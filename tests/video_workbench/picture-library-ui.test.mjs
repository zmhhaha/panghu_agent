import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {buildPictureProject, buildPictureExperiment, pictureAssetUrl, pictureDefaultCandidate,
  pictureCandidates, pictureIsActive, validateReferenceFile, pictureCandidateRole} from '../../video_workbench/animation_lab_web/picture-model.mjs';
import {PictureLibraryController, picturePendingStorage, referenceBody, renderPictureDetail, renderPictureCard, mountPictureLibrary} from '../../video_workbench/animation_lab_web/picture-library.mjs';

const root = new URL('https://video-service.panghuer.top/dev/animations/');
const projectCatalog = 'api/picture-lab/catalog?view=projects&limit=15&offset=0';
const isCatalog = path => path.startsWith('api/picture-lab/catalog?');
const uuid = '00000000-0000-4000-8000-000000000001';
const fields = {title: '山石的皴擦', goal: '学习笔触怎样构成体积', width: 1280, height: 720, max_rounds: 3, max_minutes: 15};
const project = (extra = {}) => ({id: 'picture-project-1', title: fields.title, goal: fields.goal, state: 'completed',
  references: [{id: 'ref-1', file_name: 'reference.png', url: '/api/picture-lab/references/ref-1/media'}],
  experiments: [{id: 'exp-1', state: 'completed', request_id: uuid, mode: 'new', frozen: {goal: fields.goal, use_wikiskill: false}, candidates: []}],
  candidates: [], ...extra});
const candidate = (id, extra = {}) => ({id, work_kind: 'reproduction',
  picture_url: '/api/picture-lab/projects/picture-project-1/artifacts/' + id + '-png',
  source_url: '/api/picture-lab/projects/picture-project-1/artifacts/' + id + '-source',
  receipt_url: '/api/picture-lab/projects/picture-project-1/artifacts/' + id + '-receipt', ...extra});
const catalog = (projects = [], extra = {}) => ({availability: {enabled: true}, csrf_token: 'csrf', owner_key: 'owner-test', projects, ...extra});
const page = (total, offset = 0) => ({pagination: {limit: 15, offset, total}});
function memoryStorage() {
  const values = new Map(); return {getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key)};
}
function deferred() { let resolve; const promise = new Promise(done => { resolve = done; }); return {promise, resolve}; }
function fakeIndexedDB({abortWrites = false} = {}) {
  const values = new Map(), stores = new Set();
  const database = {objectStoreNames: {contains: name => stores.has(name)}, createObjectStore: name => stores.add(name),
    transaction: (_name, mode) => {
      const tx = {aborted: false, abort: () => { tx.aborted = true; tx.onabort?.(); }, objectStore: () => Object.fromEntries(['get', 'put', 'delete'].map(method => [method, (first, second) => {
        const request = {};
        queueMicrotask(() => {
          if (tx.aborted) return;
          if (mode === 'readwrite' && abortWrites) { tx.abort(); return; }
          if (method === 'put') values.set(second, first);
          else if (method === 'delete') values.delete(first);
          request.result = method === 'get' ? values.get(first) : undefined;
          request.onsuccess?.(); queueMicrotask(() => { if (!tx.aborted) tx.oncomplete?.(); });
        }); return request;
      }]))}; return tx;
    }};
  return {values, open: () => { const request = {};
    queueMicrotask(() => { request.result = database; request.onupgradeneeded?.(); request.onsuccess?.(); }); return request; }};
}
function harness(handler = () => catalog(), options = {}) {
  const requests = [], timers = new Map(); let sequence = 0;
  const controller = new PictureLibraryController({root, uuid: () => uuid, storage: memoryStorage(),
    request: async (path, request = {}) => { requests.push({path, request}); return handler(path, request); },
    schedule: fn => { timers.set(++sequence, fn); return sequence; }, unschedule: id => timers.delete(id), ...options});
  return {controller, requests, timers};
}
class Element {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.attributes = {}; this.handlers = {}; this._text = ''; this.open = false; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this._text = ''; this.children = items; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  querySelectorAll(tag) { return all(this).filter(node => node !== this && node.tagName === tag.toUpperCase()); }
  querySelector(tag) { return this.querySelectorAll(tag)[0] ?? null; }
  focus() {}
}
const doc = {createElement: tag => new Element(tag), createDocumentFragment: () => new Element('fragment')};
const all = node => [node, ...node.children.flatMap(all)];
const buttons = node => all(node).filter(child => child.tagName === 'BUTTON');

test('a new image project transmits actual reference identities, a separate output size, static criteria and explicit knowledge choice', () => {
  const body = buildPictureProject({...fields, width: 960, height: 540, use_wikiskill: false,
    criteria_text: '笔触参与造型\n远景与近景浓淡分明'}, ['reference-one'], uuid);
  assert.equal(body.width, 960); assert.equal(body.height, 540);
  assert.equal(body.use_wikiskill, false); assert.deepEqual(body.reference_ids, ['reference-one']);
  assert.deepEqual(body.criteria, ['笔触参与造型', '远景与近景浓淡分明']);
  assert.equal(body.max_rounds, 3); assert.equal(body.max_seconds, 900);
  for (const field of ['duration_seconds', 'fps', 'reference_url', 'source']) assert.equal(Object.hasOwn(body, field), false);
  assert.throws(() => buildPictureProject(fields, [], uuid), /参考/);
  assert.throws(() => buildPictureProject({...fields, max_minutes: 61}, ['ref'], uuid), /时间/);
  assert.throws(() => buildPictureProject({...fields, width: 1921}, ['ref'], uuid), /宽度/);
  assert.throws(() => buildPictureProject({...fields, use_wikiskill: 'false'}, ['ref'], uuid), /明确/);
});

