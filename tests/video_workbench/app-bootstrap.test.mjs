import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { setImmediate as nextTurn } from 'node:timers/promises';

const html = await readFile(new URL('../../video_workbench/web/index.html', import.meta.url), 'utf8');

// Run the actual application entrypoint and all three real panels together.
// Individual panel tests inject an already-built context and cannot expose a
// cycle between the application's context builders and panel status queries.
class Element {
  constructor(tag = 'div') {
    this.tagName = tag; this.children = []; this.listeners = new Map(); this.dataset = {};
    this.value = ''; this.content = ''; this.hidden = false; this.disabled = false;
    this.checked = false; this.open = false; this.paused = true;
    const classes = new Set();
    this.classList = { contains: name => classes.has(name),
      toggle(name, enabled) { enabled ? classes.add(name) : classes.delete(name); } };
  }
  set textContent(value) { this.content = String(value); this.children = []; }
  get textContent() { return [this.content, ...this.children.map(row => row.textContent)].join('\n'); }
  set innerHTML(value) { throw new Error(`Unexpected executable markup: ${value}`); }
  append(...rows) { this.children.push(...rows.flatMap(row => row.tagName === '#fragment' ? row.children : [row])); }
  replaceChildren(...rows) { this.content = ''; this.children = []; this.append(...rows); }
  setAttribute(name, value) { this[name] = value; }
  removeAttribute(name) { delete this[name]; }
  addEventListener(name, callback) {
    if (!this.listeners.has(name)) this.listeners.set(name, []);
    this.listeners.get(name).push(callback);
  }
  async emit(name, target = this) {
    for (const callback of this.listeners.get(name) ?? []) await callback({ target, preventDefault() {} });
  }
  pause() { this.paused = true; }
  async play() { this.paused = false; await this.emit('play'); }
  load() { this.paused = true; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() {}
  reset() {}
  contains(target) { return this === target || this.children.some(child => child.contains(target)); }
  findById(id) { return this.id === id ? this : this.children.map(child => child.findById(id)).find(Boolean); }
  scrollIntoView() {}
  reportValidity() { return true; }
}

function project(id, mode = 'motion') {
  return { id, title: `项目 ${id}`, script: '先说明问题，再解释原因。', revision: 1,
    production_mode: mode, speech_settings: { voice: 'test-voice' }, scenes: [
      { id: `${id}-scene`, title: `镜头 ${id}`, narration: '先说明问题。', visual_description: '逐步展开',
        format: 'svg', duration_seconds: 5, versions: [], audio_versions: [],
        head_version_id: null, head_audio_version_id: null, production_mode: mode,
        motion: { mode, versions: [], head_version_id: null, operation: null } },
    ] };
}

test('real app bootstrap, project switches and cross-panel busy checks never rebuild each other recursively', async t => {
  const originals = Object.fromEntries(['document', 'window', 'fetch', 'setTimeout', 'clearTimeout',
    'requestAnimationFrame', 'cancelAnimationFrame']
    .map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  const nodes = new Map([...html.matchAll(/<([\w-]+)\b[^>]*\bid="([^"]+)"[^>]*>/g)].map(match => {
    const node = new Element(match[1]); node.hidden = /\bhidden\b/.test(match[0]);
    return [match[2], node];
  }));
  // New panels attach real elements dynamically; getElementById must search
  // those descendants as well as the ids parsed from the HTML entrypoint.
  const $ = id => {
    const node = nodes.get(id) ?? [...nodes.values()].map(row => row.findById(id)).find(Boolean);
    assert.ok(node, `Missing real application element ${id}`); return node;
  };
  const pageEvents = new Element(), windowEvents = new Element(), calls = [], timers = new Map(), frames = new Map();
  $('audio-word-alignment').open = true;
  let timerSequence = 0, frameSequence = 0, releaseMotionRead, delayMotionRead = true;
  const idle = project('idle'), motionBusy = project('motion-busy'), explanationBusy = project('explanation-busy');
  const batchBusy = project('batch-busy'), jointBusy = project('joint-busy'), historical = project('historical', 'static');
  const audition = project('audition');
  const unmade = project('unmade'); unmade.scenes = [];
  const auditionScene = audition.scenes[0];
  const auditionAudio = { id: 'audition-audio', number: 1, sha256: 'a'.repeat(64), duration_seconds: 4,
    voice: 'test-voice', source: 'tts', operation_id: 'original-audio-op', stale: false };
  auditionScene.audio_versions = [auditionAudio]; auditionScene.head_audio_version_id = auditionAudio.id;
  auditionScene.motion.versions = [{ id: 'audition-motion', number: 1, plan_sha256: 'b'.repeat(64) }];
  const auditionVersion = { id: 'audition-motion', project_id: audition.id, scene_id: auditionScene.id, plan: { template: 'flow', title: '逐段试听',
    takeaway: '每段单独核对', elements: [{ id: 'one', label: '第一步', detail: '先说明问题' }],
    relations: [], actions: [{ target: 'one', kind: 'move', beat_id: 'first', placement: 'start', pace: 'normal' }] }, beats: { segments: [
      { id: 'first', source_text: '先说明问题。', spoken_text: '先说明问题。' },
      { id: 'second', source_text: '再解释原因。', spoken_text: '再解释原因。' },
    ] } };
  auditionScene.motion.head_version_id = auditionVersion.id;
  const secondDraftScene = structuredClone(auditionScene);
  secondDraftScene.id = 'audition-second-scene'; secondDraftScene.title = '第二个已采用镜头';
  secondDraftScene.audio_versions[0].id = 'audition-second-audio';
  secondDraftScene.head_audio_version_id = 'audition-second-audio';
  secondDraftScene.motion.versions[0].id = 'audition-second-motion';
  secondDraftScene.motion.head_version_id = 'audition-second-motion';
  audition.scenes.push(secondDraftScene);
  motionBusy.scenes[0].motion.operation = { id: 'motion-op', status: 'running' };
  const productionBusy = project('production-busy'); productionBusy.joint_plan = {version_id:'adopted-plan'};
  const removable = project('removable');
  const editable = { ...project('editable'), workflow_mode: 'manual', workflow_brief_confirmed: true,
    joint_plan: { version_id: 'editable-plan' } };
  const drafted = project('drafted'); drafted.joint_plan = {version_id:'drafted-plan'};
  const draftedSecond = structuredClone(drafted.scenes[0]); draftedSecond.id = 'drafted-second'; drafted.scenes.push(draftedSecond);
  const all = [idle, motionBusy, explanationBusy, jointBusy, batchBusy, productionBusy, historical, audition, unmade, removable, drafted, editable];
  const deletedProjects = new Set(), lifecycleWrites = [];
  let listedProjects = [], catalog, getHistory;
  const batch = { id: 'batch-op', project_id: batchBusy.id, status: 'running', items: [] };
  const settings = { user_id: 'offline-bootstrap-test', csrf_token: 'offline-only',
    motion_enabled: true, motion_configured: true, motion_render_configured: true,
    batch_enabled: true, explanation_configured: true, joint_plan_configured: true, production_runs_enabled:true, speech_configured: true,
    speech_voice: 'test-voice', speech_voices: [{ id: 'test-voice', name: '测试音色', default: true },
      { id: 'other-voice', name: '另一音色' }] };
  const writes = [], voiceWrites = [], sceneWrites = [], mutationCalls = [];
  const storyboardWrites = [];
  const renderRows = new Map();
  const productionRunRows = new Map();
  const jointPlanRows = new Map();
  let delayWordRead = false, releaseWordRead;
  let allowProjectDraft = false, allowVoiceSave = false, allowSceneSave = false, draftFailure = null;
  let allowProjectCreate = false, briefBusy = true;
  const briefWrites = [];
  const imageRetries = [];
  const fetchFixture = async (requestedPath, options) => {
    assert.ok(requestedPath.startsWith('/api/v1/'), 'Browser requests use the public API');
    const path = requestedPath.replace(/^\/api\/v1(?=\/)/, '/api');
    calls.push(path);
    if (options.method !== 'GET') {
      mutationCalls.push({ path, method: options.method });
      if (path === '/api/projects' && options.method === 'POST') {
        assert.equal(allowProjectCreate, true);
        const body = JSON.parse(options.body), created = project(body.workflow_mode === 'automatic'
          ? 'auto-created-' + Boolean(body.auto_publish_cast) : 'newly-created');
        Object.assign(created, body, { scenes: [] });
        all.push(created);
        if (listedProjects !== all) listedProjects.push(created);
        return { ok: true, status: 201, json: async () => structuredClone(created) };
      }
      const managedProject = all.find(p => path === `/api/projects/${p.id}/trash` || path === `/api/projects/${p.id}/restore`);
      if (managedProject && ['removable', 'newly-created'].includes(managedProject.id)) {
        lifecycleWrites.push({ path, body: JSON.parse(options.body) });
        assert.equal(JSON.parse(options.body).expected_revision, managedProject.revision);
        if (path.endsWith('/trash')) deletedProjects.add(managedProject.id); else deletedProjects.delete(managedProject.id);
        managedProject.revision++;
        return { ok: true, status: 200, json: async () => ({ project: {
          id: managedProject.id, title: managedProject.title, revision: managedProject.revision,
          deleted_at: deletedProjects.has(managedProject.id) ? 123 : null,
        } }) };
      }
      if (path === '/api/projects/unmade/storyboard') {
        storyboardWrites.push(JSON.parse(options.body)); unmade.revision++;
        return { ok: false, status: 409, json: async () => ({ detail: { code: 'revision_conflict' } }) };
      }
      if (path === '/api/projects/editable/workflow/brief' && options.method === 'PATCH') {
        const body = JSON.parse(options.body);
        briefWrites.push(body);
        if (briefBusy) {
          return { ok: false, status: 409, json: async () => ({ detail: { message: '请等待当前制作结束。' } }) };
        }
        Object.assign(editable, { script: body.script, style: body.style, revision: editable.revision + 1,
          workflow_brief_confirmed: false, workflow_brief_revision: 2, workflow_needs_plan: true });
        return { ok: true, status: 200, json: async () => ({ project: structuredClone(editable) }) };
      }
      if (path === '/api/projects/editable/workflow/confirm-brief') {
        assert.equal(JSON.parse(options.body).expected_revision, editable.revision);
        editable.workflow_brief_confirmed = true;
        editable.revision++;
        return { ok: true, status: 200, json: async () => ({ project: structuredClone(editable) }) };
      }
      if (path === '/api/production-runs/staged-audit-run/images/retry') {
        const run = productionRunRows.get(editable.id)[0];
        assert.equal(options.method, 'POST');
        const request = JSON.parse(options.body);
        imageRetries.push(request);
        assert.deepEqual(request, {pause_sha256: run.image_pause.sha256});
        delete run.image_pause;
        return { ok: true, status: 200, json: async () => structuredClone(run) };
      }
      if (path === '/api/production-runs/staged-audit-run/workflow/confirm') {
        const run = productionRunRows.get(editable.id)[0];
        const { checkpoint, image_manifest_sha256 } = JSON.parse(options.body);
        assert.equal(checkpoint, run.workflow_checkpoint);
        if (checkpoint === 'assets' && image_manifest_sha256 !== run.image_manifest_sha256) {
          return { ok: false, status: 409, json: async () => ({ detail: { code: 'generated_image_manifest_changed' } }) };
        }
        if (checkpoint !== 'assets') assert.equal(image_manifest_sha256, undefined);
        run.workflow_approved.push(checkpoint);
        run.workflow_checkpoint = run.workflow_stages[run.workflow_approved.length] ?? null;
        run.phase = {
          audio: 'audio', assets: 'resources', shots: 'module',
          preview: 'shot_preview', draft: 'draft', review: 'completed',
        }[run.workflow_checkpoint] ?? 'completed';
        if (run.phase === 'completed') run.status = 'completed';
        return { ok: true, status: 200, json: async () => structuredClone(run) };
      }
      if (allowSceneSave && path === '/api/scenes/audition-scene' && options.method === 'PATCH') {
        const body = JSON.parse(options.body);
        sceneWrites.push(body);
        const { expected_revision, base_fields, ...fields } = body;
        Object.assign(auditionScene, fields); audition.revision++;
        return { ok: true, status: 200, json: async () => structuredClone(audition) };
      }
      if (allowVoiceSave && path === '/api/projects/audition/speech' && options.method === 'PATCH') {
        const body = JSON.parse(options.body);
        assert.equal(body.expected_revision, audition.revision);
        assert.equal(body.voice, 'other-voice');
        voiceWrites.push(body);
        audition.speech_settings.voice = body.voice; audition.revision++;
        for (const scene of audition.scenes) {
          scene.audio_versions.forEach(audio => { audio.stale = true; }); scene.audio_stale = true;
        }
        return { ok: true, status: 200, json: async () => structuredClone(audition) };
      }
      assert.equal(allowProjectDraft, true, `Bootstrap and switching must never submit: ${path}`);
      assert.equal(options.method, 'POST');
      assert.equal(path, '/api/projects/audition/motion-renders');
      writes.push({ path, body: JSON.parse(options.body) });
      if (draftFailure === 'timing-review') {
        assert.equal(writes.at(-1).body.purpose, 'delivery');
        return { ok: false, status: 409, json: async () => ({ detail: { code: 'motion_timing_needs_review' } }) };
      }
      if (draftFailure === '409') {
        audition.revision++;
        return { ok: false, status: 409, json: async () => ({ detail: { code: 'revision_conflict' } }) };
      }
      if (draftFailure === 'network') {
        renderRows.set(audition.id, [{ id: 'accepted-before-disconnect', status: 'running', purpose: 'draft', created_at: Date.now() / 1000 }]);
        throw new TypeError('fetch failed after admission');
      }
      return { ok: true, status: 202, json: async () => ({ id: 'whole-project-draft', purpose: 'draft', status: 'queued' }) };
    }
    let result;
    if (path === '/api/session') result = settings;
    else if (path === '/api/projects/history/catalog-history') result = await getHistory();
    else if (path === '/api/projects') result = catalog ?? { projects: listedProjects.filter(p => !deletedProjects.has(p.id))
      .map(p => ({ id: p.id, title: p.title, revision: p.revision, scene_count: p.scenes.length })) };
    else if (path === '/api/projects?deleted=true') result = { projects: listedProjects.filter(p => deletedProjects.has(p.id))
      .map(p => ({ id: p.id, title: p.title, revision: p.revision, scene_count: p.scenes.length, deleted_at: 123 })) };
    else if (path === '/api/batches/batch-op') result = batch;
    else if (/^\/api\/audio-versions\/[^/]+\/word-alignment$/.test(path)) {
      const versionId = decodeURIComponent(path.split('/')[3]);
      const sourceProject = all.find(item => item.scenes.some(scene => scene.audio_versions.some(audio => audio.id === versionId)));
      const scene = sourceProject?.scenes.find(scene => scene.audio_versions.some(audio => audio.id === versionId));
      const recording = scene?.audio_versions.find(audio => audio.id === versionId);
      assert.ok(recording, 'Word timings read the selected recording');
      result = {project_id:sourceProject.id,scene_id:scene.id,audio_version_id:recording.id,audio_sha256:recording.sha256,
        status:recording.stale ? 'stale' : 'unavailable',alignment:null};
      if (recording.id === auditionAudio.id && !recording.stale) {
        result.status = 'available';
        result.beats = {spoken_text:'先说明问题。'};
        result.alignment = {audio_sha256:recording.sha256,audio_seconds:4,review_status:'pending',
          source:{kind:'provider_native',provider:'test-provider',model:'speech-v1',version:'1'},
          units:[
            {spoken_start:0,spoken_end:1,text:'先',start:.25,end:.65},
            {spoken_start:1,spoken_end:3,text:'说明',start:.85,end:1.55},
            {spoken_start:3,spoken_end:5,text:'问题',start:1.55,end:2.25},
          ]};
      }
      if (delayWordRead && recording.id === auditionAudio.id) {
        delayWordRead = false;
        await new Promise(resolve => { releaseWordRead = resolve; });
      }
    }
    else if (path === '/api/motion-versions/audition-motion') result = auditionVersion;
    else if (path === '/api/motion-versions/audition-motion/timing?audio_version_id=audition-audio') result = {
      scene_id: auditionScene.id, version_id: auditionVersion.id, audio_version_id: auditionAudio.id,
      project_revision: audition.revision, beats: auditionVersion.beats, audio: auditionAudio,
      alignment: { method: 'estimated', review_status: 'pending', segments: [
        { beat_id: 'first', start: 0, end: 2 }, { beat_id: 'second', start: 2, end: 4 }] },
      alignment_sha256: 'c'.repeat(64), requires_review: true,
    };
    else {
      const [, id, suffix] = path.match(/^\/api\/projects\/([^/]+)(?:\/(.*))?$/) ?? [];
      const p = all.find(row => row.id === id);
      assert.ok(p, `Unexpected application request ${path}`);
      if (!suffix) result = p;
      else if (suffix === 'renders') result = { renders: renderRows.get(id) ?? [] };
      else if (suffix.startsWith('timeline?')) result = { duration_seconds: 5, scenes: [
        { id: p.scenes[0].id, title: p.scenes[0].title, start_seconds: 0, duration_seconds: 5,
          leading_seconds: 0.5, audio_duration_seconds: 4, audio_version_id: 'historical-audio',
          visual_version_id: 'historical-visual', cues: [] },
      ] };
      else if (suffix === 'motion') {
        if (id === motionBusy.id && delayMotionRead) {
          delayMotionRead = false; await new Promise(resolve => { releaseMotionRead = resolve; });
        }
        result = p;
      } else if (suffix === 'explanation') result = { versions: [],
        operation: id === explanationBusy.id ? { id: 'explanation-op', status: 'running' } : null };
      else if (suffix === 'joint-plan') result = jointPlanRows.get(id) ?? { versions: [],
        operation: id === jointBusy.id ? { id: 'joint-op', status: 'running' } : null };
      else if (suffix === 'batches') result = { batches: id === batchBusy.id ? [batch] : [] };
      else if (suffix === 'refinements') result = {enabled:false,sequences:[],operations:[]};
      else if (suffix === 'production-workspace/git-previews') result = {available:false,bases:[],previews:[]};
      else if (suffix === 'production-selection') result = {project_id:id,revision:0,adopted:null,versions:[],history:[]};
      else if (suffix === 'production-runs') result = {runs:productionRunRows.get(id) ?? (id === productionBusy.id ? [{id:'whole-video-run',project_id:id,
        joint_plan_version_id:'adopted-plan',request_key:'production-run:existing',voice:'test-voice',status:'running',phase:'audio',items:[]}] : [])};
      else assert.fail(`Unexpected application request ${path}`);
    }
    return { ok: true, status: 200, json: async () => structuredClone(result) };
  };
  const clickProject = id => {
    const button = $('project-list').children.find(row => row.dataset.projectId === id);
    assert.ok(button, `Project selector ${id}`); return button.emit('click');
  };
  const healthy = id => {
    assert.equal($('global-error').hidden, true, $('error-text').textContent);
    assert.equal($('loading-view').hidden, true);
    assert.equal($('workspace').hidden, false);
    assert.equal($('project-title').textContent, `项目 ${id}`);
    assert.equal($('scene-title').textContent, `镜头 ${id}`);
  };
  try {
    Object.assign(globalThis, {
      document: { hidden: false, getElementById: $, createElement: tag => new Element(tag),
        createDocumentFragment: () => new Element('#fragment'),
        addEventListener: (...args) => pageEvents.addEventListener(...args) },
      window: { addEventListener: (...args) => windowEvents.addEventListener(...args), confirm: () => true },
      fetch: fetchFixture,
      setTimeout: (callback, duration) => { const id = ++timerSequence; timers.set(id, { callback, duration }); return id; },
      clearTimeout: id => timers.delete(id),
      requestAnimationFrame: callback => { const id = ++frameSequence; frames.set(id, callback); return id; },
      cancelAnimationFrame: id => frames.delete(id),
    });
    await import('../../video_workbench/web/app.mjs?bootstrap-integration');
    await nextTurn();
    assert.equal($('welcome').hidden, false, 'An empty workspace must also render without context recursion');
    assert.equal($('global-error').hidden, true, $('error-text').textContent);
    await t.test('catalog-only rows never bootstrap a project, even after a focus refresh', async () => {
      assert.equal($('show-archived-projects').hidden, true);
      const history = { id: 'history', title: '历史作品', revision: 1, catalog_only: true };
      catalog = { catalog_enabled: true, catalog_status: 'offline', projects: [history] };
      await $('refresh-all').emit('click');
      assert.equal($('welcome').hidden, false);
      assert.equal($('new-project').disabled, false);
      assert.equal($('show-archived-projects').hidden, false);
      assert.match($('project-catalog-status').textContent, /离线/);
      catalog.catalog_status = 'synced';
      history.title = '新同步的作品';
      await windowEvents.emit('focus');
      assert.equal($('project-catalog-status').hidden, true);
      assert.match($('project-list').textContent, /新同步的作品/);
      const media = '/api/v1/projects/history/catalog-history/media/';
      const labels = ['需求确认', '文稿策划', '配音与对齐', '画面策划', '镜头制作', '重点预演', '草稿渲染与审阅', '成片交付'];
      const steps = labels.map((label, i) => ({ label, state:
        ['completed', 'completed', 'completed', 'partial', 'completed', 'skipped', 'current', 'unknown'][i], artifacts: [] }));
      steps[1].artifacts = [{ label: '剧本', text: '<script>unsafe</script>' }];
      steps[2].artifacts = [{ label: '旁白', audio_url: media + 'voice' }];
      steps[7].artifacts = [{ label: '交付', text: '暂无记录' }];
      const interrupted = (index, state, artifacts = []) => steps.map((step, i) => i === index ? { ...step, state, artifacts }
        : i > index ? { ...step, state: 'pending', artifacts: [] } : step);
      const detail = { ...history, script: '照原文播读', runs: [
        { id: 'recent', stage: labels[6], steps, versions: [{ id: 'v2', label: '修订版', video_url: media + 'v2' },
          { id: 'v1', label: '初稿', video_url: media + 'v1' }] },
        { id: 'cancelled', steps: interrupted(4, 'cancelled'), versions: [] },
        { id: 'initial', steps: interrupted(2, 'failed', [
          { label: '外部', audio_url: 'https://example.com/audio' },
          { label: '其他项目', video_url: media.replace('/history/', '/other/') + 'video' },
          { label: '非法路径', video_url: media + '../video' },
        ]), versions: [] },
      ] };
      const first = $('project-list').children[0].children[0];
      const callsBefore = calls.length;
      getHistory = () => { throw new Error('offline'); };
      await first.emit('click');
      assert.equal($('catalog-retry').hidden, false);
      assert.equal($('workspace').hidden, true);
      assert.equal($('welcome').hidden, true);
      assert.equal($('catalog-history').hidden, false);
      getHistory = () => detail;
      await $('catalog-retry').emit('click');
      assert.equal($('catalog-retry').hidden, true);
      assert.equal($('catalog-title').textContent, history.title);
      assert.deepEqual($('catalog-steps').children.map(li => li.children[0].children[1].textContent), labels);
      const selectedStep = () => $('catalog-steps').children.findIndex(li => li.children[0]['aria-pressed'] === 'true');
      assert.equal(selectedStep(), 6);
      for (const [index, label] of [[3, '部分记录'], [5, '不适用'], [7, '未记录']]) {
        const item = $('catalog-steps').children[index];
        assert.ok(item.textContent.includes(label));
        assert.notEqual(item.className, 'workflow-step-complete');
      }
      assert.equal($('delete-project').disabled, true);
      await $('catalog-steps').children[2].children[0].emit('click');
      const audio = $('catalog-artifacts').children.find(item => item.tagName === 'audio');
      const video = $('catalog-player').children[0];
      assert.equal(audio.src, media + 'voice');
      assert.equal(video.src, media + 'v2');
      await audio.play(); await video.play();
      assert.equal(audio.paused, true);
      $('catalog-version').value = 'v1'; await $('catalog-version').emit('change');
      assert.equal(video.paused, true);
      assert.equal(video.src, undefined);
      assert.equal($('catalog-player').children[0].src, media + 'v1');
      await $('catalog-steps').children[1].children[0].emit('click');
      assert.match($('catalog-artifacts').textContent, /<script>unsafe/);
      assert.equal(audio.src, undefined);
      $('catalog-run').value = 'cancelled'; await $('catalog-run').emit('change');
      assert.equal(selectedStep(), 4);
      assert.match($('catalog-steps').children[4].textContent, /已取消/);
      $('catalog-run').value = 'initial'; await $('catalog-run').emit('change');
      assert.equal(selectedStep(), 2);
      assert.match($('catalog-steps').children[2].textContent, /失败/);
      assert.equal($('catalog-versions').hidden, true);
      assert.equal($('catalog-artifacts').children.some(item => ['audio', 'video'].includes(item.tagName)), false);
      assert.deepEqual(calls.slice(callsBefore), Array(2).fill('/api/projects/history/catalog-history'));
      assert.equal(mutationCalls.length, 0);
      getHistory = () => ({ ...history, runs: [] });
      await $('refresh-all').emit('click');
      assert.match($('catalog-message').textContent, /暂无历史/);
      catalog.projects.push(idle);
      let releaseRead;
      getHistory = () => new Promise(resolve => { releaseRead = resolve; });
      const late = $('refresh-all').emit('click');
      await nextTurn();
      assert.equal($('workspace').hidden, true);
      await $('project-list').children[1].children[0].emit('click');
      releaseRead(detail);
      await late;
      getHistory = () => detail;
      assert.equal($('catalog-history').hidden, true);
      assert.equal($('catalog-player').children.length, 0);
      healthy(idle.id);
      await $('toggle-scene-editor').emit('click');
      $('scene-title-input').value = '未保存的标题'; await $('scene-form').emit('input');
      const historyRequests = calls.filter(path => path.endsWith('/catalog-history')).length;
      await $('project-list').children[0].children[0].emit('click');
      assert.match($('error-text').textContent, /保存或撤销/);
      assert.equal(calls.filter(path => path.endsWith('/catalog-history')).length, historyRequests);
      assert.equal($('scene-title-input').value, '未保存的标题');
      await $('reset-scene-draft').emit('click');
      await $('cancel-scene-edit').emit('click');
      await $('refresh-all').emit('click');
      healthy(idle.id);
      assert.ok(!calls.includes('/api/projects/history'));
      catalog = null;
    });
    listedProjects = all;
    await $('refresh-all').emit('click');
    healthy(idle.id);
    assert.equal($('session-label').textContent, '已连接工作台');
    assert.equal($('generate-motion').disabled, false);
    assert.equal($('generate-explanation').disabled, true, 'Previous planner remains available for historical review only');
    assert.equal($('generate-joint-plan').disabled, false);
    assert.equal($('preview-batch').disabled, false);

    const selectingMotion = clickProject(motionBusy.id);
    await nextTurn();
    healthy(motionBusy.id);
    assert.equal(typeof releaseMotionRead, 'function');
    assert.equal($('preview-batch').disabled, true, 'Project detail blocks batch before motion metadata arrives');
    releaseMotionRead(); await selectingMotion;
    assert.equal($('generate-motion').disabled, true);
    assert.equal($('convert-project-motion').disabled, true);

    await clickProject(explanationBusy.id);
    healthy(explanationBusy.id);
    assert.equal($('generate-motion').disabled, true, 'Explanation work still blocks competing motion work');
    assert.equal($('preview-batch').disabled, true);

    await clickProject(jointBusy.id);
    healthy(jointBusy.id);
    assert.equal($('generate-joint-plan').disabled, true);
    assert.equal($('generate-motion').disabled, true, 'Whole-video planning blocks competing scene work');
    assert.equal($('preview-batch').disabled, true);
    assert.equal($('convert-project-motion').disabled, true);

    await clickProject(productionBusy.id);
    healthy(productionBusy.id);
    for (const id of ['start-production-run','generate-joint-plan','adopt-joint-plan','generate-motion','preview-batch',
      'project-speech-voice','save-project-speech','add-scene','toggle-scene-editor','scene-narration','generate-audio']) {
      assert.equal($(id).disabled,true,`Whole-video run must fence ${id}`);
    }
    assert.match($('production-run-status').textContent,/制作中/);
    assert.equal($('cancel-production-run').disabled,false);
    const beforeBusyWrites=mutationCalls.length;
    await $('create-storyboard').emit('click'); await $('generate-audio').emit('click');
    assert.equal(mutationCalls.length,beforeBusyWrites,'Busy protection must also fence programmatic actions');

    await clickProject(batchBusy.id);
    healthy(batchBusy.id);
    await $('toggle-scene-editor').emit('click');
    assert.equal($('save-scene').disabled, true);
    assert.match($('scene-edit-note').textContent, /批量制作.*暂时不能保存.*批次结束或取消完成/);
    $('scene-visual').value = '批次运行期间先整理的画面草稿';
    await $('scene-form').emit('input');
    assert.match($('draft-status').textContent, /草稿未保存.*等待批次结束/);
    await $('cancel-scene-edit').emit('click');
    assert.match($('success-message').textContent, /未保存的草稿已保留/);
    for (const [id, timer] of timers) if (timer.duration === 5000) {
      timers.delete(id); timer.callback();
    }
    await $('toggle-scene-editor').emit('click');
    assert.equal($('scene-visual').value, '批次运行期间先整理的画面草稿');
    batch.status = 'completed';
    await $('refresh-all').emit('click');
    assert.equal($('save-scene').disabled, false);
    assert.match($('scene-edit-note').textContent, /收起编辑会保留.*重新载入会放弃/);
    batch.status = 'running';
    await $('refresh-all').emit('click');
    assert.equal($('generate-audio').disabled, true);
    assert.equal($('generate-explanation').disabled, true);
    assert.equal($('generate-joint-plan').disabled, true);
    assert.equal($('generate-motion').disabled, true);
    assert.equal($('preview-batch').disabled, true);

    await clickProject(historical.id);
    healthy(historical.id);
    assert.equal($('batch-panel').hidden, true);
    assert.equal($('generate-joint-plan').disabled, false, 'Previous project activity cannot leak into the new project');
    assert.equal($('convert-project-motion').disabled, false);
    motionBusy.scenes[0].motion.operation.status = 'uncertain';
    await clickProject(motionBusy.id);
    healthy(motionBusy.id);
    assert.equal($('convert-project-motion').disabled, true, 'An uncertain operation remains unresolved');
    assert.equal($('preview-batch').disabled, true);
    assert.ok([...timers.values()].some(timer => timer.duration === 15000), 'Uncertain work keeps a slow read-only reconciliation loop');
    assert.ok(![...timers.values()].some(timer => timer.duration === 3500), 'Uncertain work is not treated as a running operation');
    await clickProject(idle.id);
    healthy(idle.id);
    assert.equal($('generate-motion').disabled, false);
    assert.equal($('preview-batch').disabled, false);
    await $('refresh-all').emit('click');
    healthy(idle.id);
    assert.ok(calls.includes('/api/projects/batch-busy/batches'));
    assert.ok(calls.includes('/api/projects/explanation-busy/explanation'));
    assert.ok(calls.includes('/api/projects/joint-busy/joint-plan'));
    const mediaIds = [...html.matchAll(/<(?:audio|video)\b[^>]*\bid="([^"]+)"/g)].map(match => match[1]);
    const pauseAll = () => mediaIds.forEach(id => $(id).pause());
    await t.test('candidate narration and timing audition stop each other when native controls start playback', async () => {
      for (const [first, second] of [['audio-preview', 'motion-timing-audio'], ['motion-timing-audio', 'audio-preview']]) {
        pauseAll(); await $(first).play(); await $(second).play();
        assert.equal($(first).paused, true, `${second} must pause ${first}`);
        assert.equal($(second).paused, false, 'Starting media must keep playing');
      }
    });
    await t.test('all native media controls keep only the latest player active in every ordered pair', async () => {
      assert.equal(mediaIds.length, 6, 'Cover every native audio and video player in the real page');
      for (const first of mediaIds) for (const second of mediaIds) {
        if (first === second) continue;
        pauseAll(); await $(first).play(); await $(second).play();
        for (const id of mediaIds) assert.equal($(id).paused, id !== second,
          `${first} followed by ${second}: ${id} playback state`);
      }
      pauseAll();
    });
    await t.test('switching projects still stops every native media player', async () => {
      for (const id of mediaIds) {
        pauseAll(); await clickProject(idle.id); await $(id).play();
        assert.equal($(id).paused, false);
        await clickProject(historical.id); healthy(historical.id);
        for (const other of mediaIds) assert.equal($(other).paused, true, `Switch must stop ${other} after ${id}`);
      }
    });
    await t.test('another player stops project preview during silence and speech without stopping its own playback', async () => {
      pauseAll(); await clickProject(historical.id);
      await $('preview-project').emit('click'); await nextTurn();
      assert.equal($('project-player-dialog').open, true);
      await $('project-player-toggle').emit('click');
      assert.equal($('project-player-audio').paused, true, 'The leading silence has no native audio playing');
      assert.equal(frames.size, 1, 'Project preview is still advancing through its leading silence');
      await $('audio-preview').play();
      assert.equal(frames.size, 0, 'Competing media must also stop the project animation loop');
      assert.equal($('project-player-toggle').textContent, '播放');
      assert.equal($('audio-preview').paused, false);
      await $('project-player-toggle').emit('click');
      $('project-player-seek').valueAsNumber = 1; await $('project-player-seek').emit('input');
      assert.equal($('project-player-audio').paused, false, 'Native project play must preserve its own controller');
      assert.equal($('project-player-toggle').textContent, '暂停');
      assert.equal($('audio-preview').paused, true);
      await $('motion-timing-audio').play();
      assert.equal($('project-player-audio').paused, true);
      assert.equal($('project-player-toggle').textContent, '播放');
      assert.equal(frames.size, 0);
      await clickProject(idle.id);
      assert.equal($('project-player-dialog').open, false);
      assert.equal($('project-player-audio').src, undefined);
      assert.equal(frames.size, 0);
    });
    await t.test('timing segment audition keeps its boundary until another native player takes over', async () => {
      await clickProject(audition.id); healthy(audition.id);
      assert.equal($('motion-timing-rows').children.length, 2);
      const listen = $('motion-timing-rows').children[0].children.at(-1);
      const audio = $('motion-timing-audio');
      await listen.emit('click');
      audio.currentTime = 1; await audio.emit('timeupdate'); assert.equal(audio.paused, false);
      audio.currentTime = 2; await audio.emit('timeupdate'); assert.equal(audio.paused, true,
        'The native play handler must not clear its own segment end');
      await listen.emit('click'); await $('audio-preview').play();
      assert.equal(audio.paused, true);
      await audio.play(); audio.currentTime = 3; await audio.emit('timeupdate');
      assert.equal(audio.paused, false, 'Taking over with another player clears the old segment boundary');
      assert.equal($('audio-preview').paused, true);
    });
    await t.test('the real whole-project draft button submits all adopted scenes without verifying estimated timing', async () => {
      await clickProject(audition.id); healthy(audition.id);
      assert.equal(audition.scenes.length, 2, 'This action must not become a selected-scene draft');
      assert.equal($('preview-batch-project').disabled, false);
      assert.match($('motion-timing-status').textContent, /待人工核对|估算/);
      assert.equal($('confirm-motion-timing').checked, false);
      assert.equal(writes.length, 0, 'Reading candidates and estimated timing must remain read-only');
      $('render-end-hold').checked = true;
      allowProjectDraft = true;
      await $('preview-batch-project').emit('click');
      await nextTurn();
      allowProjectDraft = false;
      assert.deepEqual(writes, [{ path: '/api/projects/audition/motion-renders',
        body: { expected_revision: 1, purpose: 'draft', subtitles: false, end_hold_seconds: 4 } }]);
      assert.equal($('global-error').hidden, true, $('error-text').textContent);
      assert.match($('success-message').textContent, /整片草稿制作已开始/);
      assert.match($('motion-timing-status').textContent, /待人工核对|估算/,
        'Rendering a draft must not mark its recording-bound timing as verified');
      assert.equal($('confirm-motion-timing').checked, false);
    });
    await t.test('word timings match the auditioned recording and highlight exact playback ranges', async () => {
      await clickProject(audition.id);
      await nextTurn();
      const audio = $('audio-preview'), transcript = $('audio-word-transcript'), seek = $('audio-word-seek');
      const originalCaptionStatus = $('captions-status').textContent;
      assert.equal(transcript.hidden,false);
      assert.equal(transcript.children.map(row => row.textContent).join(''),'先说明问题。');
      assert.match($('audio-word-source').textContent,/语音服务原生时间 · test-provider · speech-v1 · 1/);
      assert.match($('audio-word-status').textContent,/待核对/);
      const [first, second] = transcript.children;
      audio.currentTime = .25;
      await audio.emit('timeupdate');
      assert.equal(first.classList.contains('audio-word-current'),true);
      audio.currentTime = .65;
      await audio.emit('timeupdate');
      assert.equal(first.classList.contains('audio-word-current'),false);
      assert.equal(second.classList.contains('audio-word-current'),false);
      seek.value = '1';
      await seek.emit('change');
      assert.equal(audio.currentTime,.85);
      assert.equal(second.classList.contains('audio-word-current'),true);
      assert.match($('audio-word-inspected').textContent,/说明 · 0.85–1.55 秒 · 字符索引 \[1, 3\)/);
      assert.equal($('captions-status').textContent,originalCaptionStatus);
      assert.equal(auditionScene.head_audio_version_id,auditionAudio.id);
      assert.equal(writes.length,1);
    });
    await t.test('a delayed timing response cannot expose the previous project recording', async () => {
      await clickProject(idle.id);
      delayWordRead = true;
      await clickProject(audition.id);
      await nextTurn();
      assert.equal(typeof releaseWordRead,'function');
      await clickProject(idle.id);
      releaseWordRead();
      await nextTurn();
      assert.equal($('audio-word-alignment').hidden,true);
      assert.equal($('audio-word-transcript').children.length,0);
      assert.equal($('audio-word-inspected').hidden,true);
      await clickProject(audition.id);
      await nextTurn();
      assert.equal($('audio-word-transcript').hidden,false);
    });
    await t.test('completed narration has an explicit exact-result audition without adopting or replacing playback on refresh', async () => {
      await clickProject(audition.id);
      const audio = $('audio-preview'), button = $('audition-operation-audio');
      const originalMotion = structuredClone(auditionScene.motion);
      const originalAudio = structuredClone(auditionAudio);
      await audio.play(); audio.currentTime = 1.25;
      $('project-speech-voice').value = 'other-voice'; await $('project-speech-voice').emit('change');
      assert.equal($('generate-audio').disabled, true, 'An unsaved project voice still blocks synthesis');
      allowVoiceSave = true;
      await $('save-project-speech').emit('click'); await nextTurn();
      allowVoiceSave = false;
      assert.deepEqual(voiceWrites, [{ expected_revision: 1, voice: 'other-voice' }]);
      assert.match($('success-message').textContent, /有效的动态图解可继续使用.*再核对画面时序/);
      assert.equal($('audio-version-select').value, auditionAudio.id);
      assert.equal(audio.paused, false); assert.equal(audio.currentTime, 1.25);
      const completed = { id: 'voice-change-op', kind: 'speech', status: 'completed', candidate_id: 'changed-audio' };
      const changed = { ...auditionAudio, id: completed.candidate_id, number: 2,
        operation_id: completed.id, voice: 'other-voice', stale: false };
      const unrelated = { ...changed, id: 'unrelated-newer-audio', number: 3,
        operation_id: 'another-op', source: 'upload' };
      auditionScene.audio_versions.push(changed, unrelated);
      auditionScene.audio_operation = completed; audition.revision++;
      await $('refresh-all').emit('click');
      assert.equal($('audio-version-select').value, auditionAudio.id, 'Completion preserves the historical audition');
      assert.equal(audio.src, '/api/v1/audio-versions/audition-audio/audio');
      assert.equal(audio.paused, false); assert.equal(audio.currentTime, 1.25);
      assert.equal(button.hidden, false); assert.equal(button.disabled, false);
      assert.equal(button.textContent, '试听本次配音 A2 · 另一音色');
      assert.match($('audio-status-text').textContent, /当前试听版本保持不变/);
      assert.doesNotMatch(button.textContent, /最新|A3/);
      await $('motion-timing-audio').play();
      await button.emit('click');
      await nextTurn();
      assert.equal($('audio-version-select').value, changed.id);
      assert.equal(audio.src, '/api/v1/audio-versions/changed-audio/audio');
      assert.equal(audio.paused, false); assert.equal(audio.currentTime, 0);
      assert.equal($('motion-timing-audio').paused, true, 'The existing media mutex handles explicit audition');
      assert.equal(button.hidden, true);
      assert.match($('audio-version-summary').textContent, /^A2 · 另一音色/);
      assert.match($('audio-status-text').textContent, /已选为试听版本/);
      assert.equal(auditionScene.head_audio_version_id, auditionAudio.id, 'Audition is never adoption');
      assert.equal($('audio-word-transcript').hidden,true);
      assert.match($('audio-word-status').textContent,/此录音暂无逐词时间/);
      assert.deepEqual(auditionScene.motion, originalMotion, 'Existing diagram versions and adoption stay intact');
      assert.deepEqual(auditionAudio, { ...originalAudio, stale: true }, 'The original recording identity stays intact');
      assert.equal($('confirm-motion-timing').checked, false);
      assert.equal(writes.length, 1, 'Only the earlier explicit draft POST exists; audition issues no POST');

      $('audio-version-select').value = auditionAudio.id; await $('audio-version-select').emit('change');
      $('project-speech-voice').value = 'test-voice'; await $('project-speech-voice').emit('change');
      await $('refresh-all').emit('click');
      assert.equal($('project-speech-voice').value, 'test-voice', 'Refresh preserves the unsaved voice');
      assert.equal($('generate-audio').disabled, true);
      assert.match($('audio-status-text').textContent, /音色尚未保存.*已保存的设置/);
      await button.emit('click');
      assert.equal($('project-speech-voice').value, 'test-voice', 'Audition never saves a voice draft');
      assert.equal(audition.speech_settings.voice, 'other-voice');
      assert.equal(voiceWrites.length, 1); assert.equal(writes.length, 1);
    });
    await t.test('invalid, stale and other-scene operation results never expose or activate the completion audition', async () => {
      const button = $('audition-operation-audio'), audio = $('audio-preview');
      const completed = structuredClone(auditionScene.audio_operation);
      const changed = auditionScene.audio_versions.find(row => row.id === completed.candidate_id);
      $('audio-version-select').value = auditionAudio.id; await $('audio-version-select').emit('change');
      const currentSource = audio.src;
      for (const operation of [null,
        ...['running', 'failed', 'cancelled', 'timed_out'].map(status => ({ ...completed, status })),
        { ...completed, candidate_id: null }, { ...completed, candidate_id: 'missing' },
        { ...completed, candidate_id: secondDraftScene.audio_versions[0].id },
        { ...completed, id: 'mismatched-operation' },
        { ...completed, kind: 'unrecognized' },
      ]) {
        auditionScene.audio_operation = operation; audition.revision++;
        await $('refresh-all').emit('click');
        assert.equal(button.hidden, true, `No shortcut for ${JSON.stringify(operation)}`);
        assert.equal(button.disabled, true);
        await button.emit('click'); assert.equal(audio.src, currentSource);
      }
      auditionScene.audio_operation = completed; changed.stale = true; audition.revision++;
      await $('refresh-all').emit('click');
      assert.equal(button.hidden, true); assert.match($('audio-status-text').textContent, /本次配音 A2 · 另一音色.*需更新/);
      await button.emit('click'); assert.equal($('audio-version-select').value, auditionAudio.id);
      assert.equal($('adopt-audio').disabled, true, 'The preserved stale audition remains ineligible for adoption');
      changed.stale = false; audition.revision++;
      await $('refresh-all').emit('click'); assert.equal(button.hidden, false);
      auditionScene.audio_operation = { id: 'another-op', kind: 'audio_upload', status: 'completed',
        candidate_id: 'unrelated-newer-audio' }; audition.revision++;
      await $('refresh-all').emit('click');
      assert.equal(button.textContent, '试听本次配音 A3 · 上传录音', 'A later operation resolves its own exact recording without inferring a voice');
      assert.match($('audio-status-text').textContent, /^上传配音/);
      await button.emit('click'); assert.equal(audio.src, '/api/v1/audio-versions/unrelated-newer-audio/audio');
      assert.equal(auditionScene.head_audio_version_id, auditionAudio.id);
      $('audio-version-select').value = auditionAudio.id; await $('audio-version-select').emit('change');
      auditionScene.audio_operation = completed; audition.revision++;
      await $('refresh-all').emit('click');
      const play = audio.play;
      audio.play = async () => { throw new Error('Offline autoplay rejection'); };
      await button.emit('click'); audio.play = play;
      assert.equal(audio.src, '/api/v1/audio-versions/changed-audio/audio');
      assert.match($('success-message').textContent, /已切换到配音 A2.*点击播放/);
      assert.equal($('global-error').hidden, true);
      $('audio-version-select').value = auditionAudio.id; await $('audio-version-select').emit('change');
      const secondSceneButton = $('scene-list').children.find(row => row.dataset.sceneId === secondDraftScene.id);
      await secondSceneButton.emit('click'); await nextTurn();
      assert.equal(button.hidden, true); assert.equal(audio.paused, true);
      assert.equal(audio.src, '/api/v1/audio-versions/audition-second-audio/audio');
      assert.equal($('project-speech-voice').value, 'test-voice', 'Scene switches preserve the unsaved project voice');
      const firstSceneButton = $('scene-list').children.find(row => row.dataset.sceneId === auditionScene.id);
      await firstSceneButton.emit('click'); await nextTurn();
      assert.equal(button.hidden, false); assert.equal($('audio-version-select').value, auditionAudio.id);
      await clickProject(idle.id);
      assert.equal(button.hidden, true); await button.emit('click');
      assert.equal(audio.src, undefined); assert.equal(writes.length, 1); assert.equal(voiceWrites.length, 1);
    });
    await t.test('saving a dirty scene submits its original editable base after an unrelated refresh', async () => {
      await clickProject(audition.id);
      const originalNarration = auditionScene.narration, originalRevision = audition.revision;
      await $('toggle-scene-editor').emit('click');
      $('scene-narration').value = '这段旁白正在编辑。';
      await $('scene-form').emit('input');
      audition.scenes[1].title = '另一镜头更新'; audition.revision++;
      await $('refresh-all').emit('click');
      assert.equal($('scene-narration').value, '这段旁白正在编辑。');
      $('global-error').hidden = false; $('error-text').textContent = '旧的错误提示';
      allowSceneSave = true;
      await $('scene-form').emit('submit'); allowSceneSave = false;
      assert.equal(sceneWrites.length, 1);
      assert.equal(sceneWrites[0].expected_revision, originalRevision);
      assert.equal(sceneWrites[0].base_fields.narration, originalNarration);
      assert.equal(sceneWrites[0].narration, '这段旁白正在编辑。');
      assert.equal(sceneWrites[0].dirty, undefined);
      assert.equal($('global-error').hidden, true);
    });
    await t.test('whole-project 409 and lost admission responses reconcile with GETs and never automatically repeat POST', async () => {
      await clickProject(audition.id); await $('reset-project-speech').emit('click');
      for (const scene of audition.scenes) {
        scene.audio_stale = false; scene.audio_versions.forEach(audio => { audio.stale = false; });
      }
      await $('refresh-all').emit('click');
      assert.equal($('preview-batch-project').disabled, false);
      const before = writes.length, previousRevision = audition.revision, beforeReads = calls.length;
      allowProjectDraft = true; draftFailure = '409';
      await $('preview-batch-project').emit('click'); await nextTurn();
      assert.equal(writes.length, before + 1);
      assert.equal(writes.at(-1).body.expected_revision, previousRevision);
      assert.ok(calls.slice(beforeReads).includes('/api/projects/audition'));
      assert.ok(calls.slice(beforeReads).includes('/api/projects/audition/renders'));
      assert.equal($('global-error').hidden, false);
      assert.match($('error-text').textContent, /已有更新.*所选范围会保留/);
      assert.equal($('delivery-panel').open, true);
      assert.equal($('delivery-error').hidden, false);
      assert.match($('delivery-error-text').textContent, /已有更新/);
      await $('reload-delivery').emit('click');
      assert.equal(writes.length, before + 1, 'The local output recovery button only reads');
      assert.equal($('delivery-error').hidden, false, 'A GET does not silently dismiss the write failure');
      assert.equal($('preview-batch-project').disabled, false, 'Failed submit releases its pending lock after reading the latest revision');
      draftFailure = 'network';
      await $('preview-batch-project').emit('click'); await nextTurn();
      assert.equal(writes.length, before + 2);
      assert.equal($('global-error').hidden, false);
      assert.match($('error-text').textContent, /结果尚未确认.*不会自动重复提交/);
      assert.match($('render-history').textContent, /制作中/);
      assert.equal($('preview-batch-project').disabled, true, 'A recovered in-flight render blocks a duplicate submission');
      allowProjectDraft = false; draftFailure = null; renderRows.delete(audition.id);
      await $('refresh-all').emit('click');
    });
    await t.test('delivery timing review rejection explains the manual gate without verifying or retrying the export', async () => {
      await clickProject(audition.id);
      assert.equal($('render-motion-project').disabled, false);
      assert.equal($('confirm-motion-timing').checked, false);
      const beforeWrites = writes.length, beforeMutations = mutationCalls.length, previousRevision = audition.revision;
      allowProjectDraft = true; draftFailure = 'timing-review';
      await $('render-motion-project').emit('click'); await nextTurn();
      allowProjectDraft = false; draftFailure = null;
      assert.equal(writes.length, beforeWrites + 1);
      assert.equal(writes.at(-1).body.purpose, 'delivery');
      assert.equal(writes.at(-1).body.expected_revision, previousRevision);
      const message = '动态时序仍待人工试听核对，完成后才能正式导出。';
      assert.equal($('global-error').hidden, false);
      assert.equal($('error-text').textContent, message);
      assert.equal($('delivery-error').hidden, false);
      assert.equal($('delivery-error-text').textContent, message);
      await $('reload-delivery').emit('click'); await $('refresh-all').emit('click'); await nextTurn();
      assert.equal($('delivery-error-text').textContent, message, 'Read-only reconciliation keeps the actionable review message');
      assert.deepEqual(mutationCalls.slice(beforeMutations), [
        { path: '/api/projects/audition/motion-renders', method: 'POST' },
      ], 'A rejected delivery neither retries the export nor submits timing verification');
      assert.equal($('confirm-motion-timing').checked, false);
      assert.match($('motion-timing-status').textContent, /尚未人工核对/);
      assert.equal(audition.revision, previousRevision);
    });
    await t.test('a failed storyboard start has a persistent local error and a read-only recovery button', async () => {
      await clickProject(unmade.id);
      $('storyboard-max-scenes').valueAsNumber = 6;
      await $('create-storyboard').emit('click'); await nextTurn();
      assert.equal(storyboardWrites.length, 1);
      assert.equal(storyboardWrites[0].max_scenes, 6);
      assert.equal($('storyboard-status').hidden, false);
      assert.match($('storyboard-status-text').textContent, /已有更新/);
      assert.equal($('reload-storyboard').hidden, false);
      assert.equal($('cancel-storyboard').hidden, true);
      await $('reload-storyboard').emit('click');
      assert.equal(storyboardWrites.length, 1);
      assert.equal($('storyboard-status').hidden, false);
      assert.equal($('storyboard-max-scenes').valueAsNumber, 6);
    });
    await t.test('render failures retrieve and highlight the exact frozen candidate instead of the current adopted version', async () => {
      const beforeWrites = writes.length;
      renderRows.set(audition.id, [{ id: 'failed-old-render', status: 'failed', purpose: 'draft', error: 'motion_invisible_move',
        scenes: [{ scene_id: auditionScene.id, visual_mode: 'motion', visual_version_id: auditionVersion.id }],
        diagnostic: { scene_index: 0, motion_context: { target: 'one', kind: 'move', ordinal: 0, beat_id: 'first' } } }]);
      const before = calls.length;
      await clickProject(audition.id);
      assert.ok(calls.slice(before).includes('/api/motion-versions/audition-motion'));
      assert.match($('render-history').textContent, /第一步（one）.*移动/);
      const walk = row => [row, ...row.children.flatMap(walk)];
      const locate = walk($('render-history')).find(row => row.tagName === 'button' && row.textContent === '查看问题图元与动作');
      assert.ok(locate); await locate.emit('click');
      assert.equal($('motion-version').value, auditionVersion.id);
      assert.ok(walk($('motion-review')).some(row => row.className === 'motion-diagnostic-target'));
      assert.equal(writes.length, beforeWrites);
      renderRows.delete(audition.id);
    });
    await t.test('wall-clock progress advances without network and visibility, focus and pageshow reconcile every panel once', async () => {
      const originalNow = Date.now; let now = originalNow(); Date.now = () => now;
      const beforeWrites = writes.length;
      try {
        batch.status = 'running';
        batch.created_at = now / 1000 - 60;
        const render = { id: 'background-render', status: 'running', created_at: now / 1000 - 60,
          progress: { stage: 'rendering_scene', scene_index: 0, completed_scenes: 0, total_scenes: 1 } };
        renderRows.set(batchBusy.id, [render]);
        await clickProject(batchBusy.id);
        assert.match($('render-history').textContent, /已等待 1分0秒/);
        assert.match($('batch-status').textContent, /已等待 1分0秒/);
        const beforeTick = calls.length;
        now += 125000;
        const clock = [...timers.entries()].find(([, timer]) => timer.duration === 1000);
        assert.ok(clock); timers.delete(clock[0]); clock[1].callback();
        assert.match($('render-history').textContent, /已等待 3分5秒/);
        assert.match($('batch-status').textContent, /已等待 3分5秒/);
        assert.equal(calls.length, beforeTick, 'Clock tick redraws time without polling the server');
        document.hidden = true; await pageEvents.emit('visibilitychange');
        assert.ok(![...timers.values()].some(timer => [1000, 3500, 15000].includes(timer.duration)));
        batch.status = 'completed'; render.status = 'completed'; now += 40000;
        document.hidden = false;
        const beforeResume = calls.length;
        await Promise.all([pageEvents.emit('visibilitychange'), windowEvents.emit('focus'), windowEvents.emit('pageshow')]);
        const resumed = calls.slice(beforeResume);
        for (const suffix of ['', '/renders', '/motion', '/explanation', '/joint-plan', '/batches', '/continuity']) {
          // Continuity is feature-gated in this fixture; the enabled panels must all catch up.
          if (suffix === '/continuity') continue;
          assert.equal(resumed.filter(path => path === `/api/projects/batch-busy${suffix}`).length, 1, suffix);
        }
        assert.match($('batch-status').textContent, /已完成/);
        assert.match($('render-history').textContent, /已完成/);
        assert.doesNotMatch($('render-history').textContent, /申请取消|已等待/);
        assert.equal($('cancel-batch').hidden, true);
        batch.status = 'running';
        const beforeFocus = calls.length; await windowEvents.emit('focus');
        assert.ok(calls.length > beforeFocus, 'Focus alone also catches up when visibility did not fire');
        assert.match($('batch-status').textContent, /制作中/);
        batch.status = 'completed'; await windowEvents.emit('pageshow');
        assert.equal($('cancel-batch').hidden, true);
        assert.equal(writes.length, beforeWrites, 'All recovery events remain read-only');
      } finally { Date.now = originalNow; renderRows.delete(batchBusy.id); }
    });
    await t.test('whole-video candidates are distinct from adoption, show measured duration, and never follow the history selector', async () => {
      const previousMutations = mutationCalls.length;
      const current = {id:'drafted-run',project_id:drafted.id,joint_plan_version_id:'drafted-plan',voice:'test-voice',
        status:'completed',phase:'completed',current:true,created_at:2,draft_render_id:'drafted-render',duration_seconds:24,
        items:drafted.scenes.map((scene,index)=>({scene_id:scene.id,title:scene.title,audio_seconds:index ? 10 : 13,
          duration_seconds:index ? 10.5 : 13.5,audio_version_id:`audio-${index}`,motion_version_id:`motion-${index}`,
          candidate_current:true,status:'completed'}))};
      const old={...structuredClone(current),id:'older-run',created_at:1,current:false,draft_render_id:'older-render'};
      productionRunRows.set(drafted.id,[current,old]);
      renderRows.set(drafted.id,[{id:'drafted-render',status:'completed',selection:'draft_only',purpose:'draft',
        content_state:'current',actual_duration_seconds:24.5},
        {id:'older-render',status:'completed',selection:'draft_only',purpose:'draft',content_state:'changed',actual_duration_seconds:20}]);
      await clickProject(drafted.id);
      for(const card of $('scene-list').children) {
        assert.match(card.textContent,/草稿画面就绪.*草稿配音就绪/s);
        assert.match(card.textContent,/人工采用：画面未采用.*配音未采用/s);
        assert.doesNotMatch(card.textContent,/动态图解待制作/);
      }
      assert.match($('project-meta').textContent,/整片草稿实际 24.5 秒/);
      assert.match($('project-duration-summary').textContent,/视频实际 24.5 秒.*全片录音 23 秒.*排程 24 秒/s);
      assert.equal($('production-run-status').textContent.match(/草稿待审阅/g)?.length,1);
      assert.equal($('render-history').children.length,0,'The same completed run render is not repeated in legacy output history');
      current.items[1].candidate_current=false;
      await $('refresh-all').emit('click');
      assert.match($('scene-list').children[0].textContent,/草稿画面就绪/);
      assert.match($('scene-list').children[1].textContent,/草稿画面待确认.*草稿配音待确认/s);
      assert.doesNotMatch($('project-meta').textContent,/整片草稿实际/,'An unverified pair cannot establish current whole-video duration');
      current.items[1].candidate_current=true;
      await $('refresh-all').emit('click');
      $('production-run-select').value=old.id;await $('production-run-select').emit('change');
      assert.equal($('production-run-video').src,'/api/v1/renders/older-render/video');
      assert.match($('production-run-review-note').textContent,/项目内容已变化/);
      assert.match($('project-meta').textContent,/整片草稿实际 24.5 秒/,'Reviewing history does not replace current project duration');
      assert.ok($('scene-list').children.every(card=>/草稿画面就绪/.test(card.textContent)));
      await $('workflow-open-history').emit('click');
      assert.equal($('workspace').dataset.workflowStage, 'history');
      assert.equal($('workspace').dataset.workflowHistory, 'runs');
      assert.equal($('workflow-history-view').hidden, false);
      assert.equal($('workflow-confirmation').hidden, true);
      await $('workflow-open-history').emit('click');
      assert.equal($('workflow-history-view').hidden, true);
      assert.equal($('workspace').dataset.workflowStage, 'review');
      current.current=false;
      await $('refresh-all').emit('click');
      assert.ok($('scene-list').children.every(card=>!/草稿画面就绪|草稿配音就绪/.test(card.textContent)));
      assert.doesNotMatch($('project-meta').textContent,/整片草稿实际/);
      current.current=true;
      productionRunRows.set(drafted.id,[{...structuredClone(current),id:'failed-latest',created_at:3,status:'failed',error:'child_failed'},current,old]);
      await $('refresh-all').emit('click');
      assert.ok($('scene-list').children.every(card=>!/草稿画面就绪/.test(card.textContent)),
        'A newer failed attempt cannot project older completed candidates as this attempt');
      await clickProject(idle.id);
      assert.equal($('production-run-player').hidden,true);
      assert.equal($('production-run-video').src,undefined);
      assert.equal(mutationCalls.length,previousMutations);
      for(const scene of drafted.scenes) {
        assert.equal(scene.head_audio_version_id,null);assert.equal(scene.motion.head_version_id,null);
      }
      productionRunRows.delete(drafted.id); renderRows.delete(drafted.id);
    });
    await t.test('deleting the selected project stops its players and restores the same project without generation', async () => {
      await clickProject(removable.id);
      for (const id of ['audio-preview', 'motion-timing-audio', 'batch-audio-preview',
        'project-player-audio', 'motion-render-video', 'production-run-video', 'refinement-video']) await $(id).play();
      assert.equal($('delete-project').disabled, false);
      const previousMutations = mutationCalls.length;
      $('project-options').open = true;
      await $('delete-project').emit('click');
      assert.equal($('project-options').open, false);
      assert.equal($('delete-project-dialog').open, true);
      assert.equal(mutationCalls.length, previousMutations, 'Opening a confirmation does not delete');
      await $('confirm-delete-project').emit('click');
      assert.equal(lifecycleWrites.length, 1);
      assert.equal($('delete-project-dialog').open, false);
      assert.equal($('project-title').textContent, idle.title);
      assert.ok(!$('project-list').children.some(row => row.dataset.projectId === removable.id));
      for (const id of ['audio-preview', 'motion-timing-audio', 'batch-audio-preview',
        'project-player-audio', 'motion-render-video', 'production-run-video', 'refinement-video']) assert.equal($(id).paused, true, id);
      await $('show-project-trash').emit('click');
      assert.equal($('project-count').textContent, '1');
      for (const [prefix, projectId] of [['joint-plan', unmade.id], ['explanation', historical.id]]) {
        await $('show-active-projects').emit('click'); await clickProject(projectId);
        for (const field of ['audience', 'goal', 'instruction']) {
          $(`${prefix}-${field}`).value = `尚未提交的${field}`;
          await $(`${prefix}-${field}`).emit('input'); await $('workspace').emit('input');
          assert.equal($('delete-project').disabled, true, `${prefix} ${field} must fence deletion`);
          await $('delete-project').emit('click');
          assert.equal(lifecycleWrites.length, 1);
          assert.match($('error-text').textContent, /保存或撤销/);
          await $('show-project-trash').emit('click');
          await $('project-list').children[0].children[1].emit('click');
          assert.equal(lifecycleWrites.length, 1, 'Restore-and-open must not lose an unsubmitted brief');
          assert.match($('error-text').textContent, /保存或撤销/);
          await $('show-active-projects').emit('click');
        }
      }
      await clickProject(idle.id);
      assert.equal($('delete-project').disabled, false, 'Drafts on other projects do not block this project');
      await $('show-project-trash').emit('click');
      const restore = $('project-list').children[0].children[1];
      await restore.emit('click');
      assert.equal(lifecycleWrites.length, 2);
      assert.equal($('project-title').textContent, removable.title);
      assert.ok($('project-list').children.some(row => row.dataset.projectId === removable.id));
      assert.deepEqual(mutationCalls.slice(previousMutations), [
        { path: '/api/projects/removable/trash', method: 'POST' },
        { path: '/api/projects/removable/restore', method: 'POST' },
      ], 'Deletion and restore do not generate or adopt media');
    });
    await t.test('newly created empty projects release the creation lock before the first delete or planning action', async () => {
      const previousMutations = mutationCalls.length;
      await $('new-project').emit('click');
      assert.equal($('create-project-dialog').open, true);
      $('new-title').value = '新建后立即管理'; $('new-script').value = '一段尚未开始制作的文稿。'; $('new-style').value = '';
      allowProjectCreate = true;
      await $('create-project-form').emit('submit');
      allowProjectCreate = false;
      assert.equal($('create-project-dialog').open, false);
      assert.equal($('project-title').textContent, '新建后立即管理');
      assert.equal($('scene-count').textContent, '0 个镜头');
      assert.equal($('delete-project').disabled, false, 'The completed create-project intent must not leave deletion locked');
      assert.equal($('delete-project-note').hidden, true);
      assert.equal($('generate-joint-plan').disabled, false, 'Planning must also see the released creation lock');
      await $('delete-project').emit('click'); await $('confirm-delete-project').emit('click');
      assert.ok(!$('project-list').children.some(row => row.dataset.projectId === 'newly-created'));
      assert.deepEqual(mutationCalls.slice(previousMutations), [
        { path: '/api/projects', method: 'POST' },
        { path: '/api/projects/newly-created/trash', method: 'POST' },
      ], 'Create and delete must not require a manual refresh or trigger paid production');
    });
    await t.test('returning to the brief is the only way to edit, and saving requires a new confirmation', async () => {
      await clickProject(editable.id);
      assert.equal($('workspace').dataset.workflowStage, 'audio');
      assert.equal($('workflow-brief-actions').hidden, true);
      assert.equal($('workflow-stage-actions').hidden, true);
      await $('workflow-edit-brief').emit('click');
      assert.equal($('workflow-brief-editor').open, false);

      const steps = $('workflow-steps');
      const briefButton = steps.children.flatMap(item => item.children).find(button => button.dataset.stage === 'brief');
      briefButton.closest = () => briefButton;
      steps.querySelector = () => null;
      await steps.emit('click', briefButton);
      assert.equal($('workflow-brief-actions').hidden, false);
      assert.equal($('workflow-stage-actions').hidden, false);
      assert.equal($('workflow-confirmation').hidden, true);
      await $('workflow-edit-brief').emit('click');
      assert.equal($('workflow-brief-editor').open, true);
      $('workflow-brief-script').value = '新版需求与参考资料。';
      await $('workflow-brief-form').emit('submit');
      assert.equal($('workflow-brief-editor').open, true);
      assert.equal($('workflow-brief-script').value, '新版需求与参考资料。');
      assert.match($('workflow-brief-editor-error').textContent, /请等待当前制作结束/);

      briefBusy = false;
      await $('workflow-brief-form').emit('submit');
      assert.deepEqual(briefWrites, Array(2).fill({ expected_revision: 1, script: '新版需求与参考资料。', style: '' }));
      assert.equal($('workflow-brief-editor').open, false);
      assert.equal($('workspace').dataset.workflowActive, 'brief');
      assert.equal($('workflow-confirmation').hidden, false);
      assert.ok(steps.children.slice(1).every(item => item.children[0].disabled));
      await $('workflow-edit-brief').emit('click');
      await $('workflow-brief-editor-close').emit('click');
      await $('workflow-confirm').emit('click');
      assert.equal($('workspace').dataset.workflowStage, 'plan',
        'Closing the editor must not keep the confirmed brief pinned over the next stage');
      assert.equal($('joint-plan-panel').open, true);
      assert.equal($('workflow-confirmation').hidden, true);
    });
    await t.test('each server-confirmed production step opens the next stage and delivery', async () => {
      const stages = ['audio', 'assets', 'shots', 'preview', 'draft', 'review'];
      const run = { id: 'staged-audit-run', project_id: editable.id, current: true,
        joint_plan_version_id: 'editable-plan', status: 'running', phase: 'audio', items: [],
        sequence_id: 'audit-sequence', sequence_registration: { status: 'registered' },
        workflow_stages: stages, workflow_checkpoint: 'audio', workflow_approved: [] };
      editable.workflow_needs_plan = false;
      productionRunRows.set(editable.id, [run]);
      try {
        await $('refresh-all').emit('click');
        for (const stage of stages) {
          assert.equal($('workspace').dataset.workflowStage, stage);
          assert.equal($('workflow-confirmation').hidden, false, stage);
          await $('workflow-confirm').emit('click');
        }
        assert.equal($('workspace').dataset.workflowStage, 'delivery');
        assert.equal($('production-formal-versions').open, true);
        assert.equal($('workflow-confirmation').hidden, true);
        assert.deepEqual(run.workflow_approved, stages);
      } finally {
        productionRunRows.delete(editable.id);
      }
    });
    await t.test('image confirmation displays each use and binds the reviewed batch across refreshes', async () => {
      const sha = 'a'.repeat(64);
      const candidate = { node_id: 'kitchen', objective: '厨房全景', png: { sha256: sha, width: 1024, height: 576 },
        placements: ['pan', 'plate'].map((shot_id, index) => ({ shot_id, scene_id: editable.scenes[0].id,
          start_frame: index * 24, frame_count: 24, fit: 'cover' })) };
      const review = { passed: true, summary: '台面清楚，右侧留白。' };
      const run = { id: 'staged-audit-run', project_id: editable.id, current: true,
        joint_plan_version_id: 'editable-plan', status: 'running', phase: 'resources', items: [],
        workflow_stages: ['assets', 'shots', 'draft'], workflow_checkpoint: 'assets', workflow_approved: [],
        image_manifest_sha256: 'b'.repeat(64), image_manifest: { images: [{candidate, review}] },
        resources: { nodes: [{id: 'kitchen', producer: 'generated-image', kind: 'image'}] } };
      productionRunRows.set(editable.id, [run]);
      const panel = $('workflow-artifacts');
      const descendants = el => [el, ...el.children.flatMap(descendants)];
      const preview = () => descendants(panel).find(el => el.tagName === 'img');
      try {
        await $('refresh-all').emit('click');
        assert.match(panel.textContent, /厨房全景/);
        assert.match(panel.textContent, /台面清楚/);
        assert.match(panel.textContent, /镜头 pan · 场景第 0–23 帧/);
        assert.match(panel.textContent, /镜头 plate · 场景第 24–47 帧/);
        assert.equal(preview().src, '/api/v1/production-runs/staged-audit-run/images/' + sha);
        assert.equal(descendants(panel).filter(el => el.tagName === 'input').length, 0);
        assert.equal($('workflow-confirm').disabled, true);
        await preview().emit('load');
        assert.equal($('workflow-confirm').disabled, false);
        const old = preview();
        run.image_manifest_sha256 = 'c'.repeat(64);
        candidate.png.sha256 = 'd'.repeat(64);
        candidate.postprocess = ['cutout', 'upscale', 'depth'];
        candidate.depth_png = { sha256: 'e'.repeat(64), width: 1024, height: 576 };
        await $('workflow-confirm').emit('click');
        assert.deepEqual(run.workflow_approved, []);
        assert.match($('error-text').textContent, /本批图片或使用位置已变化/);
        assert.notEqual(preview(), old);
        assert.match(panel.textContent, /抠图 → 2 倍超分 → 相对深度图（近亮远暗）/);
        const [, depth] = descendants(panel).filter(el => el.tagName === 'img');
        assert.equal(depth.src, '/api/v1/production-runs/staged-audit-run/images/' + candidate.depth_png.sha256);
        assert.match(depth.alt, /近亮远暗/);
        await old.emit('load');
        await preview().emit('error');
        assert.match(panel.textContent, /图片载入失败/);
        assert.equal($('workflow-confirm').disabled, true);
        await preview().emit('load');
        assert.equal($('workflow-confirm').disabled, true);
        await depth.emit('load');
        assert.equal($('workflow-confirm').disabled, false);
        await $('workflow-confirm').emit('click');
        assert.deepEqual(run.workflow_approved, ['assets']);
      } finally {
        productionRunRows.delete(editable.id);
      }
    });
    await t.test('only a retriable image pause offers an action and it posts the exact pause digest once', async () => {
      const run = { id: 'staged-audit-run', project_id: editable.id, current: true, status: 'running',
        joint_plan_version_id: 'editable-plan', phase: 'resources', items: [],
        workflow_stages: ['assets', 'shots', 'draft'], workflow_approved: [],
        image_budget: {max_jobs: 3, max_repairs: 1}, image_jobs_used: 2 };
      productionRunRows.set(editable.id, [run]);
      const panel = $('workflow-artifacts');
      const descendants = el => [el, ...el.children.flatMap(descendants)];
      try {
        for (const [retry, label] of [['budget', '暂不支持追加额度'], ['revision', '暂不支持修订图片'],
          ['generation', '重试生成'], ['review', '重新审核']]) {
          const sha = (retry === 'generation' ? 'a' : 'b').repeat(64);
          run.image_pause = { retry, sha256: sha, node_id: 'pan', reason: 'test_reason' };
          if (retry === 'generation') {
            run.resources = {stop_proven: false};
            await $('refresh-all').emit('click');
            assert.match(panel.textContent, /暂不能重试/);
            assert.equal(descendants(panel).some(el => el.tagName === 'button'), false);
            run.resources.stop_proven = true;
          }
          await $('refresh-all').emit('click');
          assert.match(panel.textContent, /图片预制已暂停 · pan/);
          assert.match(panel.textContent, /生图任务已用 2 \/ 3/);
          assert.ok(panel.textContent.includes(label));
          const button = descendants(panel).find(el => el.tagName === 'button');
          if (['generation', 'review'].includes(retry)) {
            assert.equal(button.textContent, label);
            await Promise.all([button.emit('click'), button.emit('click')]);
            assert.doesNotMatch(panel.textContent, /图片预制已暂停/);
          } else assert.equal(button, undefined);
        }
        assert.deepEqual(imageRetries, [{pause_sha256: 'a'.repeat(64)}, {pause_sha256: 'b'.repeat(64)}]);
        Object.assign(run, {image_budget: {max_images: 16, max_repairs: 1}, image_count: 12, image_repairs_used: 2});
        await $('refresh-all').emit('click');
        assert.match(panel.textContent, /计划配图 12 \/ 16 张 · 已重绘 2 次/);
        assert.doesNotMatch(panel.textContent, /undefined/);
      } finally {
        productionRunRows.delete(editable.id);
      }
    });
    await t.test('viewing the recorded timeline preserves the selected visual plan and its checkpoint', async () => {
      const plan = (id, created_at) => ({ id, created_at, result: { scenes: [] }, staged: {
        recording_first: { status: 'confirmed', sha256: id.repeat(64), total_seconds: 4, units: [
          { status: 'confirmed', segment_id: 'opening', narration: '开场。', duration_seconds: 4,
            audio_url: '/api/v1/recordings/' + id },
        ] },
      } });
      editable.workflow_needs_plan = true;
      jointPlanRows.set(editable.id, { versions: [plan('a', 1), plan('b', 2)], operation: null });
      const steps = $('workflow-steps');
      steps.querySelector = selector => selector === 'button[data-stage="recording"]'
        ? steps.children.map(row => row.children[0]).find(button => button.dataset.stage === 'recording') : null;
      await $('refresh-all').emit('click');
      const workspace = $('workspace').dataset;
      assert.equal(workspace.workflowPlanning, 'visuals');
      $('joint-plan-version').value = 'a';
      await $('joint-plan-version').emit('change');
      const walk = row => [row, ...row.children.flatMap(walk)];
      const panel = () => walk($('joint-plan-recording'));
      const before = calls.length;
      const view = panel().find(item => item.tagName === 'button' && item.textContent === '返回配音与对齐');
      assert.ok(view);
      await view.emit('click');
      assert.equal(workspace.workflowPlanning, 'recording');
      assert.equal(workspace.workflowHistorical, 'true');
      const audio = panel().find(item => item.tagName === 'audio');
      assert.equal(audio.src, '/api/v1/recordings/a');
      await audio.play();
      await $('workflow-back').emit('click');
      assert.ok(audio.paused);
      assert.equal(workspace.workflowPlanning, 'visuals');
      assert.equal(workspace.workflowHistorical, 'false');
      assert.equal($('joint-plan-version').value, 'a');
      assert.deepEqual(calls.slice(before), []);
    });
    await t.test('a cancelled visual replan reopens step four with a completed recording step and no writes', async () => {
      const previousMutations = mutationCalls.length;
      const recording = { status: 'confirmed', sha256: 'c'.repeat(64), units: [
        { status: 'confirmed', segment_id: 'opening', narration: '开场。', duration_seconds: 4,
          audio_url: '/api/v1/recordings/retained' },
      ] };
      jointPlanRows.set(editable.id, {
        project_revision: editable.revision, head_stale: true, head_version_id: 'a',
        versions: [{ id: 'a', stale: true, result: { scenes: [] } }],
        operation: { id: 'visual-only', status: 'cancelled', staged: { mode: 'independent', recording_first: recording },
          visual_planning: { pending: true, token: 'b'.repeat(64), requires_grant: true, style: '绘本动画' } },
      });
      await clickProject(idle.id);
      await clickProject(editable.id);
      await $('refresh-all').emit('click');
      assert.equal($('workspace').dataset.workflowPlanning, 'visuals');
      assert.equal($('visual-planning').hidden, false);
      assert.equal($('visual-planning-style').value, '绘本动画');
      const steps = $('workflow-steps').children;
      assert.match(steps[2].textContent, /配音与对齐.*已完成/s);
      assert.match(steps[3].textContent, /画面策划.*待确认/s);
      const walk = row => [row, ...row.children.flatMap(walk)];
      const panel = () => walk($('joint-plan-recording'));
      await panel().find(item => item.textContent === '返回配音与对齐').emit('click');
      assert.equal($('workspace').dataset.workflowPlanning, 'recording');
      assert.equal(panel().find(item => item.tagName === 'audio').src, '/api/v1/recordings/retained');
      await $('workflow-back').emit('click');
      assert.equal($('workspace').dataset.workflowPlanning, 'visuals');
      assert.equal(mutationCalls.length, previousMutations);
    });
    await t.test('automatic creation requests Git publication only with fresh consent and no director opt-in', async () => {
      for (const consent of [true, false]) {
        await $('new-project').emit('click');
        $('workflow-automatic').checked = true;
        await $('workflow-automatic').emit('change');
        assert.equal($('new-cast-consent').hidden, false);
        assert.equal($('new-cast-publish').checked, false);
        $('new-cast-publish').checked = consent;
        $('new-title').value = '自动制作'; $('new-script').value = '一名学生举手。';
        allowProjectCreate = true;
        await $('create-project-form').emit('submit');
        allowProjectCreate = false;
        const created = all.at(-1);
        assert.equal(created.workflow_mode, 'automatic');
        assert.equal(created.auto_publish_cast, consent || undefined);
        assert.ok(!('direction' in created));
      }
    });
    for (const [id, timer] of timers) if (timer.duration === 5000) {
      timers.delete(id); timer.callback();
    }
    await windowEvents.emit('pagehide');
    assert.equal(timers.size, 0, 'Project switch and page teardown clear polling');
  } finally {
    for (const [key, descriptor] of Object.entries(originals)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor); else delete globalThis[key];
    }
  }
});
