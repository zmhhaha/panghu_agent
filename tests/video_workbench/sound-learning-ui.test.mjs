import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {evidenceTime, groupSoundSources, mediaSource, soundLearningPath, soundLearningView, visibleSoundSources}
  from '../../video_workbench/web/sound-learning.mjs';
import {createSoundRequest} from '../../video_workbench/web/sound-learning-request.mjs';
import {mountSoundSkillView, soundSkillId, verifiedPauseRecipes} from '../../video_workbench/web/sound-skill-view.mjs';

test('the sound learning page requires the user to select directions', () => {
  const html = readFileSync(new URL('../../video_workbench/web/sound-learning.html', import.meta.url), 'utf8');
  const inputs = [...html.matchAll(/<input type="checkbox" name="target" value="([^"]+)"([^>]*)>/g)];
  assert.deepEqual(inputs.map(([, name]) => name), ['narration', 'music', 'sound_effects']);
  assert.ok(inputs.every(([, , attributes]) => !/\bchecked\b/.test(attributes)));
  assert.match(html, /<button[^>]+type="submit" disabled>/);
  assert.match(html, /<noscript>/);
  const index = readFileSync(new URL('../../video_workbench/web/index.html', import.meta.url), 'utf8');
  assert.match(index, /href="\/dev\/sounds\/"/);
});

test('the form offers four continuous sampling lengths and defaults to 45 seconds', () => {
  const html = readFileSync(new URL('../../video_workbench/web/sound-learning.html', import.meta.url), 'utf8');
  const select = html.match(/<select\b[^>]*name="sample_seconds"[^>]*>([\s\S]*?)<\/select>/);
  assert.ok(select);
  const options = [...select[1].matchAll(/<option value="(\d+)"( selected)?>/g)];
  assert.deepEqual(options.map(([, value]) => Number(value)), [12, 30, 45, 60]);
  assert.deepEqual(options.filter(([, , selected]) => selected).map(([, value]) => Number(value)), [45]);
});

test('retry retains the requested sampling length and original request ID', async t => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (_path, options) => {
    requests.push(JSON.parse(options.body));
    if (requests.length === 1) throw new Error('network');
    return Response.json({id: 'source'});
  });
  const request = createSoundRequest('test-token');
  const endpoint = '/api/v1/sound-learning/sources';
  const body = {source_url: 'https://www.bilibili.com/video/BV1XKyfzEECR/', targets: ['narration'], sample_seconds: 60};
  await assert.rejects(request(endpoint, body));
  await request(endpoint, body);
  assert.equal(requests[0].sample_seconds, 60);
  assert.ok(requests[0].request_id);
  assert.deepEqual(requests[1], requests[0]);
});

test('sound evidence time labels retain subsecond ranges', () => {
  assert.equal(evidenceTime({start_seconds: 15.2, end_seconds: 15.7}), '00:15.2–00:15.7');
  assert.equal(evidenceTime({start_seconds: 75, end_seconds: 80}), '01:15–01:20');
  assert.equal(evidenceTime({start_seconds: null, end_seconds: 6}), '');
});

test('inline playback accepts only HTTP media from the workbench origin', () => {
  const origin = 'https://video-service.example';
  assert.equal(mediaSource('/api/v1/sound-learning/sources/example/evidence/narration.wav', origin)?.origin, origin);
  assert.equal(mediaSource('https://outside.example/music.ogg', origin), null);
  assert.equal(mediaSource('https://someone@video-service.example/voice.wav', origin), null);
  assert.equal(mediaSource('blob:https://video-service.example/dataset', origin), null);
});

test('sound learning uses source, comparison and knowledge views with stable links', () => {
  const html = readFileSync(new URL('../../video_workbench/web/sound-learning.html', import.meta.url), 'utf8');
  assert.deepEqual([...html.matchAll(/data-view="([^"]+)"/g)].map(([, view]) => view),
    ['sources', 'validations', 'skills']);
  assert.equal(soundLearningView('?id=existing-source'), 'sources');
  assert.equal(soundLearningView('?view=validations&id=study'), 'validations');
  assert.equal(soundLearningView('?view=skills&id=study'), 'skills');
  assert.equal(soundLearningPath('validations', {source_id: 'source', candidate_index: 0}),
    '/dev/sounds/?view=validations&source_id=source&candidate_index=0');
});

test('the source list excludes acquisition failures and keeps other learning outcomes', () => {
  const completed = {id: 'completed', state: 'completed'};
  const acquisitionFailure = {id: 'capture-failed', state: 'failed', source_acquisition_failed: true};
  const analysisFailure = {id: 'analysis-failed', state: 'failed', source_acquisition_failed: false};
  const insufficient = {id: 'insufficient', state: 'insufficient_evidence'};
  const running = {id: 'running', state: 'running'};
  assert.deepEqual(visibleSoundSources([completed, acquisitionFailure, analysisFailure, insufficient, running]),
    [completed, analysisFailure, insufficient, running]);
});