test('continue binds the selected reproduction; fresh drops old source selections and retry preserves original inputs', () => {
  const common = {...fields, feedback: '石面皴擦需要更有转折', base_candidate_id: 'candidate-one', use_wikiskill: false};
  assert.equal(buildPictureExperiment({...common, mode: 'continue'}, uuid).base_candidate_id, 'candidate-one');
  const fresh = buildPictureExperiment({...common, mode: 'fresh', source: {files: []}}, uuid);
  assert.equal(fresh.use_wikiskill, false); assert.equal(Object.hasOwn(fresh, 'base_candidate_id'), false);
  assert.equal(Object.hasOwn(fresh, 'source'), false);
  assert.deepEqual(buildPictureExperiment({...common, mode: 'retry', max_rounds: 8, max_minutes: 60}, uuid), {request_id: uuid, mode: 'retry'});
  assert.throws(() => buildPictureExperiment({mode: 'continue'}, uuid), /改善/);
});

test('the upload contains the exact selected PNG bytes, without replacing them with textual descriptions or a URL', async () => {
  const bytes = Uint8Array.from([137, 80, 78, 71, 13, 10, 26, 10]);
  const file = {name: 'reference.png', type: 'image/png', size: bytes.length, arrayBuffer: async () => bytes.buffer};
  const body = await referenceBody(file, uuid);
  assert.deepEqual([...Buffer.from(body.content_base64, 'base64')], [...bytes]);
  assert.equal(body.mime_type, 'image/png'); assert.equal(body.file_name, 'reference.png');
  assert.throws(() => validateReferenceFile({...file, type: 'image/svg+xml'}), /PNG/);
  assert.throws(() => validateReferenceFile({...file, size: 8 * 1024 * 1024 + 1}), /8 MB/);
  await assert.rejects(() => referenceBody({...file, size: 9}, uuid), /变化/);
});

test('all image and source URLs stay in the authenticated picture API, including executor-root URLs', () => {
  assert.equal(pictureAssetUrl('/api/picture-lab/references/ref/media', root), root.href + 'api/picture-lab/references/ref/media');
  for (const value of ['https://evil.example/image.png', 'javascript:alert(1)', 'data:image/png;base64,AA',
    '/api/method-lab/catalog', 'api/picture-lab/%2e%2e/secret', 'api/picture-lab/a%2fb',
    'api/picture-lab/catalog?run=true', 'api/picture-lab/catalog#part']) assert.equal(pictureAssetUrl(value, root), null, value);
});

test('opening and polling an active picture project only read state; disabled availability never starts a task', async () => {
  const running = project({state: 'running', experiments: [{id: 'exp', state: 'running'}]});
  const h = harness(path => isCatalog(path) ? catalog([running]) : running);
  await h.controller.refresh(); await h.controller.open(running.id);
  const timer = [...h.timers.entries()][0]; h.timers.delete(timer[0]); await timer[1]();
  assert.ok(h.requests.length >= 4); assert.ok(h.requests.every(row => !row.request.method));
  h.controller.destroy(); assert.equal(h.timers.size, 0);
  const disabled = harness(() => catalog([], {availability: {enabled: false, reason: '尚未准入'}}));
  await disabled.controller.refresh(); assert.equal(await disabled.controller.start(fields, null), false);
  assert.equal(disabled.requests.length, 1);
});

test('new project submission uploads once and starts one immutable paid request; a successful detail response needs no further execution', async () => {
  const bytes = new Uint8Array([1, 2, 3]);
  const h = harness((path, request) => path.endsWith('references') ? {id: 'ref-1'}
    : request.method === 'POST' ? project({state: 'queued', experiments: [{id: 'exp-1', state: 'queued'}]}) : catalog());
  await h.controller.refresh();
  assert.equal(await h.controller.start(fields, {name: 'ref.png', type: 'image/png', size: 3, arrayBuffer: async () => bytes.buffer}), true);
  assert.deepEqual(h.requests.map(row => row.path), [projectCatalog, 'api/picture-lab/references', 'api/picture-lab/projects']);
  assert.equal(JSON.parse(h.requests.at(-1).request.body).request_id, uuid); assert.equal(h.controller.state.pending, null);
  assert.equal(h.controller.state.detail.id, 'picture-project-1');
});

test('unknown submission persists across reload and explicit replay sends exactly the same key and frozen content', async () => {
  const storage = memoryStorage(), original = buildPictureProject(fields, ['ref'], uuid);
  const first = harness((_path, request) => { if (request.method) throw Error('网络中断'); return catalog(); }, {storage});
  await first.controller.refresh(); assert.equal(await first.controller.send('api/picture-lab/projects', original), false);
  original.goal = 'mutated outside';
  const second = harness((path, request) => request.method ? project() : catalog(), {storage, uuid: () => '00000000-0000-4000-8000-000000000099'});
  await second.controller.refresh(); assert.ok(second.controller.state.pending); assert.equal(await second.controller.replayPending(), true);
  const replay = JSON.parse(second.requests.find(row => row.request.method).request.body);
  assert.equal(replay.request_id, uuid); assert.equal(replay.goal, fields.goal); assert.equal(second.controller.state.pending, null);
});

test('catalog request identity can reconcile a lost new-project response without a second POST', async () => {
  const h = harness(() => catalog([project({request_id: uuid})]));
  await h.controller.refresh();
  await h.controller.setPending({path: 'api/picture-lab/projects', body: buildPictureProject(fields, ['ref'], uuid)});
  await h.controller.refresh(); assert.equal(h.controller.state.pending, null);
  assert.equal(h.controller.state.detail.id, 'picture-project-1'); assert.equal(h.requests.length, 2);
  assert.equal(h.requests[0].request.method, undefined);
});

test('running experiments reject next feedback and adoption; stopping is an explicit request without new generation', async () => {
  const running = project({state: 'running', experiments: [{id: 'exp', state: 'running'}]});
  const h = harness((path, request) => request.method ? project({state: 'stopping', experiments: [{id: 'exp', state: 'stopping'}]}) : isCatalog(path) ? catalog() : running);
  await h.controller.refresh(); await h.controller.open(running.id);
  assert.equal(await h.controller.experiment({mode: 'continue', feedback: '修改'}), false);
  assert.equal(await h.controller.adopt('candidate-1'), false);
  assert.equal(await h.controller.stop(), true); assert.equal(h.requests.length, 3);
  assert.equal(h.requests[2].path, 'api/picture-lab/projects/picture-project-1/stop');
  assert.deepEqual(JSON.parse(h.requests[2].request.body), {});
});

