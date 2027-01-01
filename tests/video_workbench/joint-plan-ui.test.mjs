import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { getProductionWorkflow } from '../../video_workbench/web/production-workflow.mjs';
import { createJointPlanAdoption, createJointPlanPanel, createJointPlanRequest, jointPlanDraft,
  jointPlanErrorLabel, jointPlanEstimate, jointPlanSelection } from '../../video_workbench/web/joint-plan.mjs';

const html = await readFile(new URL('../../video_workbench/web/index.html', import.meta.url), 'utf8');
class Element {
  constructor(tag = 'div') {
    this.tagName = tag; this.children = []; this.listeners = new Map(); this.value = '';
    this.checked = false; this.disabled = false; this.hidden = false; this.content = ''; this.dataset = {};
    this.classes = new Set(); this.classList = { toggle: (name, on) => on ? this.classes.add(name) : this.classes.delete(name) };
  }
  set textContent(value) { this.content = String(value); this.children = []; }
  get textContent() { return this.content + this.children.map(child => child.textContent).join('\n'); }
  set innerHTML(value) { throw new Error(`Unsafe HTML assignment: ${value}`); }
  append(...children) {
    for (const child of children) {
      if (child.parentElement) child.parentElement.children = child.parentElement.children.filter(row => row !== child);
      child.parentElement = this;
      this.children.push(child);
    }
  }
  replaceChildren(...children) { this.content = ''; this.children = []; this.append(...children); }
  remove() {
    if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(row => row !== this);
    this.parentElement = null;
  }
  focus() {}
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, callback) {
    if (!this.listeners.has(name)) this.listeners.set(name, []);
    this.listeners.get(name).push(callback);
  }
  async emit(name) { for (const fn of this.listeners.get(name) ?? []) await fn({ target: this, preventDefault() {} }); }
  reportValidity() { return true; }
}
function project(id = 'p1', revision = 1) {
  return { id, revision, script: '原始总文稿', speech_settings: { voice: 'one-project-voice' }, scenes: [] };
}
function version(id = 'v1', created_at = 1) {
  return { id, created_at, stale: false, adoptable: true, result: {
    schema_version: 'video-joint-plan-result.v1', input_sha256: 'a'.repeat(64), summary: '从全片目标安排表达',
    understanding_goal: '看懂队列如何分配工作', visual_style: '统一的对象和颜色', continuity: '同一个任务贯穿段落',
    method_decision: null, warnings: ['核对数值和边界条件'], scenes: [
      { segment_id: 'task-enters', source_scene_ids: [], title: '任务进入', narration: '<script>不要执行</script>',
        visual_description: '一个任务逐步进入队列', duration_seconds: 8, expression: '跟随一个对象的旅程',
        pronunciation: { SDK: '艾斯迪开' }, key_points: ['等待不是丢失'], visual_steps: ['先看入口', '任务移动到队尾'],
        delivery_note: '先提出问题，再解释原因', source_quotes: ['原始总文稿'] },
      { segment_id: 'worker-takes', source_scene_ids: [], title: '执行器接走', narration: '再由空闲执行器取走任务。',
        visual_description: '执行器从队头接走同一个任务', duration_seconds: 10, expression: '运动揭示对象关系',
        pronunciation: {}, key_points: ['按顺序处理'], visual_steps: ['执行器接近队头', '接走任务'],
        source_quotes: ['原始总文稿'] },
    ],
  } };
}
const response = (versions = [version()], operation = null, head_version_id = null) => ({ versions, operation, head_version_id });
function harness(defaultView) {
  const nodes = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(match => [match[1], new Element()]));
  const document = { defaultView, createElement: tag => new Element(tag), getElementById: id => {
    assert.ok(nodes.has(id), `Missing page element ${id}`); return nodes.get(id);
  } };
  const state = { context: { project: project(), epoch: 1, configured: true, unsaved: false, projectBusy: false },
    calls: [], errors: [], successes: [], data: response(), refreshes: 0, transport: null, refreshAction: null };
  const panel = createJointPlanPanel({ document, getContext: () => state.context,
    request: async (path, options = {}) => {
      state.calls.push({ path, options });
      return state.transport ? state.transport(path, options) : structuredClone(state.data);
    },
    refresh: async () => { state.refreshes += 1; if (state.refreshAction) await state.refreshAction(); },
    onError: error => state.errors.push(error), onSuccess: value => state.successes.push(value),
    onViewRecording: () => { state.context.planningStep = 'recording'; panel.render(); },
  });
  return { state, panel, $: id => nodes.get(id), load: () => panel.load(state.context.project.id, state.context.epoch) };
}
test('new formal plans display the server budget and distinguish GPU waits', async () => {
  const h = recordingHarness();
  h.state.data.planning_timeout_seconds = 3600;
  await h.load();
  assert.match(h.$('joint-plan-brief-note').textContent, /60 分钟.*等待 GPU 配音时暂停计时/);
});

async function fill(h) {
  for (const [field, value] of [['audience', '初学者'], ['goal', '理解任务的全过程'], ['instruction', '使用贯穿全片的例子']]) {
    h.$(`joint-plan-${field}`).value = value; await h.$(`joint-plan-${field}`).emit('input');
  }
}
const posts = h => h.state.calls.filter(call => call.options.method === 'POST');

function recordingHarness(status = 'ready', defaultView) {
  const h = harness(defaultView);
  Object.assign(h.state.context, { stagedPlanning: true, recordingFirst: true, planningStep: 'recording' });
  h.state.context.project.workflow_mode = 'manual';
  const recording = { status, sha256: 'd'.repeat(64), voice: 'one', speed: 1, voices: ['one', 'two', 'three'],
    units: [{ segment_id: 'queue', recording_unit_id: 'unit-1', narration: '排队。', status: 'pending',
      estimated_seconds: 5 }] };
  const op = { id: 'op/one', status: 'running', staged: { mode: 'independent', recording_first: recording } };
  h.state.data = response([], op);
  h.state.transport = (_, options) => structuredClone(options.method === 'POST' ? op : h.state.data);
  const all = root => [root, ...root.children.flatMap(all)];
  const controls = () => all(h.$('joint-plan-recording'));
  const action = name => controls().find(e => e.dataset.recordingAction === name);
  return { ...h, recording, op, controls, action };
}

function creativeRetryHarness(step = 'script', error = 'creative_step_timed_out') {
  const h = recordingHarness(step === 'storyboard' ? 'confirmed' : 'writing');
  const { project } = h.state.context;
  Object.assign(project, { workflow_brief_confirmed: true, workflow_needs_plan: true });
  h.state.context.planningStep = step === 'storyboard' ? 'visuals' : 'writing';
  Object.assign(h.op, { status: 'needs_input', error, creative_retry_token: 'e'.repeat(64), job_id: 'failed-job' });
  Object.assign(h.op.staged, { phase: 'creative', creative_partial: { blocked_step: step, reason: error },
    creative_steps: [{ step, status: 'needs_input', job_id: 'failed-job' }] });
  const stage = () => getProductionWorkflow(project, null, null, false, false, h.panel.recordingFirst(project), true).current;
  return { ...h, stage, retry: h.$('retry-creative-step') };
}

for (const [step, name, stage] of [['script', '剧本', 'writing'], ['narration', '旁白稿', 'writing'],
  ['storyboard', '创意分镜', 'visuals']]) {
  test('retry ' + step + ' in place on the current manual step without regenerating the plan', async () => {
    const h = creativeRetryHarness(step);
    await h.load();
    assert.equal(h.stage(), stage);
    assert.equal(h.panel.creativeRetryStage(h.state.context.project), stage);
    assert.ok(h.$('joint-plan-status-text').textContent.includes(name + '生成超时'));
    assert.ok(h.$('joint-plan-creative-steps').textContent.includes(name + ' · 待重试'));
    assert.match(h.$('joint-plan-status-text').textContent, /修改意见/);
    assert.equal(h.$('joint-plan-form').hidden, true);
    assert.equal(h.$('generate-joint-plan').disabled, true);
    await h.panel.generate();
    assert.equal(h.retry.hidden, false);
    assert.equal(h.retry.textContent, '重试' + name);
    assert.equal(h.retry.disabled, false);
    h.state.transport = () => ({ ...h.op, status: 'queued', error: null, creative_retry_token: undefined, job_id: null,
      staged: { ...h.op.staged, creative_partial: undefined, creative_steps: [{ step, status: 'queued' }] } });
    await Promise.all([h.retry.emit('click'), h.retry.emit('click')]);
    assert.deepEqual(posts(h), [{ path: '/api/v1/joint-plan-operations/op%2Fone/retry-creative',
      options: { method: 'POST', body: { creative_retry_token: h.op.creative_retry_token } } }]);
    assert.equal(h.state.refreshes, 1);
    assert.equal(h.stage(), stage);
    assert.equal(h.panel.creativeRetryStage(h.state.context.project), null);
    assert.ok(h.retry.hidden);
    assert.ok(h.$('joint-plan-status-text').textContent.includes(name + ' · 排队中，等待派发'));
    await h.retry.emit('click');
    assert.equal(posts(h).length, 1);
  });
}

test('creative retry requires the current failed step and a fresh, writable project', async () => {
  const h = creativeRetryHarness();
  for (const [target, key, value] of [[h.op, 'creative_retry_token', null], [h.op, 'version_id', 'v1'],
    [h.op, 'status', 'cancelled'], [h.op.staged, 'phase', 'technical'], [h.op.staged, 'mode', 'grouped'],
    [h.op.staged, 'awaiting_step', 'script'], [h.op.staged.creative_partial, 'blocked_step', 'narration'],
    [h.op.staged.creative_steps[0], 'status', 'validated'], [h.state.data, 'project_revision', 0]]) {
    const old = target[key];
    target[key] = value;
    await h.load();
    assert.equal(h.panel.creativeRetryStage(h.state.context.project), null, key);
    assert.ok(h.retry.hidden);
    await h.retry.emit('click');
    target[key] = old;
  }
  await h.load();
  for (const [key, value] of [['projectBusy', true], ['unsaved', true], ['readOnly', true],
    ['planningHistory', true], ['planningStep', 'recording'], ['configured', false]]) {
    const old = h.state.context[key];
    h.state.context[key] = value;
    h.panel.render();
    assert.ok(h.retry.disabled);
    await h.retry.emit('click');
    h.state.context[key] = old;
  }
  assert.deepEqual(posts(h), []);
});

test('creative retry conflict refreshes the same operation without posting a second time', async () => {
  const h = creativeRetryHarness('script', 'model_step_budget_exhausted');
  await h.load();
  assert.match(h.$('joint-plan-status-text').textContent, /额度/);
  h.state.transport = (_, options) => {
    if (options.method === 'POST') {
      delete h.op.creative_retry_token;
      throw Object.assign(new Error('conflict'), { status: 409, code: 'joint_plan_creative_retry_unavailable' });
    }
    return structuredClone(h.state.data);
  };
  h.state.refreshAction = h.load;
  await h.retry.emit('click');
  assert.equal(h.state.refreshes, 1);
  assert.match(h.$('joint-plan-read-error').textContent, /刷新/);
  assert.equal(h.retry.hidden, true);
  assert.equal(posts(h).length, 1);
});

function technicalHarness(status = 'timed_out') {
  const h = recordingHarness('confirmed');
  const { project } = h.state.context;
  Object.assign(project, { workflow_brief_confirmed: true, workflow_needs_plan: true });
  h.state.context.planningStep = 'visuals';
  Object.assign(h.op, { status, error: 'agent_failed', technical_retry_token: 'c'.repeat(64),
    created_at: Date.now() / 1000 - 7200 });
  Object.assign(h.op.staged, { phase: 'technical', creative_steps: [
    { step: 'storyboard', status: 'confirmed', output_sha256: 'f'.repeat(64) },
  ] });
  h.recording.units[0].status = 'confirmed';
  const stage = () => getProductionWorkflow(project, null, null, false, false, h.panel.recordingFirst(project), true).current;
  return { ...h, stage, retry: h.$('retry-technical-plan') };
}

test('the current script row and banner distinguish queue, submission, execution and timeout during writing', async () => {
  const h = recordingHarness('writing');
  h.state.context.planningStep = 'writing';
  h.op.staged.phase = 'creative';
  for (const [status, job_id, label] of [
    ['queued', null, '排队中，等待派发'],
    ['submitting', null, '正在提交'],
    ['queued', 'agent-1', '已提交，等待执行'],
    ['running', 'agent-1', '正在生成'],
    ['timed_out', 'agent-1', '执行超时'],
    ['timed_out', null, '执行超时'],
    ['cancelled', null, '已取消'],
  ]) {
    Object.assign(h.op, { status, job_id });
    h.op.staged.creative_steps = [{ step: 'script', status, job_id }];
    await h.load();
    for (const id of ['joint-plan-status-text', 'joint-plan-creative-steps']) {
      assert.ok(h.$(id).textContent.includes('剧本 · ' + label), h.$(id).textContent);
    }
    if (['queued', 'submitting'].includes(status)) assert.equal(h.$('generate-joint-plan').textContent, label);
  }
});

for (const [status, title] of [['timed_out', '技术策划超时'], ['failed', '技术策划失败']]) {
  test(status + ' technical job retains the approved timeline and retries only this step', async () => {
    const h = technicalHarness(status);
    await h.load();
    assert.equal(h.stage(), 'visuals');
    assert.equal(h.panel.technicalRetryAvailable(h.state.context.project), true);
    assert.ok(h.$('joint-plan-status-text').textContent.includes(title));
    assert.doesNotMatch(h.$('joint-plan-status-text').textContent, /重新提交|重新生成/);
    assert.equal(h.$('joint-plan-form').hidden, true);
    assert.equal(h.$('generate-joint-plan').disabled, true);
    await h.panel.generate();
    assert.equal(posts(h).length, 0);
    assert.equal(h.retry.hidden, false);
    assert.equal(h.retry.disabled, false);
    h.state.transport = () => ({ ...h.op, status: 'queued', error: null, technical_retry_token: undefined,
      retry_started_at: Date.now() / 1000 });
    await Promise.all([h.retry.emit('click'), h.retry.emit('click')]);
    assert.deepEqual(posts(h), [{ path: '/api/v1/joint-plan-operations/op%2Fone/retry-technical',
      options: { method: 'POST', body: { technical_retry_token: h.op.technical_retry_token } } }]);
    assert.equal(h.state.refreshes, 1);
    assert.equal(h.stage(), 'visuals');
    assert.equal(h.panel.technicalRetryAvailable(h.state.context.project), false);
    assert.ok(h.retry.hidden);
    assert.match(h.$('joint-plan-status-text').textContent, /技术策划 · 排队中，等待派发.*已等待 0分/);
    assert.match(h.$('joint-plan-creative-steps').textContent, /技术策划 · 排队中，等待派发/);
    await h.retry.emit('click');
    assert.equal(posts(h).length, 1);
  });
}

test('only the bound technical failure with confirmed recording and storyboard can resume', async () => {
  const h = technicalHarness();
  for (const [target, key, value] of [[h.op, 'technical_retry_token', null], [h.op, 'version_id', 'v1'],
    [h.op, 'status', 'cancelled'], [h.op.staged, 'phase', 'creative'],
    [h.op.staged.creative_steps[0], 'status', 'validated'], [h.recording, 'status', 'awaiting_confirmation'],
    [h.state.data, 'project_revision', 0]]) {
    const old = target[key];
    target[key] = value;
    await h.load();
    assert.equal(h.stage(), 'writing', key);
    assert.equal(h.panel.technicalRetryAvailable(h.state.context.project), false, key);
    assert.ok(h.retry.hidden);
    await h.retry.emit('click');
    target[key] = old;
  }
  await h.load();
  for (const [key, value] of [['projectBusy', true], ['unsaved', true], ['readOnly', true],
    ['planningHistory', true], ['planningStep', 'recording']]) {
    const old = h.state.context[key];
    h.state.context[key] = value;
    h.panel.render();
    assert.ok(h.retry.disabled);
    await h.retry.emit('click');
    h.state.context[key] = old;
  }
  assert.deepEqual(posts(h), []);
});

test('technical retry conflict refreshes the current operation without resubmitting', async () => {
  const h = technicalHarness();
  await h.load();
  h.state.transport = (_, options) => {
    if (options.method === 'POST') {
      h.op.status = 'running';
      delete h.op.technical_retry_token;
      throw Object.assign(new Error('conflict'), { status: 409, code: 'joint_plan_stale' });
    }
    return structuredClone(h.state.data);
  };
  h.state.refreshAction = h.load;
  await h.retry.emit('click');
  assert.equal(h.state.refreshes, 1);
  assert.match(h.$('joint-plan-read-error').textContent, /刷新/);
  assert.equal(h.stage(), 'visuals');
  assert.equal(h.retry.hidden, true);
  assert.equal(posts(h).length, 1);
});