const originalUrl = 'https://www.bilibili.com/video/BV136k6z4EJE/?p=1';
function sourceAttempt(id, attributes = {}) {
  return {id, url: originalUrl, title: 'Reference', targets: ['narration'], state: 'completed', sample_seconds: 12,
    ...attributes};
}

test('same source and target set shares a listing regardless of sampling length or target order', () => {
  const newest = sourceAttempt('new', {sample_seconds: 45, targets: ['narration', 'music']});
  const older = sourceAttempt('old', {targets: ['music', 'narration']});
  const music = sourceAttempt('music', {targets: ['music']});
  const partTwo = sourceAttempt('part-two', {url: originalUrl.replace('p=1', 'p=2'), targets: newest.targets});
  assert.deepEqual(groupSoundSources([newest, music, partTwo, older]), [
    {representative: newest, attempts: [newest, older]},
    {representative: music, attempts: [music]},
    {representative: partTwo, attempts: [partTwo]},
  ]);
});

test('new attempts stay in history and the newest usable result of the strongest status represents a source', () => {
  const acquisitionFailure = sourceAttempt('hidden', {state: 'failed', source_acquisition_failed: true});
  const failed = sourceAttempt('failed', {state: 'failed'});
  const active = sourceAttempt('active', {state: 'running'});
  const insufficient = sourceAttempt('insufficient', {state: 'insufficient_evidence'});
  const partial = sourceAttempt('partial', {state: 'partial'});
  const completed = sourceAttempt('completed');
  const olderCompleted = sourceAttempt('older-completed');
  const attempts = [failed, active, insufficient, partial, completed, olderCompleted];
  assert.deepEqual(groupSoundSources([acquisitionFailure, ...attempts]), [{representative: completed, attempts}]);
  assert.equal(groupSoundSources(attempts.slice(0, 4))[0].representative, partial);
  assert.equal(groupSoundSources(attempts.slice(0, 3))[0].representative, insufficient);
  assert.equal(groupSoundSources(attempts.slice(0, 2))[0].representative, active);
});

test('a direct old attempt shows its evidence until archived, then links back to the list', async t => {
  class Element {
    constructor(tag) {
      this.tag = tag;
      this.childNodes = [];
      this.attributes = {};
      this.events = {};
    }
    append(...nodes) { this.childNodes.push(...nodes); }
    replaceChildren(...nodes) { this.childNodes = nodes; }
    setAttribute(name, value) { this.attributes[name] = value; }
    addEventListener(name, handler) { this.events[name] = handler; }
  }
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, new Element('div'));
    return elements.get(id);
  };
  const location = new URL('https://workbench.example/dev/sounds/?id=old');
  globalThis.window = {location, addEventListener() {}};
  globalThis.document = {getElementById: get, createElement: tag => new Element(tag),
    querySelector: () => null, querySelectorAll: () => []};
  t.after(() => { delete globalThis.document; delete globalThis.window; });
  get('sound-learning-form').querySelector = () => new Element('button');
  get('sound-learning-form').querySelectorAll = () => [];
  let latest = sourceAttempt('new', {sample_seconds: 45});
  const media = '/api/v1/sound-learning/sources/old/evidence/source.m4a';
  let old = sourceAttempt('old', {results: {narration: {state: 'completed',
    evidence: [{start_seconds: 1, end_seconds: 13, media_url: media}],
    candidates: [{title: 'Narration technique', start_seconds: 1, end_seconds: 13}]}}});
  const paths = [];
  t.mock.method(globalThis, 'fetch', async path => {
    paths.push(path);
    return Response.json(path.endsWith('/old') ? old : {sources: old.archived ? [latest] : [latest, old]});
  });
  const settle = () => new Promise(resolve => setImmediate(resolve));
  await import('../../video_workbench/web/sound-learning.mjs?history-test');
  await settle();
  const children = node => [node, ...node.childNodes.flatMap(children)];
  const detail = get('sound-learning-detail');
  const audio = children(detail).find(node => node.tag === 'audio');
  const history = children(detail).find(node => node.tag === 'details');
  assert.equal(get('sound-learning-count').textContent, '1');
  assert.ok(paths.includes('/api/v1/sound-learning/sources/old'));
  assert.equal(audio.src, new URL(media, location).href);
  assert.equal(history.open, true);
  const links = children(history).filter(node => node.tag === 'a');
  assert.deepEqual(links.map(link => link.href), ['/dev/sounds/?view=sources&id=new', '/dev/sounds/?view=sources&id=old']);
  assert.match(links[0].textContent, /45 秒.*列表展示/);
  assert.match(links[1].textContent, /12 秒.*当前查看/);
  assert.equal(links[1].attributes['aria-current'], 'page');
  assert.ok(children(detail).some(node => node.textContent === '生成停顿对照'));
  assert.equal(children(detail).find(node => node.textContent === '查看 WikiSkill').href,
    '/dev/sounds/?view=skills&id=old-narration-0');

  latest = {...latest, state: 'partial'};
  get('sound-learning-refresh').events.click();
  await settle();
  assert.equal(children(detail).find(node => node.tag === 'audio'), audio);
  assert.match(children(history).find(node => node.tag === 'a').textContent, /部分完成/);

  old = {...old, archived: true};
  get('sound-learning-refresh').events.click();
  await settle();
  const archivedDetail = children(detail);
  assert.equal(archivedDetail.find(node => node.tag === 'h2').textContent, old.title);
  assert.ok(archivedDetail.some(node => node.textContent === '这次采样已归档。'));
  assert.deepEqual(archivedDetail.filter(node => node.tag === 'a').map(node => node.href), ['/dev/sounds/?view=sources']);
  assert.ok(!archivedDetail.some(node => ['audio', 'video', 'details'].includes(node.tag)));
});