test('reproduction and transfer stay inside one project; adopted output wins over a newer internal best', () => {
  const one = candidate('one'), two = candidate('two'), transfer = candidate('transfer', {work_kind: 'transfer'});
  const p = project({candidates: [one, two, transfer], best_candidate_id: 'two', adopted_candidate_id: 'one'});
  assert.equal(pictureCandidates(p).length, 3); assert.equal(pictureDefaultCandidate(p).id, 'one');
  assert.equal(pictureDefaultCandidate(p, 'transfer').id, 'transfer'); assert.equal(pictureCandidateRole(transfer), '换内容验证作品');
  assert.equal(pictureIsActive(p), false);
});

test('picture aesthetics belong to the selected output and leave historical reviews unchanged', () => {
  const review = {summary: '形态对照', score: 88, aesthetics: {
    depth: {status: 'positive', frame_ids: ['photo-1'], evidence: '前后景区分清楚', suggestion: ''}}};
  const p = project({candidates: [candidate('one', {review}), candidate('two')], best_candidate_id: 'one'});
  const panel = all(renderPictureDetail(doc, p, {root})).find(item => item.className?.includes('aesthetic-review'));
  assert.match(panel.textContent, /空间层次表现良好.*前后景区分清楚.*photo-1/);
  assert.doesNotMatch(panel.textContent, /88/);
  assert.doesNotMatch(renderPictureDetail(doc, p, {root, selection: 'two'}).textContent, /视觉美学评价/);
});

test('detail compares real reference and result, provides source and receipt, and never exposes edit controls while running', () => {
  const p = project({candidates: [candidate('one')], best_candidate_id: 'one'});
  const detail = renderPictureDetail(doc, p, {root});
  const images = all(detail).filter(row => row.tagName === 'IMG'); assert.equal(images.length, 2);
  assert.match(images[0].src, /references\/ref-1\/media$/); assert.match(images[1].src, /artifacts\/one-png$/);
  assert.ok(all(detail).some(row => row.tagName === 'A' && row.textContent === '下载绘制源码' && row.href.endsWith('one-source')));
  assert.ok(all(detail).some(row => row.tagName === 'A' && row.textContent === '下载渲染回执' && row.href.endsWith('one-receipt')));
  assert.match(detail.textContent, /连续运动与声音尚未验证/); assert.match(detail.textContent, /尚未发起换内容验证/);
  const active = renderPictureDetail(doc, {...p, experiments: [{id: 'exp', state: 'running'}]}, {root});
  const labels = buttons(active).map(row => row.textContent);
  assert.ok(labels.includes('停止本次实验')); assert.equal(labels.includes('继续优化'), false);
  assert.equal(labels.includes('从零重做'), false); assert.equal(labels.includes('采用为默认作品'), false);
});

test('source-only failed candidates keep their download and retry but cannot continue or become the adopted image', async () => {
  const sourceOnly = candidate('source-only', {picture_url: null, receipt_url: null});
  const p = project({state: 'failed', candidates: [sourceOnly],
    experiments: [{id: 'exp', state: 'failed'}]});
  const detail = renderPictureDetail(doc, p, {root});
  const labels = buttons(detail).map(row => row.textContent);
  assert.ok(labels.includes('技术重试')); assert.ok(labels.includes('从零重做'));
  assert.equal(labels.includes('继续优化'), false); assert.equal(labels.includes('采用为默认作品'), false);
  assert.match(detail.textContent, /图片未完成/); assert.match(detail.textContent, /绘制源码已保存/);
  assert.ok(all(detail).some(row => row.tagName === 'A' && row.textContent === '下载绘制源码'));
  assert.equal(all(detail).filter(row => row.tagName === 'IMG').length, 1);
  const h = harness(path => isCatalog(path) ? catalog() : p);
  await h.controller.refresh(); await h.controller.open(p.id);
  assert.equal(await h.controller.experiment({mode: 'continue', feedback: '继续', base_candidate_id: sourceOnly.id}), false);
  assert.equal(await h.controller.adopt(sourceOnly.id), false);
  assert.equal(h.requests.some(row => row.request.method), false);
});

test('transfer validation images cannot be continued or adopted as reproduction baselines', async () => {
  const transfer = candidate('transfer', {work_kind: 'transfer'}), p = project({candidates: [transfer]});
  const detail = renderPictureDetail(doc, p, {root});
  assert.equal(buttons(detail).some(row => ['继续优化', '采用为默认作品'].includes(row.textContent)), false);
  const h = harness(path => isCatalog(path) ? catalog() : p);
  await h.controller.refresh(); await h.controller.open(p.id);
  assert.equal(await h.controller.experiment({mode: 'continue', feedback: '继续', base_candidate_id: transfer.id}), false);
  assert.equal(await h.controller.adopt(transfer.id), false);
  assert.equal(h.requests.some(row => row.request.method), false);
});

test('untrusted titles, reviews and goals stay text; malicious artifact URLs do not become images or anchors', () => {
  const p = project({title: '<img src=x onerror=alert(1)>', goal: '<script>evil()</script>',
    candidates: [candidate('one', {picture_url: 'https://evil.example/image.png', source_url: 'javascript:evil()', review: {summary: '<svg onload=evil()>'}})]});
  const detail = renderPictureDetail(doc, p, {root});
  assert.equal(all(detail).filter(row => row.tagName === 'IMG').length, 1); assert.match(detail.textContent, /<svg onload/);
  assert.equal(all(detail).some(row => /evil\.example|javascript:/.test(row.href ?? '')), false);
  const card = renderPictureCard(doc, p, {root, onOpen: () => {}}); assert.match(card.textContent, /<img src=x/);
});

test('exact role input inspection is lazy and read-only', async () => {
  const inspected = [], detail = renderPictureDetail(doc, project(), {root, onInspect: async id => { inspected.push(id); return {input: {goal: 'actual goal'}}; }});
  assert.equal(inspected.length, 0);
  const section = all(detail).find(row => row.tagName === 'DETAILS' && row.children[0]?.textContent === '查看实际 Agent 输入');
  section.open = true; await section.handlers.toggle(); assert.deepEqual(inspected, ['exp-1']);
  assert.match(section.textContent, /actual goal/); await section.handlers.toggle(); assert.equal(inspected.length, 1);
});