const qwen = 'Qwen3-TTS-12Hz-1.7B-CustomVoice';
function visualHarness(status = 'cancelled') {
  const h = recordingHarness('confirmed');
  const { project } = h.state.context;
  Object.assign(project, { workflow_brief_confirmed: true, joint_plan: { version_id: 'parent' } });
  h.state.context.planningStep = 'visuals';
  const parent = version('parent');
  parent.staged = { recording_first: { status: 'confirmed', units: [{ narration: '旧版录音' }] } };
  Object.assign(h.op, { status, visual_planning: { pending: true, token: 'a'.repeat(64),
    style: '旧画风', requires_grant: status !== 'running' } });
  h.op.staged.phase = 'creative';
  if (status === 'running') h.op.staged.awaiting_step = 'visual_planning';
  Object.assign(h.recording.units[0], { status: 'confirmed', audio_url: '/api/v1/recordings/current' });
  h.state.data = response([parent], h.op, parent.id);
  const workflow = () => getProductionWorkflow(project, { id: 'old', status: 'completed' }, { run_id: 'old' },
    false, false, h.panel.recordingFirst(project), true, h.panel.visualPlanning(project));
  return { ...h, workflow, form: h.$('visual-planning'), style: h.$('visual-planning-style'),
    submit: h.$('visual-planning-submit') };
}
test('confirmed narration waits for explicit visual design and does not issue any request on refresh', async () => {
  const h = visualHarness('running');
  await h.load();
  assert.equal(h.workflow().current, 'visuals');
  assert.equal(h.workflow().delivered, false);
  assert.equal(h.form.hidden, false);
  assert.equal(h.style.value, '旧画风');
  assert.equal(h.style.readOnly, false);
  assert.match(h.$('joint-plan-status-text').textContent, /请确认视觉表现/);
  assert.match(h.$('joint-plan-creative-steps').textContent, /4.2 创意分镜.*\n4.3 技术策划/);
  assert.doesNotMatch(h.submit.textContent, /授权/);
  h.style.value = '   ';
  await h.style.emit('input');
  assert.ok(h.submit.disabled);
  h.style.value = ' 水墨绘本 ';
  await h.style.emit('input');
  await h.load();
  assert.equal(h.style.value, ' 水墨绘本 ');
  assert.deepEqual(posts(h), []);
  await Promise.all([h.form.emit('submit'), h.form.emit('submit')]);
  assert.deepEqual(posts(h), [{ path: '/api/v1/joint-plan-operations/op%2Fone/visual-planning',
    options: { method: 'POST', body: { token: h.op.visual_planning.token, style: '水墨绘本' } } }]);
});
test('visual cast drafts survive refresh and require the existing explicit visual authorization', async () => {
  const h = visualHarness();
  await h.load();
  const cast = h.$('visual-planning-cast');
  assert.equal(cast.value, 'auto');
  cast.value = 'none';
  await cast.emit('change');
  await h.load();
  assert.equal(cast.value, 'none');
  assert.deepEqual(posts(h), []);
  await h.form.emit('submit');
  assert.deepEqual(posts(h)[0].options.body,
    { token: h.op.visual_planning.token, style: '旧画风', visual_cast: 'none' });
});

test('cancelled visual replan keeps the confirmed recording playable and never regenerates the script', async () => {
  const h = visualHarness();
  h.state.context.project.workflow_needs_plan = true;
  h.state.data.versions[0].stale = true;
  await h.load();
  assert.equal(h.workflow().current, 'visuals');
  assert.equal(h.$('joint-plan-form').hidden, true);
  assert.equal(h.$('joint-plan-adoption').hidden, true);
  assert.match(h.$('joint-plan-status-text').textContent, /画面策划已取消/);
  assert.match(h.submit.textContent, /授权复用 7 天/);
  await h.panel.generate();
  h.state.context.planningStep = 'recording';
  h.state.context.planningHistory = true;
  h.panel.render();
  assert.ok(h.form.hidden);
  assert.equal(h.controls().find(el => el.tagName === 'audio').src, '/api/v1/recordings/current');
  assert.doesNotMatch(h.$('joint-plan-recording').textContent, /旧版录音/);
  await h.form.emit('submit');
  assert.deepEqual(posts(h), []);
});
test('revisit step four to replan an adopted video while archive, busy and unbound states stay protected', async () => {
  const h = visualHarness('completed');
  h.op.visual_planning.pending = false;
  h.op.version_id = 'parent';
  h.state.context.planningHistory = true;
  await h.load();
  assert.notEqual(h.workflow().current, 'visuals');
  assert.equal(h.submit.disabled, false);
  for (const key of ['readOnly', 'projectBusy', 'unsaved']) {
    h.state.context[key] = true;
    h.panel.render();
    assert.ok(h.submit.disabled);
    await h.form.emit('submit');
    h.state.context[key] = false;
  }
  h.state.data.project_revision = 0;
  await h.load();
  assert.ok(h.form.hidden);
  h.state.data.project_revision = 1;
  h.op.visual_planning.token = null;
  await h.load();
  assert.ok(h.submit.disabled);
  assert.deepEqual(posts(h), []);
  h.op.visual_planning.token = 'b'.repeat(64);
  await h.load();
  await h.form.emit('submit');
  assert.equal(posts(h).length, 1);
  assert.equal(posts(h)[0].options.body.token, 'b'.repeat(64));
});
function gpuHarness(status) {
  const h = recordingHarness(status);
  Object.assign(h.recording, { model: 'kokoro-rk3588', providers: [
    { model: 'kokoro-rk3588', voices: h.recording.voices, voice: 'one' },
    { model: qwen, voices: ['Serena', 'Dylan', 'Vivian'], voice: 'Serena' },
  ] });
  h.recording.units.push({ ...h.recording.units[0], segment_id: 'rain', recording_unit_id: 'unit-2',
    narration: '等一下！我写的是下大雨，怎么只有一滴？' });
  const input = label => h.controls().find(e => e.tagName === 'label' && e.content.startsWith(label))?.children[0];
  async function change(label, value) {
    const control = input(label);
    assert.ok(control && !control.disabled, label);
    control.value = value;
    await control.emit(control.tagName === 'select' ? 'change' : 'input');
  }
  return { ...h, input, change };
}

test('a missing GPU preserves the selected provider until the user switches or the GPU returns', async () => {
  for (const inherited of [true, false]) {
    const h = gpuHarness();
    const gpu = h.recording.providers[1];
    if (inherited) Object.assign(h.recording, gpu);
    await h.load();
    if (!inherited) await h.change('配音引擎', qwen);
    h.recording.providers.pop();
    await h.load();
    assert.equal(h.input('配音引擎').value, qwen);
    assert.match(h.$('joint-plan-recording').textContent, /暂不可用/);
    assert.equal(h.action('start'), undefined);
    assert.equal(h.action('sample'), undefined);
    assert.equal(posts(h).length, 0);
    h.recording.providers.push(gpu);
    await h.load();
    assert.equal(h.input('配音引擎').value, qwen);
    assert.equal(h.input('默认音色').value, 'Serena');
    await h.action('start').emit('click');
    assert.equal(posts(h)[0].options.body.model, qwen);
  }
});

test('an unavailable inherited GPU voice requires explicit replacement before recording', async () => {
  const h = gpuHarness();
  Object.assign(h.recording, h.recording.providers[1], { voice: 'Retired' });
  await h.load();
  assert.equal(h.input('默认音色').value, 'Retired');
  assert.match(h.$('joint-plan-recording').textContent, /音色暂不可用/);
  assert.ok(h.action('start').disabled);
  await h.action('start').emit('click');
  assert.equal(posts(h).length, 0);
  await h.change('默认音色', 'Dylan');
  await h.action('start').emit('click');
  assert.equal(posts(h)[0].options.body.voice, 'Dylan');
});

test('GPU samples retain explicit role voices and the batch style without switching the engine implicitly', async () => {
  const h = gpuHarness();
  await h.load();
  assert.equal(h.input('配音引擎').value, 'kokoro-rk3588');
  assert.equal(h.input('第 1 段音色'), undefined);
  await h.change('配音引擎', qwen);
  assert.equal(h.input('语速').disabled, true);
  assert.equal(h.input('默认音色').value, 'Serena');
  await h.change('第 2 段音色', 'Dylan');
  assert.equal(h.input('第 2 段语气'), undefined);
  assert.equal(h.input('全片讲述风格').value, 'conversational');
  await h.change('全片讲述风格', 'lively');
  for (const box of h.controls().filter(e => e.type === 'checkbox').slice(0, 2)) {
    box.checked = true;
    await box.emit('change');
  }
  await h.action('sample').emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'sample', model: qwen, voices: ['Serena', 'Dylan'], narration_style: 'lively',
    expected_sha256: h.recording.sha256 });
  Object.assign(h.recording, { status: 'recording', sha256: 'e'.repeat(64), samples: [
    { model: qwen, voice: 'Serena', status: 'waiting_gpu', gpu_state: 'running' }] });
  await h.load();
  assert.match(h.$('joint-plan-recording').textContent, /小样 · Qwen3-TTS · 本地 GPU · Serena · GPU 正在合成/);
  assert.equal(h.action('start'), undefined);
  Object.assign(h.recording, { status: 'ready', sha256: 'a'.repeat(64) });
  Object.assign(h.recording.samples[0], { status: 'recorded', audio_url: '/api/v1/recordings/try' });
  await h.load();
  assert.equal(h.input('配音引擎').value, qwen);
  assert.equal(h.input('第 2 段音色').value, 'Dylan');
  assert.equal(h.input('全片讲述风格').value, 'lively');
  await h.action('start').emit('click');
  assert.deepEqual(posts(h)[1].options.body, { action: 'start', model: qwen, voice: 'Serena', speed: 1,
    segment_voices: { rain: 'Dylan' }, narration_style: 'lively', expected_sha256: h.recording.sha256 });
});

test('new Qwen batches use a single style and preserve the selected voice', async () => {
  const h = gpuHarness();
  Object.assign(h.recording, h.recording.providers[1]);
  await h.load();
  assert.equal(h.input('全片讲述风格').value, 'conversational');
  assert.equal(h.input('第 1 段语气'), undefined);
  await h.action('start').emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'start', model: qwen, voice: 'Serena', speed: 1,
    segment_voices: {}, narration_style: 'conversational', expected_sha256: h.recording.sha256 });
});

test('existing role instructions remain intact until a new style is explicitly selected', async () => {
  for (const legacy of [true, false]) {
    const h = gpuHarness('awaiting_confirmation');
    Object.assign(h.recording, h.recording.providers[1], legacy ? {} : { narration_style: 'lively' });
    for (const unit of h.recording.units) Object.assign(unit, { status: 'aligned', voice: 'Serena', instruction: '旧版指令' });
    await h.load();
    assert.equal(h.input('全片讲述风格').value, legacy ? '' : 'lively');
    assert.equal(h.action('start').disabled, true);
    assert.match(h.$('joint-plan-recording').textContent, /预计录制 0 段/);
    await h.change('全片讲述风格', 'neutral');
    assert.match(h.$('joint-plan-recording').textContent, /预计录制 2 段/);
    await h.action('start').emit('click');
    assert.deepEqual(posts(h)[0].options.body, { action: 'start', model: qwen, voice: 'Serena', speed: 1,
      segment_voices: {}, narration_style: 'neutral', expected_sha256: h.recording.sha256 });
  }
});

test('editing one voice on a legacy take does not submit replacement instructions', async () => {
  const h = gpuHarness('awaiting_confirmation');
  Object.assign(h.recording, h.recording.providers[1]);
  for (const unit of h.recording.units) Object.assign(unit, { status: 'aligned', voice: 'Serena', instruction: '原讲述语气' });
  await h.load();
  await h.change('第 2 段音色', 'Dylan');
  assert.match(h.$('joint-plan-recording').textContent, /预计录制 1 段/);
  await h.action('start').emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'start', model: qwen, voice: 'Serena', speed: 1,
    segment_voices: { rain: 'Dylan' }, expected_sha256: h.recording.sha256 });
});

test('Qwen warns only above 160, permits exactly 240 and keeps long text out of the repair flow', async () => {
  for (const length of [160, 161, 213, 240]) {
    const h = gpuHarness();
    h.recording.units[1].spoken_length = length;
    await h.load();
    await h.change('配音引擎', qwen);
    const content = h.$('joint-plan-recording').textContent;
    assert.match(content, /超过 160 个字符仅提醒，最多 240 个字符，单段音频最长 60 秒/);
    assert.equal(content.includes('第 2 段超过 160 个字符，仍可录制'), length > 160);
    assert.doesNotMatch(content, /默认音色为|退回文稿精简/);
    assert.equal(h.action('start').disabled, false);
    assert.deepEqual(posts(h), []);
    await h.action('start').emit('click');
    assert.equal(posts(h)[0].options.body.model, qwen);
  }
});

test('Qwen blocks overlong spoken text only on this engine, and falls back only on explicit selection', async () => {
  const h = gpuHarness();
  h.recording.units[1].spoken_length = 241;
  await h.load();
  await h.change('配音引擎', qwen);
  assert.match(h.$('joint-plan-recording').textContent, /第 2 段播读文本超过 240/);
  assert.ok(h.action('start').disabled);
  await h.action('start').emit('click');
  assert.deepEqual(posts(h), []);
  await h.change('配音引擎', 'kokoro-rk3588');
  assert.equal(h.input('语速').disabled, false);
  await h.action('start').emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'start', voice: 'one', speed: 1, expected_sha256: h.recording.sha256 });
});

test('a first switch to Qwen carries its default voice into a manual length repair without role overrides', async () => {
  const h = gpuHarness();
  h.recording.calls = 0;
  h.recording.units[1].spoken_length = 241;
  await h.load();
  await h.change('配音引擎', qwen);
  await h.change('默认音色', 'Vivian');
  await h.change('第 2 段音色', 'Dylan');
  await h.change('全片讲述风格', 'lively');
  assert.match(h.$('joint-plan-recording').textContent, /按 Qwen3-TTS 本地 GPU.*默认音色为 Vivian.*分段音色和讲述风格不会保留/);
  assert.equal(h.action('start').disabled, true);
  assert.equal(h.action('revise_narration').disabled, true);
  await h.change('修改意见', '只缩短超限段落');
  assert.deepEqual(posts(h), []);
  await h.action('revise_narration').emit('click');
  assert.deepEqual(posts(h).map(call => call.options.body), [{ action: 'revise_narration',
    expected_sha256: h.recording.sha256, notes: ['只缩短超限段落'], model: qwen, voice: 'Vivian' }]);
});

test('other revision actions do not persist a draft engine or replace saved audio settings', async () => {
  for (const scenario of ['fits', 'switchedBack', 'recorded', 'existingTake', 'script']) {
    const h = gpuHarness();
    h.recording.units[1].spoken_length = scenario === 'fits' ? 240 : 241;
    if (scenario === 'recorded') h.recording.calls = 1;
    if (scenario === 'existingTake') h.recording.units[0].status = 'aligned';
    await h.load();
    await h.change('配音引擎', qwen);
    if (scenario === 'switchedBack') await h.change('配音引擎', 'kokoro-rk3588');
    if (scenario !== 'script') assert.doesNotMatch(h.$('joint-plan-recording').textContent, /默认音色为/);
    const action = scenario === 'script' ? 'revise_script' : 'revise_narration';
    await h.change('修改意见', '调整节奏');
    await h.action(action).emit('click');
    assert.deepEqual(posts(h)[0].options.body, { action, notes: ['调整节奏'], expected_sha256: h.recording.sha256 });
  }
});

test('GPU progress refresh reads the existing recording and cannot enqueue another take', async () => {
  const h = gpuHarness('recording');
  h.recording.model = qwen;
  for (const [index, [state, message]] of [['queued', '等待 GPU 接单'], ['running', 'GPU 正在合成'],
    ['offline', '等待 GPU 队列恢复']].entries()) {
    h.recording.sha256 = String(index).repeat(64);
    Object.assign(h.recording.units[0], { status: 'waiting_gpu', voice: 'Serena', gpu_state: state });
    await h.load();
    assert.ok(h.$('joint-plan-status-text').textContent.includes(message));
    assert.ok(h.$('joint-plan-recording').textContent.includes('第 1 段 · ' + message + ' · Serena'));
    assert.equal(h.action('rerecord'), undefined);
    assert.equal(h.action('confirm_timeline'), undefined);
    await h.controls().find(e => e.textContent === '刷新配音进度').emit('click');
  }
  assert.equal(h.state.refreshes, 3);
  assert.deepEqual(posts(h), []);
});

test('changing just one role spends one call and switching away explicitly restores Kokoro', async () => {
  const h = gpuHarness('awaiting_confirmation');
  Object.assign(h.recording, h.recording.providers[1], { calls: 53 });
  for (const unit of h.recording.units) Object.assign(unit, { voice: 'Serena', status: 'aligned' });
  await h.load();
  assert.ok(h.action('start').disabled);
  await h.change('第 1 段音色', 'Dylan');
  assert.match(h.$('joint-plan-recording').textContent, /预计录制 1 段 · 剩余语音额度 1 次/);
  assert.equal(h.action('start').disabled, false);
  await h.change('配音引擎', 'kokoro-rk3588');
  assert.ok(h.action('start').disabled);
  h.recording.calls = 52;
  h.recording.sha256 = 'f'.repeat(64);
  await h.load();
  await h.action('start').emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'start', model: 'kokoro-rk3588', voice: 'one', speed: 1,
    expected_sha256: h.recording.sha256 });
});

