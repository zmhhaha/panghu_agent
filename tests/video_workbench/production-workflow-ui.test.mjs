import test from 'node:test';
import assert from 'node:assert/strict';
import { getProductionWorkflow } from '../../video_workbench/web/production-workflow.mjs';

const project = { id: 'project', workflow_mode: 'manual' };
const planned = { ...project, workflow_brief_confirmed: true, joint_plan: { version_id: 'plan' } };
const run = { id: 'run', status: 'running', phase: 'audio',
  workflow_stages: ['audio', 'shots', 'draft', 'review'], workflow_approved: [] };

test('manual reload uses server confirmations and only the stages this run needs', () => {
  assert.equal(getProductionWorkflow({}, null, null), null);
  const brief = getProductionWorkflow(project, null, null);
  assert.equal(brief.current, 'brief');
  assert.equal(brief.ready, true);
  assert.equal(getProductionWorkflow({ ...project, workflow_brief_confirmed: true }, null, null).current, 'plan');
  assert.equal(getProductionWorkflow(planned, null, null).current, 'audio');
  const audio = getProductionWorkflow(planned, { ...run, workflow_checkpoint: 'audio' }, null);
  assert.deepEqual(audio.route, ['brief', 'plan', 'audio', 'shots', 'draft', 'review', 'delivery']);
  assert.equal(audio.current, 'audio');
  assert.equal(audio.ready, true);
  const shots = getProductionWorkflow(planned, { ...run, phase: 'module', workflow_approved: ['audio'] }, null);
  assert.equal(shots.current, 'shots');
  assert.equal(shots.ready, false);
});

test('interleaved previews do not advance the stage before the shots checkpoint', () => {
  const previews = { ...run, phase: 'shot_preview',
    workflow_stages: ['audio', 'assets', 'shots', 'preview', 'draft', 'review'], workflow_approved: ['audio', 'assets'] };
  assert.equal(getProductionWorkflow(planned, previews, null).current, 'shots');
  const paused = { ...previews, workflow_approved: [...previews.workflow_approved, 'shots'],
    workflow_checkpoint: 'preview' };
  assert.equal(getProductionWorkflow(planned, paused, null).current, 'preview');
  assert.equal(getProductionWorkflow(planned, paused, null).ready, true);
});

test('the staged recording checkpoint waits for exact cue evidence', () => {
  const pending = { ...run, workflow_checkpoint: 'audio', staged_narration: { status: 'pending' } };
  assert.equal(getProductionWorkflow(planned, pending, null).current, 'audio');
  assert.equal(getProductionWorkflow(planned, pending, null).ready, false);
  const ready = { ...pending, staged_narration: { status: 'ready' } };
  assert.equal(getProductionWorkflow(planned, ready, null).ready, true);
});

test('recording-first starts with eight stages at the brief and retains the silent slot', () => {
  const order = ['brief', 'writing', 'recording', 'visuals', 'shots', 'preview', 'draft', 'delivery'];
  const route = (p, recording) => getProductionWorkflow(p, null, null, false, false, recording, true);
  assert.deepEqual(route(project).route, order);
  assert.equal(route(project).current, 'brief');
  const writing = { ...project, workflow_brief_confirmed: true };
  assert.deepEqual(route(writing).route, order);
  assert.equal(route(writing).current, 'writing');
  const silent = { ...writing, workflow_brief_audio_mode: 'silent' };
  assert.deepEqual(route(silent).route, order);
  assert.equal(route(silent).noRecording, true);
  assert.equal(route(silent).current, 'writing');
  assert.equal(route(silent, { status: 'skipped' }).current, 'visuals');
});