test('navigation exposes the independent image and video libraries with the documented picture JSON contract', () => {
  const base = new URL('../../video_workbench/animation_lab_web/', import.meta.url);
  for (const name of ['method-gallery.html', 'knowledge.html', 'picture-library.html', 'video-library.html']) {
    const html = readFileSync(new URL(name, base), 'utf8'); assert.match(html, /href="\.\/picture-library\.html"/);
    assert.match(html, /workspace-nav/); assert.match(html, /href="\.\/video-library\.html"/);
  }
  const contract = JSON.parse(readFileSync(new URL('picture-api.openapi.json', base), 'utf8'));
  assert.equal(contract.servers[0].url, root.href + 'api/picture-lab');
  for (const path of ['/catalog', '/references', '/projects', '/projects/{project_id}/experiments', '/projects/{project_id}/stop', '/projects/{project_id}/adopt']) assert.ok(contract.paths[path]);
  assert.equal(contract.components.schemas.ProjectStart.properties.use_wikiskill.default, true);
  assert.deepEqual(contract.components.schemas.ExperimentStart.allOf[0].then.not.anyOf.map(row => row.required[0]),
    ['feedback', 'base_candidate_id', 'use_wikiskill', 'max_rounds', 'max_seconds', 'capability_selection', 'allow_collaboration', 'allow_probes', 'approve_candidate']);
});

test('internal rendered studies appear in experiment evidence without entering ordinary picture versions or cards', () => {
  const internal=candidate('probe',{role:'internal_probe',probe_id:'dry-brush',review:{summary:'Observed texture',score:60}});
  const p=project({candidates:[candidate('work')],experiments:[{id:'exp-1',state:'running',mode:'new',frozen:{},
    learning_progress:{phase:'probe_review',probes:[{id:'dry-brush',goal:'texture study',status:'authored'}],components:[]},internal_attempts:[internal]}]});
  const detail=renderPictureDetail(doc,p,{root});
  assert.match(detail.textContent,/本次学习过程/);assert.match(detail.textContent,/内部小样：dry-brush/);
  assert.match(detail.textContent,/Observed texture/);
  assert.equal(buttons(detail).filter(row=>row.textContent.startsWith('复现')).length,1);
  const card=renderPictureCard(doc,p,{root,onOpen:()=>{}});
  assert.match(card.textContent,/1 份作品/);assert.doesNotMatch(card.textContent,/dry-brush|texture study/);
});

test('a failed catalogue read clears write readiness and stale CSRF cannot submit another operation', async () => {
  let reads = 0;
  const h = harness((_path, request) => {
    assert.equal(request.method, undefined);
    if (++reads === 1) return catalog();
    const failure = Error('expired'); failure.status = 403; throw failure;
  });
  await h.controller.refresh(); assert.equal(h.controller.enabled(), true);
  await h.controller.refresh(); assert.equal(h.controller.enabled(), false);
  assert.equal(h.controller.state.catalog.csrf_token, '');
  assert.equal(await h.controller.send('api/picture-lab/projects', buildPictureProject(fields, ['ref'], uuid)), false);
  assert.equal(h.requests.length, 2);
});

test('pending operations remain isolated by authenticated owner across account changes', async () => {
  const store = memoryStorage(); let owner = 'first-owner';
  const h = harness((_path, request) => { if (request.method) throw Error('lost response'); return catalog([], {owner_key: owner}); }, {storage: store});
  await h.controller.refresh();
  await h.controller.send('api/picture-lab/projects', buildPictureProject(fields, ['ref'], uuid));
  assert.ok(h.controller.state.pending);
  owner = 'second-owner'; await h.controller.refresh();
  assert.equal(h.controller.state.pending, null); assert.equal(h.controller.state.detail, null);
  assert.equal(await h.controller.replayPending(), false);
  owner = 'first-owner'; await h.controller.refresh();
  assert.equal(h.controller.state.pending.owner_key, 'first-owner');
  assert.equal(h.requests.filter(row => row.request.method).length, 1);
});

test('a malformed success acknowledgement retains the original identity for reconciliation', async () => {
  const h = harness((_path, request) => request.method ? {} : catalog());
  await h.controller.refresh();
  assert.equal(await h.controller.send('api/picture-lab/projects', buildPictureProject(fields, ['ref'], uuid)), false);
  assert.equal(h.controller.state.pending.body.request_id, uuid);
  assert.equal(await h.controller.start(fields, null), false);
  assert.equal(h.requests.filter(row => row.request.method).length, 1);
});

test('unwritable pending storage rejects a paid submission before POST', async () => {
  const h = harness(() => catalog(), {storage: {getItem: () => null, setItem: () => { throw Error('quota'); }, removeItem: () => {}}});
  await h.controller.refresh();
  await assert.rejects(() => h.controller.send('api/picture-lab/projects', buildPictureProject(fields, ['ref'], uuid)), /存储空间/);
  assert.equal(h.requests.filter(row => row.request.method).length, 0);
});

test('late detail reads never replace the project most recently opened', async () => {
  let resolveOld;
  const waiting = new Promise(resolve => { resolveOld = resolve; });
  const h = harness(path => path.endsWith('/old') ? waiting : isCatalog(path) ? catalog() : project({id: 'new'}));
  await h.controller.refresh(); const older = h.controller.open('old'); await h.controller.open('new');
  resolveOld(project({id: 'old'})); await older;
  assert.equal(h.controller.state.detail.id, 'new');
});

test('a lost stop response is reconciled from terminal state without repeated stop POSTs', async () => {
  let stopped = false;
  const h = harness((_path, request) => {
    if (request.method) { stopped = true; throw Error('response lost'); }
    return catalog([project({state: stopped ? 'cancelled' : 'running', experiments: []})]);
  });
  await h.controller.refresh();
  await h.controller.send('api/picture-lab/projects/picture-project-1/stop', {});
  assert.ok(h.controller.state.pending); await h.controller.refresh();
  assert.equal(h.controller.state.pending, null);
  assert.equal(h.requests.filter(row => row.request.method).length, 1);
});

