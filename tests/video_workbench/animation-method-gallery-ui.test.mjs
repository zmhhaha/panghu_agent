import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {
  MethodGalleryController, mountMethodGallery, buildCommissionRequest, buildTransferRequest, methodAssetUrl, methodStateLabel, layoutPreviewDetail, continuationFeedback, continuationDuration,
  publicationSelection, publicationApprovalBinding, methodsPublished, canPublish, renderMethodMedia, renderMethodCard, renderMethodDetail,
} from '../../video_workbench/animation_lab_web/method-gallery.mjs';

const root = new URL('https://video-service.panghuer.top/dev/animations/');
const firstId = '00000000-0000-4000-8000-000000000001';
const secondId = '00000000-0000-4000-8000-000000000002';
const fields = {title: '群体筛选', goal: '理解筛选如何改变统计值', duration_seconds: 24, max_rounds: 3, max_minutes: 15};
const candidate = (id = 'clip-1') => ({id, title: '完整筛选过程', technical_status: 'passed',
  media_url: 'api/method-lab/commissions/commission-1/candidates/' + id + '/media',
  demonstration_id: 'demonstration-' + id});
const run = (changes = {}) => ({id: 'commission-1', request_id: firstId, title: fields.title, goal: fields.goal,
  state: 'queued', candidates: [], criteria: [], methods: [], transfers: [], ...changes});
const catalog = (commissions = [], changes = {}) => ({effects: [], commissions, csrf_token: 'csrf-test',
  availability: {enabled: true}, ...changes});
function storage() {
  const data = new Map();
  return {data, getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value),
    removeItem: key => data.delete(key)};
}
function deferred() { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return {promise, resolve, reject}; }
function harness(handler, overrides = {}) {
  const requests = [], timers = new Map(), store = overrides.storage ?? storage(); let next = 0;
  const controller = new MethodGalleryController({root, storage: store, uuid: () => firstId,
    request: async (path, options = {}) => { requests.push({path, options}); return handler(path, options); },
    schedule: fn => { const id = ++next; timers.set(id, fn); return id; }, unschedule: id => timers.delete(id),
    ...overrides});
  return {controller, requests, timers, store};
}

test('opening the gallery only reads and a disabled service retains its actual availability', async () => {
  const h = harness(() => catalog([], {availability: {enabled: false, reason: '尚未接通制作执行器'}}));
  await h.controller.refresh();
  assert.equal(h.controller.snapshot.catalog.availability.reason, '尚未接通制作执行器');
  assert.equal(await h.controller.start(fields), false);
  assert.deepEqual(h.requests.map(row => row.options.method ?? 'GET'), ['GET']);
});

test('layout preview carries no generated media, accepted evidence or publishable methods', () => {
  const detail = layoutPreviewDetail();
  assert.equal(detail.ui_preview, true);
  assert.equal(canPublish(detail), false);
  assert.equal(detail.candidates.some(row => row.media_url || row.demonstration_id), false);
  assert.deepEqual(publicationSelection(detail), {method_version_ids: [], demonstration_ids: []});
  assert.match(detail.goal, /不是已生成/);
});

test('commission input preserves reference ranges, independent budget and exact continuation candidate', () => {
  const value = buildCommissionRequest({...fields, reference_url: 'https://www.bilibili.com/video/example/',
    reference_start: '12.5', reference_end: '38', base_commission_id: 'older', base_candidate_id: 'original-clip',
    feedback: '筛选后数值变化太突然', criteria_text: '对象移动时仍可追踪\n筛选与统计变化的因果可见'}, firstId);
  assert.equal(value.duration_seconds, 24);
  assert.deepEqual(value.budget, {max_rounds: 3, max_seconds: 900});
  assert.deepEqual(value.reference, {url: 'https://www.bilibili.com/video/example/', start_seconds: 12.5, end_seconds: 38});
  assert.equal(value.base_commission_id, 'older'); assert.equal(value.base_candidate_id, 'original-clip');
  assert.deepEqual(value.criteria.map(row => row.description), ['对象移动时仍可追踪', '筛选与统计变化的因果可见']);
  assert.throws(() => buildCommissionRequest({...fields, base_commission_id: 'older'}, firstId), /修改意见/);
  assert.throws(() => buildCommissionRequest({...fields, max_rounds: 0}, firstId), /轮数/);
  assert.throws(() => buildCommissionRequest({...fields, reference_url: 'javascript:alert(1)'}, firstId), /HTTP/);
  assert.throws(() => buildCommissionRequest({...fields, reference_url: 'https://example.com', reference_start: 2}, firstId), /同时/);
});

test('retry input keeps its origin without requiring feedback or changing it into continuation or transfer', () => {
  const value = buildCommissionRequest({...fields, retry_of_commission_id: 'failed-run',
    base_commission_id: 'unrelated-base', base_candidate_id: 'unrelated-clip', feedback: ''}, firstId);
  assert.equal(value.retry_of_commission_id, 'failed-run');
  assert.equal(Object.hasOwn(value, 'base_commission_id'), false);
  assert.equal(Object.hasOwn(value, 'base_candidate_id'), false);
  assert.equal(Object.hasOwn(value, 'transfer_commission_id'), false);
  assert.deepEqual(Object.keys(value).sort(), ['budget', 'request_id', 'retry_of_commission_id']);
  assert.throws(() => buildTransferRequest({...fields, retry_of_commission_id: 'failed-run'}, firstId), /不能同时/);
});

test('supplemental review sends only a fixed review budget and original commission', () => {
  const review = {...fields, review_of_commission_id: 'original', feedback: '变更需求', max_rounds: 7,
    base_candidate_id: 'another', use_wikiskill: false, creation_mode: 'fresh', criteria_text: '新标准'};
  assert.deepEqual(buildCommissionRequest(review, firstId), {request_id: firstId, review_of_commission_id: 'original',
    budget: {max_rounds: 1, max_seconds: 1200}});
  assert.throws(() => buildCommissionRequest({...review, retry_of_commission_id: 'failed'}, firstId), /单独/);
  assert.throws(() => buildCommissionRequest({...review, review_of_commission_id: ' '}, firstId), /单独/);
  assert.throws(() => buildTransferRequest(review, firstId), /不能同时/);
});

test('fresh creation keeps effect ownership and current constraints without inheriting a creative baseline', () => {
  const value = buildCommissionRequest({...fields, creation_mode: 'fresh', effect_id: 'ink-effect',
    base_commission_id: 'old-run', base_candidate_id: 'old-clip', feedback: '旧版的全部创作指令',
    use_wikiskill: false, problem_summary_text: '岩石笔触像线束\n远山重复',
    criteria_text: '新的笔触需要参与造型', criteria_metadata: [{id: 'old-standard', requires_audio: true}]}, firstId);
  assert.equal(value.effect_id, 'ink-effect'); assert.equal(value.creation_mode, 'fresh');
  assert.equal(value.use_wikiskill, false);
  for (const field of ['base_commission_id', 'base_candidate_id', 'feedback', 'method_versions']) assert.equal(Object.hasOwn(value, field), false, field);
  assert.deepEqual(value.problem_summary, [{text: '岩石笔触像线束', source: 'developer'}, {text: '远山重复', source: 'developer'}]);
  assert.deepEqual(value.criteria, [{id: 'criterion-1', description: '新的笔触需要参与造型', requires_motion: true}]);
  assert.equal(Object.hasOwn(buildCommissionRequest({...fields, creation_mode: 'fresh', effect_id: 'ink-effect'}, firstId), 'criteria'), false);
  assert.equal(buildCommissionRequest({...fields, creation_mode: 'fresh', effect_id: 'ink-effect'}, firstId).use_wikiskill, true);
  assert.throws(() => buildCommissionRequest({...fields, creation_mode: 'fresh'}, firstId), /所属效果/);
  assert.throws(() => buildCommissionRequest({...fields, use_wikiskill: 'false'}, firstId), /明确是否/);
  const fresh = {...fields, creation_mode: 'fresh', effect_id: 'ink-effect'};
  assert.equal(buildCommissionRequest({...fresh, problem_summary_text: '山'.repeat(4000)}, firstId).problem_summary[0].text.length, 4000);
  assert.throws(() => buildCommissionRequest({...fresh, problem_summary_text: '山'.repeat(4001)}, firstId), /4000/);
  assert.throws(() => buildCommissionRequest({...fresh, problem_summary_text: Array(3).fill('山'.repeat(3000)).join('\n')}, firstId), /整体过长/);
});

test('technical retry never serializes editable creative fields or a new knowledge selection', () => {
  const value = buildCommissionRequest({retry_of_commission_id: 'failed-run', max_rounds: 1, max_minutes: 5,
    goal: '换一种完全不同的创作', creation_mode: 'fresh', effect_id: 'other', use_wikiskill: false,
    criteria_text: '修改标准', capability_selection: {creation: ['three']}, problem_summary_text: '换方向'}, firstId);
  assert.deepEqual(value, {request_id: firstId, retry_of_commission_id: 'failed-run', budget: {max_rounds: 1, max_seconds: 300}});
});

test('adopting a candidate uses the displayed effect revision without generating or publishing work', async () => {
  const detail = run({state: 'completed', effect_id: 'effect-1', representative_revision: 4,
    adopted_candidate_id: 'old', candidates: [candidate()], best_candidate_id: 'clip-1'});
  const h = harness((path, options) => options?.method === 'POST' ? detail : path.endsWith('catalog') ? catalog([detail]) : detail);
  await h.controller.refresh(); await h.controller.select(detail.id);
  assert.equal(await h.controller.adoptCandidate('clip-1'), true);
  const posts = h.requests.filter(row => row.options.method === 'POST');
  assert.equal(posts.length, 1); assert.equal(posts[0].path, 'api/method-lab/commissions/commission-1/adopt');
  assert.deepEqual(JSON.parse(posts[0].options.body), {request_id: firstId, effect_id: 'effect-1', candidate_id: 'clip-1', expected_revision: 4});
  assert.equal(h.requests.some(row => /publish|transfer/.test(row.path)), false);
  assert.equal(await h.controller.adoptCandidate('foreign-candidate'), false);
  h.controller.state.detail.baseline_candidate = candidate('inherited-baseline');
  h.controller.state.detail.candidates.push(candidate('inherited-baseline'));
  assert.equal(await h.controller.adoptCandidate('inherited-baseline'), false, 'a copied baseline is owned by its original commission');
  h.controller.state.detail.candidates.push({...candidate('retained-retry-baseline'), commission_id: 'previous-failed-run'});
  assert.equal(await h.controller.adoptCandidate('retained-retry-baseline'), false);
  assert.equal(h.requests.filter(row => row.options.method === 'POST').length, 1); h.controller.close();
});

test('only same-origin controlled method-lab media can be embedded', () => {
  assert.equal(methodAssetUrl(candidate().media_url, root), new URL(candidate().media_url, root).href);
  assert.equal(methodAssetUrl('/api/method-lab/commissions/c/candidates/v/media', root),
    'https://video-service.panghuer.top/dev/animations/api/method-lab/commissions/c/candidates/v/media');
  for (const value of ['https://evil.example/api/method-lab/media', 'javascript:alert(1)', 'data:video/mp4;base64,AA',
    '/oauth2/sign_out', 'api/method-lab/../private', 'api/method-lab/', 'api/method-lab/a%2fb/media',
    '/api/method-lab/media?token=unexpected', '/api/method-lab/media#fragment',
    'https://user:secret@video-service.panghuer.top/dev/animations/api/method-lab/media']) {
    assert.equal(methodAssetUrl(value, root), null, value);
  }
});

test('service limits and criterion evidence requirements survive continuation edits', () => {
  const value = buildCommissionRequest({...fields, duration_seconds: 60, max_rounds: 8, max_minutes: 60,
    criteria_text: '修改后的动态标准\n音效与动作对应',
    criteria_metadata: [{id: 'track', description: '旧标准', requires_motion: true, requires_audio: false,
      observation: '观察对象移动全过程'}, {id: 'sound', description: '旧音效标准', requires_audio: true}]}, firstId);
  assert.equal(value.duration_seconds, 60); assert.deepEqual(value.budget, {max_rounds: 8, max_seconds: 3600});
  assert.deepEqual(value.criteria[0], {id: 'track', description: '修改后的动态标准', requires_motion: true,
    requires_audio: false, observation: '观察对象移动全过程'});
  assert.equal(value.criteria[1].requires_audio, true);
  assert.throws(() => buildCommissionRequest({...fields, duration_seconds: 61}, firstId), /时长/);
  assert.throws(() => buildCommissionRequest({...fields, max_rounds: 9}, firstId), /轮数/);
  assert.throws(() => buildCommissionRequest({...fields, max_minutes: 1.5}, firstId), /时间/);
  assert.throws(() => buildCommissionRequest({...fields, criteria_text: Array(17).fill('观察过程').join('\n')}, firstId), /16/);
  assert.equal(buildCommissionRequest({...fields, criteria_text: '因果过程可追踪'}, firstId).criteria[0].requires_motion, true);
});

test('a transfer creates a materially different task from the selected sample and uses the transfer route', async () => {
  const input = {...fields, transfer_commission_id: 'original-commission', base_candidate_id: 'exact-best',
    transfer_dimension: 'object_count', transfer_before: '8', transfer_after: '40',
    goal: '对象数量增加后仍能追踪筛选和汇总的关联'};
  const body = buildTransferRequest(input, firstId);
  assert.equal(body.base_candidate_id, 'exact-best'); assert.equal(body.base_commission_id, undefined);
  assert.equal(Object.hasOwn(body, 'creation_mode'), false);
  assert.equal(body.use_wikiskill, true);
  assert.equal(buildTransferRequest({...input, use_wikiskill: false}, firstId).use_wikiskill, false);
  assert.equal(buildTransferRequest({...input, criteria_text: '不能用当前委托的新标准替换方法原标准'}, firstId).criteria, undefined);
  assert.deepEqual(body.structural_changes, {object_count: {before: 8, after: 40}});
  assert.throws(() => buildTransferRequest({...input, transfer_after: '8'}, firstId), /变化/);
  assert.throws(() => buildTransferRequest({...input, transfer_before: ''}, firstId), /真正改变/);
  const h = harness((path, options) => options.method ? run({id: 'transfer-new'}) : catalog());
  await h.controller.refresh(); assert.equal(await h.controller.start(input), true);
  const post = h.requests.find(row => row.options.method);
  assert.equal(post.path, 'api/method-lab/commissions/original-commission/transfer');
  assert.deepEqual(JSON.parse(post.options.body), body);
  h.controller.close();
});