test('objective narration screening shows limited evidence and seeks the current take only', async () => {
  const h = recordingHarness('awaiting_confirmation');
  const [unit] = h.recording.units;
  Object.assign(unit, {status: 'aligned', duration_seconds: 5, audio_sha256: 'a'.repeat(64), audio_url: '/api/v1/sound'});
  unit.narration_review = {source: {recording_unit_id: unit.recording_unit_id, audio_sha256: unit.audio_sha256},
    baseline: {recording_version: 'old'}, result: {mode: 'objective_only', skill_version: '0.1.2', objective: [
      {candidate: 'X', metric: 'quiet_region_count', value: 1},
      {candidate: 'X', metric: 'integrated_loudness', value: -15},
      {candidate: 'X', metric: 'quiet_start', value: 2, scope: 'quiet-1'},
      {candidate: 'X', metric: 'quiet_end', value: 2.3, scope: 'quiet-1'},
      {candidate: 'Y', metric: 'true_peak', value: -4},
    ]}};
  await h.load();
  const content = h.$('joint-plan-recording').textContent;
  assert.match(content, /旁白客观检测 · 未进行听评/);
  assert.match(content, /响度 -15 LUFS/);
  assert.match(content, /同文上次录音 · 真峰值 -4 dBTP/);
  const jump = h.controls().find(el => el.tagName === 'button' && el.textContent.startsWith('试听 2 秒'));
  const player = h.controls().find(el => el.tagName === 'audio');
  let plays = 0;
  player.play = async () => plays++;
  await jump.emit('click');
  assert.equal(plays, 1);
  assert.equal(player.currentTime, 1.65);
  unit.audio_sha256 = 'b'.repeat(64);
  h.recording.sha256 = 'c'.repeat(64);
  await h.load();
  await jump.emit('click');
  assert.equal(plays, 1);
  assert.doesNotMatch(h.$('joint-plan-recording').textContent, /旁白客观检测/);
  assert.equal(posts(h).length, 0);
});

test('enabled manual narration always starts recording-first with no legacy toggle', async () => {
  const h = recordingHarness();
  h.state.data.operation = null;
  const context = h.state.context;
  context.planningStep = 'writing';
  await h.load();
  assert.doesNotMatch(html, /id="joint-plan-recording-first"/);
  const options = h.$('joint-plan-recording-options');
  assert.equal(options.hidden, false);
  assert.equal(h.$('joint-plan-form').hidden, false);
  assert.equal(h.$('generate-joint-plan').textContent, '生成文稿');
  assert.equal(h.$('joint-plan-duration-mode').disabled, false);
  for (const [target, key, value] of [[context, 'recordingFirst', false], [context, 'stagedPlanning', false],
    [context.project, 'workflow_mode', 'automatic'], [context.project, 'workflow_brief_audio_mode', 'silent']]) {
    const previous = target[key];
    target[key] = value;
    h.panel.render();
    assert.equal(options.hidden, true);
    target[key] = previous;
    h.panel.render();
  }
  h.$('joint-plan-duration-mode').value = 'maximum';
  await h.$('joint-plan-duration-mode').emit('change');
  h.$('joint-plan-duration-seconds').value = '601';
  await h.$('joint-plan-duration-seconds').emit('input');
  await h.panel.generate();
  assert.equal(posts(h).length, 0);
  h.$('joint-plan-duration-seconds').value = '600';
  await h.$('joint-plan-duration-seconds').emit('input');
  await h.panel.generate();
  assert.equal(posts(h)[0].options.body.recording_first, true);
  assert.deepEqual(posts(h)[0].options.body.duration_policy, { mode: 'maximum', seconds: 600 });
});

test('manual writing allows an explicit recording model and keeps inheritance as the default', async () => {
  const h = recordingHarness();
  h.state.data.operation = null;
  h.state.context.planningStep = 'writing';
  h.state.data.recording_models = [{ model: 'kokoro-rk3588', voice: 'one', limit: null },
    { model: qwen, voice: 'Serena', limit: 240, warning_threshold: 160 }];
  await h.load();
  const select = h.$('joint-plan-recording-model');
  assert.equal(h.$('joint-plan-recording-model-field').hidden, false);
  assert.equal(select.value, '');
  assert.match(select.textContent, /本地 GPU.*超过 160 个字符仅提醒，最多 240 个字符.*60 秒/);
  select.value = qwen;
  await select.emit('change');
  await h.load();
  assert.equal(select.value, qwen);
  for (const [target, key, value] of [[h.state.context, 'recordingFirst', false],
    [h.state.context.project, 'workflow_mode', 'automatic'], [h.state.context.project, 'workflow_brief_audio_mode', 'silent']]) {
    const previous = target[key];
    target[key] = value;
    h.panel.render();
    assert.equal(h.$('joint-plan-recording-model-field').hidden, true);
    assert.equal(select.disabled, true);
    target[key] = previous;
    h.panel.render();
  }
  assert.equal(posts(h).length, 0);
  await h.panel.generate();
  const body = posts(h)[0].options.body;
  assert.equal(body.recording_model, qwen);
  assert.equal(body.recording_first, true);
  assert.equal('voice' in body, false);
  const draft = { ...jointPlanDraft(), recording_first: true, recording_model: qwen };
  const refined = createJointPlanRequest(project(), draft, { version_id: 'v1', notes: ['只改画面'] });
  assert.equal('recording_model' in refined.body, false);
});

test('the model cannot silently change if unavailable and the operator can explicitly restore inheritance', async () => {
  const h = recordingHarness();
  h.op.status = 'cancelled';
  h.recording.model = qwen;
  h.state.context.planningStep = 'writing';
  h.state.data.recording_models = [{ model: 'kokoro-rk3588', voice: 'one', limit: null },
    { model: qwen, voice: 'Serena', limit: 240, warning_threshold: 160 }];
  await h.load();
  const select = h.$('joint-plan-recording-model');
  assert.match(select.textContent, /沿用上次选择.*本地 GPU/);
  select.value = qwen;
  await select.emit('change');
  h.state.data.recording_models.pop();
  await h.load();
  assert.equal(select.value, qwen);
  assert.match(select.textContent, /暂不可用/);
  assert.equal(h.$('generate-joint-plan').disabled, true);
  await h.panel.generate();
  assert.equal(posts(h).length, 0);
  select.value = '';
  await select.emit('change');
  await h.panel.generate();
  assert.equal('recording_model' in posts(h)[0].options.body, false);
});

test('silent planning moves from the script to visuals without recording a narration', async () => {
  const h = recordingHarness();
  h.state.context.project.workflow_brief_audio_mode = 'silent';
  h.state.context.planningStep = 'visuals';
  h.op.staged = { mode: 'independent', awaiting_step: 'storyboard', creative_steps: [
    { step: 'script', status: 'confirmed' }, { step: 'narration', status: 'skipped' },
    { step: 'storyboard', status: 'running' },
  ] };
  await h.load();
  assert.equal(h.panel.recordingFirst(h.state.context.project).status, 'skipped');
  assert.equal(h.$('joint-plan-recording-options').hidden, true);
  assert.equal(h.$('joint-plan-recording').hidden, true);
  assert.match(h.$('joint-plan-creative-steps').textContent, /分镜/);
  assert.doesNotMatch(h.$('joint-plan-creative-steps').textContent, /旁白/);
});

test('script rejection shows evidence, withholds confirmation and keeps revision available', async () => {
  const h = recordingHarness('writing');
  h.state.context.planningStep = 'writing';
  h.op.staged.creative_steps = [{ step: 'narration', status: 'validated', output_sha256: 'a'.repeat(64),
    result: { segments: [{ segment_id: 'queue', narration: '排队。', duration_seconds: 5 }] } }];
  h.op.staged.awaiting_step = 'narration';
  h.op.script_review = { status: 'revision_required', report: { summary: '正文应说明顺序',
    findings: [{ severity: 'blocking', evidence: '[queue] 排队。', impact: '顺序不明确', recommendation: '说明先后' }] } };
  await h.load();
  const target = h.$('joint-plan-creative-steps');
  assert.match(target.textContent, /文稿编审要求修改/);
  assert.match(target.textContent, /\[queue\] 排队/);
  const all = root => [root, ...root.children.flatMap(all)];
  assert.equal(all(target).find(e => e.textContent === '确认文稿，进入配音').disabled, true);
  assert.match(target.textContent, /打回修改/);
  assert.equal(posts(h).length, 0);
});

function narrationCheckHarness(lengths = [160,241,124,158,250,151,281,306,293]) {
  const h = recordingHarness('writing');
  h.state.context.planningStep = 'writing';
  const segments = lengths.map((spoken_length, i) => ({
    segment_id: 's0' + (i + 1), spoken_length, error: spoken_length > 240 ? 'candidate_gpu_text_too_long' : null,
    warning: spoken_length > 160 && spoken_length <= 240 ? 'candidate_gpu_text_long' : null,
  }));
  const check = { status: segments.some(s => s.error) ? 'blocked' : 'ready', model: qwen, limit: 240,
    warning_threshold: 160, segments };
  Object.assign(h.op.staged, { awaiting_step: 'narration', narration_preflight: check, creative_steps: [
    { step: 'narration', status: 'validated', output_sha256: 'a'.repeat(64), result: {
      segments: segments.map(({ segment_id }) => ({ segment_id, narration: '旁白。', duration_seconds: 25 })) } },
  ] });
  h.op.script_review = { status: 'approved', report: { summary: '内容通过' } };
  const panel = h.$('joint-plan-creative-steps');
  const all = root => [root, ...root.children.flatMap(all)];
  const find = tag => all(panel).find(el => el.tagName === tag);
  const button = label => all(panel).find(el => el.textContent === label);
  return { ...h, panelText: panel, check, find, button };
}

test('the nine original segments have five advisories and can be confirmed without edits', async () => {
  const h = narrationCheckHarness([160,166,124,158,213,151,181,206,193]);
  await h.load();
  assert.match(h.panelText.textContent, /配音预检通过/);
  assert.match(h.panelText.textContent, /第 2、5、7、8、9 段超过 160 个字符，仍可录制/);
  assert.doesNotMatch(h.panelText.textContent, /未通过|需要修改/);
  assert.equal(h.button('确认文稿，进入配音').disabled, false);
  assert.deepEqual(posts(h), []);
  await h.button('确认文稿，进入配音').emit('click');
  assert.deepEqual(posts(h).map(call => call.options.body.action), ['confirm']);
});

test('narration mentioning its own runtime is flagged without blocking confirmation', async () => {
  const h = narrationCheckHarness([120, 140, 100]);
  await h.load();
  assert.doesNotMatch(h.panelText.textContent, /本片时长/);
  h.op.staged.narration_duration_mentions = [1, 3];
  await h.load();
  assert.match(h.panelText.textContent, /第 1、3 段可能提到了本片时长/);
  assert.equal(h.button('确认文稿，进入配音').disabled, false);
  assert.deepEqual(posts(h), []);
});

test('expired recorded storyboard needs fresh permission and an explicit confirmation', async () => {
  const h = recordingHarness('confirmed');
  h.state.context.planningStep = 'visuals';
  h.state.context.project.workflow_brief_confirmed = true;
  const sha = 'a'.repeat(64);
  Object.assign(h.op, { status: 'timed_out', error: 'joint_plan_creative_review_expired' });
  Object.assign(h.op.staged, { phase: 'creative', awaiting_step: 'storyboard',
    creative_steps: [{ step: 'storyboard', status: 'validated', output_sha256: sha, result: { shots: [] } }] });
  const all = root => [root, ...root.children.flatMap(all)];
  const button = () => all(h.$('joint-plan-creative-steps')).find(el => el.textContent === '确认原分镜，继续技术策划');
  await h.load();
  assert.equal(button(), undefined);
  h.op.staged.storyboard_resume_available = true;
  await h.load();
  const stale = button();
  assert.equal(stale.disabled, false);
  h.op.staged.storyboard_resume_available = false;
  await h.load();
  await stale.emit('click');
  assert.equal(h.state.calls.filter(call => call.options.method === 'POST').length, 0);
  h.op.staged.storyboard_resume_available = true;
  await h.load();
  await button().emit('click');
  const posts = h.state.calls.filter(call => call.options.method === 'POST');
  assert.deepEqual(posts.map(call => call.options.body), [{ action: 'confirm', expected_output_sha256: sha }]);
});

test('expired narration can resume only after a fresh preflight and explicit service permission', async () => {
  const h = narrationCheckHarness([160,161,240]);
  h.op.status = 'timed_out';
  h.op.error = 'joint_plan_creative_review_expired';
  await h.load();
  assert.equal(h.button('确认文稿，进入配音').disabled, true);
  h.op.staged.narration_resume_available = true;
  await h.load();
  assert.match(h.$('joint-plan-status-text').textContent, /旁白稿待确认/);
  assert.equal(h.$('joint-plan-form').hidden, true);
  assert.equal(h.button('提交修改意见'), undefined);
  assert.equal(h.panel.recordingFirst(h.state.context.project).status, 'writing');
  const stale = h.button('确认文稿，进入配音');
  assert.equal(stale.disabled, false);
  h.op.staged.narration_resume_available = false;
  await h.load();
  await stale.emit('click');
  h.op.staged.narration_resume_available = true;
  await h.load();
  await h.panel.generate();
  assert.deepEqual(posts(h), []);
  await h.button('确认文稿，进入配音').emit('click');
  assert.deepEqual(posts(h).map(call => call.options.body.action), ['confirm']);
});

test('expired approved narration can be revised as a whole or by segment without confirming first', async () => {
  for (const target of ['', 'segment:s01']) {
    const h = narrationCheckHarness([135,213]);
    h.op.status = 'timed_out';
    h.op.error = 'joint_plan_creative_review_expired';
    Object.assign(h.op.staged, { narration_resume_available: true, narration_revision_available: true });
    await h.load();
    assert.match(h.$('joint-plan-status-text').textContent, /可修改旁白稿/);
    assert.equal(h.button('确认文稿，进入配音').disabled, false);
    assert.equal(h.button('提交修改意见').disabled, true);
    const select = h.find('select');
    assert.deepEqual(select.children.map(option => option.value), ['', 'segment:s01', 'segment:s02']);
    select.value = target;
    await select.emit('change');
    const note = h.find('textarea');
    note.value = '保留笑点，精简口播。';
    await note.emit('input');
    assert.equal(h.button('提交修改意见').disabled, false);
    await h.find('form').emit('submit');
    assert.deepEqual(posts(h), [{ path: '/api/v1/joint-plan-operations/op%2Fone/creative-step/narration',
      options: { method: 'POST', body: { expected_output_sha256: 'a'.repeat(64), action: 'revise',
        notes: [note.value], ...(target ? { segment_id: 's01' } : {}) } } }]);
  }
});

test('turning off approved narration edits removes the form and rejects stale submissions, preserving confirmation', async () => {
  for (const status of ['running', 'timed_out']) {
    const h = narrationCheckHarness([135,213]);
    h.op.status = status;
    if (status === 'timed_out') {
      h.op.error = 'joint_plan_creative_review_expired';
      h.op.staged.narration_resume_available = true;
    }
    await h.load();
    assert.equal(Boolean(h.find('form')), status === 'running');
    h.op.staged.narration_revision_available = true;
    await h.load();
    const note = h.find('textarea');
    note.value = '精简口播';
    await note.emit('input');
    const stale = h.find('form');
    h.op.staged.narration_revision_available = false;
    await h.load();
    assert.equal(h.find('form'), undefined);
    await stale.emit('submit');
    assert.deepEqual(posts(h), []);
    assert.equal(h.button('确认文稿，进入配音').disabled, false);
    await h.button('确认文稿，进入配音').emit('click');
    assert.deepEqual(posts(h).map(call => call.options.body.action), ['confirm']);
  }
});

test('approved content with excess spoken lengths blocks confirmation and offers a manual revision only', async () => {
  const h = narrationCheckHarness();
  await h.load();
  const panel = h.panelText;
  assert.match(panel.textContent, /文稿编审已通过/);
  assert.match(panel.textContent, /配音预检未通过/);
  assert.match(panel.textContent, /5 段需要修改/);
  for (const [number, length] of [[2,241], [5,250], [7,281], [8,306], [9,293]]) {
    assert.ok(panel.textContent.includes(`第 ${number} 段 · ${length} 个字符，超出 ${length - 240} 个`));
  }
  assert.match(panel.textContent, /播读 160 \/ 240 字符/);
  assert.doesNotMatch(panel.textContent, /第 1 段 ·/);
  assert.match(h.$('joint-plan-status-text').textContent, /旁白稿待修改/);
  const confirm = h.button('确认文稿，进入配音');
  assert.equal(confirm.disabled, true);
  await confirm.emit('click');
  assert.equal(posts(h).length, 0);
  const note = h.find('textarea');
  assert.match(note.value, /只修正未通过配音预检的段落/);
  assert.equal(h.button('提交修改意见').disabled, false);
  await Promise.all([h.find('form').emit('submit'), h.find('form').emit('submit')]);
  assert.deepEqual(posts(h), [{ path: '/api/v1/joint-plan-operations/op%2Fone/creative-step/narration',
    options: { method: 'POST', body: { expected_output_sha256: 'a'.repeat(64), action: 'revise', notes: [note.value] } } }]);
});

test('latest preflight wins across refreshes and distinguishes invalid text from overlong text', async () => {
  const h = narrationCheckHarness();
  h.check.status = 'ready';
  h.check.segments.forEach(row => Object.assign(row, { error: null, spoken_length: 160 }));
  await h.load();
  assert.match(h.panelText.textContent, /配音预检通过/);
  const old = h.button('确认文稿，进入配音');
  assert.equal(old.disabled, false);
  h.check.status = 'blocked';
  Object.assign(h.check.segments[1], { error: 'speech_invalid_input', spoken_length: null });
  h.check.segments[4].error = 'candidate_gpu_text_invalid';
  await h.load();
  assert.match(h.panelText.textContent, /第 2 段 · 请检查旁白内容和读音标注/);
  assert.match(h.panelText.textContent, /第 5 段 · 播读文本含有不支持的字符/);
  assert.equal(h.button('确认文稿，进入配音').disabled, true);
  await old.emit('click');
  assert.equal(posts(h).length, 0);
  assert.match(jointPlanErrorLabel('candidate_gpu_text_too_long'), /240/);
});