test('recording-first restores eight navigation stages without using production audio for candidate approval', () => {
  const writing = { ...project, workflow_brief_confirmed: true };
  for (const [status, current] of [['writing', 'writing'], ['needs_segmentation', 'recording'],
    ['ready', 'recording'], ['alignment_required', 'recording'], ['duration_exceeded', 'recording'],
    ['awaiting_confirmation', 'recording'], ['confirmed', 'visuals']]) {
    const flow = getProductionWorkflow(writing, null, null, false, false, { status });
    assert.deepEqual(flow.route, ['brief', 'writing', 'recording', 'visuals', 'shots', 'preview', 'draft', 'delivery']);
    assert.equal(flow.current, current);
    assert.equal(flow.ready, false);
  }
  const silent = getProductionWorkflow({ ...writing, workflow_brief_audio_mode: 'silent' },
    null, null, false, false, { status: 'ready' });
  assert.equal(silent.current, 'plan');
  assert.ok(!silent.route.includes('recording'));
});

test('recorded runs group assets/shots and draft/review while preserving independent checkpoints', () => {
  const recorded = { ...planned, joint_plan: { ...planned.joint_plan, recording_adoption: {} } };
  const stages = ['assets', 'shots', 'preview', 'draft', 'review'];
  for (const stage of stages) {
    const workflow = getProductionWorkflow(recorded, { ...run, workflow_stages: stages, workflow_checkpoint: stage }, null);
    assert.equal(workflow.current, stage);
    assert.equal(workflow.route.length, 8);
    assert.equal(workflow.route.includes('audio'), false);
    assert.equal(workflow.route.indexOf(stage), ['assets', 'shots'].includes(stage) ? 4 : stage === 'preview' ? 5 : 6);
    assert.equal(workflow.ready, true);
  }
  const completed = { ...run, status: 'completed', phase: 'completed', workflow_stages: ['shots', 'draft', 'review'] };
  const draft = getProductionWorkflow(recorded, completed, null);
  assert.equal(draft.current, 'review');
  assert.equal(draft.noPreview, true);
  assert.equal(draft.ready, false);
  assert.equal(getProductionWorkflow(recorded, { ...completed, workflow_approved: ['draft', 'review'] }, null).current,
    'delivery');
});

test('draft review waits for active refinements and delivery follows durable approval', () => {
  const completed = { ...run, status: 'completed', phase: 'completed', sequence_id: 'series',
    workflow_checkpoint: 'review', workflow_approved: ['audio', 'shots', 'draft'] };
  assert.equal(getProductionWorkflow(planned, completed, null, true).ready, false);
  assert.equal(getProductionWorkflow(planned, completed, null).ready, true);
  const approved = { ...completed, workflow_checkpoint: null,
    workflow_approved: [...completed.workflow_approved, 'review'] };
  assert.equal(getProductionWorkflow(planned, approved, null).current, 'delivery');
  assert.equal(getProductionWorkflow(planned, approved, { run_id: 'previous' }).delivered, false);
  assert.equal(getProductionWorkflow(planned, approved, { sequence_id: 'series' }).delivered, true);
});

test('automatic tasks follow scheduler status without human confirmation', () => {
  const automatic = { ...planned, workflow_mode: 'automatic',
    workflow_automation: { state: 'running', phase: 'review' } };
  assert.equal(getProductionWorkflow({ ...project, workflow_mode: 'automatic' }, null, null).current, 'plan');
  const completed = { ...run, status: 'completed', phase: 'completed' };
  assert.equal(getProductionWorkflow(automatic, completed, null).current, 'review');
  assert.equal(getProductionWorkflow(automatic, completed, null).ready, false);
  const done = { ...automatic, workflow_automation: { state: 'completed', phase: 'delivery' } };
  assert.equal(getProductionWorkflow(done, completed, { run_id: run.id }).delivered, true);
});

const historical = { id: 'old-project', production_mode: 'motion' };
const historicalPlan = { ...historical, joint_plan: { version_id: 'old-plan' } };

test('an existing motion project without an adopted plan opens planning', () => {
  const workflow = getProductionWorkflow(historical, null, null);
  assert.equal(workflow.current, 'plan');
  assert.equal(workflow.ready, false);
  assert.equal(getProductionWorkflow({ id: 'still-project', production_mode: 'static' }, null, null), null);
});