test('Skill transfers bind the exact original and new goals without sending reference material or approvals', () => {
  const originalGoal = '  说明同一路径的请求如何依次完成  ';
  const input = {...fields, transfer_protocol: 'skills', transfer_original_goal: originalGoal,
    goal: '  解释多分支竞争后为何需要汇合  ', base_candidate_id: 'exact-reference',
    reference_url: 'https://example.com/original-reference', reference_start: 2, reference_end: 6,
    transfer_dimension: 'relations', transfer_before: '单一路径', transfer_after: '并行分支与汇合'};
  const body = buildTransferRequest(input, firstId);
  assert.deepEqual(body.content_changes, {before: originalGoal, after: '解释多分支竞争后为何需要汇合',
    reason: '开发者指定的结构变化：单一路径 → 并行分支与汇合'});
  assert.equal(body.content_changes.after, body.goal);
  assert.deepEqual(body.structural_changes, {relations: {before: '单一路径', after: '并行分支与汇合'}});
  assert.equal(body.reference, null);
  assert.equal(body.base_candidate_id, 'exact-reference');
  for (const field of ['transfer_protocol', 'transfer_original_goal', 'human_verification', 'acceptance']) {
    assert.equal(Object.hasOwn(body, field), false);
  }
  assert.throws(() => buildTransferRequest({...input, transfer_original_goal: ''}, firstId), /原实验/);
  assert.throws(() => buildTransferRequest({...input, goal: originalGoal}, firstId), /新的表达目标/);
  for (const dimension of ['object_count', 'timing']) {
    assert.throws(() => buildTransferRequest({...input, transfer_dimension: dimension,
      transfer_before: '8', transfer_after: '40'}, firstId), /真实的关系结构/);
  }
});

test('invalid Skill transfer content stops before persistence or a paid submission', async () => {
  const h = harness(() => catalog());
  await h.controller.refresh();
  const input = {...fields, transfer_commission_id: 'original', transfer_protocol: 'skills',
    transfer_dimension: 'relations', transfer_before: '单链', transfer_after: '分支'};
  assert.equal(await h.controller.start(input), false);
  assert.match(h.controller.snapshot.error, /确切的原始目标/);
  assert.equal(h.requests.some(row => row.options.method), false);
  assert.equal(h.store.data.size, 0);
  h.controller.close();
});

test('double click saves the original request before the only submission', async () => {
  const post = deferred(); let body;
  const h = harness((path, options) => {
    if (options.method === 'POST') {
      body = JSON.parse(options.body);
      assert.equal(JSON.parse([...h.store.data.values()][0]).request_id, body.request_id);
      return post.promise;
    }
    return catalog();
  });
  await h.controller.refresh(); const started = h.controller.start(fields);
  assert.equal(await h.controller.start(fields), false);
  post.resolve(run()); assert.equal(await started, true);
  assert.equal(h.requests.filter(row => row.options.method === 'POST').length, 1);
  assert.equal(h.controller.snapshot.pending, null); assert.equal(h.store.data.size, 0);
  h.controller.close();
});

test('a lost creation response is recovered by matching the saved request using GET, never another POST', async () => {
  const store = storage(); let admitted = false, posts = 0;
  const handler = (path, options) => {
    if (options.method === 'POST') { posts++; admitted = true; throw Error('response lost'); }
    return path.endsWith('/catalog') ? catalog(admitted ? [run()] : []) : run();
  };
  const first = harness(handler, {storage: store}); await first.controller.refresh();
  assert.equal(await first.controller.start(fields), false); assert.ok(first.controller.snapshot.pending);
  assert.equal(await first.controller.start(fields), false); first.controller.close();
  const reopened = harness(handler, {storage: store, uuid: () => assert.fail('GET recovery must not allocate a request')});
  await reopened.controller.refresh();
  assert.equal(reopened.controller.snapshot.detail.id, 'commission-1');
  assert.equal(reopened.controller.snapshot.pending, null); assert.equal(posts, 1);
  assert.ok(reopened.requests.every(row => !row.options.method)); reopened.controller.close();
});

test('retry double submission and a lost response recover the same request without spending a second budget', async () => {
  const store = storage(), response = deferred(), input = {...fields, retry_of_commission_id: 'failed-run', max_rounds: 1};
  const retried = run({id: 'retry-run', retry_of_commission_id: 'failed-run'}); let admitted = false;
  const handler = (path, options) => {
    if (options.method === 'POST') {
      admitted = true;
      assert.equal(path, 'api/method-lab/commissions');
      assert.equal(JSON.parse(options.body).retry_of_commission_id, 'failed-run');
      assert.equal(JSON.parse([...store.data.values()][0]).request_id, firstId);
      return response.promise;
    }
    return path.endsWith('/catalog') ? catalog(admitted ? [retried] : []) : retried;
  };
  const first = harness(handler, {storage: store}); await first.controller.refresh();
  const started = first.controller.start(input);
  assert.equal(await first.controller.start(input), false);
  response.reject(Error('response lost')); assert.equal(await started, false);
  assert.equal(first.requests.filter(row => row.options.method === 'POST').length, 1);
  assert.equal(first.controller.snapshot.pending.request_id, firstId); first.controller.close();
  const reopened = harness(handler, {storage: store, uuid: () => assert.fail('recovery cannot create another retry')});
  await reopened.controller.refresh();
  assert.equal(reopened.controller.snapshot.detail.id, 'retry-run');
  assert.equal(reopened.controller.snapshot.pending, null);
  assert.ok(reopened.requests.every(row => !row.options.method)); reopened.controller.close();
});

test('a supplemental review cannot target another selection, spend twice or replay an uncertain POST', async () => {
  const source = run({id: 'source', request_id: secondId, state: 'failed', evidence_state: 'needs_evidence',
    can_recheck_evidence: true, candidates: [candidate()]});
  const receipt = run({id: 'receipt', state: 'running', evidence_state: 'supplementing'});
  const input = {review_of_commission_id: source.id}, response = deferred();
  let commissions = [source];
  const h = harness((path, options) => options.method === 'POST' ? response.promise :
    path.endsWith('catalog') ? catalog(commissions) : path.endsWith('/source') ? source : receipt);
  await h.controller.refresh(); await h.controller.select(source.id);
  assert.equal(await h.controller.start({review_of_commission_id: 'other'}), false);
  const pending = h.controller.start(input);
  assert.equal(await h.controller.start(input), false);
  response.reject(Error('回执中断'));
  assert.equal(await pending, false);
  assert.equal(await h.controller.start(input), false);
  assert.equal(h.controller.snapshot.pending.review_of_commission_id, source.id);
  commissions = [receipt, source]; await h.controller.refresh();
  assert.equal(h.controller.snapshot.detail.id, receipt.id);
  assert.equal(h.controller.snapshot.pending, null);
  assert.equal(await h.controller.start(input), false);
  assert.equal(h.requests.filter(row => row.options.method === 'POST').length, 1);
});

test('a definitive media conflict clears the rejected review but leaves the source commission untouched', async () => {
  const source = run({id: 'source', state: 'completed', evidence_state: 'needs_evidence',
    can_recheck_evidence: true, candidates: [candidate()]});
  const h = harness((path, options) => {
    if (options.method === 'POST') throw Object.assign(Error('HTTP 409'), {status: 409, code: 'animation_method_media_changed'});
    return path.endsWith('catalog') ? catalog([source]) : source;
  });
  await h.controller.refresh(); await h.controller.select(source.id);
  assert.equal(await h.controller.start({review_of_commission_id: source.id}), false);
  assert.match(h.controller.snapshot.error, /恢复原始媒体/);
  assert.equal(h.controller.snapshot.detail.id, source.id);
  assert.equal(h.controller.snapshot.pending, null); assert.equal(h.store.data.size, 0);
  assert.equal(h.requests.filter(row => row.options.method === 'POST').length, 1);
});

test('missing acknowledgement blocks a replacement request and does not poll forever', async () => {
  const h = harness((path, options) => { if (options.method) throw Error('unknown'); return catalog(); });
  await h.controller.refresh(); await h.controller.start(fields); await h.controller.refresh();
  assert.ok(h.controller.snapshot.pending); assert.match(h.controller.snapshot.notice, /尚待核对/);
  assert.equal(await h.controller.start(fields), false); assert.equal(h.timers.size, 0);
  assert.equal(h.requests.filter(row => row.options.method === 'POST').length, 1);
});

test('a completed commission can be explicitly continued with a new budget without any lifetime round gate', async () => {
  let uuidIndex = 0, posts = 0;
  const h = harness((path, options) => {
    if (options.method) { const body = JSON.parse(options.body); posts++; return run({id: 'new-' + posts, request_id: body.request_id, state: 'completed'}); }
    return catalog();
  }, {uuid: () => [firstId, secondId][uuidIndex++]});
  await h.controller.refresh(); assert.equal(await h.controller.start(fields), true);
  assert.equal(await h.controller.start({...fields, base_commission_id: 'new-1', base_candidate_id: 'clip',
    feedback: '继续改善对象消失与统计的关联'}), true);
  assert.equal(posts, 2);
  const secondBody = JSON.parse(h.requests.filter(row => row.options.method)[1].options.body);
  assert.equal(secondBody.request_id, secondId); assert.equal(secondBody.base_commission_id, 'new-1');
});

test('late detail reads cannot replace the currently selected effect', async () => {
  const slow = deferred();
  const h = harness(path => path.endsWith('/old') ? slow.promise : run({id: 'new'}));
  const pending = h.controller.select('old'); await h.controller.select('new');
  slow.resolve(run({id: 'old'})); await pending;
  assert.equal(h.controller.snapshot.detail.id, 'new'); h.controller.close();
});

test('unwritable persistence prevents creation before any network mutation', async () => {
  const h = harness(() => catalog(), {storage: {getItem: () => null, setItem() { throw Error('quota'); }}});
  await h.controller.refresh(); assert.equal(await h.controller.start(fields), false);
  assert.ok(h.controller.snapshot.error);
  assert.equal(h.requests.some(row => row.options.method === 'POST'), false);
});

test('technical success never supplies publication permission or missing transfer evidence', () => {
  const detail = run({state: 'completed', candidates: [candidate()], best_candidate_id: 'clip-1',
    methods: [{id: 'method-1'}], transfers: [{demonstration_id: 'transfer-demo'}]});
  assert.equal(canPublish(detail), false);
  assert.equal(canPublish({...detail, publishable: true, transfers: []}), false);
  assert.equal(canPublish({...detail, publishable: true, publication_blockers: ['迁移未通过']}), false);
  assert.equal(canPublish({...detail, publishable: true}), true);
  assert.deepEqual(publicationSelection(detail), {method_version_ids: ['method-1'],
    demonstration_ids: ['demonstration-clip-1', 'transfer-demo']});
  assert.match(methodStateLabel('completed'), /待评价/);
});

function actualServiceDetail(changes = {}) {
  const best = {...candidate('best'), method_version_ids: ['best-method-v2'],
    media_url: '/api/method-lab/commissions/commission-1/candidates/best/media'};
  return run({schema: 'video.animation-method-lab-detail.v1', state: 'completed',
    candidates: [{...candidate('old'), method_version_ids: ['old-method-v1']}, best], best_candidate_id: 'best',
    methods: [{id: 'old-method-v1', title: '旧候选方法', status: 'candidate'},
      {id: 'best-method-v2', title: '当前最佳方法', status: 'candidate'}],
    publication_method_version_ids: ['best-method-v2'], requires_audio_verification: false,
    validations: [
      {id: 'old-reference', method_version_id: 'old-method-v1', role: 'reference', outcome: 'passed', demonstration_version_id: 'old-demo'},
      {id: 'reference-v2', method_version_id: 'best-method-v2', role: 'reference', outcome: 'incomplete', demonstration_version_id: 'demonstration-best'},
      {id: 'transfer-v2', method_version_id: 'best-method-v2', role: 'transfer', outcome: 'incomplete',
        demonstration_version_id: 'different-structure-demo', baseline_demonstration_version_id: 'demonstration-best'},
      {id: 'failed-transfer', method_version_id: 'best-method-v2', role: 'transfer', outcome: 'failed', demonstration_version_id: 'failed-demo'}],
    transfers: [{id: 'transfer-v2', method_version_id: 'best-method-v2', demonstration_version_id: 'different-structure-demo',
      role: 'transfer', outcome: 'incomplete', title: '分支汇合', goal: '追踪交错完成的请求',
      media_url: '/api/method-lab/commissions/transfer-commission/candidates/transfer/media',
      structural_changes: {relations: {before: '单路径', after: '分支与汇合'}}}],
    publication_ready: true, publishable: true, publication_blockers: [],
    summary: '保持了更清楚的对象身份', execution: [{id: 'operation', stage: 'creator', status: 'completed'}], ...changes});
}

test('actual service publication selects only the best method and its nonfailed reference and transfer evidence', () => {
  const detail = actualServiceDetail();
  assert.deepEqual(publicationSelection(detail), {method_version_ids: ['best-method-v2'],
    demonstration_ids: ['demonstration-best', 'different-structure-demo']});
  assert.equal(canPublish(detail), true);
  assert.deepEqual(publicationSelection({...detail, publication_method_version_ids: []}),
    {method_version_ids: [], demonstration_ids: []});
  const published = {...detail, methods: detail.methods.map(row => row.id === 'best-method-v2' ? {...row, status: 'published'} : row)};
  assert.equal(methodsPublished(published), true); assert.equal(canPublish(published), false);
  assert.equal(canPublish({...detail, state: 'running'}), false);
});

test('actual feedback and publication records trigger GET detail refresh without resubmitting mutations', async () => {
  let detail = actualServiceDetail();
  const h = harness((path, options) => {
    if (options.method && path.endsWith('/feedback')) return {id: 'feedback-record', commission_id: detail.id,
      candidate_id: 'best', comment: '改进节奏', source: 'explicit_developer_feedback'};
    if (options.method && path.endsWith('/publish')) {
      detail = {...detail, methods: detail.methods.map(row => ({...row, status: 'published'}))};
      return {methods: detail.methods, publication: 'published'};
    }
    return path.endsWith('/catalog') ? catalog([detail]) : detail;
  });
  await h.controller.refresh(); await h.controller.select(detail.id);
  assert.equal(await h.controller.saveFeedback({candidate_id: 'best', comment: '改进节奏'}), true);
  assert.equal(h.requests.at(-1).path, 'api/method-lab/commissions/commission-1');
  assert.equal(h.requests.at(-1).options.method, undefined);
  assert.equal(await h.controller.publish(false), false);
  assert.equal(await h.controller.publish(true, publicationApprovalBinding(detail)), true);
  const posts = h.requests.filter(row => row.options.method);
  assert.deepEqual(posts.map(row => row.path.split('/').at(-1)), ['feedback', 'publish']);
  assert.deepEqual(JSON.parse(posts[1].options.body).human_verification, {motion_watched: true, audio_listened: false});
  assert.equal(h.requests.at(-1).options.method, undefined);
  assert.equal(methodsPublished(h.controller.snapshot.detail), true);
  assert.equal(await h.controller.publish(true), false);
  h.controller.close();
});