test('expired drafts can only be repaired if the server explicitly allows it', async () => {
  const h = narrationCheckHarness();
  h.op.status = 'timed_out';
  h.op.error = 'joint_plan_creative_review_expired';
  await h.load();
  assert.equal(h.button('提交修改意见').disabled, true);
  h.op.staged.narration_repair_available = true;
  await h.load();
  assert.equal(h.$('joint-plan-form').hidden, true);
  assert.equal(h.panel.recordingFirst(h.state.context.project).status, 'writing');
  assert.match(h.$('joint-plan-status-text').textContent, /仍可打回修改旁白/);
  assert.deepEqual(h.find('select').children.map(option => option.value),
    ['', 'segment:s02', 'segment:s05', 'segment:s07', 'segment:s08', 'segment:s09']);
  assert.equal(h.button('确认文稿，进入配音').disabled, true);
  const form = h.find('form');
  h.state.context.planningHistory = true;
  h.panel.render();
  assert.equal(h.find('form'), undefined);
  await form.emit('submit');
  h.state.context.planningHistory = false;
  h.panel.render();
  await h.panel.generate();
  assert.equal(posts(h).length, 0);
  assert.equal(h.button('提交修改意见').disabled, false);
  await h.find('form').emit('submit');
  assert.deepEqual(posts(h).map(call => call.options.body.action), ['revise']);
});

test('assembly return posts a single rewrite decision for the latest rejected candidate', async () => {
  const h = recordingHarness('confirmed');
  const script = { status: 'approved' };
  const review = { status: 'revision_required', report: { summary: '正文需纠正事实', findings: [] } };
  Object.assign(h.op, { status: 'needs_input', version_id: 'v1', script_review: script, editorial_review: review });
  h.state.context.planningStep = 'visuals';
  h.state.data.versions = [{ ...version(), script_review: script, editorial_review: review, adoptable: false,
    staged: { recording_first: structuredClone(h.recording) } }];
  await h.load();
  const target = h.$('joint-plan-review');
  assert.match(target.textContent, /画面策划合稿编审/);
  const all = root => [root, ...root.children.flatMap(all)];
  const button = all(target).find(e => e.textContent === '退回旁白稿并重新编审');
  assert.equal(button.disabled, true);
  const note = all(button.parentElement).find(e => e.tagName === 'textarea');
  note.value = '补上正确的时间';
  await note.emit('input');
  assert.equal(button.disabled, false);
  await button.parentElement.emit('submit');
  assert.deepEqual(posts(h).map(call => call.options.body), [
    { action: 'revise_narration', expected_sha256: h.recording.sha256, notes: [note.value] }]);
});

test('narration confirmation, optional samples and main recording use separate explicit requests', async () => {
  const h = recordingHarness('writing');
  const staged = h.op.staged;
  staged.creative_steps = [{ step: 'narration', status: 'validated', output_sha256: 'a'.repeat(64),
    result: { segments: [{ segment_id: 'queue', narration: '排队。', duration_seconds: 5 }] } }];
  staged.awaiting_step = 'narration';
  h.state.context.planningStep = 'writing';
  await h.load();
  assert.equal(h.$('joint-plan-recording').hidden, true);
  await h.$('joint-plan-creative-steps').children[1].children.find(e => e.textContent === '确认文稿，进入配音').emit('click');
  assert.deepEqual(posts(h).map(call => call.options.body.action), ['confirm']);
  staged.awaiting_step = null;
  h.recording.status = 'ready';
  h.state.context.planningStep = 'recording';
  await h.load();
  const checks = h.controls().filter(e => e.type === 'checkbox');
  assert.equal(h.action('sample').disabled, true);
  for (const box of checks.slice(0, 2)) {
    box.checked = true;
    await box.emit('change');
  }
  await h.action('sample').emit('click');
  assert.deepEqual(posts(h).at(-1).options.body, { action: 'sample', expected_sha256: h.recording.sha256,
    voices: ['one', 'two'] });
  const speed = h.controls().find(e => e.type === 'number');
  speed.value = '2.1';
  await speed.emit('input');
  assert.equal(h.action('start').disabled, true);
  speed.value = '1.15';
  await speed.emit('input');
  const start = h.action('start');
  await Promise.all([start.emit('click'), start.emit('click')]);
  assert.equal(posts(h).length, 3);
  assert.deepEqual(posts(h)[2], { path: '/api/v1/joint-plan-operations/op%2Fone/recording-first',
    options: { method: 'POST', body: { action: 'start', voice: 'one', speed: 1.15,
      expected_sha256: h.recording.sha256 } } });
});

test('continuous preview uses the current digest, excludes revoked recordings, and shares playback with segments', async () => {
  const h = recordingHarness('awaiting_confirmation');
  const unit = h.recording.units[0];
  Object.assign(unit, { status: 'aligned', duration_seconds: 8, audio_url: '/api/v1/candidates/u/audio',
    pause_before_seconds: .25, pause_after_seconds: .46, mix_gain_db: 1.23, voice_warnings: ['pitch_shift', 'spectrum_shift'] });
  const full = '/api/v1/joint-plan-operations/op%2Fone/recording-preview/' + h.recording.sha256;
  Object.assign(h.recording, { total_seconds: 8.71, preview_url: full });
  await h.load();
  const panel = h.$('joint-plan-recording');
  assert.match(panel.textContent, /全片 8.71 秒（含停顿）/);
  assert.match(panel.textContent, /段前补停顿 0.25 秒.*段后补停顿 0.46 秒.*混音增益 \+1.23 dB/);
  assert.match(panel.textContent, /音高变化较大、音色变化较大.*可重录此段/);
  const audios = () => h.controls().filter(e => e.tagName === 'audio');
  const [preview, original] = audios();
  assert.equal(preview.src, full);
  assert.equal(preview.preload, 'none');
  assert.equal(preview['aria-label'], '全片连续试听');
  assert.equal(original.src, unit.audio_url);
  let paused = 0;
  preview.pause = () => { paused++; };
  await original.emit('play');
  assert.equal(paused, 1);
  assert.ok(h.action('confirm_timeline'));
  for (const url of ['https://example.org/audio', full + 'x', '/api/v1/recordings/other']) {
    h.recording.preview_url = url;
    await h.load();
    assert.equal(audios().length, 1);
  }
  h.recording.preview_url = full;
  Object.assign(unit, { grant_id: 'revoked', grant_revoked: true });
  await h.load();
  assert.equal(audios().length, 1);
  assert.equal(h.action('confirm_timeline'), undefined);
  assert.deepEqual(posts(h), []);
});

function directedRecordingHarness() {
  const h = recordingHarness('awaiting_confirmation');
  const segments = [
    { segment_id: 'queue', title: '任务入队', understanding: '说明等待的原因' },
    { segment_id: 'worker', title: '接取任务', understanding: '解释什么让队列前进' },
  ];
  Object.assign(h.op.staged, { whole_film_direction: { schema: 'video.whole-film-direction.v1' },
    creative_steps: [
      { step: 'script', status: 'confirmed', output_sha256: 'a'.repeat(64), result: {
        summary: '跟踪同一张任务卡', understanding_goal: '理解任务的生命周期',
        continuity: '用卡片交接串起等待和执行', segments } },
      { step: 'narration', status: 'confirmed', output_sha256: 'b'.repeat(64), result: {
        segments: [{ segment_id: 'queue', narration: '先排队。' }, { segment_id: 'worker', narration: '等到有空位。' }] } },
    ] });
  Object.assign(h.recording.units[0], { status: 'aligned', duration_seconds: 59.99 });
  h.recording.units.push({ status: 'aligned', duration_seconds: 2, segment_id: 'worker',
    recording_unit_id: 'unit-2', narration: '等到有空位。' });
  Object.assign(h.recording, { total_seconds: 1500 / 24,
    preview_url: '/api/v1/joint-plan-operations/op%2Fone/recording-preview/' + h.recording.sha256,
    preview_clock: { fps: 24, segments: [
      { segment_id: 'queue', start_frame: 0, end_frame: 1440 },
      { segment_id: 'worker', start_frame: 1440, end_frame: 1500 },
    ] } });
  return h;
}

test('only versioned plans explain the narrative and segment purposes in writing and visual planning', async () => {
  const h = directedRecordingHarness();
  const panel = h.$('joint-plan-creative-steps');
  h.state.context.planningStep = 'writing';
  await h.load();
  assert.match(panel.textContent, /导演 · 全片叙事方案[\s\S]*跟踪同一张任务卡[\s\S]*理解任务的生命周期[\s\S]*用卡片交接/);
  assert.match(panel.textContent, /按播放顺序连读[\s\S]*本段作用 · 说明等待的原因\s*先排队。/);
  assert.match(panel.textContent, /本段作用 · 解释什么让队列前进\s*等到有空位。/);
  h.state.context.planningStep = 'visuals';
  h.panel.render();
  assert.match(panel.textContent, /逐镜核对[\s\S]*用卡片交接[\s\S]*接取任务 · 解释什么让队列前进/);
  assert.doesNotMatch(panel.textContent, /按播放顺序连读|先排队。/);
  delete h.op.staged.whole_film_direction;
  await h.load();
  assert.doesNotMatch(panel.textContent, /全片叙事方案|逐镜核对/);
  h.state.context.planningStep = 'writing';
  h.panel.render();
  assert.match(panel.textContent, /段落衔接[\s\S]*用卡片交接/);
  assert.doesNotMatch(panel.textContent, /全片叙事方案|本段作用|按播放顺序连读/);
  assert.deepEqual(posts(h), []);
});

test('the listening guide uses preview frames and segment identities, never assumes playback or approval', async () => {
  const h = directedRecordingHarness();
  const panel = h.$('joint-plan-recording');
  const { preview_url } = h.recording;
  h.op.staged.creative_steps[0].result.segments.reverse();
  delete h.recording.preview_url;
  await h.load();
  assert.match(panel.textContent, /当前没有可用的全片试听/);
  assert.doesNotMatch(panel.textContent, /00:00|全片叙事与段落时码/);
  h.recording.preview_url = preview_url;
  await h.load();
  assert.match(panel.textContent, /重音和情绪.*自动检测不能判断/);
  assert.match(panel.textContent, /00:00\.000–01:00\.000 · 第 1 段 · 任务入队\s*说明等待的原因/);
  assert.match(panel.textContent, /01:00\.000–01:02\.500 · 第 2 段 · 接取任务\s*解释什么让队列前进/);
  assert.doesNotMatch(panel.textContent, /已试听|听评通过|当前没有可用/);
  assert.equal(h.controls().filter(e => e.tagName === 'audio').length, 1);
  h.recording.preview_clock.segments[1].segment_id = 'replaced';
  await h.load();
  assert.doesNotMatch(panel.textContent, /全片叙事与段落时码/);
  h.recording.preview_clock.segments[1].segment_id = 'worker';
  h.recording.preview_url += 'stale';
  await h.load();
  assert.doesNotMatch(panel.textContent, /全片叙事与段落时码/);
  h.recording.preview_url = preview_url;
  Object.assign(h.recording.units[1], { grant_id: 'expired', grant_revoked: true });
  await h.load();
  assert.doesNotMatch(panel.textContent, /全片叙事与段落时码/);
  assert.deepEqual(posts(h), []);
});

test('a historical recording never borrows the latest director guide, even with matching segment IDs', async () => {
  const h = directedRecordingHarness();
  Object.assign(h.op, { status: 'completed', version_id: 'v2' });
  h.state.data.versions = [
    { ...version('v1', 1), staged: { recording_first: structuredClone(h.recording) } },
    { ...version('v2', 2), staged: { recording_first: h.recording } },
  ];
  await h.load();
  const panel = h.$('joint-plan-recording');
  assert.match(panel.textContent, /全片叙事与段落时码/);
  h.$('joint-plan-version').value = 'v1';
  await h.$('joint-plan-version').emit('change');
  assert.doesNotMatch(panel.textContent, /全片叙事与段落时码|用卡片交接|解释什么让队列前进/);
  assert.deepEqual(posts(h), []);
});

test('the version review shows its own saved direction only when the current step does not already show it', async () => {
  const h = directedRecordingHarness();
  h.state.context.planningStep = 'visuals';
  Object.assign(h.op, { status: 'completed', version_id: 'v2' });
  const plan = { ...h.op.staged.whole_film_direction, ...h.op.staged.creative_steps[0].result };
  h.state.data.versions = [
    { ...version('v1', 1), whole_film_direction: { ...plan, sha256: '1'.repeat(64), summary: '旧稿从空位讲起' } },
    { ...version('v2', 2), whole_film_direction: { ...plan, sha256: '2'.repeat(64) } },
  ];
  await h.load();
  const steps = h.$('joint-plan-creative-steps'), review = h.$('joint-plan-review');
  assert.match(steps.textContent, /导演 · 全片叙事方案/);
  assert.doesNotMatch(review.textContent, /导演 · 本版叙事方案/);
  h.$('joint-plan-version').value = 'v1';
  await h.$('joint-plan-version').emit('change');
  assert.doesNotMatch(steps.textContent, /导演 · 全片叙事方案/);
  assert.match(review.textContent, /导演 · 本版叙事方案[\s\S]*旧稿从空位讲起/);
  assert.doesNotMatch(review.textContent, /跟踪同一张任务卡/);
  assert.deepEqual(posts(h), []);
});

test('target +30 only warns beyond the allowance; maximum and 600 seconds are hard limits', async () => {
  for (const [mode, target, total, warning, allowed] of [
    ['target', 270, 300, false, true], ['target', 270, 300.04, true, true],
    ['target', 570, 600, false, true], ['target', 600, 600.04, false, false],
    ['maximum', 300, 300, false, true], ['maximum', 300, 300.04, false, false],
  ]) {
    const h = recordingHarness('awaiting_confirmation');
    Object.assign(h.recording, { duration_policy: { mode, seconds: target }, total_seconds: total,
      duration_check: { target_warning: warning, target_seconds: target } });
    h.recording.units[0].status = 'aligned';
    await h.load();
    const content = h.$('joint-plan-recording').textContent;
    assert.equal(content.includes('30 秒以上'), warning);
    assert.equal(content.includes('硬性上限'), !allowed);
    assert.equal(Boolean(h.action('confirm_timeline')), allowed);
    assert.deepEqual(posts(h), []);
  }
});

test('only the active audio digest can retry, import, re-record or confirm the timeline', async () => {
  const h = recordingHarness('alignment_required');
  const unit = h.recording.units[0];
  Object.assign(unit, { status: 'manual_required', audio_url: '/api/v1/candidates/unit-1/audio', duration_seconds: 7,
    warning: true });
  await h.load();
  assert.match(h.$('joint-plan-recording').textContent, /待人工处理.*估时 5 秒.*实录 7 秒/);
  assert.equal(h.controls().find(e => e.tagName === 'audio').src, unit.audio_url);
  assert.equal(h.action('confirm_timeline'), undefined);
  const retry = h.action('retry_alignment');
  await retry.emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'retry_alignment', expected_sha256: h.recording.sha256,
    recording_unit_id: 'unit-1' });
  const file = h.controls().find(e => e.type === 'file');
  file.files = [{ size: 2, text: async () => '[]' }];
  await file.emit('change');
  assert.equal(posts(h).length, 1);
  file.files = [{ size: 2, text: async () => '{"units":[]}' }];
  await file.emit('change');
  assert.deepEqual(posts(h)[1].options.body.alignment, { units: [] });
  assert.equal(posts(h)[1].options.body.action, 'import_alignment');
  await h.action('rerecord').emit('click');
  assert.equal(posts(h)[2].options.body.recording_unit_id, 'unit-1');
  Object.assign(h.recording, { status: 'duration_exceeded', sha256: 'b'.repeat(64), total_seconds: 7,
    duration_policy: { mode: 'maximum', seconds: 5 } });
  Object.assign(unit, { status: 'aligned', recording_unit_id: 'unit-2' });
  await h.load();
  await retry.emit('click');
  assert.equal(posts(h).length, 3);
  assert.equal(h.action('confirm_timeline'), undefined);
  h.recording.status = 'awaiting_confirmation';
  h.recording.sha256 = 'c'.repeat(64);
  h.recording.duration_policy.mode = 'target';
  await h.load();
  assert.match(h.$('joint-plan-recording').textContent, /差额 \+2 秒/);
  const submit = h.action('confirm_timeline');
  await submit.emit('click');
  assert.deepEqual(posts(h)[3].options.body, { action: 'confirm_timeline', expected_sha256: h.recording.sha256, await_visuals: true });
  h.state.context.readOnly = true;
  h.panel.render();
  await submit.emit('click');
  assert.equal(posts(h).length, 4);
});

test('segmentation blocks synthesis and returns notes to the appropriate writing job', async () => {
  const h = recordingHarness('needs_segmentation');
  await h.load();
  assert.equal(h.action('start'), undefined);
  assert.equal(h.action('rerecord'), undefined);
  const note = h.controls().find(e => e.tagName === 'textarea');
  note.value = '拆成两段';
  await note.emit('input');
  await h.action('revise_script').emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'revise_script', notes: ['拆成两段'],
    expected_sha256: h.recording.sha256 });
});

