import { createCanvasContinuityControls } from './canvas-continuity-controls.mjs';
import {layerControls} from './production-layer-panel.mjs';
import { appendShotPipeline, createLocalPreview, gpuFallbackLabel } from './production-local-previews.mjs';
import { createCharacterStudiesPanel } from './character-studies.mjs';
import { createDirectionPanel } from './film-direction.mjs';
/** One explicit whole-video production intent; media stays a draft for review. */
import { mutationErrorLabel, speechVoiceName } from './model.mjs';
import { createGitPreviewsPanel } from './git-previews.mjs';
import { createProductionSelectionPanel } from './production-selection.mjs';
import { hasRecordingAdoption } from './recording-first.mjs';
import { appendAesthetics } from './refinements.mjs';

const TERMINAL = new Set(['completed', 'failed', 'cancelled', 'stale']);
const STATUS = { queued: '等待制作', running: '制作中', completed: '草稿待审阅', failed: '制作未完成', cancelled: '已取消', stale: '项目内容已变化' };
const PHASE = { character_continuity:'等待角色跨镜头六项复核', audio: '制作全片配音', resources: '按方案准备动画与声音资源', motion: '按实际录音制作动画', module: '编排完整视频画面', shot_preview: '预览与评审重点镜头', draft: '渲染整片草稿', completed: '草稿待审阅' };
Object.assign(PHASE,{scene_space_author:'规划并绘制完整场景',scene_space_preview:'制作取景预演',
  scene_space_clip_preview:'制作短片预演',scene_space_repair:'修正本次预演画面',
  scene_space_review:'核对预演画面',scene_space_planned:'准备场景漫游',scene_space_rendering:'渲染完整漫游'});
const animationReady = (run, item) => run.renderer_mode === 'scene-space'
  ? Boolean(item.world_source_sha256 && item.scene_space_plan_sha256===run.scene_space?.plan_sha256)
  : run.renderer_mode === 'hyperframes-film'
  ? Boolean(item.module_version_id) : Boolean(item.motion_version_id);
const uncertain = error => typeof error === 'string' && /uncertain|unconfirmed/.test(error);
export const productionRunUnresolved = run => Boolean(run?.id && (!TERMINAL.has(run.status)
  || run.blocked_reason || run.draining === true || uncertain(run.error) || run.items?.some(item => uncertain(item.error))));
const pathFor = id => `/api/v1/projects/${encodeURIComponent(id)}/production-runs`;
const positive = value => typeof value === 'number' && Number.isFinite(value) && value > 0;
const seconds = value => Math.round(value * 1000) / 1000;
const renderingAdmissionPending = value => Boolean((value.project?.joint_plan?.rendering_intent
  || value.project?.joint_plan?.silent_handoff)
  && value.renderingAdmission === null);
const audioModes = value => {
  const modes = value.renderingAdmission?.audio_modes;
  if (hasRecordingAdoption(value.project)) return ['narration'];
  if (value.project?.joint_plan?.silent_handoff) return modes ? modes.filter(mode => mode === 'silent') : ['silent'];
  return modes ?? (value.settings?.scene_space_production === true ? ['narration', 'silent'] : ['narration']);
};

export function productionResourceProgress(run) {
  const nodes = Array.isArray(run?.resources?.nodes)
    ? run.resources.nodes.filter(node => node?.producer !== 'verified-recording') : [];
  if (!nodes.length) return '';
  const ready = nodes.filter(node => node.status === 'completed' && node.stop_proven === true).length;
  return `预制资源 ${ready}/${nodes.length}`;
}

/** Current-content projection is independent of the history dropdown. */
export function currentProductionRun(project, runs = []) {
  if (!project?.id || !project.joint_plan?.version_id || !project.scenes?.length) return null;
  const matching = runs.filter(run => run.project_id === project.id && run.current === true
    && run.joint_plan_version_id === project.joint_plan.version_id
    && Array.isArray(run.items) && run.items.length === project.scenes.length
    && new Set(run.items.map(item => item.scene_id)).size === project.scenes.length
    && project.scenes.every((scene, index) => run.items[index].scene_id === scene.id))
    .sort((a, b) => Number(a.created_at ?? 0) - Number(b.created_at ?? 0));
  const latest = matching.at(-1);
  // A newer failed attempt must not borrow older successful candidates.
  return latest && ['queued', 'running', 'completed'].includes(latest.status)
    && !latest.error && !latest.blocked_reason && latest.draining !== true ? latest : null;
}

export function productionRunDraftReady(run) {
  return Boolean(run?.status === 'completed' && run.current === true && run.draft_render_id
    && !run.error && !run.blocked_reason && run.draining !== true
    && run.items?.length && run.items.every(item => item.candidate_current === true
      && (run.audio_mode==='silent' ? item.audio_status==='not_requested' && item.audio_version_id==null
        : item.audio_version_id) && animationReady(run, item) && !item.error));
}

export function productionRunActualSeconds(run, renders = []) {
  if (!productionRunDraftReady(run)) return null;
  const render = renders.find(item => item.id === run.draft_render_id && item.status === 'completed'
    && item.selection === 'draft_only' && item.content_state === 'current'
    && positive(item.actual_duration_seconds));
  return render?.actual_duration_seconds ?? null;
}