test('publication sends human watching/listening evidence only after explicit acknowledgement', async () => {
  const detail = run({state: 'completed', candidates: [candidate()], best_candidate_id: 'clip-1',
    methods: [{id: 'method-1'}], transfers: [{demonstration_id: 'transfer-demo'}], publishable: true});
  const h = harness((path, options) => path.endsWith('/catalog') ? catalog() : detail);
  await h.controller.refresh(); await h.controller.select(detail.id);
  assert.equal(await h.controller.publish(false), false);
  assert.equal(h.requests.some(row => row.options.method), false);
  assert.equal(await h.controller.publish(true), true);
  assert.deepEqual(JSON.parse(h.requests.at(-1).options.body).human_verification,
    {motion_watched: true, audio_listened: true});
  h.controller.state.detail = {...detail, requires_audio_verification: false};
  await h.controller.publish(true);
  assert.deepEqual(JSON.parse(h.requests.at(-1).options.body).human_verification,
    {motion_watched: true, audio_listened: false});
});

test('an acknowledgement of an older displayed method/sample cannot publish a background-updated version', async () => {
  const detail = run({state: 'completed', candidates: [candidate()], best_candidate_id: 'clip-1',
    methods: [{id: 'method-1'}], transfers: [{demonstration_id: 'transfer-demo'}], publishable: true});
  const h = harness(path => path.endsWith('/catalog') ? catalog() : detail);
  await h.controller.refresh(); await h.controller.select(detail.id);
  const displayed = publicationApprovalBinding(detail);
  h.controller.state.detail = {...detail, methods: [{id: 'method-2'}]};
  assert.equal(await h.controller.publish(true, displayed), false);
  assert.match(h.controller.snapshot.error, /已经更新/);
  assert.equal(h.requests.some(row => row.options.method), false);
  assert.equal(canPublish({...detail, state: 'published'}), false);
});

test('saving feedback binds an actual candidate and never starts another commission', async () => {
  const detail = run({state: 'completed', candidates: [candidate()]});
  const h = harness(path => path.endsWith('/catalog') ? catalog() : detail);
  await h.controller.refresh(); await h.controller.select(detail.id);
  assert.equal(await h.controller.saveFeedback({candidate_id: 'unrelated', comment: '改进'}), false);
  assert.equal(await h.controller.saveFeedback({candidate_id: 'clip-1', comment: '统计值变化与筛选过程没有关联',
    start_seconds: 2, end_seconds: 5}), true);
  const posts = h.requests.filter(row => row.options.method === 'POST');
  assert.equal(posts.length, 1); assert.ok(posts[0].path.endsWith('/commission-1/feedback'));
  assert.equal(JSON.parse(posts[0].options.body).candidate_id, 'clip-1');
  assert.equal(JSON.parse(posts[0].options.body).start_seconds, 2);
});

class FakeElement {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.handlers = {}; this.attributes = {}; this.dataset = {}; this.className = ''; this._text = ''; this.readyState = 0; this.duration = NaN; this.currentTime = 0; this.paused = true; this.classList = {add: value => { this.className += ' ' + value; }}; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(row => row.textContent).join(''); }
  append(...nodes) { this.children.push(...nodes); for (const node of nodes) node.parentElement = this; }
  replaceChildren(...nodes) { this._text = ''; this.children = []; this.append(...nodes); }
  replaceWith(node) { node.parentElement = this.parentElement; this.parentElement.children[this.parentElement.children.indexOf(this)] = node; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, fn) { this.handlers[name] = fn; }
  removeEventListener(name, fn) { if (this.handlers[name] === fn) delete this.handlers[name]; }
  removeAttribute(name) { delete this.attributes[name]; }
  async play() { this.paused = false; }
  pause() { this.paused = true; }
  load() {}
  querySelectorAll(tag) { return this.descendants(tag); }
  contains(node) { return this === node || this.descendants().includes(node); }
  closest(tag) { return this.tagName === tag.toUpperCase() ? this : this.parentElement?.closest(tag) ?? null; }
  focus() { if (this.ownerDocument) this.ownerDocument.activeElement = this; }
  descendants(tag) { return this.children.flatMap(row => [row, ...row.descendants(tag)]).filter(row => !tag || row.tagName === tag.toUpperCase()); }
}
const doc = {createElement: tag => new FakeElement(tag), createDocumentFragment: () => new FakeElement('fragment')};
const callbacks = {onBack() {}, onContinue() {}, onCancel() {}, onFeedback() {}, onPublish() {}};

test('aesthetic review history identifies the reviewed candidate and preserves each disclosure', () => {
  const reviews = ['best', 'old'].map((candidate_id, index) => ({
    candidate_id, operation_id: 'operation-' + index,
    evidence: {aesthetics: {style: {status: 'advisory', frame_ids: ['frame-' + index],
      evidence: '主体可辨', suggestion: '统一线宽'}}},
  }));
  const view = renderMethodDetail(doc, actualServiceDetail({reviews}), root,
    {...callbacks, disclosureState: {'aesthetics-operation-1': true}});
  const panels = view.descendants('details').filter(d => d.className.includes('aesthetic-review'));
  assert.equal(panels.length, 2);
  assert.match(panels[0].textContent, /第 1 次审阅 · 版本 2.*统一线宽.*frame-0/);
  assert.match(panels[1].textContent, /第 2 次审阅 · 版本 1.*统一线宽.*frame-1/);
  assert.equal(panels[1].open, true);
  assert.equal(panels[0].open, false);
});

function mountedGallery(initial, {catalogValue = null, detailRecords = [], inspection = null, defaultView} = {}) {
  const html = readFileSync(new URL('../../video_workbench/animation_lab_web/method-gallery.html', import.meta.url), 'utf8');
  const nodes = new Map([...html.matchAll(/<([a-z][a-z0-9]*)\b[^>]*\bid="([^"]+)"/g)]
    .map(([, tag, id]) => [id, new FakeElement(tag)]));
  const document = {defaultView, activeElement: null, getElementById: id => nodes.get(id),
    createElement(tag) { const element = new FakeElement(tag); element.ownerDocument = this; return element; },
    createDocumentFragment: () => new FakeElement('fragment')};
  const get = id => nodes.get(id);
  const budgetDetails = new FakeElement('details'); budgetDetails.open = false;
  budgetDetails.append(get('experiment-rounds'));
  get('gallery-search').value = ''; get('gallery-state').value = 'all'; get('gallery-engine').value = 'all';
  get('gallery-form-panel').hidden = get('gallery-detail').hidden = true;
  get('experiment-form').reset = () => {
    for (const node of nodes.values()) node.value = '';
    get('experiment-duration').value = '24'; get('experiment-rounds').value = '3'; get('experiment-seconds').value = '15';
  };
  let current = initial;
  const records = new Map(detailRecords.map(row => [row.id, row])), requests = [];
  const controller = mountMethodGallery({document, root, storage: storage(), uuid: () => firstId,
    schedule: () => 1, unschedule() {}, fetch: async (url, options = {}) => {
      requests.push({url, options});
      if (inspection && (url.pathname.endsWith('/prompt-inspection') || /\/operations\/[^/]+\/input$/.test(url.pathname))) {
        return {ok: true, status: 200, json: async () => inspection(url)};
      }
      return {ok: true, status: 200, json: async () => structuredClone(url.pathname.endsWith('/catalog')
        ? catalogValue ?? catalog([current]) : records.get(url.pathname.split('/commissions/')[1]?.split('/')[0]) ?? current)};
    }});
  return {controller, document, get, requests, ready: () => new Promise(resolve => setImmediate(resolve)),
    update: value => { current = value; }};
}

test('gallery observes visible posters only, keeps playback across polls and retries media on demand', async () => {
  const observed = new Set();
  let notify;
  class IntersectionObserver {
    constructor(callback) { notify = callback; }
    observe(node) { observed.add(node); }
    unobserve(node) { observed.delete(node); }
    disconnect() { observed.clear(); }
  }
  const effects = [run({id: 'first', best_candidate: candidate(), state: 'completed'}),
    run({id: 'second', best_candidate: candidate('later')})];
  const h = mountedGallery(effects[0], {catalogValue: catalog(effects, {effects}), defaultView: {IntersectionObserver}});
  await h.ready();
  const grid = h.get('gallery-cards');
  const [first, second] = grid.descendants('img');
  assert.equal(grid.descendants('video').length, 0);
  assert.equal(observed.size, 2);
  assert.equal(first.src, undefined);
  first.isConnected = second.isConnected = true;
  notify([{target: first, isIntersecting: true}, {target: second, isIntersecting: false}]);
  assert.equal(first.src, new URL(candidate().media_url.replace('/media', '/poster'), root).href);
  assert.equal(second.src, undefined);
  first.handlers.error();
  assert.equal(first.hidden, true);
  assert.equal(grid.descendants('video').length, 0);
  const play = first.parentElement;
  play.handlers.click();
  const video = grid.descendants('video')[0];
  assert.equal(video.src, new URL(candidate().media_url, root).href);
  assert.equal(video.controls, true);
  assert.equal(video.paused, false);
  effects[1].state = 'completed';
  await h.controller.refresh();
  assert.equal(grid.descendants('video')[0], video);
  assert.equal(video.paused, false);
  assert.equal(observed.size, 1);
  assert.ok(!observed.has(second));
  video.handlers.error();
  assert.equal(grid.descendants('video').length, 0);
  play.handlers.click();
  assert.equal(grid.descendants('video').length, 1);
  h.controller.close();
  assert.equal(observed.size, 0);
});

test('automatic polling never overlaps an active submission or another refresh', async () => {
  const pending = deferred(), task = run();
  const h = harness((path, options) => options.method === 'POST' ? pending.promise : catalog([task]));
  await Promise.all([h.controller.refresh(), h.controller.refresh()]);
  assert.equal(h.requests.length, 1);
  assert.equal(h.timers.size, 1);
  const submission = h.controller.start(fields);
  assert.equal(h.timers.size, 0);
  pending.resolve(task);
  assert.equal(await submission, true);
  assert.equal(h.timers.size, 1);
  h.controller.close();
});

test('the homepage opens the representative commission when the server has no latest execution field', async () => {
  const original = run({id: 'root', state: 'completed'}), continuation = run({id: 'continuation', state: 'completed'});
  const failedTransfer = run({id: 'failed-transfer', state: 'failed'});
  const effect = {...original, id: 'root', effect_id: 'root', open_commission_id: continuation.id,
    commissions: [original, continuation, failedTransfer]};
  const h = mountedGallery(original, {catalogValue: catalog([original, continuation, failedTransfer], {effects: [effect]}),
    detailRecords: [continuation]});
  await h.ready();
  const cards = h.get('gallery-cards').descendants('article');
  assert.equal(cards.length, 1); assert.equal(cards[0].dataset.effectId, 'root');
  assert.equal(h.get('gallery-count').textContent, '1 个效果');
  cards[0].descendants('button')[0].handlers.click();
  await h.ready();
  assert.ok(h.requests.some(row => row.url.pathname.endsWith('/commissions/continuation')));
  assert.equal(h.requests.some(row => row.options.method), false);
  h.controller.close();
});

test('effect cards open the latest execution independently of its status or the representative sample', () => {
  for (const state of ['completed', 'failed']) {
    const selected = [];
    const card = renderMethodCard(doc, {id: 'original', title: '效果', state, open_commission_id: 'original',
      latest_commission_id: 'latest', review_commission_id: 'review'}, root, id => selected.push(id));
    card.descendants('button').find(node => node.textContent === '效果').handlers.click();
    assert.deepEqual(selected, ['latest']);
    assert.equal(card.textContent.includes('本次执行失败'), state === 'failed');
  }
});

test('commissions never become fallback effect cards and similarly named independent effects stay separate', async () => {
  const original = run(), h = mountedGallery(original, {catalogValue: catalog([original])});
  await h.ready();
  assert.equal(h.get('gallery-cards').descendants('article').length, 0);
  assert.equal(h.get('gallery-count').textContent, '0 个效果'); h.controller.close();
  const independent = mountedGallery(original, {catalogValue: catalog([original], {effects: [
    {...original, id: 'root-one', open_commission_id: 'run-one'},
    {...original, id: 'root-two', open_commission_id: 'run-two'}]})});
  await independent.ready();
  assert.equal(independent.get('gallery-cards').descendants('article').length, 2);
  independent.controller.close();
});

test('rendering technology, state and alias search combine and can be reset without starting work', async () => {
  const effects = [
    {id: 'svg-effect', title: '队列', goal: '追踪请求', state: 'completed', engine: 'html-svg', engine_status: 'rendered'},
    {id: 'canvas-effect', title: '波动', goal: '理解传播', state: 'creating', engine: 'canvas', engine_status: 'rendered'},
    {id: 'three-effect', title: '装配', goal: '理解结构', state: 'completed', engine: 'three', engine_status: 'rendered'},
    {id: 'unknown-effect', title: '探索中', goal: '尚未验证', state: 'failed', engine: null, engine_status: 'unverified'},
  ];
  const h = mountedGallery(run(), {catalogValue: catalog([], {effects, availability: {enabled: true, allowed_engines: ['html-svg']}})});
  await h.ready();
  const visibleIds = () => h.get('gallery-cards').descendants('article').map(row => row.dataset.effectId);
  const select = (id, value) => { h.get(id).value = value; h.get(id).handlers.change(); };
  const search = value => { h.get('gallery-search').value = value; h.get('gallery-search').handlers.input(); };
  assert.match(h.get('gallery-engine-availability').textContent, /当前可生成：HTML\/SVG；Canvas 2D、Three\.js 暂未开放/);
  select('gallery-state', 'active'); select('gallery-engine', 'canvas'); search('2d');
  assert.deepEqual(visibleIds(), ['canvas-effect']); assert.equal(h.get('gallery-count').textContent, '1 / 4 个效果');
  search('threejs'); assert.deepEqual(visibleIds(), []); assert.equal(h.get('gallery-no-results').hidden, false);
  h.get('gallery-reset').handlers.click();
  assert.equal(h.get('gallery-state').value, 'all'); assert.equal(h.get('gallery-engine').value, 'all');
  assert.equal(h.get('gallery-search').value, ''); assert.equal(h.get('gallery-count').textContent, '4 个效果');
  assert.equal(h.get('gallery-no-results').hidden, true);
  search('html/svg'); assert.deepEqual(visibleIds(), ['svg-effect']);
  search('threejs'); assert.deepEqual(visibleIds(), ['three-effect']);
  search('待验证'); select('gallery-engine', 'unknown'); assert.deepEqual(visibleIds(), ['unknown-effect']);
  assert.equal(h.requests.some(row => row.options.method), false); h.controller.close();
});