test('expired permission blocks timeline confirmation without hiding the saved recording', async () => {
  const h = recordingHarness('awaiting_confirmation');
  Object.assign(h.recording.units[0], { status: 'aligned', grant_id: 'grant', grant_expires_at: 1,
    audio_url: '/api/v1/other/recordings/old' });
  await h.load();
  assert.match(h.$('joint-plan-recording').textContent, /复用授权已过期/);
  assert.equal(h.action('confirm_timeline'), undefined);
  assert.equal(h.action('retry_alignment'), undefined);
  assert.ok(h.controls().some(e => e.tagName === 'audio'));
  assert.equal(posts(h).length, 0);
});

test('an expired reviewed take resumes only on explicit permission and can target one segment', async () => {
  const h = recordingHarness('awaiting_confirmation');
  h.op.status = 'timed_out';
  h.recording.units[0].status = 'aligned';
  await h.load();
  assert.equal(h.action('confirm_timeline'), undefined);
  Object.assign(h.op.staged, {recording_resume_available: true, recorded_revision_available: true});
  await h.load();
  assert.match(h.$('joint-plan-status-text').textContent, /配音确认已超时/);
  assert.ok(h.action('confirm_timeline'));
  assert.equal(h.action('rerecord'), undefined);
  const note = h.controls().find(e => e.tagName === 'textarea');
  note.value = '删掉片长说明';
  await note.emit('input');
  assert.ok(h.action('revise_narration').disabled);
  const target = h.controls().find(e => e.tagName === 'select' && e.textContent.includes('请选择要修改的段落'));
  target.value = 'queue';
  await target.emit('change');
  await h.action('revise_narration').emit('click');
  assert.deepEqual(posts(h)[0].options.body, {action: 'revise_narration', segment_id: 'queue',
    notes: ['删掉片长说明'], expected_sha256: h.recording.sha256});
});

test('queued revision restores writing progress and old timing cannot be confirmed', async () => {
  const h = recordingHarness('duration_exceeded');
  await h.load();
  const note = h.controls().find(e => e.tagName === 'textarea');
  note.value = '缩短第二段';
  await note.emit('input');
  await h.action('revise_narration').emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'revise_narration', notes: ['缩短第二段'],
    expected_sha256: h.recording.sha256 });
  h.op.status = 'queued';
  h.recording.status = 'writing';
  h.recording.sha256 = 'f'.repeat(64);
  await h.load();
  assert.equal(h.panel.recordingFirst(h.state.context.project).status, 'writing');
  assert.equal(h.$('joint-plan-recording').hidden, true);
  assert.equal(h.action('confirm_timeline'), undefined);
});

test('previous recordings are preview-only by default and require per-version consent', async () => {
  const h = recordingHarness();
  const unit = h.recording.units[0];
  unit.reuse_options = [{ source_unit_id: 'source', recording_version: 'old', duration_seconds: 4,
    audio_url: '/api/v1/joint-plan-operations/other/recordings/source' }];
  await h.load();
  assert.equal(h.controls().find(e => e.tagName === 'audio').src, unit.reuse_options[0].audio_url);
  const reuse = h.action('reuse');
  assert.ok(reuse.disabled);
  await reuse.emit('click');
  assert.equal(posts(h).length, 0);
  await h.action('start').emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'start', expected_sha256: h.recording.sha256,
    voice: 'one', speed: 1 });
  const consent = h.action('reuse').parentElement.children[0].children[0];
  assert.equal(consent.checked, false);
  consent.checked = true;
  await consent.emit('change');
  assert.equal(posts(h).length, 1);
  await h.action('reuse').emit('click');
  assert.deepEqual(posts(h)[1].options.body, { action: 'reuse', expected_sha256: h.recording.sha256,
    recording_unit_id: 'unit-1', source_unit_id: 'source' });
  assert.equal(h.action('reuse').disabled, true);
});

test('partial consent protects bound units and submits start without new voice settings', async () => {
  const h = recordingHarness();
  const unit = h.recording.units[0];
  h.recording.units.push({ ...unit, recording_unit_id: 'unit-2' });
  Object.assign(unit, { status: 'aligned', grant_id: 'grant', grant_expires_at: Date.now()/1000 + 120 });
  await h.load();
  assert.match(h.$('joint-plan-recording').textContent, /已授权复用 · 到期时间/);
  assert.match(h.$('joint-plan-recording').textContent, /预计录制 1 段/);
  for (const input of h.controls().filter(e => e.tagName === 'select' || e.type === 'number')) assert.ok(input.disabled);
  await h.action('start').emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'start', expected_sha256: h.recording.sha256 });
});

function shotHarness() {
  const fetches = [], clips = [], files = new WeakMap();
  class AudioContext {
    destination = {};
    state = 'suspended';
    async resume() { this.state = 'running'; }
    async close() { this.state = 'closed'; }
    async decodeAudioData(bytes) { return { duration: 5, url: files.get(bytes) }; }
    createBufferSource() {
      const context = this;
      return {
        context, stopped: false, connected: false,
        connect(destination) { this.connected = destination === context.destination; },
        start(...interval) {
          assert.ok(this.connected);
          assert.equal(context.state, 'running');
          this.interval = interval;
          clips.push(this);
        },
        stop() { this.stopped = true; },
        disconnect() { this.connected = false; },
      };
    }
  }
  const view = { AudioContext, AbortController, async fetch(url, { signal }) {
    fetches.push({ url, signal });
    const bytes = new ArrayBuffer(16);
    files.set(bytes, url);
    return { ok: true, arrayBuffer: async () => bytes };
  } };
  const h = recordingHarness('confirmed', view);
  h.state.context.planningStep = 'visuals';
  const [unit] = h.recording.units;
  Object.assign(unit, {
    status: 'confirmed', duration_seconds: 4, narration: '先排队，再出发。', warning: true,
    audio_sha256: 'a'.repeat(64), audio_url: '/api/v1/recordings/queue',
    anchors: [{ start: 1, end: 3, start_seconds: .625 }, { start: 5, end: 7, start_seconds: 2.75 }],
    narration_review: { source: { recording_unit_id: 'unit-1', audio_sha256: 'a'.repeat(64) },
      result: { mode: 'objective_only', skill_version: '0.1.2', objective: [] } },
  });
  const second = { segment_id: 'arrival', recording_unit_id: 'unit-2', status: 'confirmed',
    narration: '到啦。', duration_seconds: 2.5, audio_url: '/api/v1/recordings/arrival',
    anchors: [{ start: 0, end: 1, start_seconds: .5 }] };
  h.recording.units.push(second);
  h.recording.total_seconds = 6.5;
  const shots = [
    { shot_id: 'first', segment_id: 'queue', start_seconds: .25, end_seconds: 2,
      cue: { at_seconds: .625, start: 1, end: 3, excerpt: '排队' } },
    { shot_id: 'second', segment_id: 'queue', start_seconds: 2, end_seconds: 4,
      cue: { at_seconds: 2.75, start: 5, end: 7, excerpt: '出发' } },
    { shot_id: 'third', segment_id: 'arrival', start_seconds: .125, end_seconds: 2.25,
      cue: { at_seconds: .5, start: 0, end: 1, excerpt: '到' } },
  ];
  h.op.staged.creative_steps = [{ step: 'storyboard', status: 'confirmed',
    output_sha256: 'f'.repeat(64), result: { shots } }];
  const button = label => h.controls().find(el => el.tagName === 'button' && el.textContent === label);
  const picker = () => h.controls().find(el => el.tagName === 'select');
  const select = async index => {
    const input = picker();
    input.value = String(index);
    await input.emit('change');
  };
  return { ...h, shots, unit, second, button, view, fetches, clips, picker, select };
}

test('storyboard preview keeps the confirmed timeline compact and returns to full recording controls', async () => {
  const h = shotHarness();
  await h.load();
  const panel = h.$('joint-plan-recording');
  assert.match(panel.textContent, /分镜试听/);
  assert.match(panel.textContent, /时间轴已确认/);
  assert.doesNotMatch(panel.textContent, /估时偏差|旁白客观检测/);
  assert.ok(!h.controls().some(el => ['recording-unit', 'recording-word'].includes(el.className)));
  assert.ok(!h.controls().some(el => el.tagName === 'audio'));
  assert.deepEqual(h.fetches, []);
  await h.button('试听本镜').emit('click');
  assert.deepEqual(h.clips[0].interval, [0, .25, 1.75]);
  assert.ok(!h.controls().some(el => el.tagName === 'audio'));
  await h.button('返回配音与对齐').emit('click');
  assert.equal(h.state.context.planningStep, 'recording');
  assert.ok(h.clips[0].stopped);
  assert.equal(h.clips[0].connected, false);
  assert.equal(h.controls().filter(el => el.className === 'recording-unit').length, 2);
  assert.ok(h.controls().some(el => el.className === 'recording-word'));
  assert.match(panel.textContent, /估时偏差/);
  assert.match(panel.textContent, /旁白客观检测/);
  assert.deepEqual(posts(h), []);
});

test('storyboard preview honors each audio window, survives polling and never autoplays on shot changes', async () => {
  const h = shotHarness();
  await h.load();
  await h.select(1);
  assert.deepEqual(h.fetches, []);
  await h.button('从词点试听').emit('click');
  const [clip] = h.clips;
  assert.equal(clip.buffer.url, h.unit.audio_url);
  assert.deepEqual(clip.interval, [0, 2.75, 1.25]);
  h.panel.render();
  await h.load();
  assert.equal(h.picker().value, '1');
  assert.equal(h.clips.length, 1);
  assert.equal(clip.stopped, false);
  clip.onended();
  assert.equal(clip.connected, false);
  await h.button('试听本镜').emit('click');
  assert.deepEqual(h.clips[1].interval, [0, 2, 2]);
  await h.select(2);
  assert.ok(h.clips[1].stopped);
  assert.equal(h.clips.length, 2);
  await h.button('从词点试听').emit('click');
  assert.equal(h.clips[2].buffer.url, h.second.audio_url);
  assert.deepEqual(h.clips[2].interval, [0, .5, 1.75]);
  await h.button('停止试听').emit('click');
  assert.ok(h.clips[2].stopped);
  assert.equal(h.clips[2].connected, false);
  assert.deepEqual(h.state.errors, []);
  assert.deepEqual(posts(h), []);
});

test('switching shots cancels a pending download and ignores a response arriving after the new clip starts', async () => {
  const h = shotHarness();
  await h.load();
  const fetch = h.view.fetch;
  let release;
  const waiting = new Promise(resolve => { release = resolve; });
  h.view.fetch = async (url, options) => {
    const response = await fetch(url, options);
    // Simulate a late response even when the client already aborted it.
    if (url === h.unit.audio_url) await waiting;
    return response;
  };
  const pending = h.button('试听本镜').emit('click');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.fetches[0].url, h.unit.audio_url);
  await h.select(2);
  assert.ok(h.fetches[0].signal.aborted);
  await h.button('试听本镜').emit('click');
  release();
  await pending;
  assert.equal(h.clips.length, 1);
  assert.equal(h.clips[0].buffer.url, h.second.audio_url);
  assert.deepEqual(h.clips[0].interval, [0, .125, 2.125]);
  assert.equal(h.clips[0].stopped, false);
  assert.deepEqual(h.state.errors, []);
  assert.deepEqual(posts(h), []);
});

test('storyboard preview uses the selected version’s own mapping and audio, even with matching shot IDs', async () => {
  const h = shotHarness();
  Object.assign(h.op, { status: 'completed', version_id: 'v2' });
  const old = structuredClone(h.recording);
  old.sha256 = 'e'.repeat(64);
  old.units[0].audio_url = '/api/v1/recordings/earlier';
  h.state.data.versions = [
    { ...version('v1', 1), staged: { recording_first: old }, staged_adaptation: { mapping: {
      status: 'ready', storyboard_shots: [{ ...h.shots[0], start_seconds: .375 }] } } },
    { ...version('v2', 2), staged: { recording_first: h.recording } },
  ];
  await h.load();
  await h.button('试听本镜').emit('click');
  assert.deepEqual(h.clips[0].interval, [0, .25, 1.75]);
  assert.equal(h.clips[0].buffer.url, h.unit.audio_url);
  h.$('joint-plan-version').value = 'v1';
  await h.$('joint-plan-version').emit('change');
  assert.ok(h.clips[0].stopped);
  assert.equal(h.clips.length, 1);
  await h.button('试听本镜').emit('click');
  assert.equal(h.clips[1].buffer.url, old.units[0].audio_url);
  assert.deepEqual(h.clips[1].interval, [0, .375, 1.625]);
  h.$('joint-plan-version').value = 'v2';
  await h.$('joint-plan-version').emit('change');
  assert.ok(h.clips[1].stopped);
  await h.button('试听本镜').emit('click');
  assert.equal(h.clips[2].buffer.url, h.unit.audio_url);
  assert.deepEqual(posts(h), []);
});

test('storyboard preview excludes a right-edge cue even when it is a real word onset', async () => {
  const h = shotHarness();
  h.shots[0].end_seconds = h.shots[0].cue.at_seconds;
  await h.load();
  const cue = h.button('从词点试听');
  assert.ok(!cue || cue.disabled || cue.hidden);
  await h.button('试听本镜').emit('click');
  assert.deepEqual(h.clips[0].interval, [0, .25, .375]);
});

test('storyboard preview cannot borrow a neighboring segment when the bound recording is unavailable', async () => {
  for (const change of [h => { h.shots[0].segment_id = 'missing'; },
    h => { delete h.unit.duration_seconds; }, h => { h.unit.duration_seconds = 0; }]) {
    const h = shotHarness();
    h.shots.splice(1);
    change(h);
    await h.load();
    for (const label of ['试听本镜', '从词点试听']) {
      const action = h.button(label);
      assert.ok(!action || action.disabled || action.hidden);
    }
    assert.ok(!h.controls().some(el => el.tagName === 'audio'));
    assert.deepEqual(h.fetches, []);
    assert.deepEqual(posts(h), []);
  }
});

test('confirmed reuse can be revoked only via the linked live operation and never replaces its audio', async () => {
  const h = recordingHarness('confirmed');
  const unit = h.recording.units[0];
  const saved = '/api/v1/joint-plan-operations/other/recordings/source';
  Object.assign(unit, { status: 'confirmed', grant_id: 'grant', grant_expires_at: Date.now()/1000 + 120, audio_url: saved });
  Object.assign(h.op, { status: 'completed', version_id: 'v1' });
  h.state.data.versions = [{ ...version(), staged: { recording_first: structuredClone(h.recording) } }];
  h.state.context.planningStep = 'visuals';
  await h.load();
  const revoke = h.action('revoke');
  assert.ok(revoke.disabled);
  await revoke.emit('click');
  assert.equal(posts(h).length, 0);
  const consent = revoke.parentElement.children[0].children[0];
  consent.checked = true;
  await consent.emit('change');
  await revoke.emit('click');
  assert.deepEqual(posts(h)[0].options.body, { action: 'revoke', expected_sha256: h.recording.sha256,
    recording_unit_id: 'unit-1' });
  unit.grant_revoked = true;
  h.recording.sha256 = 'e'.repeat(64);
  await h.load();
  assert.match(h.$('joint-plan-recording').textContent, /授权已撤销/);
  assert.equal(h.action('revoke'), undefined);
  assert.equal(h.controls().find(e => e.tagName === 'audio').src, saved);
  assert.ok(h.$('confirm-joint-plan-adoption').disabled);
  assert.equal(h.panel.adoptedGrantBlocked({ ...h.state.context.project, joint_plan: { version_id: 'v1' } }), true);
  h.state.context.readOnly = true;
  h.state.data.operation = null;
  await h.load();
  assert.match(h.$('joint-plan-recording').textContent, /到期时间/);
  assert.equal(h.action('revoke'), undefined);
  await revoke.emit('click');
  assert.equal(posts(h).length, 1);
});

test('candidate playback seeks exact Unicode onsets, pauses peer audio and survives unchanged polling', async () => {
  const h = recordingHarness('awaiting_confirmation');
  const unit = h.recording.units[0];
  Object.assign(unit, { status: 'aligned', narration: '𠮷，排队。', duration_seconds: 5,
    audio_url: '/api/v1/unit-1/audio', anchors: [
      { start: 0, end: 1, start_seconds: 0.4 }, { start: 2, end: 4, start_seconds: 2.125 },
    ] });
  h.recording.units.push({ ...unit, recording_unit_id: 'unit-2', audio_url: '/api/v1/unit-2/audio',
    anchors: [{ start: 0, end: 7, start_seconds: 0 }] });
  await h.load();
  const [first, second] = h.controls().filter(e => e.tagName === 'audio');
  const words = h.controls().filter(e => e.className === 'recording-word');
  assert.deepEqual(words.map(e => e.textContent), ['𠮷', '排队']);
  let plays = 0, pauses = 0;
  first.play = async () => { plays++; await first.emit('play'); };
  second.pause = () => { pauses++; };
  await words[1].emit('click');
  assert.equal(first.currentTime, 2.125);
  assert.equal(plays, 1);
  assert.equal(pauses, 1);
  assert.ok(words[1].classes.has('audio-word-current'));
  first.currentTime = .7;
  await first.emit('timeupdate');
  assert.ok(words[0].classes.has('audio-word-current'));
  assert.ok(!words[1].classes.has('audio-word-current'));
  await h.load();
  assert.ok(h.controls().includes(first));
  h.state.context.project = project('replacement');
  h.panel.render();
  assert.equal(pauses, 2);
  await words[1].emit('click');
  assert.equal(plays, 1);
  assert.equal(posts(h).length, 0);
});

