import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {candidateEvidence, observationDuration, pauseStudyPath} from '../../video_workbench/web/sound-pause.mjs';
import {reviewVote, trialMedia} from '../../video_workbench/web/sound-pause-review.mjs';

test('the original player uses the evidence clip containing the selected candidate', () => {
  const candidate = {start_seconds: 9, end_seconds: 12};
  const overlapping = {start_seconds: 7, end_seconds: 10, media_url: '/nearby.wav'};
  const containing = {start_seconds: 8, end_seconds: 13, media_url: '/original.wav'};
  assert.equal(candidateEvidence(candidate, [overlapping, containing]), containing);
  assert.equal(candidateEvidence(candidate, [overlapping]), undefined);
});

test('the recipe duration comes from the original pause interval in milliseconds', () => {
  assert.equal(observationDuration(12.65, 13.3006), 651);
  assert.equal(observationDuration(0, 0.1205), 121);
});

test('the comparison view deep-links to new candidates and saved studies independently', () => {
  assert.equal(pauseStudyPath({create: true}), '/dev/sounds/?view=validations&new=1');
  assert.equal(pauseStudyPath({sourceId: 'source-1', candidateIndex: 0}),
    '/dev/sounds/?view=validations&source_id=source-1&candidate_index=0');
  assert.equal(pauseStudyPath({id: 'study-1', sourceId: 'source-1', candidateIndex: 0, create: true}),
    '/dev/sounds/?view=validations&id=study-1');
});

test('blind playback accepts only the corresponding trial label on this origin', () => {
  const origin = 'https://video.example';
  const id = 'my-trial';
  const path = '/api/v1/sound-learning/pause-trials/my-trial/media/a';
  assert.equal(trialMedia(path, origin, id, 'a'), origin + path);
  assert.equal(trialMedia(path, origin, id, 'b'), null);
  assert.equal(trialMedia(path, origin, 'other-trial', 'a'), null);
  assert.equal(trialMedia('https://outside.example' + path, origin, id, 'a'), null);
  assert.equal(trialMedia(undefined, origin, id, 'a'), null);
});

test('blind rating payload retains the first answer and only anonymous labels', () => {
  const form = {naturalness_a: '4', naturalness_b: '3', preference: 'a', artifact_a: 'no', artifact_b: 'yes',
    comment: ' B 的中段有接缝。 ', understanding_answer: '另一版的回答'};
  assert.deepEqual(reviewVote(form, '第一次听到的答案'), {
    naturalness_a: 4, naturalness_b: 3, preference: 'a', artifact_a: false, artifact_b: true,
    comment: 'B 的中段有接缝。', understanding_answer: '第一次听到的答案',
  });
  const html = readFileSync(new URL('../../video_workbench/web/sound-pause-review.html', import.meta.url), 'utf8');
  assert.match(html, /id="pause-review-compare"[^>]*\bhidden\b/);
  assert.doesNotMatch(html, /expected_answer|recipe|generic|baseline/);
});
