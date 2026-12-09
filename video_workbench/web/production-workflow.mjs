const stages = {
  brief: { label: '需求确认', action: '确认需求，继续策划' },
  plan: { label: '联合策划' },
  audio: { label: '全片配音', action: '确认配音，继续制作' },
  assets: { label: '素材预制', action: '确认素材，继续制作' },
  shots: { label: '镜头制作', action: '确认镜头，继续制作' },
  preview: { label: '重点预演', action: '确认预演，继续制作' },
  draft: { label: '草稿渲染', action: '确认草稿，开始整片审阅' },
  review: { label: '审阅打磨', action: '确认审阅结果，进入交付' },
  delivery: { label: '成片交付' },
};
const productionStages = ['audio', 'assets', 'shots', 'preview', 'draft'];
const phaseStage = {
  audio: 'audio', resources: 'assets', module: 'shots', motion: 'shots',
  shot_preview: 'preview', draft: 'draft', completed: 'review',
  scene_space_author: 'shots', scene_space_preview: 'preview', scene_space_review: 'preview',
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

export function getProductionWorkflow(project, run, adopted, reviewBusy = false) {
  if (!usesStagedProduction(project)) return null;
  const historical = !project.workflow_mode;
  const manual = project.workflow_mode === 'manual';
  const allowed = project.workflow_needs_plan ? null : run?.workflow_stages;
  const planned = Array.isArray(allowed)
    ? productionStages.filter(stage => allowed.includes(stage))
    : historical ? historicalStages(run, project.joint_plan) : productionStages;
  const route = ['brief', 'plan', ...planned, 'review', 'delivery'];
  const pending = run?.workflow_checkpoint;
  const delivered = Boolean(!project.workflow_needs_plan && run && adopted && (adopted.run_id === run.id
    || run.sequence_id && adopted.sequence_id === run.sequence_id));
  let current, ready = false;
  if (manual && !project.workflow_brief_confirmed) {
    current = 'brief';
    ready = true;
  } else if (project.workflow_needs_plan || !project.joint_plan?.version_id) {
    current = 'plan';
  } else if (pending && route.includes(pending)) {
    current = pending;
    ready = !(pending === 'review' && reviewBusy);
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
  return { route, current, ready, manual, delivered, historical, deliveryAvailable };
}

const duration = seconds => Number.isFinite(seconds) && seconds > 0
  ? (Math.round(seconds * 100) / 100) + ' 秒' : '';
const resourceKind = { animation: '动画', audio: '声音', image: '图片', video: '视频',
  manim: '预制动画', 'generated-image': '生成图片' };
const resourceStatus = { completed: '已完成', running: '制作中', failed: '制作失败', blocked: '暂停' };

export function createProductionWorkflow({ document, request, refresh, context, onError, onSuccess, onView, onMediaPlay }) {
  const $ = id => document.getElementById(id);
  const workspace = $('workspace');
  const shell = $('production-workflow');
  const list = $('workflow-steps');
  const artifacts = $('workflow-artifacts');
  const settle = $('workflow-confirm');
  const briefEditor = $('workflow-brief-editor');
  const briefScript = $('workflow-brief-script');
  const briefStyle = $('workflow-brief-style');
  const briefDraft = $('workflow-brief-save-draft');
  const briefApply = $('workflow-brief-apply');
  const briefClose = $('workflow-brief-editor-close');
  const briefError = $('workflow-brief-editor-error');
  let projectId, runId, selection, shown, stepSignature, artifactSignature = '', pending = false;
  let toolsOpen = false;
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
      entries = (run?.items ?? []).map(({ title, audio_version_id, audio_seconds }) =>
        ({ title, audio_version_id, audio_seconds }));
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
      ? JSON.stringify([projectId, view, run?.id, entries]) : '';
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
    const { project, adopted, reviewBusy } = value;
    const run = project?.workflow_needs_plan ? null : value.run;
    const workflow = getProductionWorkflow(project, run, adopted, reviewBusy);
    shell.hidden = !workflow;
    if (briefEditor.open && project?.id !== briefEdit?.projectId) briefEditor.close();
    if (!workflow) {
      workspace.classList.toggle('staged-production', false);
      delete workspace.dataset.workflowStage;
      delete workspace.dataset.workflowActive;
      delete workspace.dataset.workflowRun;
      delete workspace.dataset.workflowMode;
      delete workspace.dataset.workflowLabel;
      delete workspace.dataset.workflowHistorical;
      shown = null;
      displayed = null;
      toolsOpen = false;
      renderArtifacts(null, null, null);
      return;
    }
    const { route, current, ready, manual, delivered, historical, deliveryAvailable } = workflow;
    const hasPreviousProduction = Boolean(project.joint_plan?.version_id && project.workflow_brief_revision > 1);
    const showTools = historical || hasPreviousProduction;
    const next = route.indexOf(current);
    if (projectId !== project.id || runId !== run?.id) {
      selection = null;
      if (projectId !== project.id) toolsOpen = false;
      projectId = project.id;
      runId = run?.id;
    }
    const available = key => route.indexOf(key) >= 0
      && (route.indexOf(key) <= next || key === 'delivery' && deliveryAvailable);
    if (selection && !available(selection)) selection = null;
    if (!showTools) toolsOpen = false;
    const view = toolsOpen ? 'tools' : selection ?? current;
    const previous = shown;
    shown = view;
    workspace.classList.toggle('staged-production', !toolsOpen);
    workspace.dataset.workflowStage = view;
    workspace.dataset.workflowActive = current;
    workspace.dataset.workflowRun = run?.status ?? 'new';
    workspace.dataset.workflowMode = historical ? 'existing' : manual ? 'manual' : 'automatic';
    workspace.dataset.workflowLabel = stages[view]?.label ?? '';
    workspace.dataset.workflowHistorical = String(view !== current);
    const status = project.workflow_automation?.state === 'failed'
      ? '自动制作未完成，可查看本阶段的记录。'
      : run?.workflow_checkpoint === 'review' && reviewBusy ? '等待整片评审与打磨结束。' : '';
    $('workflow-status').textContent = [status, project.workflow_brief_draft ? '有待应用的资料草稿。' : ''].filter(Boolean).join(' ');
    $('workflow-status').hidden = !($('workflow-status').textContent);
    $('workflow-mode').textContent = historical ? '已有制作记录' : manual ? '逐步确认' : '全程自动';
    $('workflow-edit-brief').textContent = project.workflow_brief_draft ? '编辑资料草稿'
      : current === 'brief' ? '编辑需求' : '补充参考';
    $('workflow-tools').hidden = !showTools;
    $('workflow-tools').textContent = toolsOpen ? '返回阶段视图' : hasPreviousProduction ? '查看以往制作' : '逐镜工具';
    if (view === 'brief') $('workflow-brief').open = true;
    if (view === 'plan') $('joint-plan-panel').open = true;
    if (['preview', 'shots'].includes(view)) $('workflow-shot-previews').open = true;
    if (view === 'delivery') $('production-formal-versions').open = true;
    $('workflow-back').hidden = view === current || toolsOpen;
    const failed = ['failed', 'cancelled', 'stale'].includes(run?.status)
      || project.workflow_automation?.state === 'failed';
    const signature = JSON.stringify([route, view, current, manual, ready, delivered, failed, deliveryAvailable]);
    if (stepSignature !== signature) {
      const focusedStep = document.activeElement?.dataset.stage;
      stepSignature = signature;
      list.className = 'workflow-step-list workflow-step-count-' + route.length;
      list.replaceChildren(...route.map((key, index) => {
        const done = index < next || key === 'delivery' && delivered;
        const label = done ? '已完成' : !available(key) ? '待解锁'
          : failed ? '未完成'
          : !run && (manual || historical) && productionStages.includes(key) ? '待开始'
          : ready ? '待确认' : key === 'delivery' ? '待采用' : '进行中';
        const item = node('li', null, done ? 'workflow-step-complete' : null);
        if (key === current) item.setAttribute('aria-current', 'step');
        const button = node('button', null, 'workflow-step-button');
        button.type = 'button';
        button.disabled = !available(key);
        button.dataset.stage = key;
        button.setAttribute('aria-pressed', String(key === view));
        if (!Array.isArray(run?.workflow_stages) && ['assets', 'preview'].includes(key)) {
          button.setAttribute('title', '由制作方案决定是否需要这一步');
        }
        const number = node('span', done ? '✓' : index + 1, 'workflow-step-number');
        number.setAttribute('aria-hidden', 'true');
        button.append(number, node('strong', stages[key].label), node('span', label, 'workflow-step-state'));
        item.append(button);
        return item;
      }));
      if (focusedStep && route.includes(focusedStep)) {
        list.querySelector('[data-stage="' + focusedStep + '"]:not(:disabled)')?.focus({ preventScroll: true });
      }
    }
    $('workflow-confirmation').hidden = !(manual && view === current && ready && stages[view]?.action);
    settle.disabled = pending || Boolean(value.unsaved);
    settle.textContent = pending ? '正在确认…' : stages[view]?.action ?? '确认并继续';
    displayed = { project, run, current, view };
    renderArtifacts(view, project, run);
    if (previous !== view) onView(previous, view);
  }

  list.addEventListener('click', event => {
    const button = event.target.closest('button[data-stage]');
    if (!button || button.disabled || !displayed) return;
    toolsOpen = false;
    selection = button.dataset.stage === displayed.current ? null : button.dataset.stage;
    render();
    list.querySelector('[aria-pressed="true"]')?.focus();
  });
  $('workflow-back').addEventListener('click', () => {
    selection = null;
    render();
    list.querySelector('[aria-pressed="true"]')?.focus();
  });
  $('workflow-tools').addEventListener('click', () => {
    toolsOpen = !toolsOpen;
    render();
  });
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
      draftRevision: project.workflow_brief_draft?.revision ?? 0 };
  }

  function showBriefError(message) {
    briefError.textContent = message;
    briefError.hidden = !message;
  }

  $('workflow-edit-brief').addEventListener('click', () => {
    if (!displayed || briefPending || briefEditor.open) return;
    const { project, current } = displayed;
    const brief = currentBrief(project);
    const beforeConfirmation = current === 'brief';
    briefEdit = { ...brief, projectId: project.id };
    briefScript.value = brief.script;
    briefStyle.value = brief.style;
    briefApply.textContent = beforeConfirmation ? '保存需求' : '应用并返回需求确认';
    $('workflow-brief-editor-effect').textContent = beforeConfirmation
      ? '保存后可在需求确认页核对新版资料。'
      : '应用后将回到需求确认，之后重新策划。原方案和产物仍可回看。正在执行的阶段会先保留草稿。'
        + (project.workflow_mode === 'automatic' ? '新版需求将改用逐步确认。' : '');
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
    if (!briefEdit || briefPending || project?.id !== briefEdit.projectId) return;
    const script = briefScript.value.trim();
    const style = briefStyle.value.trim();
    const apply = event.submitter !== briefDraft;
    if (!script) {
      showBriefError('请填写主题与参考资料。');
      briefScript.focus();
      return;
    }
    const saved = currentBrief(project);
    if (saved.draftRevision !== briefEdit.draftRevision || saved.script !== briefEdit.script
      || saved.style !== briefEdit.style) {
      showBriefError('已有更新的资料。请复制本次修改，重新打开编辑窗口后合并。');
      return;
    }
    showBriefError('');
    briefPending = true;
    briefScript.disabled = briefStyle.disabled = briefClose.disabled = briefDraft.disabled = briefApply.disabled = true;
    try {
      const result = await request('/api/v1/projects/' + encodeURIComponent(project.id) + '/workflow/brief', {
        method: 'PATCH',
        body: { expected_revision: project.revision, expected_draft_revision: briefEdit.draftRevision, script, style, apply },
      });
      if (result.applied) {
        selection = null;
        toolsOpen = false;
      }
      if (briefEditor.open) briefEditor.close();
      onSuccess(result.applied ? '需求已保存，等待确认。' : apply
        ? '资料已保存为草稿，可在当前阶段暂停或完成后应用。' : '资料草稿已保存。');
    } catch (error) {
      showBriefError(error?.status === 409 ? '项目已更新。保留了本次编辑，请刷新状态后再试。'
        : error?.message || '保存失败，请稍后重试。');
    } finally {
      try { await refresh(); } catch (error) { onError(error); }
      briefPending = false;
      briefScript.disabled = briefStyle.disabled = briefClose.disabled = briefDraft.disabled = briefApply.disabled = false;
      render();
    }
  });

  return { render };
}