test('an 8 MiB reference exceeding normal Web Storage quota is durably saved through IndexedDB before upload', async () => {
  const database = fakeIndexedDB(), storage = picturePendingStorage(database);
  const bytes = new Uint8Array(8 * 1024 * 1024).fill(131);
  let persisted;
  const h = harness((path, request) => {
    if (!request.method) return catalog();
    if (path.endsWith('references')) {
      persisted = [...database.values.values()][0];
      assert.ok(persisted.length > 5 * 1024 * 1024);
      const quotaStorage = {setItem: (_key, value) => { if (value.length > 5 * 1024 * 1024) throw Error('QuotaExceededError'); }};
      assert.throws(() => quotaStorage.setItem('pending', persisted), /QuotaExceededError/);
      assert.equal(JSON.parse(persisted).body.content_base64.length, Math.ceil(bytes.length / 3) * 4);
      throw Error('upload response unknown');
    }
    throw Error('a project must not start without an acknowledged upload');
  }, {storage});
  await h.controller.refresh();
  assert.equal(await h.controller.start(fields, {name: 'large.png', type: 'image/png', size: bytes.length, arrayBuffer: async () => bytes.buffer}), false);
  assert.equal(h.requests.filter(row => row.request.method).length, 1);
  assert.equal(JSON.parse(persisted).continuation.body.request_id, uuid);
  const reload = harness(() => catalog(), {storage: picturePendingStorage(database)});
  await reload.controller.refresh();
  assert.equal(reload.controller.state.pending.body.content_base64, JSON.parse(persisted).body.content_base64);
  assert.equal(reload.requests.some(row => row.request.method), false);
});

test('unknown reference upload reloads without POST and explicit replay retains both original identities and frozen project brief', async () => {
  const storage = picturePendingStorage(fakeIndexedDB()), bytes = new Uint8Array([1, 2, 3]);
  let count = 0;
  const first = harness((_path, request) => { if (request.method) throw Error('lost upload response'); return catalog(); },
    {storage, uuid: () => '00000000-0000-4000-8000-' + String(++count).padStart(12, '0')});
  await first.controller.refresh();
  const mutableFields = {...fields};
  assert.equal(await first.controller.start(mutableFields, {name: 'ref.png', type: 'image/png', size: 3, arrayBuffer: async () => bytes.buffer}), false);
  const original = structuredClone(first.controller.state.pending); mutableFields.goal = 'changed later';
  const second = harness((path, request) => !request.method ? catalog() : path.endsWith('references') ? {id: 'saved-reference'} : project(), {storage});
  await second.controller.refresh();
  assert.deepEqual(second.requests.map(row => row.path), [projectCatalog]);
  assert.equal(await second.controller.replayPending(), true);
  const posts = second.requests.filter(row => row.request.method);
  assert.deepEqual(JSON.parse(posts[0].request.body), original.body);
  assert.deepEqual(JSON.parse(posts[1].request.body), {...original.continuation.body, reference_ids: ['saved-reference']});
  assert.equal(JSON.parse(posts[1].request.body).goal, fields.goal);
  assert.notEqual(original.body.request_id, original.continuation.body.request_id);
  assert.equal(second.controller.state.pending, null);
});

test('known upload and unknown project submission only replay the original project, without another upload or request identity', async () => {
  const storage = picturePendingStorage(fakeIndexedDB()), bytes = new Uint8Array([7]);
  const first = harness((path, request) => !request.method ? catalog() : path.endsWith('references') ? {id: 'ref-known'} : Promise.reject(Error('project response lost')), {storage});
  await first.controller.refresh();
  assert.equal(await first.controller.start(fields, {name: 'ref.png', type: 'image/png', size: 1, arrayBuffer: async () => bytes.buffer}), false);
  const original = structuredClone(first.controller.state.pending);
  assert.equal(original.path, 'api/picture-lab/projects');
  assert.equal(original.body.content_base64, undefined); assert.equal(original.continuation, undefined);
  const second = harness((_path, request) => request.method ? project() : catalog(), {storage});
  await second.controller.refresh();
  assert.deepEqual(second.requests.map(row => row.path), [projectCatalog, projectCatalog + '&request_id=' + uuid]);
  assert.equal(await second.controller.replayPending(), true);
  assert.equal(second.requests.find(row => row.request.method).path, original.path);
  assert.deepEqual(JSON.parse(second.requests.find(row => row.request.method).request.body), original.body);
});

test('failed IndexedDB persistence prevents reference upload and every paid project request', async () => {
  const h = harness(() => catalog(), {storage: picturePendingStorage(fakeIndexedDB({abortWrites: true}))});
  await h.controller.refresh();
  await assert.rejects(() => h.controller.start(fields, {name: 'ref.png', type: 'image/png', size: 1, arrayBuffer: async () => new Uint8Array([1]).buffer}), /存储空间/);
  assert.equal(h.requests.some(row => row.request.method), false);
  assert.equal(h.controller.state.pending, null); assert.equal(h.controller.state.busy, false);
});

test('a known upload never starts paid work until the frozen project continuation has committed to durable storage', async () => {
  const saved = new Map(); let writes = 0;
  const storage = {getItem: async key => saved.get(key) ?? null,
    setItem: async (key, value) => { if (++writes === 2) throw Error('quota after upload'); saved.set(key, value); },
    removeItem: async key => saved.delete(key)};
  const h = harness((path, request) => !request.method ? catalog() : path.endsWith('references') ? {id: 'known-ref'} : project(), {storage});
  await h.controller.refresh();
  assert.equal(await h.controller.start(fields, {name: 'ref.png', type: 'image/png', size: 1, arrayBuffer: async () => new Uint8Array([1]).buffer}), false);
  const original = structuredClone(h.controller.state.pending);
  assert.equal(original.path, 'api/picture-lab/references');
  assert.equal(h.requests.filter(row => row.request.method).length, 1);
  assert.equal(await h.controller.replayPending(), true);
  const posts = h.requests.filter(row => row.request.method);
  assert.deepEqual(JSON.parse(posts[0].request.body), JSON.parse(posts[1].request.body));
  assert.equal(posts.filter(row => row.path.endsWith('projects')).length, 1);
  assert.equal(JSON.parse(posts[2].request.body).request_id, original.continuation.body.request_id);
});

