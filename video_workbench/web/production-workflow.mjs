import { hasRecordingAdoption } from './recording-first.mjs';

const stages = {
  brief: { label: '需求确认', action: '确认需求，继续策划' },
  plan: { label: '联合策划' },
  writing: { label: '文稿策划' },
  recording: { label: '配音与对齐' },
  visuals: { label: '画面策划' },
  audio: { label: '全片配音', action: '确认配音，继续制作' },
  assets: { label: '素材预制', action: '确认素材，继续制作' },
  shots: { label: '镜头制作', action: '确认镜头，继续制作' },
  preview: { label: '重点预演', action: '确认预演，继续制作' },
  draft: { label: '草稿渲染', action: '确认草稿，开始整片审阅' },
  review: { label: '审阅打磨', action: '确认审阅结果，进入交付' },
  delivery: { label: '成片交付' },
};
const productionStages = ['audio', 'assets', 'shots', 'preview', 'draft'];
const planningSteps = ['writing', 'recording', 'visuals'];
const recordingLabels = { assets: '镜头制作', draft: '草稿渲染与审阅', review: '草稿渲染与审阅' };
const narrationIssues = {
  production_run_narration_alignment_pending: '有旁白提示点待核对。请为对应录音导入逐词对齐。',
  production_run_narration_out_of_tolerance: '实录时长超出容限。请回到联合策划调整旁白或分镜。',
  production_run_narration_cue_out_of_range: '关键提示点超出镜头时段。请回到联合策划调整分镜。',
  production_run_film_too_long: '实录和段首尾留白超出全片时长上限。请调整联合策划。',
};
const phaseStage = {
  audio: 'audio', resources: 'assets', module: 'shots', motion: 'shots',
  shot_preview: 'preview', draft: 'draft', completed: 'review',
  scene_space_author: 'shots', scene_space_preview: 'preview', scene_space_review: 'preview',
  scene_space_clip_preview: 'preview', scene_space_repair: 'preview',
  scene_space_planned: 'draft', scene_space_rendering: 'draft',
};

export function usesStagedProduction(project) {
  return Boolean(project && (['manual', 'automatic'].includes(project.workflow_mode)
    || project.production_mode === 'motion' || project.joint_plan?.version_id));
}

function historicalStages(run, plan) {
  return productionStages.filter(stage => {
    if (stage === 'audio') return run?.audio_mode !== 'silent';
    if (stage === 'assets') return run?.phase === 'resources'
      || (run?.resources?.nodes ?? plan?.resource_plan?.nodes ?? []).some(node => node.producer !== 'verified-recording');
    if (stage === 'preview') return !run || phaseStage[run.phase] === 'preview'
      || run.renderer_mode === 'scene-space' || run.items?.some(item => item.shot_preview);
    return true;
  });
}