test('technology filters use only the displayed sample, ignoring family engines, method requirements and source declarations', async () => {
  const effects = [
    {id: 'representative-svg', title: '对象过程', state: 'completed', engine: 'html-svg', engine_status: 'rendered',
      engines: ['three'], commissions: [{id: 'other', engine: 'three', engine_status: 'rendered'}],
      methods: [{runtime_requirements: {engine: 'canvas'}}]},
    {id: 'declaration-only', title: '待验证对象', state: 'failed', engine: 'three', engine_status: 'unverified',
      best_candidate: {source: {engine: 'three'}}},
    {id: 'conflict', title: '待核对对象', state: 'completed', engine: 'canvas', engine_status: 'conflict'},
  ];
  const h = mountedGallery(run(), {catalogValue: catalog([], {effects, availability: {enabled: true, allowed_engines: ['html-svg']}})});
  await h.ready();
  h.get('gallery-engine').value = 'three'; h.get('gallery-engine').handlers.change();
  assert.equal(h.get('gallery-cards').descendants('article').length, 0);
  assert.match(h.get('gallery-no-results-message').textContent, /暂无 Three\.js 实际样片/);
  assert.match(h.get('gallery-no-results-message').textContent, /暂未开放生成/);
  h.get('gallery-engine').value = 'canvas'; h.get('gallery-engine').handlers.change();
  assert.equal(h.get('gallery-cards').descendants('article').length, 0);
  assert.match(h.get('gallery-no-results-message').textContent, /暂无 Canvas 2D 实际样片/);
  h.get('gallery-reset').handlers.click();
  h.get('gallery-search').value = 'threejs'; h.get('gallery-search').handlers.input();
  assert.equal(h.get('gallery-cards').descendants('article').length, 0);
  h.get('gallery-reset').handlers.click();
  h.get('gallery-engine').value = 'unknown'; h.get('gallery-engine').handlers.change();
  assert.deepEqual(h.get('gallery-cards').descendants('article').map(row => row.dataset.effectId), ['declaration-only', 'conflict']);
  assert.equal(h.requests.some(row => row.options.method), false); h.controller.close();
});

test('cards distinguish confirmed technology, unverified source and an absent sample', () => {
  const known = renderMethodCard(doc, {id: 'known', engine: 'html-svg', engine_status: 'rendered',
    media_url: candidate().media_url}, root, () => {});
  assert.match(known.textContent, /画面创作：HTML\/SVG/);
  assert.match(known.textContent, /动作编排：未记录/);
  const declared = renderMethodCard(doc, {id: 'declared', engine: null, engine_status: 'unverified',
    methods: [{runtime_requirements: {engine: 'three'}}]}, root, () => {});
  assert.match(declared.textContent, /画面创作：待确认动作编排：待确认/); assert.doesNotMatch(declared.textContent, /Three\.js/);
  const missing = renderMethodCard(doc, {id: 'missing', engine: null, engine_status: 'unknown'}, root, () => {});
  assert.match(missing.textContent, /画面创作：待确认动作编排：待确认/);
});

test('candidate, history and transfer badges show each actual sample technology and follow comparison selection', () => {
  let comparison;
  const candidates = [
    {...candidate('svg'), engine: 'html-svg', engine_status: 'rendered'},
    {...candidate('canvas'), engine: 'canvas', engine_status: 'rendered'},
    {...candidate('three'), engine: 'three', engine_status: 'rendered'},
  ];
  const rendered = renderMethodDetail(doc, run({state: 'completed', candidates, best_candidate_id: 'canvas',
    effect: {id: 'effect', commissions: [
      {id: 'original', kind: 'original', state: 'completed', engine: 'three', engine_status: 'rendered'},
      {id: 'unverified', kind: 'transfer', state: 'failed', engine: null, engine_status: 'unverified'},
    ]}, transfers: [{id: 'validation', demonstration_id: 'demo', media_url: candidate().media_url,
      engine: 'html-svg', engine_status: 'rendered'}]}), root, {...callbacks, onComparisonReady: value => { comparison = value; }});
  const comparisonBadges = () => comparison.element.descendants('span').filter(row => row.dataset.renderEngine !== undefined);
  assert.deepEqual(comparisonBadges().map(row => row.textContent), ['HTML/SVG', 'Canvas 2D']);
  const right = comparison.element.descendants('select').find(row => row.attributes['aria-label'] === '右侧样片');
  right.value = 'three'; right.handlers.change();
  assert.deepEqual(comparisonBadges().map(row => row.textContent), ['HTML/SVG', 'Three.js']);
  const left = comparison.element.descendants('select').find(row => row.attributes['aria-label'] === '左侧样片');
  left.value = 'three'; left.handlers.change();
  assert.deepEqual(comparisonBadges().map(row => row.textContent), ['Three.js']);
  left.value = 'canvas'; left.handlers.change(); right.value = 'svg'; right.handlers.change();
  assert.deepEqual(comparisonBadges().map(row => row.textContent), ['Canvas 2D', 'HTML/SVG']);
  const history = rendered.descendants('details').find(row => row.dataset.methodDisclosure === 'effect-history');
  assert.deepEqual(history.descendants('span').filter(row => row.dataset.renderEngine !== undefined).map(row => row.textContent), ['Three.js', '待验证']);
  const transfer = rendered.descendants('article').find(row => row.className === 'transfer-item');
  assert.deepEqual(transfer.descendants('span').filter(row => row.dataset.renderEngine !== undefined).map(row => row.textContent), ['HTML/SVG']);
  comparison.destroy();
});

test('effect history links exact original, continuation and failed transfer records without relabelling a global best', () => {
  const selected = [], effect = {id: 'root', title: '筛选效果', open_commission_id: 'continued', commissions: [
    {id: 'root', title: '最初目标', kind: 'original', state: 'completed'},
    {id: 'continued', title: '优化节奏', kind: 'continuation', state: 'completed'},
    {id: 'transfer-failed', title: '不同结构', kind: 'transfer', state: 'failed'}]};
  const rendered = renderMethodDetail(doc, run({id: 'continued', title: '优化节奏', effect}), root,
    {...callbacks, onSelectCommission: id => selected.push(id)});
  const history = rendered.descendants('details').find(node => node.dataset.methodDisclosure === 'effect-history');
  assert.match(history.textContent, /版本与实验记录（3）/);
  assert.match(history.textContent, /原作/); assert.match(history.textContent, /继续优化/);
  assert.match(history.textContent, /迁移验证/); assert.match(history.textContent, /本次执行失败/);
  assert.doesNotMatch(history.textContent, /全局最佳/);
  const buttons = history.descendants('button');
  assert.equal(buttons[1].attributes['aria-current'], 'true');
  buttons[1].handlers.click(); buttons[0].handlers.click(); buttons[2].handlers.click();
  assert.deepEqual(selected, ['root', 'transfer-failed']);
});

test('a representative run keeps its failure badge and links to its later successful review', () => {
  const selected = [], effect = {id: 'root', open_commission_id: 'root', latest_commission_id: 'latest',
    review_commission_id: 'review', commissions: [
      {id: 'latest', kind: 'retry', state: 'failed'}, {id: 'review', kind: 'retry', state: 'completed'},
      {id: 'root', kind: 'original', state: 'failed'}]};
  const render = (id, state) => renderMethodDetail(doc, run({id, state, effect}), root,
    {...callbacks, onSelectCommission: chosen => selected.push(chosen)});
  const original = render('root', 'failed');
  const history = original.descendants('details').find(node => node.dataset.methodDisclosure === 'effect-history');
  const [latest, reviewed, representative] = history.descendants('li');
  assert.match(latest.textContent, /本次执行失败.*最新执行/);
  assert.match(reviewed.textContent, /代表样片最新审阅/);
  assert.match(representative.textContent, /本次执行失败.*正在查看.*代表样片/);
  const shortcut = view => view.descendants('button').find(node => node.textContent === '查看代表样片最新审阅');
  shortcut(original).handlers.click();
  assert.deepEqual(selected, ['review']);
  assert.equal(shortcut(render('latest', 'failed')), undefined);
  effect.open_commission_id = effect.latest_commission_id = 'review';
  const shared = render('review', 'completed');
  assert.equal(shortcut(shared), undefined);
  assert.match(shared.textContent, /最新执行 · 代表样片/);
  assert.doesNotMatch(shared.textContent, /代表样片最新审阅/);
});

test('switching history preserves scoped feedback and continuation, with one library release entry', async () => {
  const original = run({id: 'root', state: 'completed', candidates: [candidate('original')], best_candidate_id: 'original'});
  const continued = run({id: 'continued', title: '优化版本', state: 'completed', candidates: [candidate('improved')],
    best_candidate_id: 'improved', publishable: true, methods: [{id: 'method-improved'}], transfers: [{demonstration_id: 'transfer-demo'}]});
  const effect = {id: 'root', open_commission_id: 'continued', commissions: [
    {id: 'root', title: '原版', kind: 'original', state: 'completed'},
    {id: 'continued', title: '优化版本', kind: 'continuation', state: 'completed'}]};
  original.effect = continued.effect = effect;
  const h = mountedGallery(original, {detailRecords: [original, continued]});
  await h.ready(); await h.controller.select('root');
  h.get('gallery-detail').descendants('button').find(row => row.textContent === '优化版本').handlers.click();
  await h.ready();
  assert.equal(h.controller.snapshot.detail.id, 'continued');
  const host = h.get('gallery-detail');
  host.descendants('textarea')[0].value = '保留对象轨迹';
  await host.descendants('form')[0].handlers.submit({preventDefault() {}});
  await h.ready();
  assert.ok(h.requests.some(row => row.url.pathname.endsWith('/commissions/continued/feedback')));
  const knowledge = host.descendants('a').find(row => row.textContent === '打开知识库');
  assert.equal(knowledge.href, new URL('knowledge.html', root).href);
  assert.equal(h.requests.some(row => row.url.pathname.endsWith('/publish')), false);
  host.descendants('button').find(row => row.textContent === '继续优化这版').handlers.click();
  assert.equal(h.get('experiment-title').value, '优化版本');
  assert.equal(h.requests.filter(row => row.options.method).length, 1);
  h.controller.close();
});

test('a catalog read failure after acknowledged creation preserves success without another submission', async () => {
  let reads = 0;
  const h = harness((path, options) => {
    if (options.method) return run();
    if (++reads > 1) throw Error('catalog unavailable');
    return catalog();
  });
  await h.controller.refresh();
  assert.equal(await h.controller.start(fields), true);
  assert.equal(h.controller.snapshot.pending, null); assert.equal(h.store.data.size, 0);
  assert.equal(h.controller.snapshot.detail.id, 'commission-1');
  assert.equal(h.controller.snapshot.error, ''); assert.match(h.controller.snapshot.notice, /已确认提交/);
  assert.equal(h.requests.filter(row => row.options.method).length, 1); h.controller.close();
});

test('polling preserves each commission disclosure state and time drafts without replacing focused input', async () => {
  let detail = run({state: 'running', candidates: [candidate('a')], best_candidate_id: 'a',
    feedback: [{id: 'first', candidate_id: 'a', comment: '原意见'}], methods: [{id: 'm1'}]});
  const h = mountedGallery(detail);
  await h.controller.refresh(); await h.controller.select(detail.id);
  const host = h.get('gallery-detail');
  const section = key => host.descendants('details').find(node => node.dataset.methodDisclosure === key);
  const input = label => host.descendants('input').find(node => node.attributes['aria-label'] === label);
  for (const key of ['feedback-range', 'execution', 'feedback-history', 'methods']) section(key).open = true;
  const start = input('意见开始秒数'); start.value = '2'; start.handlers.input(); start.focus();
  input('意见结束秒数').value = '3.5'; input('意见结束秒数').handlers.input();
  const comment = host.descendants('textarea')[0]; comment.value = '继续让变化更清楚'; comment.handlers.input();
  detail = {...detail, feedback: [...detail.feedback, {id: 'second', candidate_id: 'a', comment: '新增意见'}],
    methods: [...detail.methods, {id: 'm2'}], execution: [{id: 'operation', status: 'running'}]};
  h.update(detail); await h.controller.refresh();
  assert.equal(input('意见开始秒数'), start);
  h.document.activeElement = null; h.controller.emit();
  assert.notEqual(input('意见开始秒数'), start);
  for (const key of ['feedback-range', 'execution', 'feedback-history', 'methods']) assert.equal(section(key).open, true);
  assert.match(section('feedback-history').textContent, /2 条有效/);
  assert.match(section('methods').textContent, /关联创作方法（2）/);
  assert.equal(input('意见开始秒数').value, '2'); assert.equal(input('意见结束秒数').value, '3.5');
  assert.equal(host.descendants('textarea')[0].value, '继续让变化更清楚');
  section('feedback-range').open = false;
  detail = {...detail, execution: [{id: 'operation', status: 'completed'}]};
  h.update(detail); await h.controller.refresh();
  assert.equal(section('feedback-range').open, false);
  const other = run({id: 'commission-2', state: 'running', candidates: [candidate('other')], best_candidate_id: 'other'});
  h.update(other); await h.controller.select(other.id);
  assert.notEqual(section('execution').open, true); assert.equal(section('feedback-range').open, false);
  assert.equal(input('意见开始秒数').value, ''); assert.equal(host.descendants('textarea')[0].value, '');
  h.update(detail); await h.controller.select(detail.id);
  assert.equal(section('execution').open, true); assert.equal(section('feedback-range').open, false);
  assert.equal(input('意见开始秒数').value, '2'); h.controller.close();
});

test('mounted gallery lazily reads saved prompts, preserves them through polling and never reads layout previews', async () => {
  let detail = run({state: 'running', candidates: [candidate()], best_candidate_id: 'clip-1'});
  const h = mountedGallery(detail, {inspection: url => url.pathname.endsWith('/prompt-inspection') ? {
    schema: 'video.animation-prompt-inspection.v1', commission_id: detail.id,
    submission: {origin: 'captured_request', is_original: true, document: {goal: '可核对的原始需求'}, limitations: []},
    operations: [], limitations: [],
  } : assert.fail('no round was opened')});
  await h.ready(); await h.controller.select(detail.id);
  const section = key => h.get('gallery-detail').descendants('details').find(node => node.dataset.methodDisclosure === key);
  const inspectionReads = () => h.requests.filter(row => row.url.pathname.endsWith('/prompt-inspection'));
  assert.equal(section('prompt-submission').open, false); assert.equal(section('prompt-operations').open, false);
  assert.equal(inspectionReads().length, 0);
  section('prompt-submission').open = true; section('prompt-submission').handlers.toggle(); await h.ready();
  assert.equal(inspectionReads().length, 1); assert.match(section('prompt-submission').textContent, /可核对的原始需求/);
  detail = {...detail, summary: '进度已更新'}; h.update(detail); await h.controller.refresh();
  assert.equal(section('prompt-submission').open, true); assert.match(section('prompt-submission').textContent, /可核对的原始需求/);
  assert.equal(inspectionReads().length, 1);
  assert.equal(h.requests.some(row => row.options.method), false);
  h.get('gallery-preview-detail').handlers.click();
  assert.equal(section('prompt-submission'), undefined); assert.equal(section('prompt-operations'), undefined);
  assert.equal(inspectionReads().length, 1); h.controller.close();
});