test('unavailable durable storage fails closed before any upload instead of falling back to volatile memory', async () => {
  const h = harness(() => catalog(), {storage: picturePendingStorage(null)});
  await h.controller.refresh();
  assert.equal(h.controller.enabled(), false); assert.equal(h.controller.state.pendingInvalid, true);
  assert.equal(await h.controller.start(fields, null), false);
  assert.equal(h.requests.some(row => row.request.method), false);
});

test('another tab cannot overwrite an existing unknown request or clear a newer durable identity', async () => {
  const storage = picturePendingStorage(fakeIndexedDB());
  await storage.compareAndSetItem('owner', null, 'request-one');
  await assert.rejects(() => storage.compareAndSetItem('owner', null, 'request-two'), /另一个页面/);
  assert.equal(await storage.getItem('owner'), 'request-one');
  await storage.compareAndSetItem('owner', 'request-one', 'request-two');
  await assert.rejects(() => storage.compareAndSetItem('owner', 'request-one', null), /另一个页面/);
  assert.equal(await storage.getItem('owner'), 'request-two');
});

test('a delayed previous-owner pending read cannot overwrite the current owner or its request', async () => {
  const oldRead = deferred(), entered = deferred(); let owner = 'owner-old';
  const stored = {schema: 'video.picture-learning-pending.v1', owner_key: 'owner-old', path: 'api/picture-lab/projects', body: buildPictureProject(fields, ['ref'], uuid)};
  const h = harness(() => catalog([], {owner_key: owner}), {storage: {
    getItem: key => { if (key.endsWith('owner-old')) { entered.resolve(); return oldRead.promise; } return Promise.resolve(null); },
    setItem: async () => {}, removeItem: async () => {},
  }});
  const older = h.controller.refresh(); await entered.promise;
  owner = 'owner-new'; await h.controller.refresh();
  oldRead.resolve(JSON.stringify(stored)); await older;
  assert.equal(h.controller.state.owner_key, 'owner-new'); assert.equal(h.controller.state.catalog.owner_key, 'owner-new');
  assert.equal(h.controller.state.pending, null); assert.equal(h.controller.state.pendingLoading, false);
  assert.equal(h.requests.some(row => row.request.method), false);
});

test('owner changes while an async save is pending never POST the previous owners request', async () => {
  const blocked = deferred(), entered = deferred(), saved = new Map(); let owner = 'owner-old';
  const storage = {getItem: async key => saved.get(key) ?? null, setItem: async (key, value) => {
    entered.resolve(); await blocked.promise; saved.set(key, value);
  }, removeItem: async key => saved.delete(key)};
  const h = harness(() => catalog([], {owner_key: owner}), {storage});
  await h.controller.refresh();
  const submit = h.controller.send('api/picture-lab/projects', buildPictureProject(fields, ['ref'], uuid)); await entered.promise;
  owner = 'owner-new'; await h.controller.refresh(); blocked.resolve();
  assert.equal(await submit, false); assert.equal(h.controller.state.pending, null);
  assert.equal(h.requests.some(row => row.request.method), false);
  owner = 'owner-old'; await h.controller.refresh();
  assert.equal(h.controller.state.pending.body.request_id, uuid);
  assert.equal(h.requests.some(row => row.request.method), false);
});

test('an upload response arriving after account change cannot advance into a paid project in that account', async () => {
  const response = deferred(), entered = deferred(); let owner = 'owner-old';
  const storage = picturePendingStorage(fakeIndexedDB());
  const h = harness((_path, request) => {
    if (request.method) { entered.resolve(); return response.promise; }
    return catalog([], {owner_key: owner});
  }, {storage});
  await h.controller.refresh();
  const submit = h.controller.start(fields, {name: 'ref.png', type: 'image/png', size: 1, arrayBuffer: async () => new Uint8Array([1]).buffer});
  await entered.promise; owner = 'owner-new'; await h.controller.refresh(); response.resolve({id: 'old-reference'});
  assert.equal(await submit, false); assert.equal(h.controller.state.pending, null);
  assert.equal(h.requests.filter(row => row.request.method).length, 1);
  owner = 'owner-old'; await h.controller.refresh();
  assert.equal(h.controller.state.pending.path, 'api/picture-lab/references');
  assert.equal(h.requests.filter(row => row.request.method).length, 1);
});


test('manual picture validation requires explicit approval and keeps a separate one-round budget', () => {
  const input = {mode:'transfer',base_candidate_id:'chosen',approve_candidate:true,
    feedback:'old feedback',use_wikiskill:true,allow_probes:true,max_rounds:8};
  assert.deepEqual(buildPictureExperiment(input,uuid),{request_id:uuid,mode:'transfer',
    base_candidate_id:'chosen',approve_candidate:true,max_rounds:1,max_seconds:3600});
  assert.equal(buildPictureExperiment({...input,max_minutes:5},uuid).max_seconds,300);
  for (const approve_candidate of [undefined,false,'true'])
    assert.throws(()=>buildPictureExperiment({...input,approve_candidate},uuid),/认可/);
  assert.throws(()=>buildPictureExperiment({...input,base_candidate_id:undefined},uuid),/编号/);
  assert.equal('approve_candidate' in buildPictureExperiment({mode:'fresh'},uuid),false);
});