export function productionRunErrorLabel(code) {
  const labels = {
    character_continuity_review_required:'角色升级已重做相关镜头，请逐镜头与衔接填写六项复核后继续。',
    character_upgrade_reference_evidence_required:'无法核实旧角色的全部实际引用，原镜头和录音已保留，暂不能升级。',
    direction_incompatible: '请按已采用的导演方案试制，不可另选独立角色或复用原镜头。',
    direction_plan_required: '请先采用包含主角试演的画面策划方案。',
    direction_cast_required: '请先完成主角试演并发布角色。',
    direction_changed: '导演方案的依据已变更，请刷新方案后重新选择。',
    direction_cast_failed: '角色原画或试演未通过，请查看角色设计与试演记录。',
    direction_busy: '当前项目已有原画或试演任务，请先查看任务进度。',
    direction_automatic_consent_required: '自动项目按创建时的授权安排角色试演和发布。',
    character_trial_required: '已发布角色仅适用于 Canvas 整片工作流，请核对首段渲染方案并关闭分层协作。',
    character_canvas_required: '本项目首段没有 Canvas 方案。请在画面策划中加入 Canvas 整片工作流，或取消指定角色。',
    character_preview_prefab_conflict: '首段包含 Manim 或 Python2D 预制动画，角色试制预览暂时无法加载。可调整首段画面策划，或取消指定角色。',
    character_not_published: '此角色尚未在当前项目中发布，请刷新试演记录并重新选择。',
    production_shot_spatial_review_required: '关键镜头的空间和光照验收尚未通过。可查看镜头预演和评审意见。',
    production_shot_spatial_review_unavailable: '当前制作路线无法执行关键镜头验收。',
    production_run_module_reuse_spatial_review_required: '要沿用的关键镜头缺少该版本的验收记录。',
    scene_space_preview_quality_not_met:'预演画面尚未达到本次目标，已保留预演和意见，尚未导出整片。',
    scene_space_review_frame_transport_incomplete:'预演审阅尚未完成，已保留原画面并停止后续导出。',
    scene_space_export_budget_unavailable:'制作额度不足或实际用量尚未确认，已保留已有结果。',
    scene_space_usage_unknown:'部分实际用量尚未确认，已保留已有结果，暂未完成整片。',
    scene_space_budget_exhausted:'本次制作额度已用尽，已保留预演与已有结果。',
    scene_space_render_budget_insufficient:'本次可用渲染时间不足，已保留规划和已有预演，没有继续导出整片。',
    scene_space_preview_coverage_budget_exceeded:'本次场景覆盖超过预演限额，已保留规划和绘制结果，尚未启动整片导出。',
    scene_space_model_budget_unavailable:'本次学习与评审额度不足或用量未确认，已保留预演，没有继续导出整片。',
    scene_space_budget_unavailable:'本次制作额度不足或用量未确认，已保留规划和已有预演。',
    scene_space_budget_reservation_exceeded:'剩余制作额度不足，已保留规划和已有预演。',
    scene_space_repair_plan_changed:'本次修正改变了原场景规划，未采用修改，已保留原预演。',
    scene_space_repair_unchanged:'本次修正未产生有效修改，已保留原预演和意见。',
    scene_space_preview_samples_missing:'短片预演的画面证据不完整，已停止后续导出。',
    production_run_film_plan_too_long: '当前有声成片最长 10 分钟，请先缩短制作方案。尚未开始配音。',
    production_run_film_too_long: '实际录音与留白超过当前 10 分钟制作上限，已保留录音，请缩短内容后再制作。',
    production_run_film_configuration_changed: '制作服务版本已变化，已暂停后续制作。已有结果保留，请重新核对。',
    film_creation_configuration_changed: '制作服务版本已变化，已暂停后续制作。已有结果保留，请重新核对。',
    spatial_rendering_engine_unavailable: '已采用方案的渲染引擎当前不可用，请返回整片方案重新规划。',
    spatial_rendering_required_features_unavailable: '渲染引擎缺少已采用方案要求的能力，请返回整片方案查看。',
    spatial_rendering_route_unavailable: '当前暂无可用的渲染路径，请重新读取整片方案。',
    production_run_film_unavailable: '整片制作依赖暂未就绪，请稍后再试。',
    production_runs_disabled: '整片草稿制作暂未启用，已有草稿仍可查看。',
    production_skill_new_plan_required: '请先重新统筹并采用整片方案，以固定本次制作的技能版本。已有作品保留。',
    production_run_in_progress: '项目已有整片制作任务，请等待完成或申请取消。',
    production_run_project_busy: '项目还有其他制作任务，请等待结束后再制作整片草稿。',
    production_run_inputs_changed: '已采用方案、文稿或配音设置已变化，已停止后续制作；请核对当前内容。',
    production_run_cancellation_pending: '已申请取消，正在等待制作任务确认停止；请继续读取状态。',
    production_run_stale: '项目内容或音色已变化，请核对并采用匹配当前内容的整片方案。',
    joint_plan_stale: '整片方案与当前内容不匹配，请重新核对方案。',
    speech_upstream_unavailable: '配音服务暂时不可用，本次配音未完成。',
    missing_current_audio: '旁白录音暂未准备好，后续动画尚未开始。',
  };
  if (uncertain(code)) return '上游任务的真实结果尚未确认，已停止后续制作；请读取原任务状态，不要重复生成。';
  return labels[code] ?? '本次制作未完成，已保留生成记录和成功结果；请核对问题后再处理。';
}

export function createProductionRunRequest(project, { unsaved = false, busy = false, audioMode, runs = [] } = {}) {
  if (!project?.id || !Number.isInteger(project.revision)) throw new Error('请先读取项目。');
  if (unsaved) throw new Error('请先保存或重新载入未保存的修改，再制作整片草稿。');
  if (busy) throw new Error('项目已有制作任务，请等待结束或申请取消。');
  if (!project.joint_plan?.version_id || !project.scenes?.length) throw new Error('请先审阅并采用一份整片制作方案。');
  if (project.joint_plan.silent_handoff) audioMode = 'silent';
  if (hasRecordingAdoption(project) && audioMode === 'silent') {
    throw new Error('此方案已绑定正式录音，不能改为无旁白制作。');
  }
  if (audioMode!==undefined && !['narration','silent'].includes(audioMode)) throw new Error('请选择有效的声音方式。');
  const body = {
    expected_revision: project.revision, joint_plan_version_id: project.joint_plan.version_id,
    ...(audioMode===undefined?{}:{audio_mode:audioMode}),
  };
  if (!hasRecordingAdoption(project) && project.joint_plan.scene_adaptation?.status === 'ready') {
    const mode = audioMode ?? 'narration';
    const source = runs.filter(run => run.project_id === project.id && run.staged_plan === true
      && run.joint_plan_version_id !== project.joint_plan.version_id && run.status === 'completed'
      && run.renderer_mode === 'hyperframes-film' && (run.audio_mode ?? 'narration') === mode
      && !run.error && !run.blocked_reason && !run.draining)
      .sort((left, right) => Number(right.created_at ?? 0) - Number(left.created_at ?? 0))[0];
    if (source) {
      if (mode === 'narration') body.reuse_staged_recordings_from_run_id = source.id;
      if (project.scenes.length > 1) body.reuse_staged_final_cut_from_run_id = source.id;
    }
  }
  return { path: pathFor(project.id), body };
}

