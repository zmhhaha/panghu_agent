import assert from 'node:assert/strict';
import test from 'node:test';
import {evidenceTime, mediaSource} from '../../video_workbench/web/sound-learning.mjs';
import {mountReferenceComparisons, originalPlaybackOffset, referenceComparisonPath}
  from '../../video_workbench/web/sound-reference-comparison.mjs';

const comparisons = '/api/v1/sound-learning/reference-comparisons';
const sources = '/api/v1/sound-learning/sources';
const origin = 'https://video.example';
const originalUrl = 'https://www.bilibili.com/video/BV136k6z4EJE/?p=1';
const evidence = {start_seconds: 20, end_seconds: 45, media_url: sources + '/source/evidence/audio.m4a'};
const candidate = {title: 'A candidate', start_seconds: 25, end_seconds: 35};
const observation = {title: 'Source title', url: originalUrl, candidate, evidence};
const interval = {source_id: 'source', candidate_index: 0, source_start_seconds: 25, source_end_seconds: 35};

class Element {
  constructor(tag, text) {
    this.tag = tag;
    this.textContent = text;
    this.children = [];
    this.events = {};
    this.value = '';
    this.isConnected = true;
    this.currentTime = 0;
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(name, handler) { this.events[name] = handler; }
  setAttribute() {}
  pause() { this.paused = true; }
  async play() { this.paused = false; }
  get valueAsNumber() { return this.value === '' ? NaN : Number(this.value); }
}

function page(t, path, request) {
  const navigations = [];
  globalThis.window = {location: new URL(path, origin), addEventListener() {},
    history: {replaceState(_state, _title, next) { navigations.push(next); }}};
  t.after(() => { delete globalThis.window; });
  const element = (tag, text) => new Element(tag, text);
  const detail = element('section');
  mountReferenceComparisons(element('aside'), detail, {element, request, evidenceTime, mediaSource, count: element('span'),
    originalLink(url, timestamp, text) { return Object.assign(element('a', text), {href: url, timestamp}); },
    notification(_message, error) { assert.ifError(error); },
  });
  const nodes = node => [node, ...node.children.flatMap(nodes)];
  return {navigations, get: text => nodes(detail).find(node => node.textContent === text),
    byTag: tag => nodes(detail).filter(node => node.tag === tag)};
}

const settled = () => new Promise(resolve => setImmediate(resolve));

test('reference comparison paths retain the selected recording and the source offset uses the retained clip clock', () => {
  assert.equal(referenceComparisonPath({sourceId: 'source', candidateIndex: 0}),
    '/dev/sounds/?view=validations&mode=reference&source_id=source&candidate_index=0');
  assert.equal(referenceComparisonPath({id: 'comparison'}), '/dev/sounds/?view=validations&mode=reference&id=comparison');
  assert.equal(referenceComparisonPath({revise: 'comparison'}), '/dev/sounds/?view=validations&mode=reference&revise=comparison');
  assert.equal(originalPlaybackOffset({...interval, source_observation: observation}, 2.5), 7.5);
});

test('a selected clip can load platform subtitles, retain their range and submit edited punctuation and line breaks', async t => {
  const submitted = [];
  const text = '原句，稍停。\n下一句。';
  const row = {...interval, id: 'comparison', state: 'completed', text, source_observation: observation,
    transcript_source: 'platform_subtitles'};
  const ui = page(t, referenceComparisonPath({sourceId: 'source', candidateIndex: 0}), async (path, body, options) => {
    if (path === sources) return {sources: [{id: 'source', url: originalUrl, title: 'Source title',
      results: {narration: {state: 'completed', candidates: [candidate], evidence: [evidence]}}}]};
    if (path.endsWith('/transcript')) {
      assert.deepEqual(body, interval);
      assert.deepEqual(options, {includeRequestId: false});
      return {text: '平台字幕内容', needs_review: true, transcript_available: true, transcript_source: 'platform_subtitles'};
    }
    if (body) {
      submitted.push(body);
      return row;
    }
    if (path.endsWith('/comparison')) return row;
    return {comparisons: [], synthesis_available: true, transcript_available: true};
  });
  await settled();
  ui.get('获取原片字幕').events.click();
  await settled();
  const [textarea] = ui.byTag('textarea');
  assert.equal(textarea.value, '平台字幕内容');
  assert.ok(ui.get('起稿来源 · 平台字幕 · 00:25–00:35。请回听校订后再合成。'));
  assert.ok(ui.get('标点和换行会影响合成的停顿与断句。'));
  textarea.value = text;
  ui.byTag('form')[0].events.submit({preventDefault() {}});
  await settled();
  assert.deepEqual(submitted, [{...interval, text, transcript_source: 'platform_subtitles'}]);
  assert.equal(ui.navigations[0], referenceComparisonPath({id: 'comparison'}));
  assert.ok(ui.get(text));
  assert.ok(ui.get('起稿来源 · 平台字幕'));
  assert.equal(ui.get('校订原文并重做').href, referenceComparisonPath({revise: 'comparison'}));
});

test('redo preloads the saved text and exact interval, dropping subtitle provenance if the interval changes', async t => {
  const submitted = [];
  const saved = {...interval, source_start_seconds: 27, source_end_seconds: 33, id: 'prior', state: 'completed',
    text: '旧稿。\n旧断句。', transcript_source: 'video_subtitles', source_observation: observation};
  const ui = page(t, referenceComparisonPath({revise: saved.id}), async (path, body) => {
    if (path === sources) return {sources: [{id: 'source', url: originalUrl, title: 'Source title',
      results: {narration: {state: 'completed', candidates: [candidate], evidence: [evidence]}}}]};
    if (path.endsWith('/prior')) return saved;
    if (body) {
      submitted.push(body);
      return {...body, source_observation: observation, state: 'completed', id: 'next'};
    }
    if (path.endsWith('/next')) return {...submitted[0], source_observation: observation, state: 'completed', id: 'next'};
    return {comparisons: [saved], synthesis_available: true, transcript_available: true};
  });
  await settled();
  const [start, end] = ui.byTag('input');
  const [textarea] = ui.byTag('textarea');
  assert.equal(start.valueAsNumber, 27);
  assert.equal(end.valueAsNumber, 33);
  assert.equal(textarea.value, saved.text);
  assert.ok(ui.get('已载入上次的校订稿 · 起稿来源 画面字幕识别'));
  assert.equal(ui.get('查看上次对照').href, referenceComparisonPath({id: 'prior'}));
  start.value = '28';
  start.events.input();
  textarea.value = '新稿。\n第二句。';
  ui.byTag('form')[0].events.submit({preventDefault() {}});
  await settled();
  assert.deepEqual(submitted, [{...interval, source_start_seconds: 28, source_end_seconds: 33, text: textarea.value}]);
});

test('original evidence is bounded to the selected excerpt and diagnostics seek the correct player clock', async t => {
  const row = {...interval, id: 'comparison', state: 'completed', text: '同文', source_observation: observation,
    speech_url: comparisons + '/comparison/speech', differences: {state: 'aligned', source_duration_seconds: 10,
      speech_duration_seconds: 8, points: [{kind: 'pause', anchor: '片段', source_seconds: 2.5, speech_seconds: 1.5}]}};
  const ui = page(t, referenceComparisonPath({id: 'comparison'}), async path =>
    path === comparisons ? {comparisons: [row], synthesis_available: true} : row);
  await settled();
  const [original, speech] = ui.byTag('audio');
  assert.equal(new URL(original.src).hash, '#t=5,15');
  assert.equal(new URL(speech.src).hash, '');
  original.events.loadedmetadata();
  assert.equal(original.currentTime, 5);
  ui.get('听原声').events.click();
  assert.equal(original.currentTime, 7.5);
  assert.equal(speech.paused, true);
  ui.get('听合成').events.click();
  assert.equal(speech.currentTime, 1.5);
  assert.equal(original.paused, true);
});