test('manual picture validation accepts rendered unscored work and rejects unavailable or transfer work before POST', async () => {
  const work = candidate('chosen',{status:'rendered',method:{technique:'local form'}});
  const p = project({candidates:[work],best_candidate_id:work.id});
  const view=renderPictureDetail(doc,p,{root});
  assert.ok(buttons(view).some(row=>row.textContent==='认可并验证换内容'));
  const h=harness((path,r)=>r.method?p:isCatalog(path)?catalog([p]):p);
  await h.controller.refresh();await h.controller.open(p.id);
  await assert.rejects(h.controller.experiment({mode:'transfer',base_candidate_id:work.id}),/认可/);
  for(const change of [{status:'authored'},{method:null},{method:{}},{work_kind:'transfer'},{picture_url:null}]) {
    Object.assign(work,{status:'rendered',method:{technique:'local form'},work_kind:'reproduction',
      picture_url:'/api/picture-lab/projects/picture-project-1/artifacts/chosen-png'},change);
    assert.equal(await h.controller.experiment({mode:'transfer',base_candidate_id:work.id,approve_candidate:true}),false);
  }
  assert.ok(h.requests.every(row=>!row.request.method));
  Object.assign(work,{status:'rendered',method:{technique:'local form'},work_kind:'reproduction',
    picture_url:'/api/picture-lab/projects/picture-project-1/artifacts/chosen-png'});
  assert.equal(await h.controller.experiment({mode:'transfer',base_candidate_id:work.id,approve_candidate:true}),true);
  const post=h.requests.find(row=>row.request.method);
  assert.equal(post.path,'api/picture-lab/projects/picture-project-1/experiments');
  assert.equal(JSON.parse(post.request.body).base_candidate_id,work.id);
  assert.equal(h.requests.some(row=>row.path.endsWith('/adopt')),false);
});