test('the sound knowledge view shows only accepted comparisons', () => {
  const waiting = {id: 'awaiting-review'};
  const rejected = {id: 'rejected', decision: {decision: 'reject'}};
  const approved = {id: 'approved', decision: {decision: 'approve'}};
  assert.deepEqual(verifiedPauseRecipes([waiting, rejected, approved]), [approved]);
});

test('sound knowledge shows learned technique evidence and preserves approved comparison links', async t => {
  class Item {
    constructor(tag, text) { this.tag = tag; this.text = text; this.children = []; }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
    setAttribute() {}
    addEventListener(_event, callback) { this.click = callback; }
  }
  const source = 'a'.repeat(32);
  const archivedListSource = 'b'.repeat(32);
  const legacyId = soundSkillId(source, 'narration', 1);
  const origin = 'https://workbench.example';
  const location = new URL(`${origin}/dev/sounds/?view=skills&id=${legacyId}`);
  const navigations = [];
  globalThis.window = {location, history: {replaceState(_state, _title, path) { navigations.push(path); }}};
  t.after(() => { delete globalThis.window; });
  const element = (tag, text) => new Item(tag, text);
  const detail = element('section');
  const list = element('aside');
  const count = element('span');
  const media = '/api/v1/sound-learning/sources/' + source + '/evidence/source.mp4';
  const hiddenLearnedSkill = {id: legacyId, source_id: source, source_url: originalUrl, source_title: '原片名称',
    target: 'narration', title: '补充较早声音技法', description: '揭晓前留一段停顿。', start_seconds: 15, end_seconds: 18,
    evidence: {media_url: media, start_seconds: 12, end_seconds: 24, label: '原片采样'}};
  const latestLearnedSkill = {...hiddenLearnedSkill, id: soundSkillId(archivedListSource, 'narration', 1),
    source_id: archivedListSource, title: '最新原片技法', evidence: null};
  const recipe = {id: 'recipe', source_observation: {url: originalUrl, candidate: {title: '已验证配方'}},
    decision: {decision: 'approve', reason: '对照验收意见'}};
  const requests = [];
  mountSoundSkillView(list, detail, {element, count, mediaSource, evidenceTime, targetLabels: {narration: '旁白与语音'},
    originalLink(url, timestamp, text) { return Object.assign(element('a', text), {href: url, timestamp}); },
    notification(_message, error) { assert.fail(error); },
    async request(path) {
      requests.push(path);
      if (path.endsWith('/pause-studies')) return {studies: [recipe, {id: 'waiting'}]};
      if (path.endsWith('/' + legacyId)) return hiddenLearnedSkill;
      return {skills: [latestLearnedSkill]};
    },
  }, soundLearningPath);
  await new Promise(resolve => setImmediate(resolve));
  const all = node => [node, ...node.children.flatMap(all)];
  assert.equal(count.textContent, '2');
  assert.ok(requests.includes(`/api/v1/sound-learning/skills/${legacyId}`));
  assert.ok(all(detail).some(node => node.text === hiddenLearnedSkill.title));
  assert.ok(all(detail).some(node => node.text === '未做对照'));
  assert.ok(all(detail).some(node => node.text === hiddenLearnedSkill.description));
  assert.ok(all(detail).some(node => node.text === '回听原片 · 00:15–00:18'));
  assert.equal(all(detail).find(node => node.tag === 'video').src, origin + media);
  assert.equal(all(detail).find(node => node.text === '查看原片学习记录').href, `/dev/sounds/?view=sources&id=${source}`);

  list.children[1].click();
  assert.equal(navigations.at(-1), '/dev/sounds/?view=skills&id=recipe');
  assert.ok(all(detail).some(node => node.text === '已通过对照'));
  assert.ok(all(detail).some(node => node.text === '对照验收意见'));
  assert.equal(all(detail).find(node => node.text === '查看对照与验收记录').href,
    '/dev/sounds/?view=validations&id=recipe');
});