test('eligible staged candidates offer a restart step and stable scope for refinements', async () => {
  const h = harness(), candidate = h.state.data.versions[0];
  await h.load();
  assert.equal(h.$('joint-plan-refinement-scope').hidden, true);
  candidate.staged_revision_available = true;
  candidate.staged_adaptation = { mapping: { scenes: [
    { segment_id: 'queue', scene_segment_id: 'task-enters', shot_ids: ['enter-queue'] },
    { segment_id: 'queue', scene_segment_id: 'worker-takes', shot_ids: ['leave-queue'] },
  ] } };
  h.state.transport = (path, options) => options.method === 'POST'
    ? { id: 'scoped-child', status: 'queued' } : structuredClone(h.state.data);
  await h.load();
  const scope = h.$('joint-plan-refinement-scope');
  const restart = h.$('joint-plan-refinement-restart');
  const target = h.$('joint-plan-refinement-target');
  assert.equal(scope.hidden, false);
  assert.deepEqual(target.children.map(option => option.value), ['', 'segment:queue']);
  restart.value = 'technical';
  await restart.emit('change');
  assert.deepEqual(target.children.map(option => option.value),
    ['', 'segment:queue', 'shot:enter-queue', 'shot:leave-queue']);
  target.value = 'shot:leave-queue';
  await target.emit('change');
  await h.$('joint-plan-refinement-add').emit('click');
  const field = h.$('joint-plan-refinement-notes').children[0].children[0].children[0];
  field.value = '用原场景的文字图层。';
  await field.emit('input');
  await h.$('joint-plan-refinement').emit('submit');
  const request = posts(h)[0].options.body;
  assert.deepEqual(request.refinement, { version_id: candidate.id, notes: ['用原场景的文字图层。'] });
  assert.deepEqual(request.staged_revision, { restart_step: 'technical', shot_id: 'leave-queue' });
});

test('segment restructuring submits only when explicitly enabled for storyboard segment', async () => {
  for (const enabled of [false, true]) {
    const h = harness(), candidate = h.state.data.versions[0];
    candidate.staged_revision_available = true;
    candidate.segment_restructure_available = true;
    candidate.staged_adaptation = { mapping: { scenes: [
      { segment_id: 'queue', scene_segment_id: 'task-enters', shot_ids: ['enter-queue'] },
    ] } };
    h.state.transport = (path, options) => options.method === 'POST'
      ? { id: 'child', status: 'queued' } : structuredClone(h.state.data);
    await h.load();
    const restart = h.$('joint-plan-refinement-restart'), target = h.$('joint-plan-refinement-target');
    restart.value = 'storyboard'; await restart.emit('change');
    target.value = 'segment:queue'; await target.emit('change');
    const toggle = h.$('joint-plan-restructure-segment');
    assert.equal(toggle.disabled, false);
    toggle.checked = enabled;
    await h.$('joint-plan-refinement-add').emit('click');
    const field = h.$('joint-plan-refinement-notes').children[0].children[0].children[0];
    field.value = '调整本段'; await field.emit('input');
    await h.$('joint-plan-refinement').emit('submit');
    assert.deepEqual(posts(h)[0].options.body.staged_revision,
      { restart_step: 'storyboard', segment_id: 'queue', ...(enabled ? { restructure_segment: true } : {}) });
  }
});

test('independent creative review confirms the current digest and revises a selected shot', async () => {
  const h = harness();
  const script = { step: 'script', status: 'validated', output_sha256: 'a'.repeat(64),
    result: { summary: '先提出问题', understanding_goal: '理解队列', visual_style: '扁平图形',
      continuity: '同一张卡片', segments: [{ segment_id: 'queue', title: '任务入队',
        understanding: '理解等待过程', key_points: ['先入队'], source_quotes: ['原始总文稿'] }] } };
  const narration = { step: 'narration', status: 'confirmed', output_sha256: 'b'.repeat(64),
    result: { segments: [{ segment_id: 'queue', narration: '任务先加入队列。', duration_seconds: 5 }] } };
  const storyboard = { step: 'storyboard', status: 'validated', output_sha256: 'c'.repeat(64),
    result: { shots: [{ shot_id: 'queue-closeup', segment_id: 'queue',
      visual_description: '<卡片进入队列>', visual_steps: ['卡片停在队尾'], cue: { excerpt: '任务先加入队列。' } }] } };
  const operation = { id: 'op-1', status: 'running',
    staged: { mode: 'independent', phase: 'script', awaiting_step: 'script', creative_steps: [script] } };
  h.state.data.operation = operation;
  h.state.transport = (path, options) => {
    if (options.method === 'POST') {
      if (options.body.action === 'confirm') {
        operation.staged = { mode: 'independent', phase: 'storyboard', awaiting_step: 'storyboard',
          creative_steps: [{ ...script, status: 'confirmed' }, narration, storyboard] };
      } else {
        operation.staged = { mode: 'independent', phase: 'storyboard',
          creative_steps: [{ ...script, status: 'confirmed' }, narration, { step: 'storyboard', status: 'running' }] };
      }
      return structuredClone(operation);
    }
    return structuredClone(h.state.data);
  };
  await h.load();
  const panel = h.$('joint-plan-creative-steps');
  assert.equal(panel.hidden, false);
  assert.equal(h.$('generate-joint-plan').disabled, true);
  assert.match(h.$('joint-plan-status-text').textContent, /剧本待确认/);
  assert.match(panel.textContent, /任务入队/);
  assert.match(panel.textContent, /技术策划 · 待开始/);
  assert.equal(panel.children[0].open, true);
  const confirm = panel.children[0].children.find(child => child.textContent === '确认并继续');
  await confirm.emit('click');
  await confirm.emit('click');
  assert.deepEqual(posts(h).map(row => [row.path, row.options.body]), [
    ['/api/v1/joint-plan-operations/op-1/creative-step/script',
      { expected_output_sha256: script.output_sha256, action: 'confirm' }],
  ]);
  assert.match(panel.textContent, /剧本 · 已确认/);
  assert.match(panel.textContent, /旁白稿 · 已确认/);
  const shotCard = panel.children[2];
  assert.equal(shotCard.open, true);
  assert.match(shotCard.textContent, /<卡片进入队列>/);
  const form = shotCard.children.at(-1).children[1];
  const [select, note] = form.children.slice(0, 2).map(label => label.children[0]);
  select.value = 'shot:queue-closeup';
  await select.emit('change');
  note.value = '  卡片在队尾停留一秒。  ';
  await note.emit('input');
  await form.emit('submit');
  assert.deepEqual(posts(h).at(-1), {
    path: '/api/v1/joint-plan-operations/op-1/creative-step/storyboard',
    options: { method: 'POST', body: { expected_output_sha256: storyboard.output_sha256,
      action: 'revise', notes: ['卡片在队尾停留一秒。'], shot_id: 'queue-closeup' } },
  });
  assert.match(panel.textContent, /创意分镜 · 正在生成/);
  assert.doesNotMatch(panel.children[2].textContent, /确认并继续/);
});

test('the four planning steps stay visible from start through technical planning', async () => {
  const h = harness();
  h.state.context.stagedPlanning = true;
  h.state.data = response([]);
  const panel = h.$('joint-plan-creative-steps');
  await h.load();
  assert.deepEqual(panel.children.map(row => row.textContent), [
    '剧本 · 待开始', '旁白稿 · 待开始', '创意分镜 · 待开始', '技术策划 · 待开始',
  ]);

  h.state.data.operation = { id: 'op-1', status: 'running', staged: { phase: 'creative' } };
  await h.load();
  assert.match(panel.textContent, /创意分镜 · 随创作作业执行/);

  h.state.data.operation.staged = { phase: 'technical', creative_result_sha256: 'a'.repeat(64) };
  await h.load();
  assert.deepEqual(panel.children.map(row => row.textContent), [
    '剧本 · 已完成', '旁白稿 · 已完成', '创意分镜 · 已完成', '技术策划 · 正在生成',
  ]);

  Object.assign(h.state.data.operation, { status: 'completed', version_id: 'v1' });
  await h.load();
  assert.match(panel.textContent, /技术策划 · 已完成/);
});

test('silent storyboard review shows visual frames and skips narration', async () => {
  const h = harness();
  h.state.context.project.workflow_brief_audio_mode = 'silent';
  h.state.data = response([], { id: 'op-1', status: 'running', staged: {
    mode: 'independent', phase: 'storyboard', awaiting_step: 'storyboard', creative_steps: [
      { step: 'narration', status: 'skipped', result: { status: 'skipped', reason: 'silent_brief' } },
      { step: 'storyboard', status: 'validated', output_sha256: 'c'.repeat(64), result: { shots: [{
        shot_id: 'seed', segment_id: 'garden', visual_description: '叶片展开',
        visual_beats: [{ id: 'leaves', description: '两片叶子向外伸展', start_frame: 0, end_frame: 24 }],
        cues: [{ id: 'open', beat_id: 'leaves', frame: 12 }],
      }] } },
    ],
  } });
  await h.load();
  const steps = h.$('joint-plan-creative-steps').textContent;
  assert.match(steps, /旁白稿 · 按需求跳过/);
  assert.match(steps, /两片叶子向外伸展 · 第 0 至 23 帧 · 提示帧 12/);
  assert.doesNotMatch(steps, /旁白提示点/);
});

test('fact confirmation shows source locations and all production scenes mapped to the script segment', async () => {
  const h = harness(), candidate = h.state.data.versions[0];
  const [first, second] = candidate.result.scenes;
  candidate.result.scenes.push({ ...second, segment_id: 'unrelated', title: '其他段落' });
  h.state.context.project.scenes = [{ id: 'source-queue', title: '原始队列镜头' }];
  candidate.adoptable = false;
  candidate.staged_adaptation = { draft_sha256: 'b'.repeat(64), mapping: { status: 'ready', scenes: [
    { scene_segment_id: first.segment_id, segment_id: 'queue' },
    { scene_segment_id: second.segment_id, segment_id: 'queue' },
    { scene_segment_id: 'unrelated', segment_id: 'other' },
  ] } };
  candidate.fact_review = { status: 'pending', review_sha256: 'c'.repeat(64), facts: [
    { id: 'fact-1', segment_id: 'queue', quote: '原始总文稿', sources: [
      { kind: 'project_script', start: 0, end: 5 },
      { kind: 'source_scene_narration', scene_id: 'source-queue', start: 3, end: 8 },
    ] },
  ] };
  h.state.data.project_revision = 2;
  h.state.refreshAction = () => { h.state.context.project.revision = 2; };
  await h.load();
  assert.equal(h.state.refreshes, 1);
  const panel = h.$('joint-plan-review').children.find(element => element.children[0]?.textContent === '待人工确认的事实');
  const form = panel.children[1];
  const [label, details] = form.children[0].children;
  assert.equal(label.children[1].textContent, '原始总文稿');
  assert.equal(details.tagName, 'details');
  assert.equal(Boolean(details.open), false);
  assert.match(details.textContent, /项目原稿 · 字符 1–5/);
  assert.match(details.textContent, /原场景旁白 · 原始队列镜头 · 字符 4–8/);
  assert.match(details.textContent, /任务进入\n旁白\n<script>不要执行<\/script>/);
  assert.match(details.textContent, /执行器接走\n旁白\n再由空闲执行器取走任务/);
  assert.match(details.textContent, /画面\n执行器从队头接走同一个任务/);
  assert.match(details.textContent, /表达方式\n运动揭示对象关系/);
  assert.doesNotMatch(details.textContent, /其他段落/);
  label.children[0].checked = true;
  await form.emit('submit');
  assert.deepEqual(posts(h).map(call => [call.path, call.options.body.expected_revision, call.options.body.fact_ids]), [
    ['/api/v1/projects/p1/joint-plan/v1/confirm-facts', 2, ['fact-1']],
  ]);
});

test('WikiSkill usage shows located planner uses before references and keeps manual registration collapsed', async () => {
  const h = harness(), candidate = h.state.data.versions[0];
  candidate.offered_narrative_wikiskills = [
    { id: 'script-a', library: 'script', title: '先观察再解释' },
    { id: 'script-b', library: 'script', title: '纵向叙事构图' },
  ];
  candidate.whole_script_references = { release_sequence: 5, cases: [
    { analysis_id: 'whole-a', source_id: 'a'.repeat(32), source_title: '计算过程案例' },
  ] };
  candidate.result.narrative_wikiskill_uses = [
    { id: 'script-a', library: 'script', segment_id: 'task-enters',
      excerpt: '不要执行', reason: '先让观众观察，再交代解释。' },
  ];
  h.state.transport = (path) => path.endsWith('/wikiskill-usage') ? { records: [] } : structuredClone(h.state.data);
  await h.load();
  const panel = h.$('joint-plan-wikiskill-usage');
  panel.open = true;
  await panel.emit('toggle');
  const content = h.$('joint-plan-wikiskill-usage-content');
  const planned = content.children[1].textContent;
  assert.match(planned, /先观察再解释/);
  assert.match(planned, /任务进入/);
  assert.match(planned, /先让观众观察，再交代解释/);
  assert.equal(planned.includes('纵向叙事构图'), false);
  const [references, registration] = content.children.slice(-2);
  assert.match(references.textContent, /本次策划收到的 WikiSkill 参考/);
  assert.match(references.textContent, /纵向叙事构图/);
  assert.match(references.textContent, /计算过程案例/);
  assert.equal(registration.children[0].textContent, '手动登记采用');
  assert.equal(Boolean(registration.open), false);
  assert.equal(registration.hidden, false);
  const drafts = registration.children[1];
  const add = registration.children.find(child => child.textContent === '+ 添加一条采用记录');
  assert.equal(drafts.children.length, 0);
  await add.emit('click');
  await add.emit('click');
  const [first, second] = drafts.children;
  assert.equal(first['aria-label'], '采用记录草稿');
  assert.equal(Boolean(first.children[1].open), false);
  const discard = first.children.find(child => child.children.some(button => button.textContent === '移除草稿'));
  await discard.children[1].emit('click');
  assert.deepEqual(drafts.children, [second]);
  assert.equal(posts(h).length, 0);
});

test('WikiSkill usage shows staged evidence with the creative step, source and location', async () => {
  const h = harness(), candidate = h.state.data.versions[0];
  candidate.staged_wikiskill_uses = [
    { id: 'whole-a', step: 'script', library: 'whole_script', segment_id: 'task-enters',
      title: '计算过程案例', excerpt: '先让任务进入队列。', reason: '先交代任务从哪里来。', source_sha256: 'a'.repeat(64) },
    { id: 'narration-a', step: 'narration', library: 'sound_narration', segment_id: 'task-enters',
      title: '在关键句前留白', excerpt: '<先停一拍>', reason: '让观众听清进入队列这个动作。', source_sha256: 'b'.repeat(64) },
    { id: 'effects-a', step: 'storyboard', library: 'sound_effects', segment_id: 'worker-takes',
      title: '动作落点提示音', excerpt: '执行器接走任务。', reason: '将提示音对齐到任务离开队列。', source_sha256: 'c'.repeat(64) },
  ];
  h.state.transport = (path) => path.endsWith('/wikiskill-usage') ? { records: [] } : structuredClone(h.state.data);
  await h.load();
  const panel = h.$('joint-plan-wikiskill-usage');
  panel.open = true;
  await panel.emit('toggle');
  const content = h.$('joint-plan-wikiskill-usage-content');
  const rows = content.children[1].children;
  assert.equal(rows.length, 3);
  assert.match(rows[0].textContent, /剧本 · 整剧本案例 · 计算过程案例\n段落 1 · 任务进入/);
  assert.match(rows[1].textContent, /旁白稿 · 旁白技法 · 在关键句前留白\n段落 1 · 任务进入/);
  assert.equal(rows[1].children[2].tagName, 'blockquote');
  assert.equal(rows[1].children[2].textContent, '<先停一拍>');
  assert.match(rows[2].textContent, /创意分镜 · 音效技法 · 动作落点提示音\n镜头 2 · 执行器接走/);
  assert.match(rows[2].textContent, /将提示音对齐到任务离开队列/);
  assert.equal(content.children.at(-1).hidden, true);
});

test('a mismatched rendering plan cannot be adopted and replanning chooses per shot',async()=>{
  const h=harness(),chosen=h.state.data.versions[0];
  chosen.result.rendering_intent={engine:'html-svg'};
  chosen.rendering_admission={compatible:false,missing_features:['form'],compatible_engines:['three'],audio_modes:[]};
  h.state.data.rendering_capabilities={
    available_engines:['html-svg','three'],
    routes:[{engine:'three',route:'hyperframes-film',features:['form','scale'],audio_modes:['narration','silent']}],
  };
  h.state.transport=(path,options)=>options.method==='POST' ? {id:'new-plan',status:'queued'} : structuredClone(h.state.data);
  await h.load();
  const admission=h.$('joint-plan-rendering-admission');
  assert.equal(admission.hidden,false);
  assert.match(admission.textContent,/缺少立体形态/);
  assert.equal(h.$('adopt-joint-plan').disabled,true);
  assert.match(admission.textContent, /按镜头匹配可用能力/);
  assert.doesNotMatch(html, /id="joint-plan-rendering-engine"/);
  assert.equal(posts(h).length,0);
  await h.panel.generate();
  assert.equal(posts(h).length,1);
  assert.equal(Object.hasOwn(posts(h)[0].options.body, 'rendering_engine'), false);
  assert.equal(chosen.result.rendering_intent.engine,'html-svg');
});