function pictureFormDocument() {
  const html=readFileSync(new URL('../../video_workbench/animation_lab_web/picture-library.html',import.meta.url),'utf8');
  const attributes=raw=>Object.fromEntries([...raw.matchAll(/([\w:-]+)(?:="([^"]*)")?/g)].map(([,key,value])=>[key,value??'']));
  const nodes=new Map([...html.matchAll(/<([a-z][\w-]*)\b([^>]*\bid="([^"]+)"[^>]*)>/g)].map(([,tag,raw,id])=>{
    const node=new Element(tag),attrs=attributes(raw);
    Object.assign(node,attrs,{id,attributes:attrs,defaultValue:attrs.value??'',defaultChecked:'checked'in attrs,
      checked:'checked'in attrs,hidden:'hidden'in attrs,disabled:'disabled'in attrs});
    node.value=node.defaultValue;return[id,node];
  }));
  for(const [,raw,body] of html.matchAll(/<select\b([^>]*)>([\s\S]*?)<\/select>/g)) {
    const node=nodes.get(attributes(raw).id),options=[...body.matchAll(/<option\b([^>]*)>/g)].map(([,value])=>attributes(value));
    node.defaultValue=(options.find(value=>'selected'in value)??options[0])?.value??'';node.value=node.defaultValue;
  }
  const form=nodes.get('picture-form'),body=html.match(/<form id="picture-form">([\s\S]*?)<\/form>/)[1];
  form.elements=[...body.matchAll(/\bid="([^"]+)"/g)].map(([,id])=>nodes.get(id))
    .filter(node=>['INPUT','SELECT','TEXTAREA','BUTTON'].includes(node.tagName));
  form.reset=()=>{for(const node of form.elements){node.value=node.defaultValue;node.checked=node.defaultChecked;}};
  return{getElementById:id=>nodes.get(id)??null,createElement:tag=>new Element(tag),createDocumentFragment:()=>new Element('fragment')};
}

test('picture approval form waits for submission and pins the chosen version across polling', async t => {
  const formDoc=pictureFormDocument(),get=id=>formDoc.getElementById(id),sent=[];
  const first=candidate('chosen',{status:'rendered',method:{technique:'chosen'}}),later=candidate('later',{status:'reviewed',method:{technique:'later'}});
  const p=project({candidates:[first,later],best_candidate_id:first.id});
  const fetcher=async(url,request={})=>{
    if(request.method)sent.push({path:url.pathname,body:JSON.parse(request.body)});
    return{ok:true,status:200,json:async()=>url.pathname.endsWith('/catalog')?catalog([p]):p};
  };
  const NativeFormData=globalThis.FormData;
  globalThis.FormData=class{constructor(form){this.entries=form.elements.filter(node=>node.name&&!node.disabled
    &&(node.type!=='checkbox'||node.checked)).map(node=>[node.name,node.value]);}[Symbol.iterator](){return this.entries[Symbol.iterator]();}};
  t.after(()=>{globalThis.FormData=NativeFormData;});
  const app=mountPictureLibrary(formDoc,{root,fetcher,storage:memoryStorage(),uuid:()=>uuid,schedule:()=>1,unschedule:()=>{}});
  await app.ready;
  await buttons(get('picture-cards')).find(row=>row.textContent===p.title).handlers.click();
  await buttons(get('picture-detail')).find(row=>row.textContent==='认可并验证换内容').handlers.click();
  assert.equal(sent.length,0);assert.equal(get('picture-minutes').value,'60');
  assert.equal(get('picture-learning-options').hidden,true);assert.equal(get('picture-wikiskill-field').hidden,true);
  assert.equal(get('picture-submit').textContent,'认可此版本并开始验证');
  p.best_candidate_id=later.id;p.adopted_candidate_id=later.id;await app.controller.refresh();
  get('picture-minutes').value='2';await get('picture-form').handlers.submit({preventDefault(){}});
  assert.equal(sent.length,1);
  assert.deepEqual(sent[0].body,{request_id:uuid,mode:'transfer',base_candidate_id:first.id,approve_candidate:true,max_rounds:1,max_seconds:120});
  assert.equal(sent[0].path.endsWith('/experiments'),true);
  app.destroy();
});

test('lost approved picture validation replays the original candidate and approval without adoption', async () => {
  const storage=memoryStorage(),work=candidate('chosen',{status:'rendered',method:{technique:'form'}});
  const p=project({candidates:[work],experiments:[{id:'old',state:'completed',request_id:'00000000-0000-4000-8000-000000000002'}]});
  const first=harness((path,r)=>{if(r.method)throw Error('lost');return isCatalog(path)?catalog([p]):p;},{storage});
  await first.controller.refresh();await first.controller.open(p.id);
  await first.controller.experiment({mode:'transfer',base_candidate_id:work.id,approve_candidate:true,max_minutes:2});
  const original=JSON.parse(first.requests.find(row=>row.request.method).request.body);
  p.best_candidate_id='different';
  const next=harness((path,r)=>r.method?p:isCatalog(path)?catalog([p]):p,{storage});
  await next.controller.refresh();assert.ok(next.controller.state.pending);
  assert.equal(await next.controller.replayPending(),true);
  assert.deepEqual(JSON.parse(next.requests.find(row=>row.request.method).request.body),original);
  assert.ok(next.requests.every(row=>!row.path.endsWith('/adopt')));
});

test('picture list queries the whole library, changes pages, ignores a late result and polls off-page work', async () => {
  const slow = deferred();
  const first = project({id: 'first'}), last = project({id: 'off-page', title: '月亮、黑云'});
  const h = harness(path => {
    const query = new URL(path, root).searchParams;
    if (query.get('q') === '较慢') return slow.promise;
    if (query.get('q') === '黑云') return catalog([last], {...page(1), active_count: 1});
    if (query.get('offset') === '15') return catalog([last], {...page(16, 15), active_count: 1});
    return catalog([first], {...page(16), active_count: 1});
  });
  await h.controller.refresh();
  assert.deepEqual(h.requests.map(row => row.path), [projectCatalog]);
  assert.deepEqual(h.controller.state.catalog.projects, [first]);
  assert.equal(h.timers.size, 1);
  await h.controller.refresh({offset: 15, query: ''});
  assert.equal(new URL(h.requests.at(-1).path, root).searchParams.get('offset'), '15');
  assert.deepEqual(h.controller.state.catalog.projects, [last]);
  const outdated = h.controller.refresh({offset: 0, query: '较慢'});
  await h.controller.refresh({offset: 0, query: '黑云'});
  assert.equal(new URL(h.requests.at(-1).path, root).searchParams.get('q'), '黑云');
  slow.resolve(catalog([first], page(1)));
  await outdated;
  assert.deepEqual(h.controller.state.catalog.projects, [last]);
  const timer = [...h.timers.values()][0];
  await timer();
  assert.equal(new URL(h.requests.at(-1).path, root).searchParams.get('q'), '黑云');
  assert.ok(h.requests.every(row => !row.request.method));
});

test('a saved request on an older experiment is recovered by exact owner receipt outside the current project page', async () => {
  const storage = memoryStorage(), older = {id: 'prior-project', title: '历史项目', state: 'completed'};
  const pendingPath = 'api/picture-lab/projects/' + older.id + '/experiments';
  const original = {request_id: uuid, mode: 'fresh'};
  const first = harness((path, request) => {
    if (request.method) throw Error('lost response');
    return catalog([], page(0));
  }, {storage});
  await first.controller.refresh();
  assert.equal(await first.controller.send(pendingPath, original), false);
  first.controller.destroy();
  const reopened = harness(path => {
    if (!isCatalog(path)) return project({...older, experiments: [{id: 'finished', request_id: uuid}]});
    const query = new URL(path, root).searchParams;
    const extra = query.has('request_id') ? {lookup: {project: older, request_id: uuid}} : {};
    return catalog([], {...page(0), ...extra});
  }, {storage});
  await reopened.controller.refresh();
  assert.equal(reopened.controller.state.pending, null);
  assert.equal(reopened.controller.state.detail.id, older.id);
  assert.deepEqual(reopened.requests.map(row => row.path), [projectCatalog,
    projectCatalog + '&project_id=' + older.id + '&request_id=' + uuid, 'api/picture-lab/projects/' + older.id]);
  assert.ok(reopened.requests.every(row => !row.request.method));
});

test('picture picker loads saved references on demand and keeps a selection across pages', async () => {
  const formDoc = pictureFormDocument(), get = id => formDoc.getElementById(id), requests = [];
  const fetcher = async url => {
    const filter = url.searchParams;
    requests.push(Object.fromEntries(filter));
    const offset = Number(filter.get('offset'));
    const extra = filter.get('view') === 'references'
      ? {...page(18, offset), references: [{id: 'ref-' + offset, file_name: '画面-' + offset}]}
      : page(0);
    return {ok: true, json: async () => catalog([], extra)};
  };
  const app = mountPictureLibrary(formDoc, {root, fetcher, storage: memoryStorage()});
  await app.ready;
  assert.deepEqual(requests, [{view: 'projects', limit: '15', offset: '0'}]);
  get('picture-new').handlers.click();
  get('picture-reference-source').value = 'saved';
  await get('picture-reference-source').handlers.change();
  get('picture-saved-reference').value = 'ref-0';
  get('picture-saved-reference').handlers.change();
  assert.equal(get('picture-reference-previous').disabled, true);
  assert.equal(get('picture-reference-next').disabled, false);
  await get('picture-reference-next').handlers.click();
  assert.deepEqual(requests.at(-1), {view: 'references', limit: '15', offset: '15'});
  assert.equal(get('picture-reference-next').disabled, true);
  assert.equal(get('picture-reference-previous').disabled, false);
  assert.equal(get('picture-saved-reference').value, 'ref-0');
  assert.deepEqual(get('picture-saved-reference').children.map(node => node.value), ['', 'ref-0', 'ref-15']);
  app.destroy();
});

test('a direct picture project URL opens its history without looking for it on catalogue pages', async () => {
  const formDoc = pictureFormDocument(), get = id => formDoc.getElementById(id), requests = [];
  const fetcher = async url => {
    requests.push(url);
    return {ok: true, json: async () => url.pathname.endsWith('/catalog') ? catalog([], page(150))
      : project({id: 'historical-project'})};
  };
  const location = new URL('picture-library.html?project=historical-project', root);
  const history = {replaceState: (_state, _label, url) => { location.href = url.href; }};
  const app = mountPictureLibrary(formDoc, {root, fetcher, storage: memoryStorage(), location, history});
  await app.ready;
  assert.equal(get('picture-home').hidden, true);
  assert.equal(get('picture-detail').hidden, false);
  assert.deepEqual(requests.map(url => url.pathname.split('/api/')[1]), [
    'picture-lab/catalog', 'picture-lab/projects/historical-project',
  ]);
  buttons(get('picture-detail')).find(row => row.textContent === '返回图片学习库').handlers.click();
  assert.equal(get('picture-home').hidden, false);
  assert.equal(location.searchParams.has('project'), false);
  assert.equal(app.controller.state.detail, null);
  app.destroy();
});