export function getProductionWorkflow(project, run, adopted, reviewBusy = false, planStale = false, recording,
  recordingFirstEnabled = false, visualPlanning) {
  if (!usesStagedProduction(project)) return null;
  const historical = !project.workflow_mode;
  const manual = project.workflow_mode === 'manual';
  const planning = project.workflow_needs_plan || visualPlanning?.pending;
  const allowed = planning ? null : run?.workflow_stages;
  const silent = project.workflow_needs_plan || !project.joint_plan?.version_id
    ? project.workflow_brief_audio_mode === 'silent'
    : Boolean(project.joint_plan.silent_handoff || run?.audio_mode === 'silent');
  const silentWithoutResources = !run && !project.workflow_needs_plan && project.joint_plan?.silent_handoff
    && !project.joint_plan.resource_plan?.nodes?.length;
  const planned = Array.isArray(allowed)
    ? productionStages.filter(stage => allowed.includes(stage))
    : (historical ? historicalStages(run, project.joint_plan) : productionStages)
      .filter(stage => (!silent || stage !== 'audio') && (!silentWithoutResources || stage !== 'assets'));
  const recordingFirst = recordingFirstEnabled || manual && !silent && (recording || !project.workflow_needs_plan
    && hasRecordingAdoption(project));
  if (recordingFirst && planned.includes('audio')) planned.splice(planned.indexOf('audio'), 1);
  const route = ['brief', 'plan', ...planned, 'review', 'delivery'];
  const pending = run?.workflow_checkpoint;
  const delivered = Boolean(!planning && run && adopted && (adopted.run_id === run.id
    || run.sequence_id && adopted.sequence_id === run.sequence_id));
  let current, ready = false;
  if (manual && !project.workflow_brief_confirmed) {
    current = 'brief';
    ready = true;
  } else if (planning || !project.joint_plan?.version_id || (planStale && !run?.current)) {
    current = 'plan';
  } else if (pending && route.includes(pending)) {
    current = pending;
    ready = !(pending === 'review' && reviewBusy)
      && !(pending === 'audio' && run.staged_narration && run.staged_narration.status !== 'ready');
  } else if (run?.status === 'completed') {
    const automation = project.workflow_automation;
    const awaitingAutomaticReview = !manual && (reviewBusy
      || automation?.state === 'running' && automation.phase !== 'delivery');
    current = (manual && !run.workflow_approved?.includes('review')) || awaitingAutomaticReview
      || historical && !delivered
      ? 'review' : 'delivery';
  } else {
    const buildingShots = manual && run?.phase === 'shot_preview'
      && run.workflow_approved?.includes('shots') !== true;
    const phase = buildingShots ? 'shots' : phaseStage[run?.phase];
    current = route.includes(phase) ? phase : planned[0] ?? 'draft';
  }
  const deliveryAvailable = historical && run?.status === 'completed' && !reviewBusy;
  if (recordingFirst) {
    if (current === 'plan') {
      current = silent ? recording?.status === 'skipped' ? 'visuals' : 'writing'
        : recording?.status === 'confirmed' ? 'visuals'
        : !recording || recording.status === 'writing' ? 'writing' : 'recording';
    }
    // Share a navigation slot, not a confirmation: the active key remains the server checkpoint.
    const steps = ['brief', ...planningSteps, current === 'assets' ? 'assets' : 'shots', 'preview',
      ['review', 'delivery'].includes(current) ? 'review' : 'draft', 'delivery'];
    const noPreview = Array.isArray(allowed) && !allowed.includes('preview');
    return { route: steps, current, ready, manual, delivered, historical, deliveryAvailable,
      recordingFirst: true, noPreview, noRecording: silent };
  }
  return { route, current, ready, manual, delivered, historical, deliveryAvailable };
}

const duration = seconds => Number.isFinite(seconds) && seconds > 0
  ? (Math.round(seconds * 100) / 100) + ' 秒' : '';
const resourceKind = { animation: '动画', audio: '声音', image: '图片', video: '视频',
  manim: '预制动画', 'generated-image': '生成图片' };
const resourceStatus = { completed: '已完成', running: '制作中', failed: '制作失败', blocked: '暂停' };

