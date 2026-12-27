import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {comparisonFields, fieldText, targetQuery} from '../../video_workbench/web/wikiskill-targets.mjs';

import {learningLoginPath, learningNeedsRefresh, motionSequence, publishedCandidatePath, readLearningResponse, scriptEvidenceMode, shotSequence,
  skillPublicationLabel, sourceIssue, storyboardEvidence, timeLabel, timestampLink, visibleLearningRows, visualEvidenceTime}
  from '../../video_workbench/web/learning-libraries.mjs';

test('dynamic AB keeps actual source frames while changing only order and cue duration', () => {
  const shot = {id:'revised-1', source_shot_id:'beat-2', start_seconds:0, end_seconds:1,
    motion:{source_start:9, source_end:11}};
  const window = {previews:{'beat-2':[
    {evidence_time:9, preview_image:'start'}, {evidence_time:9.5, preview_image:'middle'},
    {evidence_time:10.75, preview_image:'last'}]}};
  const sequence = shotSequence(motionSequence([shot], window));
  assert.deepEqual(sequence.map(item => item.preview_image), ['start','middle','last']);
  assert.deepEqual(sequence.map(item => item.duration), [.25,.625,.125]);
  assert.deepEqual(motionSequence([shot]), [shot]);
});

test('only source acquisition failures are removed from the displayed source history', () => {
  const records = [
    {id: 'working', state: 'running'},
    {id: 'download', state: 'failed', source_acquisition_failed: true},
    {id: 'model', state: 'failed', source_acquisition_failed: false},
    {id: 'legacy', state: 'failed'},
  ];
  assert.deepEqual(visibleLearningRows('sources', records).map(row => row.id), ['working', 'model', 'legacy']);
  assert.equal(visibleLearningRows('validations', records), records);
  assert.equal(records.find(row => row.id === 'download').source_acquisition_failed, true);
});

test('source acquisition failures have a retry prompt and preserve more precise messages', () => {
  assert.deepEqual(sourceIssue('remote_reference_fetch_failed', true), {
    label: '未取得原片',
    message: '未能从这个链接取得可用的原片。请检查链接和播放权限后重新提交。',
    retry: true,
  });
  assert.equal(sourceIssue('narrative_source_duration_unsupported', true).label, '片长超出限制');
  assert.equal(sourceIssue('narrative_model_call_failed').label, '分析未完成');
});

test('original video timestamps retain the Bilibili part', () => {
  assert.equal(timestampLink('https://www.bilibili.com/video/BV1example/?p=2', 14.7),
    'https://www.bilibili.com/video/BV1example/?p=2&t=14');
  assert.equal(timestampLink('https://www.bilibili.com/video/BV1example/?p=2&t=14', 0),
    'https://www.bilibili.com/video/BV1example/?p=2&t=0');
  assert.equal(timestampLink('https://example.com/video.mp4', 4.5), 'https://example.com/video.mp4#t=4.5');
  assert.equal(timestampLink('javascript:alert(1)', 0), null);
  assert.equal(timestampLink('https://name:token@example.com/video', 0), null);
  assert.equal(timeLabel(2852), '47:32');
});

test('animatic preserves each shot duration while playing the supplied order', () => {
  const shots = [
    {id: 'later', start_seconds: 10, end_seconds: 11.25},
    {id: 'earlier', start_seconds: 1, end_seconds: 4},
    {id: 'invalid', start_seconds: 1, end_seconds: 1},
    {id: 'missing', start_seconds: null, end_seconds: 3},
  ];
  assert.deepEqual(shotSequence(shots).map(({id, duration}) => [id, duration]), [['later', 1.25], ['earlier', 3]]);
});

test('historical speech and audio failures can retry with the visual fallback', () => {
  assert.match(sourceIssue('narrative_source_no_speech').message, /从画面分析叙事/);
  assert.equal(sourceIssue('narrative_source_no_speech').retry, true);
  assert.match(sourceIssue('narrative_source_no_audio').message, /从画面分析叙事/);
  assert.equal(sourceIssue('narrative_source_no_audio').retry, true);
  assert.equal(sourceIssue({code: 'narrative_model_items_invalid'}).retry, true);
  assert.equal(sourceIssue('narrative_shot_limit').retry, undefined);
});