test('auto planning keeps each shot selection in a collapsed disclosure', async () => {
  const h = harness();
  const [first, second] = h.state.data.versions[0].result.scenes;
  first.rendering_choices = { preferred_engine: 'three', options: [{engine: 'three'}, {engine: 'canvas'}] };
  first.expression = '用立体几何表现遮挡，Canvas 补充表面纹理';
  second.rendering_choices = { preferred_engine: 'html-svg', options: [{engine: 'html-svg'}] };
  await h.load();
  const shots = h.$('joint-plan-review').children.filter(row => row.className === 'explanation-scene');
  const selections = shots.map(shot => shot.children[1].children.at(-1));
  assert.deepEqual(selections.map(row => [row.tagName, row.children[0].textContent, Boolean(row.open)]),
    [['details', '制作选型', false], ['details', '制作选型', false]]);
  assert.match(selections[0].textContent, /绘制引擎\nThree\.js\n备选引擎\nCanvas\n画面技法与选型理由\n用立体几何表现遮挡/);
  assert.match(selections[1].textContent, /绘制引擎\nHTML \/ SVG/);
  assert.doesNotMatch(h.$('joint-plan-review').textContent, /首选主引擎/);
  assert.equal(Object.hasOwn(createJointPlanRequest(project(), jointPlanDraft()).body, 'rendering_engine'), false);
});

test('refinement submits ordered notes against the selected version and opens the new candidate', async () => {
  const h = harness();
  const original = version('v1', 1), other = version('v2', 2);
  h.state.data = response([original, other]);
  await h.load();
  const picker = h.$('joint-plan-version');
  picker.value = original.id;
  await picker.emit('change');
  const add = h.$('joint-plan-refinement-add'), submit = h.$('joint-plan-refinement-submit');
  const list = h.$('joint-plan-refinement-notes');
  const first = '开场让观众先看到两个相反的答案';
  const second = '把最后一镜缩短到 15 秒';
  for (const [index, note] of [first, second].entries()) {
    await add.emit('click');
    const input = list.children[index].children[0].children[0];
    input.value = note;
    await input.emit('input');
  }
  await add.emit('click');
  assert.equal(list.children.length, 3);
  await list.children[2].children[1].emit('click');
  assert.equal(list.children.length, 2);
  assert.equal(posts(h).length, 0);

  picker.value = other.id;
  await picker.emit('change');
  assert.equal(list.children.length, 0);
  picker.value = original.id;
  await picker.emit('change');
  assert.equal(list.children[1].children[0].children[0].value, second);
  const refinement = { version_id: original.id, notes: [first, second] };
  const queued = { id: 'refine-op', status: 'queued', refinement };
  h.state.transport = (path, options) => options.method === 'POST' ? queued : structuredClone(h.state.data);
  assert.equal(submit.disabled, false);
  await h.$('joint-plan-refinement').emit('submit');
  assert.deepEqual(posts(h).map(call => call.options.body.refinement), [refinement]);
  assert.equal(submit.disabled, true);
  assert.match(h.$('joint-plan-status-text').textContent, /方案微调/);

  const revised = { ...version('v3', 3), refinement };
  h.state.data = response([original, other, revised], { ...queued, status: 'completed', version_id: revised.id });
  await h.load();
  assert.equal(picker.value, revised.id);
  assert.match(h.$('joint-plan-review').textContent, /本版收到的微调意见/);
  assert.match(h.$('joint-plan-review').textContent, /把最后一镜缩短到 15 秒/);
  assert.equal(list.children.length, 0);
  h.state.context.readOnly = true;
  h.panel.render();
  assert.equal(h.$('joint-plan-refinement').hidden, true);
});

test('a frozen proposal displays only the admitted engine as usable', async () => {
  const h = harness(), selected = h.state.data.versions[0];
  const [first] = selected.result.scenes;
  first.rendering_choices = { preferred_engine: 'canvas', options: [{engine: 'canvas'}, {engine: 'three'}] };
  selected.rendering_admission = { compatible: true, scene_choices: {
    [first.segment_id]: { preferred_engine: 'three', options: [{engine: 'three'}] },
  } };
  await h.load();
  const review = h.$('joint-plan-review').textContent;
  assert.match(review, /绘制引擎\nThree\.js\n暂不可用的引擎\nCanvas/);
  assert.doesNotMatch(review, /备选引擎/);
  assert.equal(first.rendering_choices.preferred_engine, 'canvas');
});

test('advanced release selection is made once at planning and never publishes or starts media', async () => {
  const h = harness();
  h.state.data.versions[0].library_binding = { release_id: 'release-1', release_sequence: 1 };
  h.state.data.planning_narrative_releases = {
    script: {id: 'script-5', sequence: 5, technique_count: 121, whole_script_count: 2},
    storyboard: {id: 'storyboard-4', sequence: 4, technique_count: 79, whole_script_count: 0},
  };
  h.state.transport = (path, options) => path === '/api/v1/wikiskill/releases'
    ? { active_release_id: 'release-2', releases: [
      { id: 'release-2', sequence: 2, summary: 'Current knowledge' },
      { id: 'release-1', sequence: 1, summary: 'Earlier knowledge' }] }
    : options.method === 'POST' ? { id: 'operation', status: 'queued' } : structuredClone(h.state.data);
  await h.load();
  assert.equal(h.state.calls.some(call => call.path === '/api/v1/wikiskill/releases'), false);
  assert.match(h.$('joint-plan-review').textContent, /固定使用动效 WikiSkill V1/);
  assert.equal(h.$('joint-plan-script-release').textContent, '当前发布版 V5 · 121 条技法 · 2 部整剧本案例');
  assert.equal(h.$('joint-plan-storyboard-release').textContent, '当前发布版 V4 · 79 条技法');
  h.$('joint-plan-library-options').open = true;
  await h.$('joint-plan-library-options').emit('toggle');
  assert.equal(posts(h).length, 0);
  assert.equal(h.$('joint-plan-library-release').children.length, 3);
  h.$('joint-plan-library-release').value = 'release-1';
  await h.$('joint-plan-library-release').emit('change');
  await h.panel.generate();
  assert.equal(posts(h).length, 1);
  assert.equal(posts(h)[0].options.body.library_release_id, 'release-1');
  assert.match(posts(h)[0].path, /joint-plan$/);
  const defaultIntent = createJointPlanRequest(project(), jointPlanDraft());
  assert.equal(Object.hasOwn(defaultIntent.body, 'library_release_id'), false);
});

test('readable case receipts follow the latest operation or its displayed version', async () => {
  const h = harness(), sourceId = 'b'.repeat(32);
  const references = { release_sequence: 5, cases: [
    { source_id: sourceId, source_title: '用同一问题贯穿全片', matched_goals: ['首尾呼应'] },
  ] };
  h.state.data.operation = { id: 'op-1', status: 'failed', whole_script_references: references };
  await h.load();
  const operationCases = h.$('joint-plan-operation-script-cases');
  assert.equal(operationCases.hidden, false);
  assert.match(operationCases.textContent, /最近一次任务已提供 1 部整剧本案例 · 剧本 WikiSkill V5/);
  const link = operationCases.children[0].children[1].children[0].children[0];
  assert.equal(link.href, '/dev/scripts/?view=sources&id=' + sourceId);
  assert.match(operationCases.textContent, /匹配目标 · 首尾呼应/);
  assert.doesNotMatch(h.$('joint-plan-review').textContent, /整剧本案例/);

  const [proposal] = h.state.data.versions;
  proposal.whole_script_references = references;
  h.state.data.operation = { ...h.state.data.operation, status: 'completed', version_id: proposal.id };
  await h.load();
  assert.equal(operationCases.hidden, true);
  assert.match(h.$('joint-plan-review').textContent, /本方案已提供 1 部整剧本案例 · 剧本 WikiSkill V5/);
});

test('WikiSkill is on for each new planning draft and explicit off never carries a release selection', async () => {
  assert.equal(jointPlanDraft().use_wikiskill, true);
  const disabled = createJointPlanRequest(project(), { ...jointPlanDraft(), use_wikiskill: false });
  assert.equal(disabled.body.use_wikiskill, false);
  assert.equal(Object.hasOwn(disabled.body, 'library_release_id'), false);
  assert.throws(() => createJointPlanRequest(project(), { ...jointPlanDraft(), use_wikiskill: 'false' }), /WikiSkill/);
  assert.throws(() => createJointPlanRequest(project(), { ...jointPlanDraft(), use_wikiskill: false, library_release_id: 'release-1' }), /不能同时指定/);
  const h = harness();
  h.state.transport = (path, options) => path === '/api/v1/wikiskill/releases'
    ? { active_release_id: 'release-1', releases: [{ id: 'release-1', sequence: 1 }] }
    : options.method === 'POST' ? { id: 'operation', status: 'queued' } : structuredClone(h.state.data);
  await h.load();
  assert.equal(h.$('joint-plan-use-wikiskill').checked, true);
  h.$('joint-plan-library-options').open = true; await h.$('joint-plan-library-options').emit('toggle');
  h.$('joint-plan-library-release').value = 'release-1'; await h.$('joint-plan-library-release').emit('change');
  h.$('joint-plan-use-wikiskill').checked = false; await h.$('joint-plan-use-wikiskill').emit('change');
  assert.equal(h.$('joint-plan-library-release').value, '');
  assert.equal(h.$('joint-plan-library-release').disabled, true);
  assert.equal(h.$('joint-plan-library-release').children[0].textContent, '本次关闭');
  assert.equal(h.$('joint-plan-script-release').textContent, '本次关闭');
  assert.equal(h.$('joint-plan-storyboard-release').textContent, '本次关闭');
  assert.match(h.$('joint-plan-library-note').textContent, /平台工具和 HyperFrames 运行规范仍提供/);
  await h.load(); assert.equal(h.$('joint-plan-use-wikiskill').checked, false, 'polling preserves the explicit choice');
  await h.panel.generate();
  assert.equal(posts(h).length, 1);
  assert.equal(posts(h)[0].options.body.use_wikiskill, false);
  assert.equal(Object.hasOwn(posts(h)[0].options.body, 'library_release_id'), false);
});

test('disabled knowledge can plan despite catalogue failure and adopted versions keep their actual immutable choice', async () => {
  const h = harness();
  h.state.data.versions[0].library_binding = { use_wikiskill: false, release_id: null };
  h.state.transport = (path, options) => {
    if (path === '/api/v1/wikiskill/releases') throw Error('catalogue unavailable');
    return options.method === 'POST' ? { id: 'operation', status: 'queued' } : structuredClone(h.state.data);
  };
  await h.load();
  assert.equal(h.$('joint-plan-use-wikiskill').checked, true, 'a new plan does not silently inherit the adopted off choice');
  assert.match(h.$('joint-plan-review').textContent, /本方案关闭剧本、分镜和动效 WikiSkill/);
  h.$('joint-plan-library-options').open = true; await h.$('joint-plan-library-options').emit('toggle');
  h.$('joint-plan-use-wikiskill').checked = false; await h.$('joint-plan-use-wikiskill').emit('change');
  assert.equal(h.$('generate-joint-plan').disabled, false);
  assert.doesNotMatch(h.$('joint-plan-library-note').textContent, /暂时无法读取/);
  await h.panel.generate(); assert.equal(posts(h)[0].options.body.use_wikiskill, false);
  const empty = harness();
  empty.state.data.versions[0].library_binding = { use_wikiskill: true, release_id: null };
  await empty.load();
  assert.match(empty.$('joint-plan-review').textContent, /使用空动效 WikiSkill 目录/);
  assert.doesNotMatch(empty.$('joint-plan-review').textContent, /本方案关闭/);
});

test('a saved topic can plan with bounded inputs and omits a legacy verbatim preference', () => {
  const draft = { ...jointPlanDraft(), goal: ' 讲清楚 ', preserve_script: true };
  const intent = createJointPlanRequest(project('../p?'), draft);
  assert.equal(intent.path, '/api/v1/projects/..%2Fp%3F/joint-plan');
  assert.deepEqual(intent.body, { expected_revision: 1, brief: { audience: '', goal: '讲清楚', tone: 'conversational' },
    instruction: '', use_wikiskill: true });
  draft.goal = '后来改变'; assert.equal(intent.body.brief.goal, '讲清楚');
  assert.throws(() => { intent.body.brief.goal = '改写'; }, TypeError);
  assert.throws(() => createJointPlanRequest({ ...project(), script: ' ' }, draft), /主题/);
  for (const [field, max] of [['audience', 300], ['goal', 1200], ['instruction', 2000]]) {
    assert.throws(() => createJointPlanRequest(project(), { ...draft, [field]: '字'.repeat(max + 1) }));
  }
  assert.throws(() => createJointPlanRequest(project(), { ...draft, tone: 'unknown' }));
  assert.doesNotMatch(html, /id="joint-plan-preserve-script"/);
  assert.match(html, /想讲清的主题与参考资料/);
});

test('review supports autonomous structure, global expression and inert text, without synthetic recommendations', async () => {
  const h = harness(); await h.load();
  assert.equal(h.$('generate-joint-plan').disabled, false, 'no scene split required');
  const content = h.$('joint-plan-review').textContent;
  for (const value of ['看懂队列如何分配工作', '统一的对象和颜色', '同一个任务贯穿段落', '2 个表达段落',
    '预计 18 秒', '段落 1', '段落 2', '跟随一个对象的旅程', '运动揭示对象关系',
    '<script>不要执行</script>', 'SDK = 艾斯迪开', '项目统一音色', '来源摘录']) assert.ok(content.includes(value), value);
  assert.doesNotMatch(content, /本方案的表达方法建议|示范视频|方法推荐/);
  assert.deepEqual(h.state.context.project.speech_settings, { voice: 'one-project-voice' });
  const provided = version('v2', 2); provided.result.method_decision = { delivery_sha256: 'b'.repeat(64), decisions: [
    { version_id: 'method-v1', content_sha256: 'c'.repeat(64), action: 'adapt', reason: '沿用同一对象追踪', segment_ids: ['task-enters'] },
  ] };
  h.state.data = response([provided]); await h.load();
  assert.match(h.$('joint-plan-review').textContent, /本方案的表达方法建议/);
  assert.match(h.$('joint-plan-review').textContent, /沿用同一对象追踪/);
  assert.match(h.$('joint-plan-review').textContent, /调整后使用/);
  assert.doesNotMatch(h.$('joint-plan-review').textContent, /delivery_sha256|method-v1/);
  assert.equal(jointPlanEstimate(provided), 18);
  provided.result.scenes[0].duration_seconds = '8'; assert.equal(jointPlanEstimate(provided), null);
});

test('resource sidecar updates the same candidate before overall confirmation and never starts media from a read', async () => {
  const h = harness(), candidate = version();
  candidate.adoptable = false;
  candidate.resource_planning = {status:'pending'};
  h.state.data = response([candidate]); await h.load();
  assert.match(h.$('joint-plan-review').textContent,/正在根据整片方案规划资源/);
  assert.equal(h.$('confirm-joint-plan-adoption').disabled,true);
  candidate.adoptable = true;
  candidate.resource_planning = {status:'completed',result_sha256:'a'.repeat(64),raw_result:{reason:'先用短动画解释轨迹。',warnings:[]}};
  candidate.resource_plan = {nodes:[{id:'orbit',producer:'manim',objective:'展示轨道逐步展开。',
    key_effects:['continuous-trace'],placement:{segment_id:'worker-takes',start_frame:0}}],budget:{max_attempts:1}};
  h.state.data = response([candidate]); await h.load();
  assert.match(h.$('joint-plan-review').textContent,/Manim 动画 · 段落 2 · 执行器接走/);
  assert.match(h.$('joint-plan-review').textContent,/展示轨道逐步展开/);
  assert.equal(h.$('confirm-joint-plan-adoption').disabled,false);
  assert.equal(posts(h).length,0);
});

test('automatic image selection describes adopted-shot targets, purpose and distinct empty results', async () => {
  for (const [status, expected] of [['selected', /已自动选出/], ['empty', /没有发现需要生成图片/], ['unavailable', /自动选图暂不可用/]]) {
    const h = harness(), candidate = version();
    candidate.resource_planning = { status: 'completed', image_selection: { status } };
    candidate.resource_plan = { nodes: status === 'selected' ? [{
      id: 'shell', kind: 'image', producer: 'generated-image', objective: '展示海螺的花纹',
      inputs: { postprocess: ['cutout', 'upscale', 'depth'] },
      placement: { placements: [{ scene_segment_id: 'worker-takes', segment_id: 'raw', shot_id: 'undersea', fit: 'cover' }] },
    }] : [] };
    h.state.data = response([candidate]);
    await h.load();
    const details = h.$('joint-plan-review').textContent;
    assert.match(details, expected);
    if (status === 'selected') {
      assert.match(details, /生成图片 · shell/);
      assert.match(details, /计划处理 · 抠图 → 2 倍超分 → 相对深度图（近亮远暗）/);
      assert.match(details, /段落 2 · 执行器接走 · 镜头 undersea · 裁切铺满/);
      assert.match(details, /展示海螺的花纹/);
    }
    assert.equal(posts(h).length, 0);
  }
});