export function createProductionRunsPanel({ document, getContext, request, refresh,
  onError, onSuccess, onChange = () => {}, onMediaPlay = () => {},
  makeRequestKey = () => `production-run:${globalThis.crypto.randomUUID()}`, makeGitRequestKey, makeSelectionRequestKey,
  makeStudyKey, confirmPublish, makeDirectionKey, confirmAbandon }) {
  const $ = id => document.getElementById(id);
  async function openViewing(url, kind) {
    const dialog = document.createElement('dialog');
    dialog.className = 'preview-viewing';
    const close = text('button', '退出');
    const note = text('p', '正在准备视频…');
    const video = document.createElement('video');
    dialog.append(close, note);
    document.body.append(dialog);
    dialog.showModal();
    close.onclick = () => dialog.close();
    dialog.onclose = () => { video.pause(); video.removeAttribute('src'); video.load(); dialog.remove(); };
    try {
      const path = new URL(url).pathname.replace(/video$/, 'viewings');
      const first = await request(path, { method: 'POST', body: { reviewer_kind: kind }, idempotencyKey: makeRequestKey() });
      if (!dialog.open) return;
      const play = text('button', '开始观看');
      video.playsInline = true;
      video.disablePictureInPicture = true;
      video.src = url;
      video.hidden = true;
      dialog.append(video, play);
      note.textContent = '请看完这段视频，再说说你看到了什么。';
      let invalid = false;
      const stop = () => {
        invalid = true;
        video.pause();
        play.hidden = true;
        note.textContent = '播放中断，请退出后重新观看。';
      };
      video.onseeking = video.onratechange = video.onerror = stop;
      play.onclick = async () => {
        onMediaPlay();
        play.hidden = true;
        video.hidden = false;
        note.textContent = '';
        try { await video.play(); } catch { stop(); }
      };
      video.onended = () => {
        if (invalid || video.played.length !== 1 || video.played.start(0) > 0.1 ||
            video.played.end(0) < first.duration_seconds - 0.1) return stop();
        video.hidden = true;
        note.textContent = '请按自己的理解回答。可以说不知道，请勿填写姓名。';
        const fields = ['刚才发生了什么？', '最先注意到什么？', '记住了哪句话？（可选）', '哪里没看懂？（可选）']
          .map((title, i) => {
            const label = text('label', title);
            const input = document.createElement('textarea');
            input.maxLength = i === 3 ? 1000 : 2000;
            label.append(input);
            dialog.append(label);
            return input;
          });
        const save = text('button', '保存复述');
        dialog.append(save);
        const key = makeRequestKey();
        save.onclick = async () => {
          const [what_happened, noticed_first, remembered_sentence, unsure] = fields.map(f => f.value.trim());
          if (!what_happened || !noticed_first) { note.textContent = '请回答前两个问题。'; return; }
          save.disabled = true;
          try {
            await request('/api/v1/review-passes/' + encodeURIComponent(first.id) + '/recall',
              { method: 'POST', idempotencyKey: key, body: { what_happened, noticed_first,
                remembered_sentence, uncertainties: unsure ? [unsure] : [] } });
            dialog.close();
            onSuccess('复述已保存。');
          } catch { save.disabled = false; note.textContent = '复述未保存，请稍后重试。'; }
        };
      };
    } catch { note.textContent = '视频暂不可用，请退出后重试。'; }
  }

  const lists = new Map(), selected = new Map(), sequences = new Map(), errors = new Map();
  const historySelections = new Map();
  const busy = new Set(), unresolvedStarts = new Map(), cancelPending = new Set(), loaded = new Map();
  const scopePending = new Set();
  const audioChoices = new Map();
  let sequence = 0, mediaKey = null, previewRange = null, pendingSeek = null, unavailableSeek = null;
  let renderedItemsKey = null, archivedAudio = [];
  const localPreviews = new Map();
  let inheritanceProject = null;
  const context = () => getContext();
  const characters = createCharacterStudiesPanel({
    document, getContext, request, onChange:notify, makeKey:makeStudyKey, confirmPublish,
    onMediaPlay: () => { $('production-run-video').pause(); pauseArchivedAudio(); onMediaPlay(); },
  });
  const directions = createDirectionPanel({
    document, getContext, request, onChange:notify, showStudy:characters.reveal, makeKey:makeDirectionKey, confirmAbandon,
  });
  const gitPreviews = createGitPreviewsPanel({
    document, getContext, request, refresh, notify, onError, onSuccess, makeRequestKey: makeGitRequestKey,
    selectPlayer: id => productionSelection.clearPlayer(id),
    reloadFormalVersions: (id, epoch) => productionSelection.load(id, epoch),
  });
  const productionSelection = createProductionSelectionPanel({
    document, request, refresh, notify, onError, onSuccess, makeRequestKey: makeSelectionRequestKey,
    getContext: () => {
      const value = context();
      if (value.workflowView !== 'delivery' || !value.project?.workflow_mode) return value;
      return { ...value, deliverySequence: workflowRun(value.project)?.sequence_id ?? null };
    },
    selectPlayer: id => gitPreviews.showWholeDraft(id),
    playbackTime: () => pendingSeek?.time ?? unavailableSeek ?? $('production-run-video').currentTime,
  });
  const audioMode = value => {
    if (renderingAdmissionPending(value)) return undefined;
    const modes = audioModes(value), choice = audioChoices.get(value.project?.id);
    const previous = workflowRun(value.project)?.audio_mode;
    if (modes.includes(choice)) return choice;
    if (modes.includes(previous)) return previous;
    return modes.includes('narration') ? 'narration' : modes[0];
  };
  const same = value => context().project?.id === value.project?.id && context().epoch === value.epoch;
  const rowsFor = id => lists.get(id) ?? [];
  const ordered = rows => [...rows].sort((a,b) => Number(a.created_at ?? 0) - Number(b.created_at ?? 0));
  const selectedRun = id => rowsFor(id).find(run => run.id === selected.get(id))
    ?? rowsFor(id).find(productionRunUnresolved) ?? ordered(rowsFor(id)).at(-1) ?? null;
  const historyRun = id => rowsFor(id).find(run => run.id === historySelections.get(id)) ?? selectedRun(id);
  const hasUnresolvedOperation = (id = context().project?.id) => Boolean(id &&
    (busy.has(id) || scopePending.has(id) || unresolvedStarts.has(id)
      || rowsFor(id).some(productionRunUnresolved)));
  const text = (tag, content, className) => {
    const node = document.createElement(tag);
    if (content != null) node.textContent = String(content);
    if (className) node.className = className;
    return node;
  };
  const characterContinuity = createCanvasContinuityControls({document,getContext,request,makeKey:makeRequestKey,
    confirmAction:confirmPublish,onError,
    onBusy:(id,pending)=>{ if(pending)busy.add(id);else busy.delete(id);notify(); },
    onResult:async run=>{ lists.set(run.project_id,rowsFor(run.project_id).map(row=>row.id===run.id?run:row));notify();await refresh(); }});
  function pauseArchivedAudio(except) {
    for (const audio of archivedAudio) if (audio !== except) audio.pause();
    for (const {video} of localPreviews.values()) if (video !== except) video.pause();
  }
  function pause() {
    $('production-run-video').pause();
    characters.pause();
    pauseArchivedAudio();
  }
  function clearMedia() {
    if (mediaKey === null) return;
    pause(); mediaKey = null;
    previewRange = null;
    pendingSeek = null;
    unavailableSeek = null;
    $('production-selection-seek-note').hidden = true;
    $('production-run-video').removeAttribute('src');
    $('download-production-run').removeAttribute('href');
  }
  function showMedia(key, url, label, note, filename, range = null, seek = null) {
    const video = $('production-run-video'), download = $('download-production-run');
    if (mediaKey !== key) {
      pause();
      mediaKey = key;
      previewRange = range;
      pendingSeek = Number.isFinite(seek) && seek >= 0 ? { key, url, time: seek } : null;
      unavailableSeek = null;
      $('production-selection-seek-note').hidden = true;
      video.preload = pendingSeek ? 'metadata' : 'none';
      video.src = url;
      video.setAttribute('aria-label', label);
      if (range) {
        video.setAttribute('controlslist', 'nodownload noremoteplayback');
        video.setAttribute('disablepictureinpicture', '');
      } else {
        video.removeAttribute('controlslist');
        video.removeAttribute('disablepictureinpicture');
      }
      if (filename) {
        download.href = url;
        download.setAttribute('download', filename);
      } else {
        download.removeAttribute('href');
        download.removeAttribute('download');
      }
    }
    $('production-run-player-heading').textContent = label;
    $('production-run-review-note').textContent = note;
    download.hidden = !filename;
    $('production-run-player').hidden = false;
  }
  function finishComparisonSeek(event) {
    const video = event.target;
    const seek = pendingSeek;
    if (!seek || seek.key !== mediaKey || video.readyState < 1) return;
    if (video.currentSrc && new URL(video.currentSrc).pathname !== seek.url) return;
    pendingSeek = null;
    if (Number.isFinite(video.duration) && seek.time > video.duration) {
      unavailableSeek = seek.time;
      const note = $('production-selection-seek-note');
      note.textContent = `这个版本在 ${seconds(seek.time)} 秒前已结束。`;
      note.hidden = false;
      return;
    }
    video.currentTime = seek.time;
  }
  function clearMissingComparisonTime() {
    unavailableSeek = null;
    $('production-selection-seek-note').hidden = true;
  }
  function enforcePreviewRange(event) {
    if (!previewRange) return;
    const video = event.target;
    const { start, end } = previewRange;
    if (video.currentTime >= start && video.currentTime < end) return;
    if (event.type === 'seeking' || event.type === 'timeupdate') video.pause();
    video.currentTime = start;
  }
  function notify() { render(); onChange(); }
  const currentRun = project => project?.id && loaded.get(project.id) === project.revision && !errors.has(project.id)
    && !unresolvedStarts.has(project?.id) ? currentProductionRun(project, rowsFor(project.id)) : null;
  const workflowRun = project => !project?.workflow_mode ? selectedRun(project?.id)
    : ordered(rowsFor(project.id).filter(run => run.current === true
      && run.joint_plan_version_id === project.joint_plan?.version_id)).at(-1) ?? null;

  function renderScope(run, history, value, project, id) {
    const panel = $('production-scope');
    const scope = run?.production_scope;
    panel.hidden = history || !scope;
    if (!run || !scope) return;
    const authorized = Array.isArray(scope.authorized_indices) ? scope.authorized_indices : [];
    const total = run.items?.length ?? 0;
    const blocked = Array.isArray(scope.blockers) ? scope.blockers : [];
    const replans = blocked.filter(b => b.reason === 'production_visual_replan_required');
    const active = !TERMINAL.has(run.status);
    const pending = scopePending.has(run.id) || busy.has(id);
    const status = [];
    if (scope.paused) status.push('已暂停新的镜头派发');
    else if (scope.awaiting_decision) status.push('当前批次已就绪，等待确认');
    else if (active) status.push('镜头制作进行中');
    else status.push('镜头制作已结束');
    if (authorized.length) status.push(`已授权：第 ${authorized.map(index => index + 1).join('、')} 段`);
    for (const seam of run.continuity_checks ?? []) {
      if (['pending','failed'].includes(seam.status)) status.push(
        `${seam.from_shot} → ${seam.to_shot} 接缝${seam.status === 'pending' ? '待验' : '需复查'} ${(seam.changed_fields ?? []).join('、')}`);
    }
    if (replans.length) status.push('现有技术无法实现关键节拍，请保留原音重排分镜');
    if (blocked.length) status.push(`待解决预演问题 ${blocked.length} 项`);
    if (scope.requires_selection && scope.awaiting_decision) {
      status.push('采用将确认所有已授权段的当前预演，继续只扩大制作范围');
      if (blocked.length) status.push('预演未完成或审阅未通过，暂不能采用');
    }
    for (const index of authorized) {
      const preview = run.items?.[index]?.shot_preview;
      const roles = run.items?.[index]?.team_roles;
      if (roles?.length) status.push(`第 ${index+1} 段 · 分层协作 ${roles.join(' → ')}`);
      const report = preview?.independent_report;
      if (preview?.quality_comparison) status.push(`第 ${index+1} 段${preview.repaired_layer ? ' · '+preview.repaired_layer : ''} · ${preview.quality_comparison.improved ? '采用修订版' : '保留原版'} · ${preview.quality_comparison.reason}`);
      if (preview?.revision_remaining) status.push(`第 ${index+1} 段返修剩余 ${preview.revision_remaining.rounds} 轮，剩余额度 ${preview.revision_remaining.cost_micros} 微单位`);
      if (preview?.regression) status.push(`第 ${index+1} 段修订后严重问题增加，已保留原版`);
      if (preview?.diagnostics?.flags?.length) status.push(`第 ${index+1} 段需复查 ${preview.diagnostics.flags.join('、')}`);
      if (report?.summary) status.push(`第 ${index + 1} 段首轮抽帧复述（未听原声）　${report.summary}`);
    }
    $('production-scope-status').textContent = status.join(' · ');
    const remaining = Math.max(0, total - authorized.length);
    const options = [];
    if (Array.isArray(run.production_scope_options)) {
      for (const choice of run.production_scope_options) {
        if (typeof choice?.value !== 'string') continue;
        const option = text('option', choice.label || choice.value);
        option.value = choice.value;
        options.push(option);
      }
    } else {
      for (let count = 1; count <= Math.min(3, remaining); count++) {
        const option = text('option', `再做 ${count} 段`);
        option.value = `count:${count}`;
        options.push(option);
      }
      const next = Math.max(-1, ...authorized) + 1;
      for (let index = next + 1; index <= total; index++) {
        const option = text('option', `做到第 ${index} 段`);
        option.value = `through:${index}`;
        options.push(option);
      }
      if (remaining) {
        const option = text('option', `完成本章剩余 ${remaining} 段`);
        option.value = 'all';
        options.push(option);
      }
    }
    const canContinue = active && scope.awaiting_decision && !scope.paused
      && !blocked.length && !pending && options.length > 0;
    const canAdopt = active && scope.awaiting_decision && !scope.paused
      && !blocked.length && !pending;
    $('production-scope-next').replaceChildren(...options);
    $('production-scope-next').disabled = !canContinue;
    $('production-scope-next-label').hidden = !canContinue;
    $('production-scope-continue').hidden = !canContinue;
    $('production-scope-adopt').hidden = !canAdopt;
    $('production-scope-adopt-continue').hidden = !canContinue;
    $('production-scope-retry').hidden = !active || !scope.awaiting_decision || scope.paused
      || blocked.length === replans.length || pending;
    $('production-scope-replan').hidden = !active || !scope.awaiting_decision || !replans.length || pending;
    $('production-scope-pause').hidden = !active || scope.paused || pending;
    $('production-scope-resume').hidden = !scope.paused || pending;
    $('production-scope-style-label').hidden = !active;
    $('production-scope-style-action').hidden = !active;
    for (const key of ['production-scope-continue', 'production-scope-adopt',
      'production-scope-adopt-continue', 'production-scope-pause', 'production-scope-resume',
      'production-scope-style-action']) {
      $(key).disabled = pending;
    }
  }

  function render() {
    const value = context(), project = value.project, id = project?.id;
    characters.render(hasUnresolvedOperation(id) || value.projectBusy);
    directions.render(hasUnresolvedOperation(id) || value.projectBusy);
    const history = value.workflowView === 'history';
    const staged = Boolean(value.workflowView && value.workflowView !== 'tools' && !history);
    const rows = ordered(rowsFor(id)), run = history ? historyRun(id) : staged ? workflowRun(project) : selectedRun(id);
    const waiting = unresolvedStarts.has(id);
    const formalSelection = productionSelection.render();
    const showFormal = history ? !run || formalSelection?.explicit : !staged || value.workflowView === 'delivery';
    const formal = showFormal ? formalSelection : null;
    const gitPreview = gitPreviews.render(!history && !formal?.explicit);
    const preview = staged || history ? null : gitPreview;
    const gitVisible = !staged && !history && gitPreviews.visible(id);
    const formalVisible = productionSelection.visible(id);
    const wholeDraft = value.enabled || rows.length > 0 || waiting;
    $('production-runs-panel').hidden = !project || (!wholeDraft && !gitVisible && !formalVisible);
    $('production-runs-heading').textContent = history ? '制作记录与产物' : staged && value.workflowLabel ? value.workflowLabel
      : gitVisible || formalVisible ? '制作与预览' : '整片草稿';
    $('production-run-controls').hidden = !wholeDraft;
    if (!project) {
      characterContinuity.render(null);
      renderItems(null, false);
      clearMedia();
      $('production-run-player').hidden = true;
      return;
    }
    const running = rows.some(productionRunUnresolved), adopted = Boolean(project.joint_plan?.version_id && project.scenes?.length);
    const audioSelect=$('production-run-audio-mode');
    const checkingRendering = renderingAdmissionPending(value);
    const modes = checkingRendering ? [] : audioModes(value);
    const incompatible=value.renderingAdmission?.compatible===false;
    const audioChoice=modes.includes('silent');
    const mode = audioMode(value);
    audioSelect.value = mode ?? '';
    const silent = mode === 'silent';
    const narrationUnavailable=!hasRecordingAdoption(project)
      && (audioChoice||value.renderingAdmission) && !silent && value.settings?.speech_configured===false;
    $('production-run-audio-choice').hidden=history || !audioChoice || Boolean(project.joint_plan?.silent_handoff);
    audioSelect.disabled=running || busy.has(id) || (audioChoice && !modes.includes('narration'));
    const directed = !!project.joint_plan?.direction;
    const automatic = directed && project.workflow_mode === 'automatic';
    const inheritanceChoice = $('production-creative-inheritance');
    if (inheritanceProject !== id) {
      inheritanceProject = id;
      inheritanceChoice.checked = false;
    }
    inheritanceChoice.disabled = history || automatic || value.readOnly || running || busy.has(id);
    $('start-production-run').disabled = history || automatic || directions.invalid() || project.workflow_needs_plan || !value.enabled || loaded.get(id) !== project.revision || !adopted
      || value.unsaved || value.projectBusy || hasUnresolvedOperation(id) || narrationUnavailable
      || incompatible || checkingRendering || value.grantBlocked === true || (Boolean(project.joint_plan?.silent_handoff) && !silent);
    $('start-production-run').textContent = waiting ? '正在确认原制作请求…'
      : rows.some(row => TERMINAL.has(row.status) && productionRunUnresolved(row)) ? '等待原任务状态确认'
      : automatic ? '由自动流程启动制作'
      : directions.invalid() ? '请先完成试演并发布角色'
      : directed ? '按已采用的导演方案试制第一段'
      : characters.selected() ? '使用所选角色试制第一段'
      : staged && project?.workflow_mode ? '开始阶段制作' : silent ? '制作整片无旁白草稿' : '制作整片有声草稿';
    $('production-run-note').hidden = history;
    $('production-run-note').textContent = !value.enabled ? '暂未开放新的整片制作，已有记录仍可查看。'
      : waiting ? '提交结果尚未确认，正在查询原请求。不会自动重复提交。'
      : loaded.get(id) !== project.revision ? '正在读取已有制作记录，请稍候。'
      : !adopted ? '先在上方审阅并采用整片方案，再开始制作。'
      : value.grantBlocked ? '录音复用授权已撤销或过期，不能启动制作。'
      : checkingRendering ? '待确认已采用方案的渲染能力，请重新读取状态。'
      : incompatible ? '当前渲染能力无法执行已采用方案。请返回整片方案查看缺少的能力并重新规划。'
      : value.unsaved ? '请先保存或重新载入未保存的项目修改。草稿输入会保留。'
      : running ? silent ? '本次制作按已确认的画面节拍推进。可查看进度或申请取消。'
        : '本次制作使用已确认方案和统一音色。可查看进度或申请取消。'
      : value.projectBusy ? '项目中还有其他任务，请等待结束后再制作整片草稿。'
      : automatic ? project.workflow_automation?.error === 'direction_cast_required'
        ? '请打开主角试演记录确认发布。' : '已采用导演方案，自动流程将安排制作。'
      : directions.invalid() ? '请在上方导演方案中查看原画和试演，确认角色已发布。'
      : directed ? '先按导演方案试制第一段。确认样片后可继续分批制作。'
      : staged ? '使用已采用的方案制作本片。' : '使用已采用的整片方案：先准备配音及所需资源，再编排画面并渲染整片草稿。无需逐镜确认。';
    if(!directed && silent && value.enabled && adopted && !running && !waiting && !value.unsaved && !value.projectBusy){
      $('production-run-note').textContent=value.renderingAdmission
        ? '使用已采用的整片方案制作无旁白草稿，完成后可播放审阅。'
        : '先规划并绘制完整场景，再核对预演，复用场景完成镜头漫游。无需逐镜确认。';
    }
    if(narrationUnavailable && value.enabled && !running && !waiting && !incompatible){
      $('production-run-note').textContent=audioChoice
        ? '旁白服务尚未就绪，可选择无旁白制作。' : '旁白服务尚未就绪，请稍后再制作有声草稿。';
    }
    if (value.enabled && positive(value.settings?.production_run_max_seconds)) {
      $('production-run-note').textContent += ` 当前单次最多 ${value.settings.production_run_max_seconds} 秒。`;
    }
    $('production-run-error').hidden = !errors.get(id);
    $('production-run-error').textContent = errors.get(id) ?? '';
    $('production-run-history').hidden = rows.length < (history ? 1 : 2);
    const options = rows.map((item,index) => { const option = text('option', `制作 ${index+1} · ${STATUS[item.status] ?? '状态待确认'}${item.current === false ? ' · 历史内容' : ''}`); option.value = item.id; return option; });
    $('production-run-select').replaceChildren(...options);
    if (run) {
      if (!history) selected.set(id, run.id);
      $('production-run-select').value = run.id;
    }
    $('production-run-result').hidden = !run;
    if (!run) {
      characterContinuity.render(null);
      renderItems(null, false);
      renderPlayer(value, run, false, preview, formal);
      return;
    }
    const total = run.items?.length ?? 0;
    const contentKnown = loaded.get(id) === project.revision && !errors.has(id);
    const steps = Number.isInteger(run.progress?.total) && run.progress.total > 0;
    const progress = steps ? `${run.progress.done}/${run.progress.total} 步`
      : total ? `${run.items.filter(item => animationReady(run, item)).length}/${total} 段动画` : '';
    const scope = run.production_scope;
    const awaitingScope = scope?.batches?.find(batch => batch.state === 'awaiting_decision');
    const scopeLabel = awaitingScope
      ? `镜头制作 · 第 ${awaitingScope.indices.map(index => index + 1).join('、')} 段待确认` : null;
    const status = scope?.paused ? '镜头制作已暂停'
      : scopeLabel ?? (run.workflow_checkpoint ? '等待阶段确认' : STATUS[run.status] ?? '状态待确认');
    const labels = [status];
    if (run.art_lock?.series_id === 'project-cast-' + id) {
      const actor = Object.values(run.art_lock.modules ?? {})[0];
      if (actor?.source?.kind === 'project-archive') {
        labels.push(`项目归档角色 · ${actor.id} · ${actor.commit.slice(0, 8)}`);
      }
    }
    const showPhase = !TERMINAL.has(run.status) || run.status === 'failed' || run.status === 'cancelled';
    if (showPhase && PHASE[run.phase] && PHASE[run.phase] !== status) labels.push(PHASE[run.phase]);
    if (progress) labels.push(progress);
    const resources = productionResourceProgress(run);
    if (resources) labels.push(resources);
    if (run.current === false) labels.push('历史内容，项目已变化');
    else if (!contentKnown) labels.push('内容匹配状态待读取');
    $('production-run-status').textContent = labels.join(' · ');
    $('production-run-voice').textContent = run.audio_mode==='silent' ? '本次无旁白。'
      : `统一音色：${speechVoiceName(run.voice, value.settings ?? {})}。`;
    if (run.library_binding) $('production-run-voice').textContent += run.library_binding.release_id
      ? ` 本批次固定使用技能版本 ${run.library_binding.release_sequence}。`
      : ' 本批次使用空技能目录，可自由创作。';
    const deliveryBlocked = run.sequence_registration?.status === 'blocked';
    const reason = run.error || run.blocked_reason;
    const awaitingUpstream = run.blocked_reason || run.draining;
    const problems = [];
    if (reason && (!awaitingUpstream || reason !== 'production_run_cancellation_pending')) {
      problems.push(productionRunErrorLabel(reason));
    }
    if (awaitingUpstream && reason!=='character_continuity_review_required' && !uncertain(reason)) {
      problems.push('本次制作仍在等待上游停止或结果确认，后续任务已暂停。请重新读取制作状态。');
    }
    if (deliveryBlocked) problems.push('正式版本登记遇到问题，暂时无法确认审阅。已生成的草稿仍可查看，请重新读取制作状态。');
    $('production-run-problem').hidden = problems.length === 0;
    $('production-run-problem').textContent = problems.join(' ');
    renderScope(run, history, value, project, id);
    characterContinuity.render(run,{history,blocked:!value.enabled||busy.has(id)||scopePending.has(run.id)||!!value.unsaved||!!value.projectBusy||!contentKnown});
    const publicPrefix=`/api/v1/production-runs/${encodeURIComponent(run.id)}/scene-previews/`;
    const storedPrefix=`/api/production-runs/${encodeURIComponent(run.id)}/scene-previews/`;
    const publicPreview=item=>{
      if(typeof item.url!=='string') return null;
      const previewPrefix=item.url.startsWith(publicPrefix) ? publicPrefix : storedPrefix;
      if(!item.url.startsWith(previewPrefix)) return null;
      const renderId=item.url.slice(previewPrefix.length);
      // Accept exactly one internal identifier before exposing the public route.
      if(!renderId || renderId.length>200 || !/^[A-Za-z0-9]/.test(renderId)
        || /[^A-Za-z0-9_.:-]/.test(renderId)) return null;
      return {...item,url:`/api/v1/production-runs/${encodeURIComponent(run.id)}/scene-previews/${renderId}`};
    };
    const previews=(run.scene_space?.previews ?? []).filter(item=>item.status==='completed')
      .map(publicPreview).filter(Boolean);
    const clips=(run.scene_space?.preview_clips ?? []).filter(item=>item.status==='completed')
      .map(publicPreview).filter(Boolean);
    const retainedPreviews=(run.scene_space?.retained_attempts ?? []).flatMap(attempt=>(attempt.previews ?? [])
      .map(publicPreview).filter(Boolean)
      .map(item=>({...item,attempt:attempt.attempt})));
    $('production-run-previews').hidden=!previews.length&&!clips.length&&!retainedPreviews.length;
    $('production-run-preview-images').replaceChildren(...previews.map((item,index)=>{
      const figure=text('figure'),link=text('a'),image=document.createElement('img');
      link.href=item.url;link.target='_blank';link.rel='noopener';
      image.src=item.url;image.alt=`预演画面 ${index+1}`;image.loading='lazy';link.append(image);
      figure.append(link,text('figcaption',`画面 ${index+1} · ${seconds(item.frame/24)} 秒`));return figure;
    }),...clips.map((item,index)=>{
      const figure=text('figure'),video=document.createElement('video');
      video.src=item.url;video.controls=true;video.muted=true;video.preload='metadata';
      figure.append(video,text('figcaption',`短片预演 ${index+1} · ${(item.end_frame-item.start_frame)/24} 秒`));
      return figure;
    }),...retainedPreviews.map(item=>{
      const link=text('a',`修正前预演 ${item.attempt+1} · 第 ${item.frame+1} 帧`);
      link.href=item.url;link.target='_blank';link.rel='noopener';return link;
    }));
    $('cancel-production-run').hidden = history || !['queued', 'running'].includes(run.status);
    $('cancel-production-run').disabled = cancelPending.has(run.id) || busy.has(id);
    $('cancel-production-run').textContent = cancelPending.has(run.id) ? '已申请取消，正在读取状态' : '申请取消本次制作';
    renderItems(run, history);
    renderPlayer(value, run, contentKnown, preview, formal);
  }

  function renderItems(run, history) {
    const value = context();
    const canPreview = () => {
      const {workflowView, readOnly, enabled} = context();
      return same(value) && !history && !readOnly && enabled && (!workflowView || ['shots','preview','tools'].includes(workflowView));
    };
    const local = canPreview() && run?.renderer_mode === 'hyperframes-film' && run.current === true;
    const key = run ? JSON.stringify([value.epoch, history, value.readOnly, local, run.project_id, run.id,
      run.joint_plan_version_id, run.status, run.audio_mode, run.renderer_mode, run.items, run.staged_preview_review,
      run.production_scope, run.creative_inheritance_contexts, run.shot_pipeline, run.production_timeline_sha256]) : null;
    if (key !== null && key === renderedItemsKey) return;
    renderedItemsKey = key;
    for (const audio of archivedAudio) audio.pause();
    archivedAudio = [];
    const retained = new Set();
    const versions = [];
    const items = (run?.items ?? []).map((item,index) => {
      const node = text('li', undefined, 'production-run-item');
      const stopped = TERMINAL.has(run.status) && run.status !== 'completed';
      const seconds = run.audio_mode==='silent' ? '无旁白'
        : Number.isFinite(item.audio_seconds) && item.audio_seconds > 0 ? `实测录音 ${Math.round(item.audio_seconds * 100) / 100} 秒`
        : stopped ? '配音尚未完成' : item.audio_operation_id ? '正在制作配音' : '配音待制作';
      const operation = run.renderer_mode === 'hyperframes-film' ? item.module_operation_id : item.motion_operation_id;
      const motion = animationReady(run, item) ? run.renderer_mode==='scene-space' ? '共用场景已准备' : '动画候选已生成'
        : stopped ? '动画尚未完成' : operation ? '正在制作动画' : '动画待制作';
      node.append(text('strong', `段落 ${index+1} · ${item.title ?? ''}`), text('span', `${seconds} · ${motion}`));
      appendShotPipeline(text, node, run.shot_pipeline, index);
      const inheritance = run.creative_inheritance_contexts?.[item.scene_id];
      if (inheritance) {
        const details = text('details');
        details.append(text('summary', '本段可选跨段创意来源'));
        for (const row of inheritance.verified_visible) {
          details.append(text('p', `已有画面证据 · ${row.visual_relation} · 来源 ${row.source.module_version_id} / ${row.source.preview_id}`));
        }
        for (const row of inheritance.planned) {
          details.append(text('p', `已采用策划，尚非画面事实 · ${row.visual_relation} · 来源 ${row.source.candidate_version_id} / ${row.source.shot_id}`));
        }
        node.append(details);
      }
      const stagedReview = run.staged_preview_review;
      const outstanding = stagedReview && stagedReview.candidate_version_id === run.joint_plan_version_id
        ? stagedReview.outstanding?.filter(beat => beat.scene_id === item.scene_id) ?? [] : [];
      const assessment = item.shot_preview?.staged_review;
      if (assessment && item.module_version_id && assessment.module_version_id === item.module_version_id
          && assessment.candidate_version_id === run.joint_plan_version_id && assessment.scene_id === item.scene_id) {
        const labels = { pending: '评审中', cancelled: '已取消', environment_failure: '预演环境异常',
          insufficient_evidence: '待补验', needs_revision: '需修改镜头', technique_infeasible: '需调整制作选型',
          passed: '已核对' };
        node.append(text('span', `分镜节拍 · ${labels[assessment.status] ?? '待核对'}`));
        for (const beat of assessment.beats ?? []) {
          if (assessment.status === 'pending' || assessment.status === 'cancelled') break;
          const outcome = beat.beat_status === 'insufficient_evidence' && !beat.sampled
            ? '未取样' : labels[beat.beat_status];
          node.append(text('p', `${beat.shot_id} · ${outcome ?? '待核对'}${beat.reason ? ` · ${beat.reason}` : ''}`));
        }
      } else if (outstanding.length) {
        node.append(text('span', `分镜节拍 · ${outstanding.length} 项待补验`));
      }
      if (history && item.audio_version_id) {
        const audio = text('audio');
        audio.controls = true;
        audio.preload = 'none';
        audio.src = `/api/v1/audio-versions/${encodeURIComponent(item.audio_version_id)}/audio`;
        audio.setAttribute('aria-label', `段落 ${index+1} 的旁白录音`);
        audio.addEventListener('play', () => {
          $('production-run-video').pause();
          pauseArchivedAudio(audio);
          onMediaPlay();
        });
        archivedAudio.push(audio);
        node.append(audio);
      }
      if (!history && !context().readOnly && run.production_scope && item.scene_id && !TERMINAL.has(run.status)) {
        node.append(layerControls({document,run,item,request,refresh,makeRequestKey}));
      }
      if (item.shot_preview) {
        const preview = item.shot_preview;
        const gpuNote = gpuFallbackLabel(preview.gpu_failure);
        if (gpuNote) node.append(text('p', gpuNote));
        for (const [id, report, title] of [
          [preview.preview_id, preview.initial_aesthetics, '初版镜头美学评价'],
          [preview.revised_preview_id, preview.revised_aesthetics, '修订镜头美学评价'],
        ]) {
          if (id && report?.preview_id === id) appendAesthetics(text, node, report, title);
        }
        const review = preview.spatial_review;
        if (review && (stopped || preview.selected_version_id)) {
          const labels = { passed: '通过', needs_revision: '需修改',
            insufficient_evidence: '证据不足', review_failed: '评审未完成' };
          const criteria = { spatial_structure: '空间关系', lighting: '光照关系', visual_readability: '画面可读性' };
          node.append(text('span', `关键镜头验收 · ${labels[review.status] ?? '待评审'}`));
          for (const check of review.checks ?? []) {
            const frames = check.evidence_seconds?.length
              ? `（${check.evidence_seconds.map(time => time.toFixed(2)).join('、')} 秒）` : '';
            node.append(text('p', `${criteria[check.id]} · ${labels[check.status]}${frames} ${check.reason}`));
          }
        }
        const links = [[preview.preview_id, '初版镜头预览', preview.preview_media_ready],
          [preview.revised_preview_id, '修订镜头预览', preview.revised_media_ready]];
        if (preview.selected_version_id) {
          node.append(text('span', preview.selected_version_id === preview.original_version_id
            ? '后续镜头沿用初版外观' : '后续镜头沿用修订版外观'));
        }
        for (const [previewId, label, ready] of links) {
          if (!previewId || !ready) continue;
          const link = text('a', label);
          link.href = `/api/v1/production-runs/${encodeURIComponent(run.id)}/shot-previews/${encodeURIComponent(previewId)}/video`;
          link.target = '_blank';
          link.rel = 'noopener';
          node.append(link);
          if (!context().readOnly) {
            for (const [kind, title] of [['human', '成人盲看'], ['child', '儿童盲看']]) {
              const button = text('button', title);
              button.type = 'button';
              button.addEventListener('click', () => openViewing(link.href, kind));
              node.append(button);
            }
          }
        }
      }
      if (item.error) node.append(text('p', productionRunErrorLabel(item.error), 'batch-item-error'));
      versions.push(item.module_version_id);
      const authorized = run.production_scope?.authorized_indices;
      if (local && versions.every(Boolean) && (!authorized || authorized.includes(index))) {
        const identity = JSON.stringify([value.epoch, run.project_id, run.id, run.production_timeline_sha256, item.scene_id, index, versions]);
        retained.add(identity);
        let view = localPreviews.get(identity);
        if (!view) {
          const control = createLocalPreview({text, run, index, request, makeRequestKey, current:canPreview,
            onPlay:video => {
              $('production-run-video').pause();
              characters.pause();
              pauseArchivedAudio(video);
              onMediaPlay();
            }});
          view = {...control, container:text('li', null, 'production-run-item'), info:text('div')};
          view.container.append(view.info, view.root);
          localPreviews.set(identity, view);
        }
        view.info.replaceChildren(...node.children);
        return view.container;
      }
      return node;
    });
    for (const [identity, view] of localPreviews) {
      if (retained.has(identity)) continue;
      view.destroy();
      localPreviews.delete(identity);
    }
    const list = $('production-run-items');
    if (!local || list.children.length !== items.length) list.replaceChildren(...items);
    else items.forEach((item,index) => {
      if (list.children[index] !== item) list.replaceChild(item, list.children[index]);
    });
  }

  function renderPlayer(value, run, contentKnown, preview, formal) {
    const id = value.project.id;
    if (formal && (formal.explicit || !preview)) {
      const { source, label, seek } = formal;
      showMedia(JSON.stringify([id, 'formal', source.version_id, source.sha256]), source.video_url, label,
        source.version_id, `version-${source.version_id}.mp4`, null, seek);
      $('download-production-run').textContent = '下载正式版本 MP4 ↓';
      return;
    }
    if (preview?.url) {
      showMedia(JSON.stringify([id, 'git', preview.id, preview.url]), preview.url, preview.label, preview.note, null, preview.range);
      return;
    }
    const archivedDraft = value.workflowView === 'history' && (value.renders ?? [])
      .some(item => item.id === run?.draft_render_id && item.status === 'completed');
    if (preview || (run?.status !== 'completed' && run?.workflow_checkpoint !== 'draft' && !archivedDraft)
      || typeof run?.draft_render_id !== 'string' || !run.draft_render_id) {
      clearMedia();
      $('production-run-player').hidden = true;
      return;
    }
    const draft = (value.renders ?? []).find(item => item.id === run.draft_render_id && item.status === 'completed');
    const actual = draft?.actual_duration_seconds;
    const duration = positive(actual) ? `视频实际 ${seconds(actual)} 秒。`
      : positive(run.duration_seconds) ? `${run.audio_mode==='silent'?'按画面排程':'按录音与留白排程'} ${seconds(run.duration_seconds)} 秒；视频实测时长待读取。` : '';
    const label = run.current === false ? '历史整片预览' : '整片预览';
    const note = `${run.current === false ? '这份草稿对应的项目内容已变化。' : !contentKnown ? '此草稿的内容匹配状态尚未确认。' : ''}${duration}${run.audio_mode==='silent'?'请完整观看画面，静态预演评审不能代表完整视频已审阅。':'请完整观看画面与旁白；制作完成、播放或下载都不代表你已试听、采用或核准时序。'}`;
    const url = `/api/v1/renders/${encodeURIComponent(run.draft_render_id)}/video`;
    showMedia(JSON.stringify([id, run.id, run.draft_render_id]), url, label,
      [note, gpuFallbackLabel(draft?.gpu_failure)].filter(Boolean).join(' '), `draft-${run.draft_render_id}.mp4`);
    $('download-production-run').textContent = '下载整片草稿 MP4 ↓';
  }

  async function loadRuns(projectId, epoch) {
    const value = context();
    if (value.project?.id !== projectId || value.epoch !== epoch) return;
    const ticket = ++sequence; sequences.set(projectId, ticket);
    try {
      const result = await request(pathFor(projectId));
      if (!same(value) || sequences.get(projectId) !== ticket) return;
      const rows = (result.runs ?? []).filter(run => run?.project_id === projectId);
      lists.set(projectId, rows); loaded.set(projectId, value.project.revision);
      const pending = unresolvedStarts.get(projectId);
      const found = pending && rows.find(run => run.request_key === pending.key);
      if (found) { unresolvedStarts.delete(projectId); selected.set(projectId, found.id); }
      errors.delete(projectId); notify();
    } catch (error) {
      if (!same(value) || sequences.get(projectId) !== ticket) return;
      loaded.delete(projectId);
      errors.set(projectId, '整片制作记录暂时无法读取。已有草稿保留，请重新读取状态。'); notify();
      if (error?.status === 401) onError(error);
    }
  }

  async function start() {
    const value = context(), project = value.project, id = project?.id;
    const directed = !!project?.joint_plan?.direction;
    if (directed && project.workflow_mode === 'automatic') return;
    if (value.workflowView === 'history' || directions.invalid() || value.grantBlocked || !value.enabled || !project || project.workflow_needs_plan
        || loaded.get(id) !== project.revision || hasUnresolvedOperation(id)) return;
    if (value.renderingAdmission?.compatible === false || renderingAdmissionPending(value)) return;
    const modes=audioModes(value);
    const silent = audioMode(value) === 'silent';
    if (project.joint_plan?.silent_handoff && !silent) return;
    if (!hasRecordingAdoption(project) && (modes.includes('silent')||value.renderingAdmission)
      && value.settings?.speech_configured===false && !silent) {
      onError(new Error(modes.includes('silent') ? '旁白服务尚未就绪，请选择无旁白制作。' : '旁白服务尚未就绪，请稍后再试。'));
      return;
    }
    let intent;
    try {
      const character = characters.selected();
      const direction = directions.selected();
      intent = createProductionRunRequest(project, { unsaved:value.unsaved, busy:value.projectBusy,
        audioMode:silent?'silent':undefined, runs:character || directed ? [] : rowsFor(id) });
      const teamBudget = Number($('production-team-budget')?.value);
      if ($('production-creative-inheritance')?.checked) intent.body.creative_inheritance = true;
      if (directed) intent.body.production_scope = {mode:'trial'};
      if (direction) {
        if (character || teamBudget > 0) throw new Error('使用试演角色时请取消单独指定角色并关闭分层协作。');
        intent.body.direction_id = direction;
      }
      if (character) {
        if (teamBudget > 0) throw new Error('使用已发布角色时请关闭分层协作。');
        intent.body.character_candidate_id = character;
        intent.body.production_scope = {mode:'trial'};
      }
      if ([5,7,9].includes(teamBudget)) {
        if (Object.keys(intent.body).some(k=>k.startsWith('reuse_'))) throw new Error('分层试制需要新建镜头，不能与旧模块复用同时启用。');
        intent.body.layer_team_budget = teamBudget;
        intent.body.production_scope = { mode:'trial' };
      }
    }
    catch (error) { onError(error); return; }
    const key = makeRequestKey();
    sequences.set(id, ++sequence);
    unresolvedStarts.set(id, { key }); busy.add(id); errors.delete(id); notify();
    try {
      const run = await request(intent.path, { method: 'POST', body: intent.body, idempotencyKey:key });
      if (typeof run?.id !== 'string' || run.project_id !== id || run.request_key !== key) throw new Error('production_run_response_unconfirmed');
      sequences.set(id, ++sequence);
      lists.set(id, [...rowsFor(id).filter(row => row.id !== run.id), run]);
      unresolvedStarts.delete(id); selected.set(id, run.id);
      if (same(value)) $('production-creative-inheritance').checked = false;
      if (same(value)) onSuccess(directed
        ? '已按导演方案启动第一段试制，完成后请查看样片。'
        : intent.body.character_candidate_id
        ? '已使用所选角色启动第一段试制，完成后请查看样片。'
        : project.workflow_mode === 'manual'
        ? '阶段制作已开始。每个制作步骤就绪后会暂停，等你确认。'
        : intent.body.audio_mode === 'silent'
          ? '无旁白草稿制作已开始，完成后请观看整片。'
          : '整片草稿制作已开始。将自动完成配音、动画与合成，完成后请看整片。');
    } catch (error) {
      if (Number.isInteger(error?.status) && error.status < 500) unresolvedStarts.delete(id);
      errors.set(id, mutationErrorLabel(error));
      if (same(value)) onError(error);
    } finally {
      busy.delete(id);
      if (same(value)) { try { await refresh(); } catch (error) { onError(error); } notify(); }
    }
  }

  async function cancel() {
    const value = context(), id = value.project?.id;
    if (value.workflowView === 'history') return;
    const run = value.workflowView && value.workflowView !== 'tools'
      ? workflowRun(value.project) : selectedRun(id);
    if (!run || !['queued', 'running'].includes(run.status) || cancelPending.has(run.id)) return;
    cancelPending.add(run.id); notify();
    try {
      const result = await request(`/api/v1/production-runs/${encodeURIComponent(run.id)}/cancel`, { method:'POST', body:{} });
      lists.set(id, rowsFor(id).map(row => row.id === result.id ? result : row));
      if (same(value)) onSuccess('已申请取消，将继续查询本次制作的真实状态。');
    } catch (error) {
      if (Number.isInteger(error?.status) && error.status < 500) cancelPending.delete(run.id);
      errors.set(id, mutationErrorLabel(error)); if (same(value)) onError(error);
    } finally {
      if (same(value)) { try { await refresh(); } catch (error) { onError(error); } notify(); }
    }
  }

  async function scopeAction(action) {
    const value = context(), project = value.project, id = project?.id;
    if (!id || value.workflowView === 'history') return;
    const run = value.workflowView && value.workflowView !== 'tools'
      ? workflowRun(project) : selectedRun(id);
    const scope = run?.production_scope;
    if (!run || !scope || scopePending.has(run.id)) return;
    const body = { action, expected_sha256: scope.sha256 };
    if (action === 'continue' || action === 'adopt_and_continue') {
      const choice = $('production-scope-next').value;
      if (choice === 'all') body.all = true;
      else if (choice.startsWith('through:')) body.through_index = Number(choice.slice(8));
      else if (choice.startsWith('count:')) body.count = Number(choice.slice(6));
      else return;
    } else if (action === 'change_style') {
      body.style = $('production-scope-style').value.trim();
      if (!body.style) return;
    }
    scopePending.add(run.id);
    errors.delete(id);
    notify();
    try {
      const result = await request(
        `/api/v1/production-runs/${encodeURIComponent(run.id)}/production-scope`,
        { method: 'POST', body, idempotencyKey: makeRequestKey() });
      if (typeof result?.id !== 'string' || result.project_id !== id) {
        throw new Error('production_scope_response_unconfirmed');
      }
      lists.set(id, rowsFor(id).map(row => row.id === result.id ? result : row));
      if (same(value)) onSuccess(action === 'pause' ? '已暂停新的镜头派发，已有任务仍会收尾。'
        : action === 'resume' ? '已恢复镜头制作。'
        : action === 'replan_visuals' ? '已保留原录音并提交创意分镜重排。'
        : action === 'change_style' ? '已保留配音并回到画面策划，请审阅新的画风候选。'
        : action === 'adopt' ? '已记录采用当前镜头。'
        : action === 'adopt_and_continue' ? '已记录采用并授权下一批镜头。'
        : '已授权下一批镜头。');
    } catch (error) {
      errors.set(id, mutationErrorLabel(error));
      if (same(value)) onError(error);
    } finally {
      scopePending.delete(run.id);
      if (same(value)) { try { await refresh(); } catch (error) { onError(error); } }
      notify();
    }
  }

  $('start-production-run').addEventListener('click', start);
  $('production-run-audio-mode').addEventListener('change', event => {
    const value = context(), id = value.project?.id;
    if (id && !renderingAdmissionPending(value) && audioModes(value).includes(event.target.value)) {
      audioChoices.set(id, event.target.value);
    }
    notify();
  });
  $('cancel-production-run').addEventListener('click', cancel);
  $('production-scope-continue').addEventListener('click', () => scopeAction('continue'));
  $('production-scope-adopt').addEventListener('click', () => scopeAction('adopt'));
  $('production-scope-adopt-continue').addEventListener('click', () => scopeAction('adopt_and_continue'));
  $('production-scope-replan').addEventListener('click', () => {
    if (globalThis.confirm('结束当前试制，授权本项目复用原录音 7 天并重新策划分镜？')) scopeAction('replan_visuals');
  });
  $('production-scope-retry').addEventListener('click', () => scopeAction('retry_preview'));
  $('production-scope-pause').addEventListener('click', () => scopeAction('pause'));
  $('production-scope-resume').addEventListener('click', () => scopeAction('resume'));
  $('production-scope-style-action').addEventListener('click', () => scopeAction('change_style'));
  $('reload-production-runs').addEventListener('click', async () => { try { await refresh(); } catch (error) { onError(error); } });
  $('production-run-select').addEventListener('change', event => {
    const value = context(), id = value.project?.id;
    if (id) {
      (value.workflowView === 'history' ? historySelections : selected).set(id, event.target.value);
      gitPreviews.showWholeDraft(id);
      productionSelection.clearPlayer(id);
    }
    notify();
  });
  for (const event of ['loadedmetadata', 'play', 'seeking', 'timeupdate']) {
    $('production-run-video').addEventListener(event, enforcePreviewRange);
  }
  $('production-run-video').addEventListener('loadedmetadata', finishComparisonSeek);
  $('production-run-video').addEventListener('seeking', clearMissingComparisonTime);
  $('production-run-video').addEventListener('play', clearMissingComparisonTime);
  $('production-run-video').addEventListener('play', () => { characters.pause(); pauseArchivedAudio(); });
  $('production-run-video').addEventListener('play', onMediaPlay);
  $('workflow-shot-previews').addEventListener('toggle', event => {
    if (!event.target.open) pauseArchivedAudio();
  });
  return { render, start, cancel, pause, hasUnresolvedOperation, currentRun, workflowRun,
    hasHistory: projectId => rowsFor(projectId).length > 0 || productionSelection.visible(projectId),
    adoptedWorkflowVersion: project => productionSelection.adoptedVersion(project?.id),
    async load(projectId, epoch) {
      await Promise.all([loadRuns(projectId, epoch), gitPreviews.load(projectId, epoch),
        productionSelection.load(projectId, epoch)]);
    },
    managedRenderIds: projectId => new Set(rowsFor(projectId).filter(run => run.status === 'completed'
      && run.draft_render_id).map(run => run.draft_render_id)),
    hasActiveOperation: hasUnresolvedOperation,
    hasRefreshableOperation: id => hasUnresolvedOperation(id)
      || gitPreviews.hasRefreshableOperation(id ?? context().project?.id)
      || productionSelection.hasRefreshableOperation(id ?? context().project?.id) };
}
