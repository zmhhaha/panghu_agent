import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {evidenceTime, mediaSource, soundLearningPath, soundLearningView, visibleSoundSources}
  from '../../video_workbench/web/sound-learning.mjs';
import {createSoundRequest} from '../../video_workbench/web/sound-learning-request.mjs';
import {verifiedPauseRecipes} from '../../video_workbench/web/sound-skill-view.mjs';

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

test('the sound knowledge view shows only accepted comparisons', () => {
  const waiting = {id: 'awaiting-review'};
  const rejected = {id: 'rejected', decision: {decision: 'reject'}};
  const approved = {id: 'approved', decision: {decision: 'approve'}};
  assert.deepEqual(verifiedPauseRecipes([waiting, rejected, approved]), [approved]);
});