test('visual script studies link to the observed frame and do not expose transcript editing', () => {
  const transcript = {segments: [{text: '一段台词'}]};
  const source = {coverage: {frame_scope: 'script_visual_samples'}, transcript};
  assert.equal(scriptEvidenceMode(source), 'visual');
  assert.equal(scriptEvidenceMode({transcript}), 'transcript');
  assert.equal(scriptEvidenceMode({}), null);
  assert.equal(visualEvidenceTime({start_seconds: 6, evidence_time: 7.75}), 7.75);
  assert.equal(visualEvidenceTime({start_seconds: 6}), 6);
});

test('an active whole-script analysis keeps a completed source detail refreshing', () => {
  for (const status of ['queued', 'running', 'completed', 'failed']) {
    assert.equal(learningNeedsRefresh({state: 'completed', whole_script: {status}}),
      status === 'queued' || status === 'running');
  }
  assert.equal(learningNeedsRefresh({state: 'completed', whole_script: null}), false);
  assert.equal(learningNeedsRefresh({state: 'waiting'}), true);
});

test('storyboard samples retain observed times and leave the hard cut count intact', () => {
  const firstFrame = {start_seconds: 0, end_seconds: 17};
  const samples = [
    {start_seconds: 0, evidence_time: 1.5},
    {start_seconds: 5, evidence_time: 7.75},
  ];
  const source = {
    coverage: {frame_scope: 'cut_start_frames_and_visual_samples'},
    shots: [firstFrame],
    visual_evidence: samples,
  };
  const evidence = storyboardEvidence(source);
  assert.equal(evidence.sampled, true);
  assert.equal(evidence.cutCandidates, 0);
  assert.deepEqual(evidence.shots, [firstFrame]);
  assert.deepEqual(evidence.samples.map(visualEvidenceTime), [1.5, 7.75]);

  const legacy = storyboardEvidence({shots: [firstFrame, {start_seconds: 17, end_seconds: 40}]});
  assert.equal(legacy.sampled, false);
  assert.equal(legacy.cutCandidates, 1);
  assert.deepEqual(legacy.samples, []);
});

test('the workbench uses the library names on their navigation links', () => {
  const html = readFileSync(new URL('../../video_workbench/web/index.html', import.meta.url), 'utf8');
  assert.match(html, /href="\/dev\/scripts\/">剧本学习库<\/a>/);
  assert.match(html, /href="\/dev\/storyboards\/">分镜和剪辑学习库<\/a>/);
  assert.match(html, /href="\/dev\/animations\/">动画效果库<\/a>/);
});

for (const [library, path, title] of [
  ['script', '/dev/scripts/', '剧本学习库'],
  ['storyboard', '/dev/storyboards/', '分镜和剪辑学习库'],
]) {
  test(library + ' has its own page title, headline and brand navigation', () => {
    const html = readFileSync(new URL('../../video_workbench/web/' + library + '-learning.html', import.meta.url), 'utf8');
    assert.ok(html.match(/<title>([^<]+)<\/title>/)?.[1].includes(title));
    assert.equal(html.match(/<h1\b[^>]*>([^<]+)<\/h1>/)?.[1], title);
    const header = html.match(/<header\b[^>]*>([\s\S]*?)<\/header>/)?.[1] || '';
    assert.ok(header.includes(title));
    const links = Array.from(header.matchAll(/href="([^"]+)"/g), ([, href]) => new URL(href, 'https://example.test' + path));
    assert.ok(links.every(url => url.pathname === path));
    assert.deepEqual(links.map(url => url.searchParams.get('view')).filter(Boolean).sort(),
      ['skills', 'sources', 'validations']);
    assert.match(html, /id="learning-target-browser"[^>]+hidden/);
  });
  test(library + ' login returns to the selected view, record and fragment', () => {
    const original = new URL(path + '?view=sources&id=abc&search=a%26b#chapter-3', 'https://video.test');
    const start = new URL(learningLoginPath(original), original);
    assert.equal(start.pathname, '/oauth2/start');
    assert.equal(start.searchParams.get('rd'), original.pathname + original.search + original.hash);
  });
  test(library + ' candidates link to the published WikiSkill when it is available', () => {
    const id = '0123456789abcdef0123456789abcdef';
    const link = new URL(publishedCandidatePath(library, {published_skill_id: id}), 'https://video.test');
    assert.equal(link.pathname, path);
    assert.equal(link.searchParams.get('view'), 'skills');
    assert.equal(link.searchParams.get('id'), id);
    assert.equal(publishedCandidatePath(library, {}), null);
    assert.equal(publishedCandidatePath(library, {published_skill_id: '../../'}), null);
  });
}