test('detail shows safe reference links and supplied intervals without inventing URL-only ranges', () => {
  const url = 'https://www.bilibili.com/video/BVexample/';
  const rendered = renderMethodDetail(doc, run({reference: {url, start_seconds: 0, end_seconds: 6.5}}), root, callbacks);
  const link = rendered.descendants('a')[0];
  assert.equal(link.href, url); assert.equal(link.textContent, url);
  assert.equal(link.target, '_blank'); assert.equal(link.rel, 'noopener noreferrer');
  assert.match(rendered.textContent, /参考片段：0–6\.5 秒/);
  const urlOnly = renderMethodDetail(doc, run({reference: {url, start_seconds: null, end_seconds: null}}), root, callbacks);
  assert.equal(urlOnly.descendants('a')[0].href, url); assert.doesNotMatch(urlOnly.textContent, /参考片段：/);
  for (const unsafe of ['javascript:alert(1)', 'data:text/html,<script>alert(1)</script>',
    'https://user:password@example.com/', '/relative/reference']) {
    const detail = renderMethodDetail(doc, run({reference: {url: unsafe}}), root, callbacks);
    assert.equal(detail.descendants('a').filter(row => row.textContent !== '打开知识库').length, 0); assert.ok(detail.textContent.includes(unsafe));
    assert.equal(detail.descendants('script').length, 0);
  }
  for (const reference of [null, {}]) {
    const detail = renderMethodDetail(doc, run({reference}), root, callbacks);
    assert.equal(detail.descendants('a').filter(row => row.textContent !== '打开知识库').length, 0); assert.doesNotMatch(detail.textContent, /参考视频与片段/);
  }
});

test('continue form inherits reference and selected media duration, submits them and resets for a fresh experiment', async t => {
  const detail = run({state: 'completed', candidates: [
    {...candidate('original'), media: {duration_seconds: 16}}, {...candidate('best'), media: {duration_seconds: 31}}],
    best_candidate_id: 'best', criteria: [{id: 'clear', description: '能看清变化'}],
    reference: {url: 'https://www.bilibili.com/video/BVexample/', start_seconds: 0, end_seconds: 6}});
  const h = mountedGallery(detail);
  await h.controller.refresh(); await h.controller.select(detail.id);
  const host = h.get('gallery-detail');
  const selected = host.descendants('select').find(node => node.attributes['aria-label'] === '意见对应样片');
  selected.value = 'original'; selected.handlers.change();
  host.descendants('button').find(node => node.textContent === '继续优化这版').handlers.click();
  assert.equal(h.get('experiment-duration').value, '16');
  assert.equal(h.get('experiment-rounds').value, '3'); assert.equal(h.get('experiment-seconds').value, '15');
  assert.equal(h.get('experiment-criteria').value, '能看清变化');
  assert.equal(h.get('experiment-reference').value, detail.reference.url);
  assert.equal(h.get('experiment-reference-start').value, 0); assert.equal(h.get('experiment-reference-end').value, 6);
  assert.equal(h.requests.some(row => row.options.method), false);
  h.get('experiment-feedback').value = '保留原有的墨色层次';
  const inputIds = {title: 'title', goal: 'goal', feedback: 'feedback', reference_url: 'reference',
    reference_start: 'reference-start', reference_end: 'reference-end', duration_seconds: 'duration',
    max_rounds: 'rounds', max_minutes: 'seconds', criteria_text: 'criteria'};
  t.mock.method(globalThis, 'FormData', function() {
    return Object.entries(inputIds).map(([name, id]) => [name, h.get('experiment-' + id).value]);
  });
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  const posts = h.requests.filter(row => row.options.method), body = JSON.parse(posts[0].options.body);
  assert.equal(posts.length, 1); assert.deepEqual(body.reference, detail.reference);
  assert.equal(body.base_commission_id, detail.id); assert.equal(body.base_candidate_id, 'original');
  h.get('gallery-new').handlers.click(); assert.equal(h.get('experiment-duration').value, '24');
  for (const id of ['reference', 'reference-start', 'reference-end']) assert.equal(h.get('experiment-' + id).value, '');
  assert.equal(continuationDuration({duration_seconds: 18}, null), 18);
  assert.equal(continuationDuration({...detail, candidates: [{...candidate('best'), media: {duration_seconds: NaN}}]}, 'best'), 24);
  h.controller.close();
});

test('transfer form preserves a URL-only reference through explicit submission', async t => {
  const detail = run({state: 'completed', candidates: [candidate()], best_candidate_id: 'clip-1',
    reference: {url: 'https://www.bilibili.com/video/BVexample/', start_seconds: null, end_seconds: null}});
  const h = mountedGallery(detail); await h.ready(); await h.controller.select(detail.id);
  h.get('gallery-detail').descendants('button').find(node => node.textContent === '验证不同结构').handlers.click();
  assert.equal(h.get('experiment-reference').value, detail.reference.url);
  assert.equal(h.get('experiment-reference-start').value, ''); assert.equal(h.get('experiment-reference-end').value, '');
  assert.equal(h.requests.some(row => row.options.method), false);
  h.get('experiment-goal').value = '追踪分支后的请求';
  h.get('experiment-transfer-dimension').value = 'relations';
  h.get('experiment-transfer-before').value = '依次经过同一路径';
  h.get('experiment-transfer-after').value = '分支后再汇合';
  const inputIds = {title: 'title', goal: 'goal', reference_url: 'reference', reference_start: 'reference-start',
    reference_end: 'reference-end', duration_seconds: 'duration', max_rounds: 'rounds', max_minutes: 'seconds',
    transfer_dimension: 'transfer-dimension', transfer_before: 'transfer-before', transfer_after: 'transfer-after'};
  t.mock.method(globalThis, 'FormData', function() {
    return Object.entries(inputIds).map(([name, id]) => [name, h.get('experiment-' + id).value]);
  });
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  const posts = h.requests.filter(row => row.options.method);
  assert.equal(posts.length, 1); assert.ok(posts[0].url.pathname.endsWith('/commissions/' + detail.id + '/transfer'));
  assert.deepEqual(JSON.parse(posts[0].options.body).reference, detail.reference); h.controller.close();
});

test('continued and retried forms preserve both capability axes through actual gallery submission and reset on new', async t => {
  let active;
  t.mock.method(globalThis, 'FormData', function(form) {
    return [...Object.entries({...fields, feedback: '改进动作的起落节奏'}),
      ...form.descendants('input').filter(input => input.name && !input.disabled
        && (input.type !== 'checkbox' || input.checked))
        .map(input => [input.name, input.type === 'checkbox' ? 'on' : input.value])];
  });
  for (const retry of [false, true]) {
    const selection = {creation: ['canvas', 'three'], motion: ['gsap', 'animejs']};
    const detail = run({state: retry ? 'failed' : 'completed', candidates: [candidate()],
      best_candidate_id: 'clip-1', capability_selection: selection});
    active = mountedGallery(detail, {catalogValue: catalog([detail], {availability: {enabled: true,
      allowed_engines: ['html-svg', 'canvas', 'three'], motion_tools: ['native-js', 'gsap', 'animejs']}})});
    await active.ready(); await active.controller.select(detail.id);
    active.get('gallery-detail').descendants('button')
      .find(node => node.textContent === (retry ? '技术重试' : '继续优化这版')).handlers.click();
    const controls = active.get('experiment-form').descendants('input');
    for (const name of ['creation_canvas', 'creation_three', 'motion_gsap', 'motion_animejs']) {
      assert.equal(controls.find(input => input.name === name).checked, true, name);
      assert.equal(controls.find(input => input.name === name).disabled, retry, name);
    }
    // A capability which loses admission remains a visible requested choice;
    // real FormData omits disabled boxes, but the server must still validate it.
    if (retry) controls.find(input => input.name === 'creation_canvas').disabled = true;
    assert.equal(active.requests.some(row => row.options.method), false);
    await active.get('experiment-form').handlers.submit({preventDefault() {}});
    const posts = active.requests.filter(row => row.options.method);
    assert.equal(posts.length, 1);
    assert.deepEqual(JSON.parse(posts[0].options.body).capability_selection, retry ? undefined : selection);
    active.get('gallery-new').handlers.click();
    assert.ok(controls.filter(input => input.type === 'checkbox').every(input => !input.checked));
    active.controller.close();
  }
});

test('gallery restores Canvas policy separately from observed candidate use and submits only manual overrides', async t => {
  t.mock.method(globalThis, 'FormData', function() { return Object.entries({...fields,feedback:'调整远景'}); });
  for (const mode of ['continue','auto','native','retry','fresh']) {
    const retry = mode === 'retry', fresh = mode === 'fresh';
    const sample = {...candidate(), engine: 'canvas', engine_status: 'rendered', drawing_libraries: ['ink-landscape']};
    const selection = {creation: ['canvas'], motion: ['gsap']};
    const detail = run({state: retry ? 'failed' : 'completed', candidates: [sample], best_candidate_id: sample.id,
      capability_selection: selection, drawing_library: 'ink-landscape'});
    const h = mountedGallery(detail, {catalogValue: catalog([detail], {availability: {enabled: true,
      allowed_engines: ['canvas','three'], motion_tools: ['gsap'], drawing_libraries: {'ink-landscape': {version: 'pinned'}}}})});
    await h.ready(); await h.controller.select(detail.id);
    const host = h.get('gallery-detail');
    assert.match(host.textContent, /Canvas 绘图库设置：ink-landscape/);
    assert.ok(host.descendants('span').some(node => node.dataset.renderEngine === 'canvas' && node.textContent.includes('ink-landscape')));
    const action = fresh ? '在此效果下从零重做' : retry ? '技术重试' : '继续优化这版';
    host.descendants('button').find(node => node.textContent === action).handlers.click();
    const form = h.get('experiment-form'), drawing = form.descendants('select').find(node => node.id === 'experiment-drawing-library');
    assert.equal(drawing.value, fresh ? 'auto' : 'ink-landscape');
    assert.equal(drawing.disabled, fresh || retry);
    if (mode === 'auto' || mode === 'native') { drawing.value = mode; drawing.handlers.change(); }
    await form.handlers.submit({preventDefault() {}});
    const post = h.requests.find(row => row.options.method === 'POST');
    const body = JSON.parse(post.options.body);
    assert.deepEqual(body.capability_selection, fresh || retry ? undefined : selection);
    assert.equal(body.drawing_library, fresh || retry ? undefined : mode === 'continue' ? 'ink-landscape' : mode);
    h.controller.close();
  }
});

test('new gallery Manim-only selection clears browser motion before the single submitted request', async t => {
  const h = mountedGallery(run(), {catalogValue: catalog([], {availability: {enabled: true,
    allowed_engines: ['html-svg', 'canvas', 'three'], motion_tools: ['native-js', 'gsap', 'animejs'],
    resource_authoring: {manim: {enabled: true}}}})});
  await h.ready(); h.get('gallery-new').handlers.click();
  const input = name => h.get('experiment-form').descendants('input').find(node => node.name === name);
  t.mock.method(globalThis, 'FormData', function(form) {
    return [...Object.entries(fields), ...form.descendants('input')
      .filter(node => node.name && !node.disabled && (node.type !== 'checkbox' || node.checked))
      .map(node => [node.name, node.type === 'checkbox' ? 'on' : node.value])];
  });
  for (const name of ['motion_native_js', 'motion_gsap', 'motion_animejs']) {
    input(name).checked = true; input(name).handlers.change();
  }
  input('creation_manim').checked = true; input('creation_manim').handlers.change();
  for (const name of ['motion_native_js', 'motion_gsap', 'motion_animejs']) {
    assert.equal(input(name).checked, false, name); assert.equal(input(name).disabled, true, name);
  }
  assert.match(h.get('experiment-form').textContent, /由 Manim 自身编排动画/);
  assert.equal(h.requests.some(row => row.options.method), false);
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  const posts = h.requests.filter(row => row.options.method);
  assert.equal(posts.length, 1);
  const body = JSON.parse(posts[0].options.body);
  assert.deepEqual(body.capability_selection, {creation: ['manim'], motion: []});
  assert.deepEqual(body.resource_authoring,
    {kind: 'manim', width: 640, height: 360, frame_count: 48, global_start_frame: 0, seed: 17});
  h.controller.close();
});

test('adding browser creation to Manim restores browser motion choices and submits the allowed combination', async t => {
  const h = mountedGallery(run(), {catalogValue: catalog([], {availability: {enabled: true,
    allowed_engines: ['html-svg', 'canvas', 'three'], motion_tools: ['native-js', 'gsap', 'animejs'],
    resource_authoring: {manim: {enabled: true}}}})});
  await h.ready(); h.get('gallery-new').handlers.click();
  const input = name => h.get('experiment-form').descendants('input').find(node => node.name === name);
  t.mock.method(globalThis, 'FormData', function(form) {
    return [...Object.entries(fields), ...form.descendants('input')
      .filter(node => node.name && !node.disabled && (node.type !== 'checkbox' || node.checked))
      .map(node => [node.name, node.type === 'checkbox' ? 'on' : node.value])];
  });
  input('motion_gsap').checked = true; input('motion_gsap').handlers.change();
  input('creation_manim').checked = true; input('creation_manim').handlers.change();
  assert.equal(input('motion_gsap').checked, false); assert.equal(input('motion_gsap').disabled, true);
  input('creation_canvas').checked = true; input('creation_canvas').handlers.change();
  for (const name of ['motion_native_js', 'motion_gsap', 'motion_animejs']) {
    assert.equal(input(name).disabled, false, name); assert.equal(input(name).checked, false, name);
  }
  for (const name of ['motion_gsap', 'motion_animejs']) {
    input(name).checked = true; input(name).handlers.change();
  }
  assert.match(h.get('experiment-form').textContent, /仅在采用 Manim 时制作资源/);
  assert.equal(h.requests.some(row => row.options.method), false);
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  const posts = h.requests.filter(row => row.options.method);
  assert.equal(posts.length, 1);
  const body = JSON.parse(posts[0].options.body);
  assert.deepEqual(body.capability_selection, {creation: ['canvas', 'manim'], motion: ['gsap', 'animejs']});
  assert.equal(body.resource_authoring.frame_count, 48);
  h.controller.close();
});