export function createProductionWorkflow({ document, request, refresh, context, onError, onSuccess, onView,
  onHistoryMediaPause, onMediaPlay }) {
  const $ = id => document.getElementById(id);
  const workspace = $('workspace');
  const shell = $('production-workflow');
  const list = $('workflow-steps');
  const historyButton = $('workflow-open-history');
  const historyView = $('workflow-history-view');
  const artifacts = $('workflow-artifacts');
  const settle = $('workflow-confirm');
  const briefEditor = $('workflow-brief-editor');
  const briefScript = $('workflow-brief-script');
  const briefStyle = $('workflow-brief-style');
  const briefAudio = $('workflow-brief-audio-mode');
  const briefVisualCast = $('workflow-brief-visual-cast');
  const briefSave = $('workflow-brief-save');
  const briefClose = $('workflow-brief-editor-close');
  const briefError = $('workflow-brief-editor-error');
  let projectId, runId, selection, shown, stepSignature, artifactSignature = '', pending = false;
  let toolsOpen = false, historyOpen = false, historySection = null;
  let briefEdit = null, briefPending = false;
  let artifactAudio = [];
  let displayed = null;

  function node(tag, value, className) {
    const element = document.createElement(tag);
    if (value != null) element.textContent = value;
    if (className) element.className = className;
    return element;
  }

  function renderArtifacts(view, project, run) {
    let entries = [];
    if (view === 'assets') {
      const plan = new Map((project.joint_plan?.resource_plan?.nodes ?? []).map(item => [item.id, item]));
      const scenes = new Map((project.scenes ?? []).map(scene => [scene.id, scene]));
      entries = (run?.resources?.nodes ?? []).filter(item => item.producer !== 'verified-recording').map(item => {
        const planned = plan.get(item.id);
        return { ...item, objective: planned?.objective, scene: scenes.get(planned?.placement?.scene_id)?.title };
      });
    } else if (view === 'audio') {
      const evidence = new Map((run?.staged_narration?.scenes ?? []).map(row => [row.scene_id, row]));
      entries = (run?.items ?? []).map(({ title, scene_id, audio_version_id, audio_seconds }) =>
        ({ title, audio_version_id, audio_seconds, evidence: evidence.get(scene_id) }));
    } else if (view === 'shots') {
      const scenes = new Map((project.scenes ?? []).map(scene => [scene.id, scene]));
      entries = (run?.items ?? []).map(item => {
        const scene = scenes.get(item.scene_id);
        return {
          title: item.title, duration_seconds: item.duration_seconds,
          finished: Boolean(item.module_version_id || item.motion_version_id || item.world_source_sha256),
          started: Boolean(item.module_operation_id || item.motion_operation_id),
          visual: scene?.visual_description, steps: scene?.joint_plan?.visual_steps,
        };
      });
    }
    const signature = ['audio', 'assets', 'shots'].includes(view)
      ? JSON.stringify([projectId, view, run?.id, view === 'audio' && run?.current && run?.workflow_checkpoint, entries]) : '';
    if (artifactSignature === signature) return;
    artifactSignature = signature;
    for (const audio of artifactAudio) audio.pause();
    artifactAudio = [];
    artifacts.hidden = !signature || !entries.length;
    artifacts.replaceChildren();
    if (artifacts.hidden) return;
    const rows = node('ol', null, 'workflow-artifact-list');
    for (const [index, item] of entries.entries()) {
      const row = node('li');
      if (view === 'assets') {
        const label = resourceKind[item.kind] ?? item.kind ?? '素材';
        row.append(node('strong', label + ' ' + (index + 1)),
          node('p', resourceStatus[item.status] ?? '待制作', 'field-note'));
        if (typeof item.objective === 'string') row.append(node('p', item.objective, 'workflow-artifact-note'));
        if (item.scene) row.append(node('p', '使用镜头 · ' + item.scene, 'field-note'));
        if (item.resource_version_id) row.append(node('p', '素材版本 ' + item.resource_version_id, 'field-note'));
      } else {
        row.append(node('strong', (index + 1) + '. ' + (item.title ?? '')));
        if (view === 'audio' && item.audio_version_id) {
          const audio = node('audio');
          audio.controls = true;
          audio.preload = 'none';
          audio.src = '/api/v1/audio-versions/' + encodeURIComponent(item.audio_version_id) + '/audio';
          audio.setAttribute('aria-label', '试听 ' + (item.title ?? '第 ' + (index + 1) + ' 段'));
          audio.addEventListener('play', () => {
            for (const other of artifactAudio) if (other !== audio) other.pause();
            onMediaPlay();
          });
          artifactAudio.push(audio);
          row.append(node('p', duration(item.audio_seconds), 'field-note'), audio);
          if (item.evidence) {
            const timing = item.evidence.duration;
            row.append(node('p', `旁白估时 ${duration(timing.estimated_seconds)}，容限 ±${duration(timing.tolerance_seconds)}`,
              'field-note'));
            for (const cue of item.evidence.cues) {
              const status = cue.status === 'resolved' ? `全片 ${Math.round(cue.production_seconds * 100) / 100} 秒`
                : cue.status === 'out_of_range' ? '超出镜头时段' : '待核对';
              row.append(node('p', `${cue.shot_id} · ${status}`, 'field-note'));
            }
            if (run.current && run.workflow_checkpoint === 'audio') {
              const label = node('label', '导入或更新逐词对齐（JSON）');
              const file = node('input');
              file.type = 'file';
              file.accept = '.json,application/json';
              file.addEventListener('change', async () => {
                if (!file.files?.length) return;
                file.disabled = true;
                try {
                  if (file.files[0].size > 4 * 1024 * 1024) throw new Error('逐词对齐文件过大。');
                  const alignment = JSON.parse(await file.files[0].text());
                  const body = { expected_binding_sha256: item.evidence.binding_sha256, alignment };
                  const path = '/api/v1/production-runs/' + encodeURIComponent(run.id)
                    + '/audio-versions/' + encodeURIComponent(item.audio_version_id) + '/word-alignment';
                  await request(path, { method: 'POST', body });
                } catch (error) { onError(error); }
                finally {
                  try { await refresh(); } catch (error) { onError(error); }
                  file.value = ''; file.disabled = false;
                }
              });
              label.append(file);
              row.append(label);
            }
          }
        } else if (view === 'audio') {
          row.append(node('p', '待生成录音', 'field-note'));
        } else {
          const status = item.finished ? '画面已编排' : item.started ? '正在编排画面' : '待编排画面';
          row.append(node('p', [status, duration(item.duration_seconds)].filter(Boolean).join(' · '), 'field-note'));
          if (typeof item.visual === 'string') row.append(node('p', item.visual, 'workflow-artifact-note'));
          if (Array.isArray(item.steps) && item.steps.some(step => typeof step === 'string')) {
            const steps = node('ul', null, 'workflow-visual-steps');
            for (const step of item.steps) if (typeof step === 'string') steps.append(node('li', step));
            row.append(steps);
          }
        }
      }
      rows.append(row);
    }
    artifacts.append(rows);
  }

  function render() {
    const value = context();
    const { project, adopted, reviewBusy, planHistory, runHistory, planStale } = value;
    const run = project?.workflow_needs_plan || value.visualPlanning?.pending ? null : value.run;
    const workflow = getProductionWorkflow(project, run, adopted, reviewBusy, planStale, value.recordingFirst,
      value.recordingFirstEnabled, value.visualPlanning);
    shell.hidden = !workflow;
    historyButton.hidden = !workflow;
    if (briefEditor.open && project?.id !== briefEdit?.projectId) briefEditor.close();
    if (!workflow) {
      workspace.classList.toggle('staged-production', false);
      $('workflow-brief-actions').hidden = true;
      $('workflow-confirmation').hidden = true;
      $('workflow-stage-actions').hidden = true;
      delete workspace.dataset.workflowStage;
      delete workspace.dataset.workflowPlanning;
      delete workspace.dataset.recordingFirst;
      delete workspace.dataset.workflowActive;
      delete workspace.dataset.workflowRun;
      delete workspace.dataset.workflowMode;
      delete workspace.dataset.workflowLabel;
      delete workspace.dataset.workflowHistorical;
      delete workspace.dataset.workflowHistory;
      shown = null;
      displayed = null;
      toolsOpen = false;
      historyOpen = false;
      historySection = null;
      historyView.hidden = true;
      historyButton.setAttribute('aria-expanded', 'false');
      renderArtifacts(null, null, null);
      return;
    }
    const { route, current, ready, manual, delivered, historical, deliveryAvailable } = workflow;
    const next = route.indexOf(current);
    if (projectId !== project.id) {
      selection = null;
      toolsOpen = false;
      historyOpen = false;
      historySection = null;
      projectId = project.id;
    } else if (runId !== run?.id && selection !== 'brief') {
      selection = null;
    }
    runId = run?.id;
    const available = key => !(key === 'recording' && workflow.noRecording) && route.indexOf(key) >= 0
      && (route.indexOf(key) <= next || key === 'delivery' && deliveryAvailable);
    if (selection && !available(selection)) selection = null;
    if (!historical) toolsOpen = false;
    const view = historyOpen ? 'history' : toolsOpen ? 'tools' : selection ?? current;
    const previous = shown;
    shown = view;
    workspace.classList.toggle('staged-production', !toolsOpen);
    const stageLabel = key => workflow.recordingFirst && recordingLabels[key] || stages[key]?.label;
    workspace.dataset.workflowStage = planningSteps.includes(view) ? 'plan' : view;
    workspace.dataset.workflowActive = planningSteps.includes(current) ? 'plan' : current;
    if (planningSteps.includes(view)) workspace.dataset.workflowPlanning = view;
    else delete workspace.dataset.workflowPlanning;
    if (workflow.recordingFirst) workspace.dataset.recordingFirst = 'true';
    else delete workspace.dataset.recordingFirst;
    workspace.dataset.workflowRun = run?.status ?? 'new';
    workspace.dataset.workflowMode = historical ? 'existing' : manual ? 'manual' : 'automatic';
    workspace.dataset.workflowLabel = stageLabel(view) ?? '';
    workspace.dataset.workflowHistorical = String(view !== current);
    const shownHistory = historySection === 'runs' && runHistory ? 'runs' :
      planHistory ? 'plans' : runHistory ? 'runs' : '';
    workspace.dataset.workflowHistory = shownHistory;
    historyView.hidden = !historyOpen;
    $('workflow-history-tabs').hidden = !shownHistory;
    $('workflow-history-empty').hidden = Boolean(shownHistory);
    for (const [section, available] of [['plans', planHistory], ['runs', runHistory]]) {
      const tab = $('workflow-history-' + section);
      tab.disabled = !available;
      tab.setAttribute('aria-pressed', String(section === shownHistory));
    }
    historyButton.setAttribute('aria-expanded', String(historyOpen));
    $('workflow-status').textContent = narrationIssues[view === 'audio' ? run?.staged_narration?.reason : null]
      ?? (project.workflow_automation?.state === 'failed'
      ? '自动制作未完成，可查看本阶段的记录。'
      : project.workflow_automation?.state === 'waiting'
        ? (project.workflow_automation.error === 'joint_plan_fact_confirmation_pending' ? '待人工确认策划事实。'
          : project.workflow_automation.error === 'direction_cast_required' ? '请在导演方案中查看主角试演，确认发布后自动继续制作。'
          : '待制作适配。')
      : run?.workflow_checkpoint === 'review' && reviewBusy ? '等待整片评审与打磨结束。' : '');
    $('workflow-status').hidden = !($('workflow-status').textContent);
    $('workflow-mode').textContent = historical ? '已有制作记录' : manual ? '逐步确认' : '全程自动';
    const briefAudioMode = project.workflow_brief_audio_mode ?? (project.joint_plan?.silent_handoff ? 'silent' : 'narration');
    $('workflow-brief-audio-summary').hidden = !value.silentPlanning && briefAudioMode !== 'silent';
    $('workflow-brief-audio-value').textContent = briefAudioMode === 'silent' ? '无旁白，按画面节拍策划' : '有旁白';
    $('workflow-brief-actions').hidden = view !== 'brief';
    $('workflow-visual-hint').hidden = !value.visualPlanning;
    $('workflow-tools').hidden = !historical || historyOpen;
    $('workflow-tools').textContent = toolsOpen ? '返回阶段视图' : '逐镜工具';
    if (view === 'brief') $('workflow-brief').open = true;
    if (view === 'plan' || view === 'history' || planningSteps.includes(view)) $('joint-plan-panel').open = true;
    if (['preview', 'shots', 'history'].includes(view)) $('workflow-shot-previews').open = true;
    if (view === 'delivery' || view === 'history') $('production-formal-versions').open = true;
    $('workflow-back').hidden = view === current || toolsOpen;
    const failed = ['failed', 'cancelled', 'stale'].includes(run?.status)
      || project.workflow_automation?.state === 'failed';
    const retryPlanning = current === value.creativeRetryStage || current === 'visuals' && value.technicalRetryAvailable;
    const awaitingVisuals = current === 'visuals' && Boolean(value.visualPlanning?.token);
    const signature = JSON.stringify([route, view, current, manual, ready, delivered, failed, deliveryAvailable,
      workflow.noPreview, workflow.noRecording, retryPlanning, awaitingVisuals]);
    if (stepSignature !== signature) {
      const focusedStep = document.activeElement?.dataset.stage;
      stepSignature = signature;
      list.className = 'workflow-step-list workflow-step-count-' + route.length;
      list.replaceChildren(...route.map((key, index) => {
        const skipped = key === 'preview' && workflow.noPreview || key === 'recording' && workflow.noRecording;
        const done = !skipped && (index < next || key === 'delivery' && delivered);
        const label = skipped ? key === 'recording' ? '不适用' : '无需抽样'
          : done ? '已完成' : !available(key) ? '待解锁'
          : key === current && retryPlanning ? '待重试'
          : key === 'visuals' && awaitingVisuals ? '待确认'
          : failed ? '未完成'
          : !run && (manual || historical) && productionStages.includes(key) ? '待开始'
          : ready ? '待确认' : key === 'delivery' ? '待采用' : '进行中';
        const item = node('li', null, done ? 'workflow-step-complete' : null);
        if (key === current) item.setAttribute('aria-current', 'step');
        const button = node('button', null, 'workflow-step-button');
        button.type = 'button';
        button.disabled = skipped || !available(key);
        button.dataset.stage = key;
        button.setAttribute('aria-pressed', String(key === view));
        if (!Array.isArray(run?.workflow_stages) && ['assets', 'preview'].includes(key)) {
          button.setAttribute('title', '由制作方案决定是否需要这一步');
        }
        const number = node('span', done ? '✓' : index + 1, 'workflow-step-number');
        number.setAttribute('aria-hidden', 'true');
        button.append(number, node('strong', stageLabel(key)), node('span', label, 'workflow-step-state'));
        item.append(button);
        return item;
      }));
      if (focusedStep && route.includes(focusedStep)) {
        list.querySelector('[data-stage="' + focusedStep + '"]:not(:disabled)')?.focus({ preventScroll: true });
      }
    }
    const canConfirm = manual && view === current && ready && Boolean(stages[view]?.action);
    $('workflow-confirmation').hidden = !canConfirm;
    $('workflow-stage-actions').hidden = view !== 'brief' && !canConfirm;
    settle.disabled = pending || Boolean(value.unsaved);
    settle.textContent = pending ? '正在确认…' : stages[view]?.action ?? '确认并继续';
    displayed = { project, run, current, view };
    renderArtifacts(view, project, run);
    if (previous !== view) onView(previous, view);
  }

  function selectStage(button) {
    if (!button || button.disabled || !displayed) return;
    toolsOpen = false;
    historyOpen = false;
    selection = button.dataset.stage === displayed.current ? null : button.dataset.stage;
    render();
    list.querySelector('[aria-pressed="true"]')?.focus();
  }
  list.addEventListener('click', event => selectStage(event.target.closest('button[data-stage]')));
  function viewRecording() {
    if (displayed?.view === 'visuals') selectStage(list.querySelector('button[data-stage="recording"]'));
  }
  $('workflow-back').addEventListener('click', () => {
    historyOpen = false;
    selection = null;
    render();
    list.querySelector('[aria-pressed="true"]')?.focus();
  });
  $('workflow-tools').addEventListener('click', () => {
    toolsOpen = !toolsOpen;
    render();
  });
  historyButton.addEventListener('click', () => {
    if (!displayed) return;
    historyOpen = !historyOpen;
    toolsOpen = false;
    selection = null;
    render();
    if (historyOpen) $('workflow-history-heading').focus();
  });
  for (const section of ['plans', 'runs']) {
    $('workflow-history-' + section).addEventListener('click', event => {
      if (!historyOpen || event.currentTarget?.disabled) return;
      if (section === 'plans') onHistoryMediaPause();
      historySection = section;
      render();
    });
  }
  settle.addEventListener('click', async () => {
    if (!displayed || pending || settle.disabled || $('workflow-confirmation').hidden) return;
    const { project, run, view } = displayed;
    const path = view === 'brief'
      ? '/api/v1/projects/' + encodeURIComponent(project.id) + '/workflow/confirm-brief'
      : '/api/v1/production-runs/' + encodeURIComponent(run.id) + '/workflow/confirm';
    pending = true;
    render();
    try {
      const body = view === 'brief' ? { expected_revision: project.revision } : { checkpoint: view };
      if (view === 'audio' && run.staged_narration?.review_sha256) {
        body.audio_evidence_sha256 = run.staged_narration.review_sha256;
      }
      await request(path, { method: 'POST', body });
    } catch (error) {
      onError(error);
    } finally {
      try { await refresh(); } catch (error) { onError(error); }
      pending = false;
      render();
    }
  });

  function currentBrief(project) {
    const saved = project.workflow_brief_draft ?? project;
    return { script: saved.script ?? '', style: saved.style ?? '',
      audioMode: project.workflow_brief_audio_mode ?? 'narration',
      visualCast: project.workflow_brief_visual_cast ?? 'auto',
      draftRevision: project.workflow_brief_draft?.revision ?? 0 };
  }

  function showBriefError(message) {
    briefError.textContent = message;
    briefError.hidden = !message;
  }

  $('workflow-edit-brief').addEventListener('click', () => {
    if (displayed?.view !== 'brief' || briefPending || briefEditor.open) return;
    const { project, current } = displayed;
    const brief = currentBrief(project);
    briefEdit = { ...brief, projectId: project.id };
    briefScript.value = brief.script;
    briefStyle.value = brief.style;
    briefStyle.readOnly = Boolean(context().visualPlanning);
    const available = context().silentPlanning;
    $('workflow-brief-audio-choice').hidden = !available && brief.audioMode !== 'silent';
    briefAudio.value = brief.audioMode;
    briefVisualCast.value = brief.visualCast;
    briefVisualCast.disabled = Boolean(context().visualPlanning);
    $('workflow-brief-editor-effect').textContent = current === 'brief'
      ? '保存后请确认新版需求，再开始联合策划。'
      : (briefStyle.readOnly ? '请在第 4 阶段「画面策划」调整视觉表现。' : '')
        + '修改需求后请重新确认，后续阶段将从文稿策划重新开始。之前的方案和产物仍可回看。'
        + (project.workflow_mode === 'automatic' ? '新版需求将改用逐步确认。' : '');
    if (briefVisualCast.disabled) $('workflow-brief-editor-effect').textContent += ' 人物出镜请在第 4 阶段「画面策划」调整，提交时会保留已确认的录音。';
    showBriefError('');
    briefEditor.showModal();
  });

  briefClose.addEventListener('click', () => {
    if (!briefPending) briefEditor.close();
  });
  briefEditor.addEventListener('cancel', event => {
    if (briefPending) event.preventDefault();
  });
  $('workflow-brief-form').addEventListener('submit', async event => {
    event.preventDefault();
    const { project } = context();
    if (!briefEdit || briefPending || displayed?.view !== 'brief' || project?.id !== briefEdit.projectId) return;
    const script = briefScript.value.trim();
    const style = briefStyle.value.trim();
    if (!script) {
      showBriefError('请填写主题与参考资料。');
      briefScript.focus();
      return;
    }
    const saved = currentBrief(project);
    if (saved.draftRevision !== briefEdit.draftRevision || saved.script !== briefEdit.script
      || saved.style !== briefEdit.style || saved.audioMode !== briefEdit.audioMode
      || saved.visualCast !== briefEdit.visualCast) {
      showBriefError('已有更新的资料。请复制本次修改，重新打开编辑窗口后合并。');
      return;
    }
    showBriefError('');
    briefPending = true;
    briefScript.disabled = briefStyle.disabled = briefAudio.disabled = briefClose.disabled = briefSave.disabled = true;
    briefVisualCast.disabled = true;
    const body = { expected_revision: project.revision, script, style };
    if (briefAudio.value !== saved.audioMode) body.audio_mode = briefAudio.value;
    if (briefVisualCast.value !== saved.visualCast) body.visual_cast = briefVisualCast.value;
    try {
      await request('/api/v1/projects/' + encodeURIComponent(project.id) + '/workflow/brief', {
        method: 'PATCH',
        body,
      });
      selection = null;
      toolsOpen = false;
      if (briefEditor.open) briefEditor.close();
      onSuccess('需求已保存。');
    } catch (error) {
      const message = error?.message || '保存失败，请稍后重试。';
      showBriefError(error?.status === 409 ? message + ' 本次编辑仍在当前窗口。' : message);
    } finally {
      try { await refresh(); } catch (error) { onError(error); }
      briefPending = false;
      briefScript.disabled = briefStyle.disabled = briefAudio.disabled = briefClose.disabled = briefSave.disabled = false;
      briefVisualCast.disabled = Boolean(context().visualPlanning);
      render();
    }
  });

  return { render, viewRecording };
}