test('a target search keeps the narrative query separate from animation release and engine parameters', () => {
  const query = new URLSearchParams(targetQuery({query: ' 铺垫 & 揭晓 ', target: 'reveal-order'}));
  assert.deepEqual(Object.fromEntries(query), {q: '铺垫 & 揭晓', target: 'reveal-order'});
});

test('published production scope is displayed separately from the evidence summary', () => {
  const match = {
    applicability: '旧卡条件',
    limitation: '原始评审摘记',
    evidence_summary: '0.5 秒处光点可辨认',
    production_scope: {
      applicability: '近景里光点和参照线可以同时看清',
      limitations: '现有证据覆盖成品取样帧',
      evidence_kind: 'sampled_frames_only',
      verified_scope: 'sampled_output',
    },
  };
  assert.deepEqual(comparisonFields([match]).map(([label]) => label), [
    '适用条件', '限制与反例', '验证范围', '证据类型', '验证依据',
  ]);
  assert.equal(fieldText(match, 'applicability'), '近景里光点和参照线可以同时看清');
  assert.equal(fieldText(match, 'limitation'), '现有证据覆盖成品取样帧');
  assert.equal(fieldText(match, 'verified_scope'), '已评审的成品取样帧');
  assert.equal(fieldText(match, 'evidence_kind'), '成品抽帧');
  assert.equal(fieldText(match, 'evidence_summary'), '0.5 秒处光点可辨认');
  assert.equal(fieldText({applicability: '旧卡条件'}, 'applicability'), '旧卡条件');
  assert.equal(fieldText({}, 'verified_scope'), '');
});

test('WikiSkill details distinguish direct collection from historical review', () => {
  assert.equal(skillPublicationLabel({publication_mode: 'automatic'}), '学习完成后自动收录');
  assert.equal(skillPublicationLabel({}), '人工验收后收录');
});

test('a protected API distinguishes expired sessions from denied users and stale CSRF cookies', async () => {
  await assert.rejects(readLearningResponse(Response.json({}, {status: 401})), {status: 401});
  await assert.rejects(readLearningResponse({type: 'opaqueredirect'}), {status: 401});
  for (const status of [200, 403]) {
    const response = new Response('<form action="/oauth2/start">', {status, headers: {'content-type': 'text/html'}});
    await assert.rejects(readLearningResponse(response), {status: 401});
  }
  const forbidden = code => Response.json({detail: {code, message: code}}, {status: 403});
  await assert.rejects(readLearningResponse(forbidden('learning_library_developer_required')), {
    status: 403, refreshPage: false, message: /权限/,
  });
  await assert.rejects(readLearningResponse(forbidden('csrf_rejected')), {status: 403, refreshPage: true});
});

test('invalid API responses cannot become empty learning data or be mistaken for a login page', async () => {
  const html = (text, status) => new Response(text, {status, headers: {'content-type': 'text/html'}});
  await assert.rejects(readLearningResponse(html('<p>maintenance</p>', 200)), /数据格式异常/);
  await assert.rejects(readLearningResponse(html('<a href="/oauth2/start">', 503)), {status: 503});
  const truncated = new Response('{"sources":', {headers: {'content-type': 'application/json'}});
  await assert.rejects(readLearningResponse(truncated), /数据格式异常/);
  assert.deepEqual(await readLearningResponse(Response.json({sources: []})), {sources: []});
});