test('recording adoption applies only explicit silent tails, with renewed consent and frame rounding', async () => {
  const h = harness();
  const plan = version();
  plan.staged = { recording_first: { status: 'confirmed', units: plan.result.scenes.map(scene => ({
    segment_id: scene.segment_id, status: 'confirmed', duration_seconds: 1.01,
  })) } };
  h.state.data = response([plan]);
  await h.load();
  const walk = el => [el, ...el.children.flatMap(walk)];
  const rows = walk(h.$('joint-plan-review')).filter(el => el.tagName === 'label' && el.textContent.includes('段尾留白'));
  assert.equal(rows.length, 2);
  const input = rows[1].children[0], consent = h.$('confirm-joint-plan-adoption');
  consent.checked = true;
  input.value = '4';
  await input.emit('input');
  assert.equal(consent.checked, false);
  assert.match(h.$('joint-plan-review').textContent, /6\.08 秒/);
  await h.panel.adopt();
  assert.equal(posts(h).length, 0);
  consent.checked = true;
  await consent.emit('change');
  await h.panel.adopt();
  assert.deepEqual(posts(h)[0].options.body.trailing_seconds_by_segment, { 'worker-takes': 4 });
});

test('a visual revision restores the previous recording holds by segment before adoption', async () => {
  const h = harness(), candidate = version();
  candidate.staged = { recording_first: { status: 'confirmed', units: candidate.result.scenes.map(scene => ({
    segment_id: scene.segment_id, status: 'confirmed', duration_seconds: 1.01,
  })) } };
  candidate.trailing_seconds_by_segment = { 'worker-takes': 4 };
  h.state.data = response([candidate]);
  await h.load();
  assert.match(h.$('joint-plan-review').textContent, /6\.08 秒/);
  const consent = h.$('confirm-joint-plan-adoption');
  consent.checked = true;
  await consent.emit('change');
  await h.panel.adopt();
  assert.deepEqual(posts(h)[0].options.body.trailing_seconds_by_segment, { 'worker-takes': 4 });
  const walk = el => [el, ...el.children.flatMap(walk)];
  const tail = walk(h.$('joint-plan-review')).find(el => el.tagName === 'input' && el.value === '4');
  tail.value = '0';
  await tail.emit('input');
  consent.checked = true;
  await consent.emit('change');
  await h.panel.adopt();
  assert.deepEqual(posts(h)[1].options.body.trailing_seconds_by_segment, {});
});

test('whole-plan adoption requires explicit confirmation and exact revision/head; no media production follows', async () => {
  const h = harness(); h.state.data = response([version()], null, 'old-head'); await h.load();
  await h.panel.adopt(); assert.equal(posts(h).length, 0);
  assert.match(h.$('joint-plan-adoption-note').textContent, /创建全部表达段落/);
  h.$('confirm-joint-plan-adoption').checked = true; await h.$('confirm-joint-plan-adoption').emit('change');
  assert.equal(h.$('adopt-joint-plan').disabled, false);
  h.state.transport = () => project('p1', 2); await h.panel.adopt();
  assert.deepEqual(posts(h).map(call => [call.path, call.options.body]), [[
    '/api/v1/projects/p1/joint-plan/adopt', { expected_revision: 1, version_id: 'v1', expected_head_version_id: 'old-head' },
  ]]);
  assert.equal(h.$('confirm-joint-plan-adoption').checked, false);
  assert.doesNotMatch(h.state.calls.map(call => call.path).join('\n'), /audio|render|speech/);
  const p = project(), data = response();
  assert.throws(() => createJointPlanAdoption(p, data, version(), { unsaved: true }), /未保存/);
  assert.throws(() => createJointPlanAdoption(p, data, { ...version(), stale: true }));
  assert.throws(() => createJointPlanAdoption(p, data, { ...version(), adoptable: false }));
  assert.throws(() => createJointPlanAdoption(p, { ...data, head_version_id: 'v1' }, version()));
});

test('per-shot edits adopt exact excerpts and the frozen version opens read-only', async () => {
  const h = harness(), candidate = version(), another = version('v2', 2);
  const original = { understanding: '说明为什么任务会等在队尾', narration_excerpt: '不要执行',
    visual_relation: '同一任务移动到队尾' };
  candidate.result.scenes[0].communication_objective = original;
  h.state.data = response([candidate, another]); await h.load();
  h.$('joint-plan-version').value = 'v1'; await h.$('joint-plan-version').emit('change');

  const findTextareas = node => node.tagName === 'textarea' ? [node] : node.children.flatMap(findTextareas);
  const editors = () => findTextareas(h.$('joint-plan-review'));
  const edit = async (index, value) => {
    const field = editors()[index]; field.value = value; await field.emit('input');
  };
  const confirm = async () => {
    h.$('confirm-joint-plan-adoption').checked = true; await h.$('confirm-joint-plan-adoption').emit('change');
  };
  assert.deepEqual(editors().map(field => field.value), [...Object.values(original), '', '', '']);
  await confirm();
  await edit(0, '说明任务等待而未被丢弃');
  assert.equal(h.$('confirm-joint-plan-adoption').checked, false);
  await edit(3, '说明谁取走任务');
  await edit(4, '不要执行');
  await edit(5, '执行器从队头接走任务');
  await confirm(); await h.panel.adopt();
  assert.equal(posts(h).length, 0);
  assert.match(h.$('joint-plan-read-error').textContent, /从「执行器接走」的旁白中逐字摘录/);
  await edit(4, '空闲执行器取走任务');
  h.$('joint-plan-version').value = 'v2'; await h.$('joint-plan-version').emit('change');
  assert.deepEqual(editors().map(field => field.value), ['', '', '', '', '', '']);
  h.$('joint-plan-version').value = 'v1'; await h.$('joint-plan-version').emit('change');
  await h.load();
  assert.equal(editors()[0].value, '说明任务等待而未被丢弃');
  assert.equal(h.panel.hasProjectDrafts('p1'), true);

  const frozen = structuredClone(candidate);
  frozen.id = 'adopted-v1'; frozen.created_at = 3;
  frozen.result.scenes[0].communication_objective.understanding = '说明任务等待而未被丢弃';
  frozen.result.scenes[1].communication_objective = { understanding: '说明谁取走任务',
    narration_excerpt: '空闲执行器取走任务', visual_relation: '执行器从队头接走任务' };
  h.state.transport = (path, options) => options.method === 'POST'
    ? { ...project('p1', 2), joint_plan: { version_id: frozen.id } } : structuredClone(h.state.data);
  h.state.refreshAction = async () => {
    h.state.context.project = project('p1', 2);
    h.panel.render();
    h.state.data = response([{ ...candidate, stale: true }, another, frozen], null, frozen.id);
    await h.load();
  };
  await confirm(); await h.panel.adopt();
  assert.deepEqual(posts(h)[0].options.body.communication_objectives, Object.fromEntries(
    frozen.result.scenes.map(scene => [scene.segment_id, scene.communication_objective])));
  assert.equal(h.$('joint-plan-version').value, frozen.id);
  assert.equal(editors().length, 0);
  assert.match(h.$('joint-plan-review').textContent, /说明任务等待而未被丢弃[\s\S]*空闲执行器取走任务/);
  assert.equal(h.panel.hasProjectDrafts('p1'), false);
  h.$('joint-plan-version').value = 'v1'; await h.$('joint-plan-version').emit('change');
  assert.equal(editors().length, 0);
  assert.match(h.$('joint-plan-review').textContent, /说明为什么任务会等在队尾/);
});

test('replanning opens the current candidate and keeps history selection separate', async () => {
  const h = harness();
  const original = version('old-head');
  h.state.data = response([original], null, original.id);
  await h.load();
  h.$('joint-plan-version').value = original.id;
  await h.$('joint-plan-version').emit('change');

  h.state.context.project = { ...project('p1', 2), workflow_needs_plan: true, workflow_brief_generation: 2 };
  const expired = { ...original, stale: true };
  h.state.data = { ...response([expired], null, original.id), head_stale: true };
  await h.load();
  assert.equal(h.panel.hasStaleHead('p1'), true);
  assert.equal(h.$('adopt-joint-plan').disabled, true);

  const replanned = version('new-candidate', 2);
  h.state.data.versions.push(replanned);
  await h.load();
  assert.equal(h.$('joint-plan-version').value, replanned.id);
  h.$('confirm-joint-plan-adoption').checked = true;
  await h.$('confirm-joint-plan-adoption').emit('change');
  assert.equal(h.$('adopt-joint-plan').disabled, false);

  h.state.context.readOnly = true;
  h.panel.render();
  h.$('joint-plan-version').value = original.id;
  await h.$('joint-plan-version').emit('change');
  assert.equal(h.$('joint-plan-version').value, original.id);
  assert.equal(h.$('adopt-joint-plan').disabled, true);
  h.state.context.readOnly = false;
  h.panel.render();
  assert.equal(h.$('joint-plan-version').value, replanned.id);
  assert.equal(h.$('confirm-joint-plan-adoption').checked, false);
});

test('project changes and changed adoption head invalidate confirmation while local drafts remain', async () => {
  const h = harness(); h.state.context.project.scenes = [{ id: 'old-scene', title: '旧镜头' }]; await h.load(); await fill(h);
  assert.match(h.$('joint-plan-adoption-note').textContent, /替换现有镜头结构/);
  h.$('confirm-joint-plan-adoption').checked = true;
  h.state.context.unsaved = true; h.panel.render(); await h.panel.adopt();
  assert.equal(posts(h).length, 0); assert.equal(h.$('adopt-joint-plan').disabled, true);
  assert.match(h.$('joint-plan-adoption-note').textContent, /未保存/);
  h.state.context.unsaved = false; h.state.context.project.revision = 2; h.panel.render();
  assert.equal(h.$('confirm-joint-plan-adoption').checked, false);
  assert.equal(h.$('adopt-joint-plan').disabled, true, 'wait for read at current revision');
  await h.load(); h.$('confirm-joint-plan-adoption').checked = true;
  h.state.data = response([version()], null, 'new-head'); await h.load();
  assert.equal(h.$('confirm-joint-plan-adoption').checked, false);
  assert.equal(h.$('joint-plan-goal').value, '理解任务的全过程');
});

test('polling restores settings once, preserves edits and does not reuse a legacy verbatim preference', async () => {
  const saved = { brief: { audience: '老观众', goal: '旧目标', tone: 'precise' }, instruction: '旧要求', preserve_script: true };
  const h = harness(); h.state.data = { ...response(), ...saved }; await h.load();
  assert.equal(h.$('joint-plan-goal').value, '旧目标');
  assert.equal(h.panel.hasDrafts(), false);
  await fill(h);
  await h.load();
  assert.equal(h.$('joint-plan-goal').value, '理解任务的全过程');
  h.state.context = { ...h.state.context, project: project('p2'), epoch: 2 }; await h.load();
  assert.equal(h.$('joint-plan-goal').value, '旧目标');
  h.state.context = { ...h.state.context, project: project(), epoch: 3 }; await h.load();
  assert.equal(h.$('joint-plan-goal').value, '理解任务的全过程');
  await h.panel.generate();
  assert.equal(posts(h).length, 1);
  assert.equal(Object.hasOwn(posts(h)[0].options.body, 'preserve_script'), false);
  const pending = harness(); let resolve;
  pending.state.transport = () => new Promise(done => { resolve = done; });
  const loading = pending.load(); await fill(pending);
  resolve({ ...response(), ...saved }); await loading;
  assert.equal(pending.$('joint-plan-goal').value, '理解任务的全过程');
});

test('generation uses zero scenes, keeps in-flight draft changes and never starts speech/render', async () => {
  const h = harness(); await h.load(); await fill(h);
  let resolve; h.state.transport = () => new Promise(done => { resolve = done; });
  const generating = h.panel.generate();
  h.$('joint-plan-instruction').value = '新要求'; await h.$('joint-plan-instruction').emit('input');
  resolve({ id: 'op', kind: 'joint-plan', status: 'queued' }); await generating;
  assert.equal(posts(h).length, 1);
  assert.deepEqual(posts(h)[0].options.body, { expected_revision: 1, brief: { audience: '初学者', goal: '理解任务的全过程', tone: 'conversational' },
    instruction: '使用贯穿全片的例子', use_wikiskill: true });
  assert.equal(h.panel.hasDrafts(), true); assert.equal(h.$('joint-plan-instruction').value, '新要求');
  assert.equal(h.panel.hasUnresolvedOperation(), true);
  assert.equal(h.panel.hasUnresolvedOperation('other-project'), false);
  assert.doesNotMatch(h.state.calls.map(call => call.path).join('\n'), /audio|render|speech/);
});

test('unknown submission discovers existing operation by refresh without automatically repeating POST', async () => {
  const h = harness(); await h.load();
  h.state.transport = async (path, options) => {
    if (options.method === 'POST') throw new TypeError('network response lost');
    return response([], { id: 'original-op', status: 'uncertain', error: 'submission_uncertain' });
  };
  h.state.refreshAction = h.load; await h.panel.generate();
  assert.equal(posts(h).length, 1); assert.equal(h.state.refreshes, 1);
  assert.equal(h.panel.hasUnresolvedOperation(), true);
  assert.equal(h.panel.hasRefreshableOperation(), true);
  assert.equal(h.$('generate-joint-plan').disabled, true);
  await h.panel.generate(); assert.equal(posts(h).length, 1);
  assert.match(h.$('joint-plan-status-text').textContent, /不会自动重复生成/);
});

test('cancel, progress clocks and stale reads keep project identity and never overwrite another project', async () => {
  const h = harness(); h.state.data = response([], { id: 'op/a', status: 'running', created_at: Date.now() / 1000 - 61 });
  await h.load(); assert.equal(h.$('cancel-joint-plan').hidden, false);
  assert.equal(h.panel.hasActiveOperation(), true); assert.equal(h.panel.hasRefreshableOperation(), true);
  assert.match(h.$('joint-plan-status-text').textContent, /已等待/); h.panel.refreshElapsed();
  h.state.transport = async () => ({ id: 'op/a', status: 'cancel_requested' }); await h.panel.cancel();
  assert.deepEqual(posts(h).map(call => [call.path, call.options.body]), [['/api/v1/joint-plan-operations/op%2Fa/cancel', {}]]);
  assert.equal(h.$('cancel-joint-plan').disabled, true);
  let oldResolve;
  h.state.transport = () => new Promise(done => { oldResolve = done; }); const oldRead = h.load();
  h.state.context = { ...h.state.context, project: project('p2'), epoch: 2 };
  h.state.transport = async () => response([version('p2-result')]); await h.load();
  oldResolve(response([version('wrong-project')])); await oldRead;
  assert.equal(h.$('joint-plan-version').value, 'p2-result');
});

test('new candidates preserve the reviewed version and all errors use human descriptions', async () => {
  const h = harness(); await h.load(); h.$('confirm-joint-plan-adoption').checked = true;
  h.state.data = response([version('v2', 2), version()]); await h.load();
  assert.equal(h.$('joint-plan-version').value, 'v1'); assert.equal(h.$('joint-plan-new-candidate').hidden, false);
  await h.$('joint-plan-new-candidate').emit('click');
  assert.equal(h.$('joint-plan-version').value, 'v2'); assert.equal(h.$('confirm-joint-plan-adoption').checked, false);
  assert.equal(jointPlanSelection(h.state.data, 'missing').id, 'v2');
  for (const code of ['joint_plan_profile_unavailable', 'joint_plan_plan_stale', '__proto__', 'constructor']) {
    h.state.data = response([], { id: 'op', status: 'failed', error: code }); await h.load();
    assert.ok(h.$('joint-plan-status-text').textContent.includes(jointPlanErrorLabel(code)));
    assert.ok(!h.$('joint-plan-status-text').textContent.includes(code));
  }
});

test('changed holds require explicit replan and preserve unrelated events', async () => {
  const h = harness();
  const plan = version();
  plan.staged = { recording_first: { status: 'confirmed', units: plan.result.scenes.map(scene => ({
    segment_id: scene.segment_id, status: 'confirmed', duration_seconds: 1.01,
  })) } };
  plan.staged.recording_first.holds = [{ segment_id: 'worker-takes', position: 'before', event_id: 'intro', seconds: 1 }];
  h.state.data = response([plan], { id: 'op1', version_id: plan.id, status: 'completed',
    visual_planning: { token: 'a'.repeat(64), style: 'Line art', requires_grant: true } });
  await h.load();
  const walk = el => [el, ...el.children.flatMap(walk)];
  const rows = walk(h.$('joint-plan-review')).filter(el => el.tagName === 'label' && el.textContent.includes('段尾留白'));
  assert.equal(rows.length, 2);
  const input = rows[1].children[0], consent = h.$('confirm-joint-plan-adoption');
  consent.checked = true;
  input.value = '4';
  await input.emit('input');
  assert.equal(consent.checked, false);
  assert.match(h.$('joint-plan-review').textContent, /7\.08 秒/);
  await h.panel.adopt();
  assert.equal(posts(h).length, 0);
  consent.checked = true;
  await consent.emit('change');
  const original = globalThis.confirm;
  try {
    globalThis.confirm = () => false;
    await h.panel.adopt();
    assert.equal(posts(h).length, 0);
    globalThis.confirm = () => true;
    await h.panel.adopt();
    assert.deepEqual(posts(h)[0].options.body.confirmed_holds, [...plan.staged.recording_first.holds,
      { segment_id: 'worker-takes', seconds: 4, event_id: 'trailing', position: 'after' }]);
  } finally { globalThis.confirm = original; }
});