test('existing runs use the recorded phase and omit audio for silent output', () => {
  const run = { id: 'old-run', status: 'running', phase: 'resources' };
  const workflow = getProductionWorkflow(historicalPlan, run, null);
  assert.equal(workflow.current, 'assets');
  assert.equal(workflow.ready, false);

  const silent = getProductionWorkflow(historicalPlan, { ...run, audio_mode: 'silent', phase: 'module' }, null);
  assert.equal(silent.current, 'shots');
  assert.equal(silent.route.includes('audio'), false);
  assert.equal(silent.ready, false);
});

test('existing completed runs open review or delivery based on actual adoption', () => {
  const run = { id: 'old-run', status: 'completed', phase: 'completed', sequence_id: 'old-series' };
  const review = getProductionWorkflow(historicalPlan, run, null);
  assert.equal(review.current, 'review');
  assert.equal(review.ready, false);
  assert.equal(review.delivered, false);

  const delivery = getProductionWorkflow(historicalPlan, run, { sequence_id: 'old-series' });
  assert.equal(delivery.current, 'delivery');
  assert.equal(delivery.ready, false);
  assert.equal(delivery.delivered, true);
});

test('applying supplemental references requires a new confirmation and plan despite prior artifacts', () => {
  const complete = { ...run, status: 'completed', workflow_approved: ['review'], sequence_id: 'old-sequence' };
  const adopted = { sequence_id: 'old-sequence' };
  const revised = { ...planned, workflow_needs_plan: true, workflow_brief_confirmed: false };
  const brief = getProductionWorkflow(revised, complete, adopted);
  assert.equal(brief.current, 'brief');
  assert.equal(brief.ready, true);
  assert.equal(brief.delivered, false);
  const confirmed = getProductionWorkflow({ ...revised, workflow_brief_confirmed: true }, complete, adopted);
  assert.equal(confirmed.current, 'plan');
  assert.equal(confirmed.ready, false);
});

test('saving a supplement as a draft preserves the active production checkpoint', () => {
  const draft = { script: '补充后的资料', style: '', revision: 1 };
  const paused = { ...run, workflow_checkpoint: 'audio' };
  const withDraft = getProductionWorkflow({ ...planned, workflow_brief_draft: draft }, paused, null);
  assert.equal(withDraft.current, 'audio');
  assert.equal(withDraft.ready, true);
});

test('the server checkpoint opens each produced stage in its established order', () => {
  const sequence = ['audio', 'assets', 'shots', 'preview', 'draft', 'review'];
  const progressing = { ...run, workflow_stages: sequence };
  for (const stage of sequence) {
    const ready = getProductionWorkflow(planned, { ...progressing, workflow_checkpoint: stage }, null);
    assert.equal(ready.current, stage);
    assert.equal(ready.ready, true);
  }
  for (const phase of ['scene_space_clip_preview', 'scene_space_repair']) {
    assert.equal(getProductionWorkflow(historicalPlan, { status: 'running', phase }, null).current, 'preview');
  }
});

test('an outdated plan returns to planning before accepting a fresh run', () => {
  assert.equal(getProductionWorkflow(planned, null, null, false, true).current, 'plan');
  assert.equal(getProductionWorkflow(planned, { ...run, current: true }, null, false, false).current, 'audio');
});

test('a silent brief and its adopted plan omit the audio stage before production', () => {
  const silentBrief = getProductionWorkflow({ ...project, workflow_brief_audio_mode: 'silent' }, null, null);
  assert.equal(silentBrief.current, 'brief');
  assert.equal(silentBrief.route.includes('audio'), false);

  const silentPlan = { ...planned, joint_plan: { ...planned.joint_plan, silent_handoff: {} } };
  const ready = getProductionWorkflow(silentPlan, null, null);
  assert.equal(ready.current, 'shots');
  assert.equal(ready.route.includes('audio'), false);
});