test('Manim-only continue and retry forms drop stale browser motion, inherit duration and reset cleanly on new', async t => {
  t.mock.method(globalThis, 'FormData', function(form) {
    return [...Object.entries({...fields, feedback: '改善剪切变形的节奏'}), ...form.descendants('input')
      .filter(node => node.name && !node.disabled && (node.type !== 'checkbox' || node.checked))
      .map(node => [node.name, node.type === 'checkbox' ? 'on' : node.value])];
  });
  for (const retry of [false, true]) {
    const detail = run({state: retry ? 'failed' : 'completed', candidates: [candidate()], best_candidate_id: 'clip-1',
      capability_selection: {creation: ['manim'], motion: ['native-js', 'gsap', 'animejs']},
      resource_authoring: {kind: 'manim', width: 640, height: 360, frame_count: 30, global_start_frame: 0, seed: 17}});
    const h = mountedGallery(detail, {catalogValue: catalog([detail], {availability: {enabled: true,
      allowed_engines: ['html-svg', 'canvas', 'three'], motion_tools: ['native-js', 'gsap', 'animejs'],
      resource_authoring: {manim: {enabled: true}}}})});
    await h.ready(); await h.controller.select(detail.id);
    h.get('gallery-detail').descendants('button')
      .find(node => node.textContent === (retry ? '技术重试' : '继续优化这版')).handlers.click();
    const input = name => h.get('experiment-form').descendants('input').find(node => node.name === name);
    assert.equal(input('creation_manim').checked, true); assert.equal(input('creation_manim').disabled, retry);
    assert.equal(input('manim_resource_seconds').value, '1.25');
    for (const name of ['motion_native_js', 'motion_gsap', 'motion_animejs']) {
      assert.equal(input(name).checked, false, name); assert.equal(input(name).disabled, true, name);
    }
    assert.equal(h.requests.some(row => row.options.method), false);
    await h.get('experiment-form').handlers.submit({preventDefault() {}});
    const posts = h.requests.filter(row => row.options.method);
    assert.equal(posts.length, 1);
    const body = JSON.parse(posts[0].options.body);
    assert.deepEqual(body.capability_selection, retry ? undefined : {creation: ['manim'], motion: []});
    assert.deepEqual(body.resource_authoring, retry ? undefined : detail.resource_authoring);
    assert.equal(body[retry ? 'retry_of_commission_id' : 'base_commission_id'], detail.id);
    if (!retry) assert.equal(body.base_candidate_id, 'clip-1');
    h.get('gallery-new').handlers.click();
    assert.equal(input('creation_manim').checked, false); assert.equal(input('manim_resource_seconds').disabled, true);
    for (const name of ['motion_native_js', 'motion_gsap', 'motion_animejs']) {
      assert.equal(input(name).checked, false, name); assert.equal(input(name).disabled, false, name);
    }
    h.controller.close();
  }
});

test('resource details distinguish awaiting capability planning from not adopting Manim with zero production', () => {
  const options = {kind: 'manim', width: 640, height: 360, frame_count: 30, global_start_frame: 0, seed: 17};
  for (const [status, message] of [
    ['awaiting_plan', /等待规划是否采用 Manim，尚未开始资源制作/],
    ['not_adopted', /规划未采用 Manim，本次未制作该资源/],
    ['not_started', /本次实验已结束，未开始资源制作/],
  ]) {
    const detail = run({state: status === 'awaiting_plan' ? 'running' : 'completed',
      resource_authoring: {...options, status, operation_id: null, usage: {attempts: 0}}});
    const rendered = renderMethodDetail(doc, detail, root, callbacks);
    const progress = rendered.descendants('section').find(node => node.dataset.resourceAuthoringStatus === status);
    assert.ok(progress); assert.match(progress.textContent, message);
    assert.match(progress.textContent, /资源制作次数：0/);
    assert.doesNotMatch(progress.textContent, /等待资源制作|资源制作中|资源已制作|pending/);
    assert.equal(progress.descendants('button').length, 0);
    assert.equal(detail.resource_authoring.frame_count, 30);
  }
  const completed = renderMethodDetail(doc, run({resource_authoring: {...options,
    status: 'completed', usage: {attempts: 1}}}), root, callbacks)
    .descendants('section').find(node => node.dataset.resourceAuthoringStatus === 'completed');
  assert.match(completed.textContent, /资源制作次数：1/);
  assert.match(completed.textContent, /不代表完整样片已完成或效果已获认可/);
  const unknown = renderMethodDetail(doc, run({resource_authoring: {...options, status: 'unknown'}}), root, callbacks)
    .descendants('section').find(node => node.dataset.resourceAuthoringStatus === 'unknown');
  assert.match(unknown.textContent, /资源状态待核对/);
  assert.doesNotMatch(unknown.textContent, /资源制作次数|等待资源制作|资源已制作/);
});

test('not-adopted Manim resource keeps candidate parameters for explicit continuation without starting production', async () => {
  const detail = run({state: 'completed', candidates: [candidate()], best_candidate_id: 'clip-1',
    capability_selection: {creation: ['canvas', 'manim'], motion: ['gsap']},
    resource_authoring: {kind: 'manim', width: 640, height: 360, frame_count: 30, global_start_frame: 0, seed: 17,
      status: 'not_adopted', operation_id: null, usage: {attempts: 0}}});
  const h = mountedGallery(detail, {catalogValue: catalog([detail], {availability: {enabled: true,
    allowed_engines: ['html-svg', 'canvas', 'three'], motion_tools: ['native-js', 'gsap', 'animejs'],
    resource_authoring: {manim: {enabled: true}}}})});
  await h.ready(); await h.controller.select(detail.id);
  assert.match(h.get('gallery-detail').textContent, /规划未采用 Manim/);
  h.get('gallery-detail').descendants('button').find(node => node.textContent === '继续优化这版').handlers.click();
  const input = name => h.get('experiment-form').descendants('input').find(node => node.name === name);
  for (const name of ['creation_canvas', 'creation_manim', 'motion_gsap']) {
    assert.equal(input(name).checked, true, name); assert.equal(input(name).disabled, false, name);
  }
  assert.equal(input('manim_resource_seconds').value, '1.25');
  assert.equal(h.requests.some(row => row.options.method), false);
  h.controller.close();
});

test('gallery collaboration switching retains browser and motion choices while excluding only Manim', async () => {
  const detail = run();
  const h = mountedGallery(detail, {catalogValue: catalog([], {availability: {enabled: true,
    collaboration: true, allowed_engines: ['html-svg', 'canvas', 'three'],
    motion_tools: ['native-js', 'gsap', 'animejs'], resource_authoring: {manim: {enabled: true}}}})});
  await h.ready(); h.get('gallery-new').handlers.click();
  const controls = h.get('experiment-form').descendants('input');
  for (const name of ['creation_canvas', 'creation_three', 'creation_manim', 'motion_animejs']) {
    controls.find(input => input.name === name).checked = true;
  }
  const toggle = h.get('experiment-collaboration'); toggle.checked = true; toggle.handlers.change();
  for (const name of ['creation_canvas', 'creation_three', 'motion_animejs']) {
    assert.equal(controls.find(input => input.name === name).checked, true, name);
    assert.equal(controls.find(input => input.name === name).disabled, false, name);
  }
  assert.equal(controls.find(input => input.name === 'creation_manim').checked, false);
  assert.equal(controls.find(input => input.name === 'creation_manim').disabled, true);
  toggle.checked = false; toggle.handlers.change();
  assert.equal(controls.find(input => input.name === 'creation_manim').disabled, false);
  assert.equal(controls.find(input => input.name === 'motion_animejs').checked, true);
  assert.equal(h.requests.some(row => row.options.method), false);
  h.controller.close();
});

test('clearing all capability controls explicitly restores automatic choice on continuation or retry', () => {
  for (const relation of [{base_commission_id: 'base', feedback: '重新考虑工具组合'},
    {retry_of_commission_id: 'failed'}]) {
    const body = buildCommissionRequest({...fields, ...relation}, firstId);
    assert.deepEqual(body.capability_selection, relation.retry_of_commission_id ? undefined : {creation: [], motion: []});
  }
  assert.equal(Object.hasOwn(buildCommissionRequest(fields, firstId), 'capability_selection'), false);
});

test('the actual Skill transfer form sends required v2 content changes tied to its selected baseline', async t => {
  const detail = run({state: 'completed', goal: '原目标：解释流水线中任务的顺序依赖',
    candidates: [{...candidate('baseline'), method_version_ids: ['skill-v2']}], best_candidate_id: 'baseline',
    methods: [{id: 'skill-v2', schema: 'video.animation-method.v2'}],
    reference: {url: 'https://www.bilibili.com/video/BVexample/', start_seconds: 0, end_seconds: 8}});
  const h = mountedGallery(detail); await h.ready(); await h.controller.select(detail.id);
  h.get('gallery-detail').descendants('button').find(node => node.textContent === '验证不同结构').handlers.click();
  for (const id of ['reference', 'reference-start', 'reference-end']) {
    assert.equal(h.get('experiment-' + id).value, '');
    assert.equal(h.get('experiment-' + id).disabled, true);
  }
  assert.match(h.get('experiment-base-note').textContent, /不携带参考素材/);
  assert.equal(h.requests.some(row => row.options.method), false);
  h.get('experiment-goal').value = '  新目标：解释并行分支完成后如何汇合  ';
  h.get('experiment-transfer-dimension').value = 'relations';
  h.get('experiment-transfer-before').value = '串行依赖';
  h.get('experiment-transfer-after').value = '并行分支与汇合';
  // A retained or manually changed reference control must still never enter
  // the v2 request, even when a fake FormData includes disabled inputs.
  h.get('experiment-reference').value = 'https://example.com/not-for-transfer';
  const inputIds = {title: 'title', goal: 'goal', reference_url: 'reference', reference_start: 'reference-start',
    reference_end: 'reference-end', duration_seconds: 'duration', max_rounds: 'rounds', max_minutes: 'seconds',
    transfer_dimension: 'transfer-dimension', transfer_before: 'transfer-before', transfer_after: 'transfer-after'};
  t.mock.method(globalThis, 'FormData', function() {
    return Object.entries(inputIds).map(([name, id]) => [name, h.get('experiment-' + id).value]);
  });
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  const posts = h.requests.filter(row => row.options.method);
  assert.equal(posts.length, 1);
  assert.ok(posts[0].url.pathname.endsWith('/commissions/' + detail.id + '/transfer'));
  const body = JSON.parse(posts[0].options.body);
  assert.deepEqual(body.content_changes, {before: detail.goal, after: '新目标：解释并行分支完成后如何汇合',
    reason: '开发者指定的结构变化：串行依赖 → 并行分支与汇合'});
  assert.equal(body.goal, body.content_changes.after);
  assert.equal(body.base_candidate_id, 'baseline');
  assert.equal(body.reference, null);
  assert.equal(Object.hasOwn(body, 'human_verification'), false);
  h.get('gallery-new').handlers.click();
  for (const id of ['reference', 'reference-start', 'reference-end']) assert.equal(h.get('experiment-' + id).disabled, false);
  h.controller.close();
});

test('a Skill transfer from an inherited baseline never guesses its demonstration goal from the newer brief', async t => {
  const inherited = {...candidate('inherited'), method_version_ids: ['older-skill-v2']};
  const detail = run({state: 'completed', goal: '当前实验已经改过的目标',
    candidates: [inherited], best_candidate_id: inherited.id, baseline_candidate: inherited,
    methods: [{id: 'older-skill-v2', schema: 'video.animation-method.v2'}]});
  const h = mountedGallery(detail); await h.ready(); await h.controller.select(detail.id);
  h.get('gallery-detail').descendants('button').find(node => node.textContent === '验证不同结构').handlers.click();
  h.get('experiment-goal').value = '另一个迁移目标';
  h.get('experiment-transfer-dimension').value = 'relations';
  h.get('experiment-transfer-before').value = '单链'; h.get('experiment-transfer-after').value = '分支';
  const inputIds = {title: 'title', goal: 'goal', duration_seconds: 'duration', max_rounds: 'rounds', max_minutes: 'seconds',
    transfer_dimension: 'transfer-dimension', transfer_before: 'transfer-before', transfer_after: 'transfer-after'};
  t.mock.method(globalThis, 'FormData', function() {
    return Object.entries(inputIds).map(([name, id]) => [name, h.get('experiment-' + id).value]);
  });
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  assert.equal(h.requests.some(row => row.options.method), false);
  assert.match(h.controller.snapshot.error, /打开该样片所属的原实验/);
  h.controller.close();
});

test('dispatch progress separates local waiting, submission, Agent queuing and measured stage time', () => {
  const header = dispatch => renderMethodDetail(doc, run({state: 'running', agent_dispatch: dispatch}), root, callbacks).children[0];
  const stage = {stage: 'review', status: 'submitted', wait_seconds: 3.45,
    queue_seconds: null, runtime_seconds: null, startup_seconds: null, model_request_count: null};
  const waiting = header({waiting: {stage: 'review', wait_seconds: 8}, stages: []}).textContent;
  assert.match(waiting, /审阅 · 在效果库等待投递，已等待 8 秒/);
  assert.doesNotMatch(waiting, /Agent 排队中|Agent 运行中/);
  const submitted = header({stages: [stage]}).textContent;
  assert.match(submitted, /审阅 · 已投递，Agent 状态未知/);
  assert.match(submitted, /等待投递 3.5 秒 · Agent 排队 未知 · 启动 未知 · 运行 未知 · 模型请求 未知/);
  assert.doesNotMatch(submitted, /Agent 排队中|Agent 运行中/);
  assert.match(header({stages: [{...stage, agent_state: 'queued'}]}).textContent, /审阅 · Agent 排队中/);
  const measured = header({stages: [{stage: 'render', status: 'completed', elapsed_seconds: 3.8},
    {...stage, agent_state: 'running', queue_seconds: 0, startup_seconds: 1, runtime_seconds: 3.123, model_request_count: 1}]});
  assert.match(measured.textContent, /审阅 · Agent 运行中/);
  assert.match(measured.textContent, /Agent 排队 0 秒 · 启动 1 秒 · 运行 3.1 秒 · 模型请求 1 次/);
  assert.equal(measured.descendants('li')[0].textContent, '渲染 · 已完成阶段用时 3.8 秒');
  assert.match(header({stages: [{...stage, agent_state: 'failed', error_code: 'model_error',
    last_request_status: 502}]}).textContent, /模型调用出错.*末次请求 HTTP 502/);
  assert.match(header({stages: [{...stage, agent_state: 'timed_out', last_request_state: 'admitted'}]}).textContent,
    /Agent 已超时.*末次模型请求未记录完成状态/);
  assert.doesNotMatch(header(undefined).textContent, /各阶段耗时|等待投递|Agent 排队/);
});

test('review timeout keeps playback and exposes review retry while gallery and history use the latest outcome', async t => {
  const failed = run({id: 'review-timeout', state: 'failed', evidence_state: 'waiting_for_review', evidence_reason: 'review_timeout',
    candidates: [candidate()], stop_reason: 'failed', can_retry: true, error: 'animation_method_review_timeout'});
  const effect = {id: 'effect', state: 'failed', open_commission_id: 'other', latest_commission_id: failed.id,
    commissions: [run({id: 'other', state: 'completed'}), failed]};
  const card = renderMethodCard(doc, effect, root, () => {});
  assert.match(card.textContent, /已出片，审阅超时/);
  const h = mountedGallery({...failed, effect}); await h.ready(); await h.controller.select(failed.id);
  const view = h.get('gallery-detail');
  assert.match(view.children[0].textContent, /已出片，审阅超时/);
  assert.match(view.descendants('details').find(row => row.dataset.methodDisclosure === 'effect-history').textContent, /已出片，审阅超时/);
  assert.doesNotMatch(view.textContent, /本次执行失败|本次执行未完成|补审原样片/);
  assert.ok(view.descendants('video').length);
  view.descendants('button').find(node => node.textContent === '重试审阅').handlers.click();
  assert.equal(h.get('experiment-rounds').readOnly, true);
  assert.equal(h.get('experiment-submit').textContent, '开始重试审阅');
  assert.equal(h.requests.some(row => row.options.method === 'POST'), false);
  t.mock.method(globalThis, 'FormData', function() { return [['max_rounds', '1'], ['max_minutes', '10']]; });
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  assert.deepEqual(JSON.parse(h.requests.find(row => row.options.method === 'POST').options.body),
    {request_id: firstId, retry_of_commission_id: failed.id, budget: {max_rounds: 1, max_seconds: 600}});
});

test('the historical evidence-only action submits the original commission once, never another creation', async () => {
  const source = run({id: 'source', request_id: secondId, state: 'failed', stop_reason: 'failed', error: 'animation_method_creator_timeout',
    candidates: [candidate()], evidence_state: 'needs_evidence', evidence_reason: 'budget_exhausted', can_recheck_evidence: true});
  const h = mountedGallery(source); await h.ready(); await h.controller.select(source.id);
  const view = h.get('gallery-detail');
  assert.match(view.textContent, /证据不足，待复核/); assert.match(view.textContent, /剩余预算不足/);
  assert.match(view.textContent, /1 轮补审，时间上限 20 分钟/);
  assert.doesNotMatch(view.textContent, /本次执行失败|技术重试|重试审阅/);
  const button = view.descendants('button').find(node => node.textContent === '补审原样片');
  assert.equal(button.disabled, false);
  h.update(run({id: 'supplement', state: 'running', evidence_state: 'supplementing', candidates: [candidate()]}));
  const pending = button.handlers.click();
  assert.equal(button.disabled, true);
  await button.handlers.click(); await pending;
  const posts = h.requests.filter(row => row.options.method === 'POST');
  assert.equal(posts.length, 1); assert.equal(posts[0].url.pathname, '/dev/animations/api/method-lab/commissions');
  assert.deepEqual(JSON.parse(posts[0].options.body),
    {request_id: firstId, review_of_commission_id: 'source', budget: {max_rounds: 1, max_seconds: 1200}});
  assert.match(view.textContent, /正在补审原样片/);
  assert.equal(view.descendants('button').some(node => node.textContent === '补审原样片'), false);
});

test('completed independent review links to the original assessment and missing inputs remain on hold', () => {
  const effect = {commissions: [{id: 'source', kind: 'original', state: 'failed'},
    {id: 'supplement', kind: 'evidence_review', state: 'completed', base_commission_id: 'source'}]};
  const detail = run({id: 'supplement', state: 'completed', creation_mode: 'continue',
    stop_reason: 'review_complete', candidates: [candidate()], effect});
  const selected = [];
  const view = renderMethodDetail(doc, detail, root, {...callbacks, onSelectCommission: id => selected.push(id)});
  assert.match(view.textContent, /本次仅补审原样片/);
  assert.match(view.textContent, /独立审阅已完成，等待人工判断/);
  assert.doesNotMatch(view.textContent, /本次创作：继续优化/);
  view.descendants('button').find(node => node.textContent === '查看原审阅').handlers.click();
  assert.deepEqual(selected, ['source']);
  const hold = renderMethodDetail(doc, {...detail, stop_reason: 'needs_evidence', evidence_state: 'needs_evidence',
    evidence_reason: 'input_unavailable', can_recheck_evidence: false}, root, callbacks);
  assert.match(hold.textContent, /请先恢复原始资源/);
  assert.equal(hold.descendants('button').some(button => button.textContent === '补审原样片'), false);
});

test('incomplete evidence never overrides a preference or definite failure and requires explicit eligibility', () => {
  const evidence = {evidence_state: 'needs_evidence', can_recheck_evidence: true};
  for (const changes of [{...evidence, ui_preview: true}, {...evidence, state: 'running'}, {...evidence, can_recheck_evidence: false},
    {reviews: [{outcome: 'inconclusive', evidence: {selection_policy: {schema: 'video.animation-quality-selection.v1',
      reason_codes: ['frozen_criteria_failed', 'developer_prefers_compared_baseline', 'criteria_evidence_incomplete']}}}]}]) {
    const detail = run({state: 'completed', stop_reason: 'budget_exhausted', candidates: [candidate()], ...changes});
    const view = renderMethodDetail(doc, detail, root, callbacks);
    assert.equal(view.descendants('button').some(node => node.textContent === '补审原样片'), false);
    if (changes.reviews) {
      assert.doesNotMatch(view.textContent, /证据不足，待复核/);
      assert.match(view.textContent, /明确未达标项/); assert.match(view.textContent, /依据已记录的比较意见/);
    }
  }
});

test('failed and cancelled experiments offer retry with or without usable samples, but running or completed ones do not', () => {
  for (const state of ['failed', 'cancelled']) {
    for (const candidates of [[], [candidate()]]) {
      const detail = run({state, candidates, can_retry: true}); let opened;
      const rendered = renderMethodDetail(doc, detail, root, {...callbacks, onRetry: value => { opened = value; }});
      const retry = rendered.descendants('button').find(node => node.textContent === '技术重试');
      assert.ok(retry); assert.equal(retry.disabled, false); retry.handlers.click(); assert.equal(opened, detail);
      if (candidates.length) assert.ok(rendered.descendants('button').some(node => node.textContent === '继续优化这版' && !node.disabled));
    }
  }
  for (const detail of [run({state: 'running', can_retry: true}), run({state: 'completed', can_retry: true}),
    run({state: 'failed', can_retry: false})]) {
    const rendered = renderMethodDetail(doc, detail, root, callbacks);
    assert.equal(rendered.descendants('button').some(node => node.textContent === '技术重试'), false);
  }
});

test('fresh form does not inherit standards, source-specific tools or collaboration and defaults knowledge on', async t => {
  const detail = run({state: 'completed', effect_id: 'ink-effect', use_wikiskill: false,
    candidates: [candidate()], best_candidate_id: 'clip-1', criteria: [{id: 'old', description: '旧标准'}],
    reference: {url: 'https://old.example/source'}, collaboration: {enabled: true},
    capability_selection: {creation: ['canvas'], motion: ['native-js']}});
  const h = mountedGallery(detail, {catalogValue: catalog([detail], {availability: {enabled: true, collaboration: true,
    allowed_engines: ['html-svg', 'canvas', 'three'], motion_tools: ['native-js', 'gsap', 'animejs']}})});
  await h.ready(); await h.controller.select(detail.id);
  h.get('gallery-detail').descendants('button').find(node => node.textContent === '在此效果下从零重做').handlers.click();
  assert.equal(h.get('experiment-form-title').textContent, '在原效果下从零重做');
  assert.equal(h.get('experiment-goal').value, detail.goal); assert.equal(h.get('experiment-criteria').value, '');
  assert.equal(h.get('experiment-reference').value, ''); assert.equal(h.get('experiment-use-wikiskill').checked, true);
  assert.equal(h.get('experiment-collaboration-options').hidden, false);
  assert.equal(h.get('experiment-problems-label').hidden, false);
  assert.equal(h.get('experiment-form').descendants('input').some(input => input.name === 'creation_canvas' && input.checked), false);
  h.get('experiment-use-wikiskill').checked = false;
  t.mock.method(globalThis, 'FormData', function() { return Object.entries({...fields, problem_summary_text: '笔触没有参与造型'}); });
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  const posts = h.requests.filter(row => row.options.method === 'POST'); assert.equal(posts.length, 1);
  const body = JSON.parse(posts[0].options.body);
  assert.equal(body.creation_mode, 'fresh'); assert.equal(body.effect_id, 'ink-effect'); assert.equal(body.use_wikiskill, false);
  assert.deepEqual(body.problem_summary, [{text: '笔触没有参与造型', source: 'developer'}]);
  for (const key of ['base_commission_id', 'base_candidate_id', 'method_versions', 'criteria', 'collaboration', 'reference']) {
    assert.ok(body[key] === undefined || body[key] === null, key);
  }
  h.controller.close();
});

test('fresh candidates remain explicitly adoptable and default status never follows internal best alone', () => {
  let adopted;
  const detail = run({state: 'completed', creation_mode: 'fresh', use_wikiskill: false, effect_id: 'ink-effect',
    representative_revision: 2, adopted_candidate_id: 'old-clip', candidates: [candidate()], best_candidate_id: 'clip-1'});
  const rendered = renderMethodDetail(doc, detail, root, {...callbacks, onAdopt: id => { adopted = id; }});
  assert.match(rendered.textContent, /动效 WikiSkill：关闭/); assert.match(rendered.textContent, /本次作品先作为候选保存/);
  const button = rendered.descendants('button').find(node => node.textContent === '设为默认展示样片');
  assert.equal(button.disabled, false); assert.equal(adopted, undefined); button.handlers.click(); assert.equal(adopted, 'clip-1');
});

test('adoption menus exclude inherited candidates even when retry retains their playable media', () => {
  const inherited = {...candidate('old-clip'), commission_id: 'old-run'};
  const own = {...candidate('new-clip'), commission_id: 'commission-1'};
  const detail = run({state: 'completed', effect_id: 'effect-1', representative_revision: 2,
    candidates: [inherited, own], baseline_candidate: inherited, best_candidate_id: inherited.id});
  const rendered = renderMethodDetail(doc, detail, root, callbacks);
  const select = rendered.descendants('select').find(node => node.attributes['aria-label'] === '要设为默认展示的候选');
  assert.deepEqual(select.children.map(node => node.value), ['new-clip']);
  assert.equal(select.value, 'new-clip');
});

test('opening retry only prefills the original goal, reference, standards and a new budget before explicit submission', async t => {
  const criterion = {id: 'tracking', description: '对象运动过程可追踪', requires_motion: true, observation: '看完整段运动'};
  const detail = run({state: 'failed', duration_seconds: 14, can_retry: true, base_commission_id: 'original-run',
    feedback_text: '保留上一版的轨迹，改善交叉时的可辨识度',
    reference: {url: 'https://www.bilibili.com/video/BVexample/', start_seconds: 12.5, end_seconds: 38},
    retry_budget: {max_rounds: 4, max_seconds: 901}, budget: {seconds: 88}, criteria: [criterion],
    candidates: [{...candidate('first'), media: {duration_seconds: 11}}], best_candidate_id: 'first'});
  const h = mountedGallery(detail); await h.ready(); await h.controller.select(detail.id);
  h.get('gallery-detail').descendants('button').find(node => node.textContent === '技术重试').handlers.click();
  assert.equal(h.get('gallery-form-panel').hidden, false);
  assert.equal(h.get('experiment-form-title').textContent, '技术重试：恢复本次实验');
  assert.equal(h.get('experiment-title').value, fields.title); assert.equal(h.get('experiment-goal').value, fields.goal);
  assert.equal(h.get('experiment-reference').value, detail.reference.url);
  assert.equal(h.get('experiment-reference-start').value, 12.5); assert.equal(h.get('experiment-reference-end').value, 38);
  assert.equal(h.get('experiment-criteria').value, criterion.description);
  assert.equal(h.get('experiment-duration').value, '14'); assert.equal(h.get('experiment-rounds').value, '1');
  assert.equal(h.get('experiment-rounds').closest('details').open, true);
  assert.equal(h.get('experiment-seconds').value, '16'); assert.equal(h.get('experiment-feedback').required, false);
  assert.equal(h.get('experiment-feedback').value, detail.feedback_text);
  assert.match(h.get('experiment-base-note').textContent, /只恢复或修复失败环节/);
  assert.equal(h.requests.some(row => row.options.method), false);
  const inputIds = {title: 'title', goal: 'goal', feedback: 'feedback', reference_url: 'reference',
    reference_start: 'reference-start', reference_end: 'reference-end', duration_seconds: 'duration',
    max_rounds: 'rounds', max_minutes: 'seconds', criteria_text: 'criteria'};
  t.mock.method(globalThis, 'FormData', function(form) {
    assert.equal(form, h.get('experiment-form'));
    return Object.entries(inputIds).map(([name, id]) => [name, h.get('experiment-' + id).value]);
  });
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  const posts = h.requests.filter(row => row.options.method);
  assert.equal(posts.length, 1); assert.equal(posts[0].url.pathname, '/dev/animations/api/method-lab/commissions');
  const body = JSON.parse(posts[0].options.body);
  assert.deepEqual(Object.keys(body).sort(), ['budget', 'request_id', 'retry_of_commission_id']);
  assert.equal(body.retry_of_commission_id, detail.id);
  assert.deepEqual(body.budget, {max_rounds: 1, max_seconds: 960});
  for (const field of ['goal', 'criteria', 'duration', 'reference', 'use-wikiskill']) assert.equal(h.get('experiment-' + field).disabled, true);
  assert.equal(Object.hasOwn(body, 'base_commission_id'), false); assert.equal(Object.hasOwn(body, 'base_candidate_id'), false);
  h.controller.close();
});

test('retry defaults clamp unusually long budgets and preview retries cannot execute', async () => {
  const detail = run({state: 'cancelled', can_retry: true, ui_preview: true, retry_budget: {max_seconds: 8000}});
  const h = mountedGallery(detail); await h.ready(); await h.controller.select(detail.id);
  const retry = h.get('gallery-detail').descendants('button').find(node => node.textContent === '技术重试');
  assert.equal(retry.disabled, true);
  retry.handlers.click();
  assert.equal(h.get('experiment-seconds').value, '60'); assert.equal(h.get('experiment-submit').disabled, true);
  await h.get('experiment-form').handlers.submit({preventDefault() {}});
  assert.equal(h.requests.some(row => row.options.method), false); h.controller.close();
});

test('effect history distinguishes retry and early execution from continuation', () => {
  const rendered = renderMethodDetail(doc, run({state: 'failed', effect: {commissions: [
    {id: 'early', title: '初始制作', kind: 'historical_attempt', state: 'failed'},
    {id: 'retry', title: '重试原目标', kind: 'retry', state: 'completed'}]}}), root, callbacks);
  const history = rendered.descendants('details').find(node => node.dataset.methodDisclosure === 'effect-history');
  assert.match(history.textContent, /技术重试/); assert.doesNotMatch(history.textContent, /继续优化/);
  const items = history.descendants('li');
  assert.equal(items[0].descendants('span')[0].textContent, '早期执行');
  assert.equal(items[1].descendants('span')[0].textContent, '技术重试');
});

test('real media exposes controls without forcing autoplay or muting necessary sound', () => {
  const stage = renderMethodMedia(doc, candidate(), root), video = stage.descendants('video')[0];
  assert.equal(video.controls, true); assert.equal(video.preload, 'metadata');
  assert.notEqual(video.autoplay, true); assert.notEqual(video.muted, true);
  assert.equal(renderMethodMedia(doc, {media_url: 'https://evil.example/video.mp4'}, root).descendants('video').length, 0);
});

test('cards and details keep malicious content as text and media absent when untrusted', () => {
  const hostile = '<img src=x onerror=alert(1)>';
  const card = renderMethodCard(doc, {id: 'one', title: hostile, goal: hostile, state: 'completed',
    media_url: 'javascript:alert(1)'}, root, () => {});
  assert.ok(card.textContent.includes(hostile)); assert.equal(card.descendants('img').length, 0);
  const detail = renderMethodDetail(doc, run({state: 'completed', title: hostile, criteria: [{description: hostile}],
    candidates: [candidate()], best_candidate_id: 'clip-1', remaining_issues: ['还看不清因果'],
    methods: [{id: 'm', title: '方法', guidance: hostile}], transfers: []}), root, callbacks);
  assert.ok(detail.textContent.includes(hostile)); assert.ok(detail.textContent.includes('还看不清因果'));
  assert.equal(detail.descendants('img').length, 0);
  assert.ok(detail.descendants('details').some(row => row.textContent.includes('关联创作方法')));
  assert.ok(detail.textContent.includes('尚未形成迁移验证结果'));
  assert.equal(detail.descendants('button').find(row => row.textContent === '认可并发布方法'), undefined);
});

test('an unsaved comment and selected candidate survive detail reconstruction', () => {
  const detail = renderMethodDetail(doc, run({state: 'completed', candidates: [candidate('first'), candidate('best')],
    best_candidate_id: 'best'}), root, {...callbacks,
    feedbackDraft: {candidate_id: 'first', comment: '希望继续改善原作的对象分组'}});
  assert.equal(detail.descendants('select').find(row => row.attributes['aria-label'] === '意见对应样片').value, 'first');
  assert.equal(detail.descendants('textarea')[0].value, '希望继续改善原作的对象分组');
});

test('a regressing attempt remains viewable when the frozen baseline is still best', () => {
  const baseline = candidate('baseline'), attempt = candidate('attempt');
  const rendered = renderMethodDetail(doc, run({state: 'completed', baseline_candidate: baseline,
    candidates: [baseline, attempt], best_candidate_id: 'baseline'}), root, callbacks);
  assert.equal(rendered.descendants('video').length, 2);
  const comparison = rendered.descendants('select').filter(row => ['左侧样片', '右侧样片'].includes(row.attributes['aria-label']));
  assert.deepEqual(comparison.map(row => row.value), ['baseline', 'attempt']);
  assert.match(comparison[0].textContent, /当前最佳.*优化基线/);
});

test('actual transfer metadata is playable and published methods are labelled without hiding pending motion evidence', () => {
  const detail = actualServiceDetail();
  const rendered = renderMethodDetail(doc, detail, root, callbacks);
  assert.equal(rendered.descendants('video').length, 3);
  assert.ok(rendered.descendants('video').some(video => video.src.endsWith('/transfer-commission/candidates/transfer/media')));
  assert.match(rendered.textContent, /部分证据待人工核对/);
  assert.match(rendered.textContent, /整套 WikiSkill/);
  const published = {...detail, methods: detail.methods.map(row => row.id === 'best-method-v2' ? {...row, status: 'published'} : row)};
  const card = renderMethodCard(doc, {...published, best_candidate: published.candidates[1]}, root, () => {});
  assert.match(card.textContent, /方法已发布/);
  const after = renderMethodDetail(doc, published, root, callbacks);
  assert.match(after.textContent, /打开知识库/);
  assert.equal(after.descendants('button').find(row => row.textContent === '认可并发布方法'), undefined);
});

test('three method validations of one demonstration share a single preview while retaining each result', () => {
  const methods = [{id: 'method-a', title: '对象身份'}, {id: 'method-b', title: '因果动作'}, {id: 'method-c', title: '空间编排'}];
  const outcomes = ['passed', 'incomplete', 'failed'];
  const transfers = methods.map((method, index) => ({id: 'validation-' + index, method_version_id: method.id,
    demonstration_id: 'one-demo', title: '同一迁移片段', outcome: outcomes[index],
    media_url: 'api/method-lab/commissions/transfer/candidates/one/media'}));
  const rendered = renderMethodDetail(doc, run({state: 'completed', methods, transfers}), root, callbacks);
  const previews = rendered.descendants('article').filter(row => row.className === 'transfer-item');
  assert.equal(previews.length, 1); assert.equal(previews[0].descendants('video').length, 1);
  assert.deepEqual(previews[0].descendants('p').filter(row => row.dataset.validationId)
    .map(row => [row.dataset.validationId, row.dataset.methodVersionId]),
  [['validation-0', 'method-a'], ['validation-1', 'method-b'], ['validation-2', 'method-c']]);
  assert.match(previews[0].textContent, /对象身份：检查通过 · 待认可/);
  assert.match(previews[0].textContent, /因果动作：部分证据待人工核对/);
  assert.match(previews[0].textContent, /空间编排：尚未通过目标标准/);
  assert.match(rendered.textContent, /整套 WikiSkill/);
  assert.doesNotMatch(rendered.textContent, /正式制作接入.*待完成/);
});

test('transfer preview fallback groups exact media URLs without merging different demonstrations or matching titles', () => {
  const shared = 'api/method-lab/commissions/transfer/candidates/one/media';
  const rendered = renderMethodDetail(doc, run({state: 'completed', transfers: [
    {title: '相同名称', media_url: shared, outcome: 'passed'},
    {title: '相同名称', media_url: shared, outcome: 'incomplete'},
    {title: '相同名称', media_url: shared, demonstration_id: 'different-demo', outcome: 'passed'},
    {title: '相同名称', media_url: 'api/method-lab/commissions/transfer/candidates/two/media', outcome: 'failed'},
  ]}), root, callbacks);
  assert.equal(rendered.descendants('article').filter(row => row.className === 'transfer-item').length, 3);
});

test('the new entry presents an effect gallery and goals rather than legacy module/engineering workflows', () => {
  const html = readFileSync(new URL('../../video_workbench/animation_lab_web/method-gallery.html', import.meta.url), 'utf8');
  assert.match(html, /id="method-gallery-app"/); assert.match(html, /希望观众看懂什么/);
  assert.match(html, /本次最多探索轮数/); assert.match(html, /可包含帮助表达的音效/);
  assert.match(html, /发布后，正式制作可读取这些方法；采用情况保存在制作记录中/);
  assert.doesNotMatch(html, /正式制作接入.*待完成/);
  assert.doesNotMatch(html, /组件与参数回归|跨领域需求矩阵|生成增量任务包|held_out|调优输入/);
});

test('late old detail cannot replace a newly created commission', async () => {
  const old = deferred();
  const h = harness((path, options) => options.method ? run({id: 'new'}) : path.endsWith('/old') ? old.promise : catalog());
  await h.controller.refresh(); const reading = h.controller.select('old');
  assert.equal(await h.controller.start(fields), true);
  old.resolve(run({id: 'old'})); await reading;
  assert.equal(h.controller.snapshot.detail.id, 'new'); h.controller.close();
});

test('pair preferences and withdrawal only post the explicit scoped action', async () => {
  const detail = run({state: 'completed', candidates: [candidate('a'), candidate('b')], feedback: [{id: 'f', candidate_id: 'a', comment: '节奏'}]});
  const h = harness((path, options) => path.endsWith('/catalog') ? catalog() : options.method ? {id: 'receipt'} : detail);
  await h.controller.refresh(); await h.controller.select(detail.id);
  assert.equal(await h.controller.savePreference({left_candidate_id: 'a', right_candidate_id: 'a', preference: 'left'}), false);
  assert.equal(await h.controller.savePreference({left_candidate_id: 'a', right_candidate_id: 'b', preference: 'right'}), true);
  assert.equal(await h.controller.withdrawFeedback('foreign'), false);
  assert.equal(await h.controller.withdrawFeedback('f'), true);
  const posts = h.requests.filter(row => row.options.method);
  assert.deepEqual(posts.map(row => row.path.split('/').at(-1)), ['feedback', 'withdraw_feedback']);
  assert.deepEqual(JSON.parse(posts[0].options.body), {request_id: firstId, kind: 'preference', left_candidate_id: 'a', right_candidate_id: 'b', preference: 'right'});
  assert.deepEqual(JSON.parse(posts[1].options.body), {request_id: firstId, feedback_id: 'f'});
  h.controller.state.detail = layoutPreviewDetail();
  assert.equal(await h.controller.savePreference({left_candidate_id: 'layout-original', right_candidate_id: 'layout-best', preference: 'equal'}), false);
  assert.equal(h.requests.filter(row => row.options.method).length, 2); h.controller.close();
});

test('continue preloads only active text feedback for the exact selected candidate, preserving ranges', () => {
  const detail = {feedback: [
    {candidate_id: 'a', comment: '看不清关联', start_seconds: 2, end_seconds: 4},
    {candidate_id: 'a', comment: '已不需要', withdrawn: true},
    {candidate_id: 'b', comment: '别的版本'},
    {kind: 'preference', left_candidate_id: 'a', right_candidate_id: 'b', comment: '偏好说明'},
  ]};
  assert.equal(continuationFeedback(detail, 'a', '下一步优化节奏'), '[2–4 秒] 看不清关联\n\n下一步优化节奏');
  assert.equal(continuationFeedback(detail, 'a', '看不清关联'), '[2–4 秒] 看不清关联');
});

test('review controls bind preferences, frame capture, history jump and withdrawal to visible candidate IDs', () => {
  let player, preference, feedback, withdrawn, continued;
  const detail = run({state: 'completed', candidates: [candidate('a'), candidate('b')], best_candidate_id: 'b',
    feedback: [{id: 'f', candidate_id: 'a', comment: '这里需要停顿', start_seconds: 2, end_seconds: 3},
      {id: 'gone', candidate_id: 'a', comment: '已撤销', withdrawn: true}]});
  const rendered = renderMethodDetail(doc, detail, root, {...callbacks, comparisonSelection: {left: 'b', right: 'a', time: 1, speed: .5},
    feedbackDraft: {candidate_id: 'a', comment: '让过程更清楚', start_seconds: '1', end_seconds: '3'},
    onComparisonReady: value => { player = value; }, onPreference: value => { preference = value; },
    onFeedback: value => { feedback = value; }, onWithdraw: value => { withdrawn = value; },
    onContinue: (...args) => { continued = args; }});
  const byText = label => rendered.descendants('button').find(row => row.textContent === label);
  byText('右侧更好').handlers.click();
  assert.deepEqual(preference, {left_candidate_id: 'b', right_candidate_id: 'a', preference: 'right'});
  rendered.descendants('form')[0].handlers.submit({preventDefault() {}});
  assert.deepEqual(feedback, {candidate_id: 'a', comment: '让过程更清楚', start_seconds: '1', end_seconds: '3'});
  byText('撤回意见').handlers.click(); assert.equal(withdrawn, 'f');
  assert.equal(rendered.descendants('button').filter(row => row.textContent === '撤回意见').length, 1);
  byText('继续优化这版').handlers.click(); assert.equal(continued[1], 'a'); assert.match(continued[2], /这里需要停顿/); assert.doesNotMatch(continued[2], /已撤销/);
  for (const video of rendered.descendants('video')) { video.duration = 8; video.readyState = 2; video.handlers.loadedmetadata(); }
  byText('2–3 秒 · 跳到画面').handlers.click();
  assert.equal(player.getTime('a'), 2);
  byText('用当前画面时间').handlers.click();
  const input = name => rendered.descendants('input').find(row => row.attributes['aria-label'] === name);
  assert.equal(input('意见开始秒数').value, '2.000'); assert.equal(input('意见结束秒数').value, '2.000');
  player.destroy();
});

test('switching the feedback version clears a time range from the previous version', () => {
  let draft, player;
  const rendered = renderMethodDetail(doc, run({state: 'completed', candidates: [candidate('a'), candidate('b')], best_candidate_id: 'b'}), root,
    {...callbacks, feedbackDraft: {candidate_id: 'a', comment: '节奏', start_seconds: 1, end_seconds: 4},
      onDraftChange: value => { draft = value; }, onComparisonReady: value => { player = value; }});
  const select = rendered.descendants('select').find(row => row.attributes['aria-label'] === '意见对应样片');
  select.value = 'b'; select.handlers.change();
  assert.equal(draft.candidate_id, 'b'); assert.equal(draft.start_seconds, ''); assert.equal(draft.end_seconds, '');
  player.destroy();
});

test('effect retries distinguish unfinished plans from verified input for creation', () => {
  for (const [stage, message] of [['plan', /策划未交付完整结果/], ['create', /重试从本轮画面创作继续/]]) {
    const rendered = renderMethodDetail(doc, run({state: 'failed', stop_reason: 'failed',
      creator_recovery: {stage, automatic_retry: false}}), root, callbacks);
    assert.match(rendered.textContent, message);
    assert.match(rendered.textContent, /技术重试/);
  }
});

test('host quality selection explains a failed promotion separately from uncertain motion', () => {
  const rendered = renderMethodDetail(doc, run({state: 'completed', stop_reason: 'budget_exhausted',
    candidates: [candidate('old'), candidate('new')], baseline_candidate: candidate('old'), best_candidate_id: 'old',
    reviews: [{evidence: {selection_policy: {schema: 'video.animation-quality-selection.v1',
      selected_candidate_id: 'old', model_preferred_candidate_id: 'new', model_outcome: 'improved',
      reason_codes: ['frozen_criteria_failed', 'required_observation_unavailable']}}}]}), root, callbacks);
  assert.match(rendered.textContent, /新版本有明确未达标项，保留比较基线/);
  assert.match(rendered.textContent, /抽帧无法证明连续动作、节奏或声音效果/);
  assert.doesNotMatch(rendered.textContent, /模型已经证明新版本更好/);
});
