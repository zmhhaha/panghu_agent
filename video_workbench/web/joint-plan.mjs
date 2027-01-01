/** Whole-video planning from the saved script. Media production is a separate step. */
import { isActiveOperation, isUnresolvedProductionOperation, operationNeedsRefresh,
  operationElapsedLabel, mutationErrorLabel, operationServiceErrorLabel, statusLabel } from './model.mjs';
import { createWikiSkillUsage } from './wikiskill-usage.mjs';
import { imageProcessingLabel } from './production-workflow.mjs';
import { createRecordingReview, invalidRecordingGrant, recordingAvailable, recordingOptions, recordingLabel,
  recordingErrorLabel, providerLabel, gpuTextGuide, longTextNotice } from './recording-first.mjs';

const TONES = new Set(['conversational', 'precise', 'storytelling']);
const MAX_REFINEMENT_NOTES = 12;
const MAX_REFINEMENT_NOTE_LENGTH = 600;
const CREATIVE_STEP_LABELS = { script: '剧本', narration: '旁白稿', storyboard: '创意分镜' };
const WHOLE_FILM_DIRECTION = 'video.whole-film-direction.v1';
const REFINEMENT_STEP_LABELS = { ...CREATIVE_STEP_LABELS, technical: '技术策划' };
const VISUAL_STEP_LABELS = { storyboard: '4.2 创意分镜', technical: '4.3 技术策划' };
const PLANNING_STEP_STATUS = { pending: '待开始', running: '正在生成', validated: '待确认', skipped: '按需求跳过',
  confirmed: '已确认', completed: '已完成', failed: '生成失败', stopped: '已停止',
  grouped: '随创作作业执行', unproduced: '结果未保存' };
function planningStepStatus(row) {
  if (row.status === 'queued') return row.job_id ? '已提交，等待执行' : '排队中，等待派发';
  return PLANNING_STEP_STATUS[row.status] ?? statusLabel(row.status);
}
const ENGINES = { 'html-svg': 'HTML / SVG', canvas: 'Canvas', three: 'Three.js' };
const FEATURES = { form: '立体形态', scale: '尺度关系', coverage: '画面覆盖', perspective_camera: '透视镜头',
  viewpoint_change: '视角变化', lighting: '光照', texture: '纹理', atmosphere: '氛围' };
const engineLabel = engine => ENGINES[engine] ?? engine;
const featureLabels = features => (features??[]).map(feature=>FEATURES[feature]??feature).join('、');
const OBJECTIVE_FIELDS = [
  ['understanding', '观众看完应理解什么', 500],
  ['narration_excerpt', '对应旁白摘录', 1000],
  ['visual_relation', '画面应呈现什么关系或变化', 800],
];
const objectiveValues = objective => Object.fromEntries(
  OBJECTIVE_FIELDS.map(([field]) => [field, objective?.[field] ?? '']));
const ERRORS = {
  submission_uncertain: '提交结果尚未确认，正在查询原任务，不会自动重复生成。',
  submission_unconfirmed: '本次提交未能确认，请重新读取状态后再决定是否生成。',
  cancellation_uncertain: '取消结果尚未确认，正在继续查询原任务。',
  cancellation_retry_exhausted: '取消结果仍未确认，已停止重复申请；会继续查询真实状态。',
  joint_plan_disabled: '整片方案尚未启用，已有项目仍可查看。',
  joint_plan_silent_unavailable: '无旁白策划暂未开放，可在需求确认里选择有旁白。',
  joint_plan_editorial_unavailable: '剧本与分镜评审暂未就绪。',
  joint_plan_editorial_review_required: '草案通过剧本与分镜评审后才能采用。',
  joint_plan_production_adaptation_pending: '方案待制作适配。请微调分镜，或等待共享录音区间映射可用。',
  joint_plan_fact_confirmation_pending: '请核对并确认方案中的事实。',
  joint_plan_fact_review_conflict: '事实或对应策划内容已变化，请重新读取后核对。',
  joint_plan_staged_draft_changed: '策划稿已变化，请重新读取后确认。',
  joint_plan_staged_revision_brief_change_required: '修改涉及段落结构或全片视觉设定，请先更新并确认制作需求。',
  joint_plan_staged_revision_target_unknown: '所选段落或镜头已变化，请重新读取方案。',
  joint_plan_refinement_outside_target: '返回的修改超出所选范围，请调整意见后重试。',
  joint_plan_creative_reuse_dependencies_changed: '简报、知识或作业依赖已变化，请重新生成方案。',
  joint_plan_staged_objective_refinement_required: '请通过方案微调修改分镜提示点和表达目标。',
  joint_plan_editorial_revision_required: '请根据评审意见修改后重新统筹。',
  joint_plan_script_review_required: '请先根据文稿编审意见修改并重新送审。',
  candidate_recording_guidance_too_long: '请缩短制作要求或表达目标，为所选配音引擎的限制留出空间。',
  joint_plan_editorial_recheck_required: '表达目标变更后，请重新生成方案并通过合稿编审。',
  joint_plan_split_editorial_unavailable: '文稿与合稿编审服务尚未就绪。',
  joint_plan_preflight_unavailable: '暂时无法确认方案服务是否可用，请稍后重试。',
  joint_plan_profile_unavailable: '方案服务暂未准备就绪，请稍后重试。',
  joint_plan_deadline_expired: '本次规划时间已到，请重新读取状态。',
  joint_plan_result_after_deadline: '方案返回时已超过本次处理时限，没有保存为候选。',
  joint_plan_stale: '项目内容已变化，请重新生成匹配当前输入的方案。',
  joint_plan_plan_stale: '项目内容已变化，请重新生成匹配当前输入的方案。',
  joint_plan_version_stale: '项目内容已变化，这份历史方案仅供查看。',
  joint_plan_head_conflict: '已采用方案发生变化，请重新读取后再确认。',
  joint_plan_operation_in_progress: '项目已有方案任务，请等待结束或申请取消。',
  joint_plan_technical_retry_unavailable: '技术策划状态已变化，请刷新后核对当前进度。',
  joint_plan_creative_retry_unavailable: '创作步骤已变化，请刷新后核对当前进度。',
  joint_plan_queue_limit: '方案服务正在处理其他任务，请稍后再提交。',
  joint_plan_operation_limit: '此项目的规划记录已达到保存上限。',
  joint_plan_candidate_limit: '此项目的候选方案已达到保存上限。',
  joint_plan_storage_limit: '方案存储空间已达到上限，暂时无法新增候选。',
  joint_plan_candidate_too_large: '返回的方案内容过大，本次没有保存候选。',
  joint_plan_refinement_invalid: '请检查微调意见的内容和长度。',
  joint_plan_shot_objective_invalid: '请检查镜头表达目标及对应旁白摘录。',
  spatial_rendering_engine_unavailable: '方案中的渲染引擎当前不可用，请重新规划。',
  spatial_rendering_required_features_unavailable: '当前渲染引擎缺少方案要求的能力，请重新规划。',
  spatial_rendering_route_unavailable: '当前暂无可用渲染路径，请重新读取渲染能力。',
  joint_plan_input_too_large: '主题或参考资料过长，请精简后再规划。',
  joint_plan_staged_duration_outside_brief: '分镜计划总时长超出已确认范围，请调整段落与镜头时长。',
  joint_plan_narration_requires_split: '方案中的个别段落过长，请补充拆分要求后重新规划。',
  joint_plan_visual_requires_split: '方案中的个别画面过于复杂，请补充拆分或简化要求后重新规划。',
  joint_plan_script_not_preserved: '该历史任务的结果与提交时的原稿不一致，请核对历史任务记录。',
  agent_failed: '本次方案生成未完成，请检查要求后重新提交。',
  agent_timed_out: '本次方案生成超时，没有保存候选。',
  agent_needs_input: '请检查主题、参考资料和制作要求，补充缺少的信息。',
  model_step_budget_exhausted: '本步骤已用完模型请求额度，已保存通过校验的产物。',
  model_job_budget_exhausted: '本次作业已用完模型请求额度，已保存通过校验的产物。',
  model_budget_exhausted: '已达到 Agent 请求上限，已保存通过校验的产物。',
  joint_plan_creative_review_expired: '本次策划已超过确认时限，已生成的步骤可以继续查看。',
  joint_plan_creative_job_budget_exhausted: '本次策划的步骤作业额度已用完。',
  joint_plan_creative_step_conflict: '步骤产物已变化，请重新读取后核对。',
  joint_plan_refinement_outside_target: '回改超出了所选段落或镜头，请核对修改范围。',
  creative_step_timed_out: '本步骤已达到处理时限，已保存通过校验的产物。',
  reconciliation_failed: '任务状态暂时无法更新，正在继续查询。',
};

export function jointPlanErrorLabel(code) {
  return operationServiceErrorLabel(code) ?? recordingErrorLabel(code) ?? (typeof code === 'string' && Object.hasOwn(ERRORS, code) ? ERRORS[code]
    : '整片方案暂未完成，请重新读取状态。');
}

export function jointPlanDraft() {
  return { audience: '', goal: '', tone: 'conversational', instruction: '',
    use_wikiskill: true, library_release_id: '', dirty: false };
}

export function createJointPlanRequest(project, draft, refinement, stagedRevision) {
  if (!project?.id || !Number.isInteger(project.revision)) throw new Error('请先读取项目。');
  if (typeof project.script !== 'string' || !project.script.trim()) throw new Error('请先保存想讲清的主题。');
  for (const [field, maximum] of [['audience', 300], ['goal', 1200], ['instruction', 2000]]) {
    if (typeof draft?.[field] !== 'string' || draft[field].length > maximum) throw new Error('请检查制作要求的内容和长度。');
  }
  if (!TONES.has(draft.tone)) throw new Error('请选择有效的讲述方式。');
  if (draft.library_release_id != null && (typeof draft.library_release_id !== 'string' || draft.library_release_id.length > 200)) throw new Error('请选择有效的技能版本。');
  if (draft.use_wikiskill !== undefined && typeof draft.use_wikiskill !== 'boolean') throw new Error('请明确是否加载 WikiSkill。');
  if (draft.use_wikiskill === false && draft.library_release_id) throw new Error('关闭 WikiSkill 时不能同时指定动效库版本。');
  if (refinement) {
    const { version_id, notes } = refinement;
    if (typeof version_id !== 'string' || !version_id || !Array.isArray(notes)
        || !notes.length || notes.length > MAX_REFINEMENT_NOTES
        || notes.some(note => typeof note !== 'string' || !note.trim() || [...note].length > MAX_REFINEMENT_NOTE_LENGTH)) {
      throw new Error(jointPlanErrorLabel('joint_plan_refinement_invalid'));
    }
    refinement = Object.freeze({ version_id, notes: Object.freeze([...notes]) });
  }
  return Object.freeze({ path: `/api/v1/projects/${encodeURIComponent(project.id)}/joint-plan`,
    body: Object.freeze({ expected_revision: project.revision,
      brief: Object.freeze({ audience: draft.audience.trim(), goal: draft.goal.trim(), tone: draft.tone }),
      instruction: draft.instruction.trim(), use_wikiskill: draft.use_wikiskill !== false,
      ...(draft.library_release_id ? { library_release_id: draft.library_release_id } : {}),
      ...(!refinement ? recordingOptions(draft) : {}),
      ...(refinement ? { refinement } : {}),
      ...(refinement && stagedRevision ? { staged_revision: Object.freeze({ ...stagedRevision }) } : {}) }) });
}

export function createJointPlanAdoption(project, data, version, { unsaved = false, communicationObjectives } = {}) {
  if (unsaved) throw new Error('请先保存或重新载入未保存的项目修改，再采用整份方案。你的草稿会保留。');
  if (!project?.id || !Number.isInteger(project.revision) || !version?.id
      || !data?.versions?.some(row => row.id === version.id) || version.stale
      || version.adoptable !== true || version.rendering_admission?.compatible===false || version.id === data.head_version_id) {
    throw new Error('这份方案当前不能采用，请重新读取或生成匹配当前输入的方案。');
  }
  const updates = Object.entries(communicationObjectives ?? {}).map(([segmentId, draft]) => {
    const scene = version.result?.scenes?.find(row => row.segment_id === segmentId);
    const objective = Object.fromEntries(OBJECTIVE_FIELDS.map(([field, , maximum]) => {
      const value = typeof draft?.[field] === 'string' ? draft[field].trim() : '';
      if (!value || [...value].length > maximum) {
        throw new Error(`请完整填写「${scene?.title ?? segmentId}」的表达目标、旁白摘录和画面关系。`);
      }
      return [field, value];
    }));
    if (!scene?.narration?.includes(objective.narration_excerpt)) {
      throw new Error(`请从「${scene?.title ?? segmentId}」的旁白中逐字摘录对应片段。`);
    }
    return [segmentId, Object.freeze(objective)];
  });
  return Object.freeze({ path: `/api/v1/projects/${encodeURIComponent(project.id)}/joint-plan/adopt`,
    body: Object.freeze({ expected_revision: project.revision, version_id: version.id,
      expected_head_version_id: data.head_version_id ?? null,
      ...(updates.length ? { communication_objectives: Object.freeze(Object.fromEntries(updates)) } : {}) }) });
}

const timestamp = value => typeof value === 'number' ? value * 1000 : Date.parse(value) || 0;
export const orderedJointPlanVersions = data => [...(data?.versions ?? [])].sort((a, b) => timestamp(a.created_at) - timestamp(b.created_at));
export function jointPlanSelection(data, id, { preferCurrent = false } = {}) {
  const versions = orderedJointPlanVersions(data);
  const selected = versions.find(row => row.id === id);
  if (selected) return selected;
  const current = preferCurrent ? versions.findLast(row => !row.stale) : null;
  return current ?? versions.find(row => row.id === data?.head_version_id) ?? versions.at(-1) ?? null;
}
const validEstimate = value => typeof value === 'number' && Number.isFinite(value) && value > 0;
// Only the latest operation with a server-verified project binding can resume
// the technical step. It has no candidate version until that step succeeds.
function resumableTechnicalPlan(operation) {
  const staged = operation?.staged;
  return Boolean(operation?.id && !operation.version_id && ['timed_out', 'failed'].includes(operation.status)
    && typeof operation.technical_retry_token === 'string' && operation.technical_retry_token.length
    && staged?.phase === 'technical' && staged.recording_first?.status === 'confirmed'
    && !invalidRecordingGrant(staged.recording_first)
    && staged.creative_steps?.some(row => row.step === 'storyboard' && row.status === 'confirmed'));
}
function expiredNarrationAction(operation) {
  const staged = operation?.staged;
  if (operation?.status !== 'timed_out' || staged?.mode !== 'independent'
      || staged.awaiting_step !== 'narration') return null;
  if (staged.narration_repair_available === true && staged.narration_preflight?.status === 'blocked') return 'revise';
  if (staged.narration_resume_available === true && staged.narration_preflight?.status === 'ready'
      && operation.script_review?.status !== 'revision_required') return 'confirm';
  return null;
}

function expiredRecording(operation) {
  return operation?.status === 'timed_out' && operation.staged?.recording_resume_available === true;
}

function expiredStoryboard(operation) {
  return operation?.status === 'timed_out' && operation.error === 'joint_plan_creative_review_expired'
    && !operation.version_id && operation.staged?.storyboard_resume_available === true
    && operation.staged.awaiting_step === 'storyboard' && operation.staged.recording_first?.status === 'confirmed';
}

function canReviseNarration(operation) {
  const staged = operation?.staged;
  if (operation?.status === 'running') {
    return staged?.narration_preflight?.status !== 'ready' || staged.narration_revision_available !== false;
  }
  const action = expiredNarrationAction(operation);
  return action === 'revise' || (action === 'confirm' && staged.narration_revision_available === true);
}

function resumableCreativeStep(operation) {
  const staged = operation?.staged, step = staged?.creative_partial?.blocked_step;
  if (!operation?.id || operation.version_id || operation.status !== 'needs_input'
      || typeof operation.creative_retry_token !== 'string' || !operation.creative_retry_token.length
      || staged?.mode !== 'independent' || staged.phase !== 'creative' || staged.awaiting_step
      || !Object.hasOwn(CREATIVE_STEP_LABELS, step) || invalidRecordingGrant(staged.recording_first)
      || !staged.creative_steps?.some(row => row.step === step && row.status === 'needs_input' && !row.result)) return null;
  return step;
}
const creativeStage = step => step === 'storyboard' ? 'visuals' : step ? 'writing' : null;
function showCreativeRetry(context, step) {
  return Boolean(step && context.configured && context.stagedPlanning && !context.readOnly && !context.planningHistory
    && context.project.workflow_mode === 'manual' && context.planningStep === creativeStage(step));
}
export function jointPlanEstimate(version) {
  const scenes = version?.result?.scenes;
  if (!scenes?.length || !scenes.every(scene => validEstimate(scene.duration_seconds))) return null;
  return Math.round(scenes.reduce((sum, scene) => sum + scene.duration_seconds, 0) * 10) / 10;
}

export function createJointPlanPanel({ document, getContext, request, refresh, onError, onSuccess, onViewRecording }) {
  const $ = id => document.getElementById(id);
  const wikiskillUsage = createWikiSkillUsage({ document, request });
  const recordingReview = createRecordingReview({ document, submit: updateRecording, refresh, onError });
  const cache = new Map(), drafts = new Map(), selections = new Map(), archiveSelections = new Map(), busy = new Set();
  const revisions = new Map(), readErrors = new Map(), writeErrors = new Map(), readSequences = new Map();
  const restored = new Set(), objectiveDrafts = new Map(), savedSelections = new Map();
  const refinementDrafts = new Map(), refinementSubmissions = new Map();
  const refinementScopes = new Map();
  const creativeStepDrafts = new Map();
  const visualDrafts = new Map();
  let refinementEditor = null;
  let refinementScopeKey = null;
  let library = null, libraryUnavailable = false;
  let sequence = 0, reviewKey = null, confirmationKey = null, admissionKey = null, operationCasesKey = null;
  let creativeReviewKey = null;
  let objectiveEditors = [];
  let tailEditors = [];
  const current = () => getContext();
  const same = context => current().project?.id === context.project?.id && current().epoch === context.epoch;
  const dataFor = id => cache.get(id);
  function visualPlanning(project) {
    if (!project || revisions.get(project.id) !== project.revision || project.workflow_brief_audio_mode === 'silent') return null;
    const operation = dataFor(project.id)?.operation;
    const recording = operation?.staged?.recording_first;
    return recording?.status === 'confirmed' && !invalidRecordingGrant(recording) ? operation.visual_planning : null;
  }
  const prefersCurrentPlan = (context, data) => !context.readOnly
    && Boolean(context.project.workflow_needs_plan || data?.head_stale || data?.operation?.visual_planning?.pending);
  function selectedPlan(context, data) {
    const { project, readOnly } = context;
    const choice = readOnly ? archiveSelections.get(project.id) : selections.get(project.id);
    const preferCurrent = prefersCurrentPlan(context, data);
    const id = choice?.generation === project.workflow_brief_generation && (!preferCurrent || choice?.explicit)
      ? choice?.id : null;
    if (!readOnly && !id && data?.operation?.visual_planning?.pending) {
      return data.versions?.find(row => row.id === data.operation.version_id) ?? null;
    }
    return jointPlanSelection(data, id, { preferCurrent });
  }
  function choosePlan(context, id, explicit = true) {
    const { project, readOnly } = context;
    if (!project) return;
    const choices = readOnly ? archiveSelections : selections;
    const generation = project.workflow_brief_generation;
    const previous = choices.get(project.id);
    if (!explicit && previous?.id === id && previous.generation === generation) return;
    choices.set(project.id, { id, generation, explicit });
  }
  const draftFor = id => { if (!drafts.has(id)) drafts.set(id, jointPlanDraft()); return drafts.get(id); };
  const versionKey = (project, version) => JSON.stringify([project.id, version.id]);

  function renderRefinementScope(version, key, enabled) {
    const panel = $('joint-plan-refinement-scope');
    panel.hidden = version.staged_revision_available !== true;
    if (panel.hidden) {
      refinementScopeKey = null;
      return;
    }
    const restart = $('joint-plan-refinement-restart'), target = $('joint-plan-refinement-target');
    const scope = refinementScopes.get(key) ?? { restart_step: 'script', target: '' };
    const selectionKey = JSON.stringify([key, scope.restart_step, scope.target]);
    if (refinementScopeKey !== selectionKey) {
      refinementScopeKey = selectionKey;
      $('joint-plan-restructure-segment').checked = false;
      const options = (select, entries) => select.replaceChildren(...entries.map(([value, title]) => {
        const option = text('option', title);
        option.value = value;
        return option;
      }));
      options(restart, Object.entries(REFINEMENT_STEP_LABELS));
      const scenes = new Map((version.result?.scenes ?? []).map(scene => [scene.segment_id, scene.title]));
      const segments = new Map(), shots = [];
      for (const group of version.staged_adaptation?.mapping?.scenes ?? []) {
        const title = scenes.get(group.scene_segment_id) ?? group.segment_id;
        segments.set(group.segment_id, title);
        for (const shotId of group.shot_ids) {
          shots.push(['shot:' + shotId, `镜头 ${shots.length + 1} · ${title}`]);
        }
      }
      const optionsForTarget = [['', '整个步骤'], ...[...segments].map(([id, title]) => ['segment:' + id, `段落 · ${title}`])];
      if (['storyboard', 'technical'].includes(scope.restart_step)) optionsForTarget.push(...shots);
      options(target, optionsForTarget);
      restart.value = scope.restart_step;
      target.value = scope.target;
    }
    restart.disabled = target.disabled = !enabled;
    const restructure = $('joint-plan-restructure-segment');
    restructure.disabled = !enabled || version.segment_restructure_available !== true
      || scope.restart_step !== 'storyboard' || !scope.target.startsWith('segment:');
    if (restructure.disabled) restructure.checked = false;
  }

  function renderRefinement(context, version, enabled) {
    const form = $('joint-plan-refinement');
    form.hidden = !version || context.readOnly || !context.configured || version.stale
      || version.result?.schema_version === 'video.joint-plan-silent-view.v1';
    if (form.hidden) return;
    const project = context.project;
    const key = versionKey(project, version);
    renderRefinementScope(version, key, enabled);
    const notes = refinementDrafts.get(key);
    const list = $('joint-plan-refinement-notes');
    const add = $('joint-plan-refinement-add');
    const submit = $('joint-plan-refinement-submit');
    const updateSubmit = () => {
      submit.disabled = !enabled || !notes?.some(note => note.trim());
    };
    add.disabled = !enabled || (notes?.length ?? 0) >= MAX_REFINEMENT_NOTES;
    updateSubmit();
    if (refinementEditor?.key !== key || refinementEditor.epoch !== context.epoch
        || refinementEditor.notes !== notes || refinementEditor.length !== (notes?.length ?? 0)) {
      const controls = (notes ?? []).map((note, index) => {
        const row = text('div', undefined, 'joint-plan-refinement-row');
        const label = text('label', '微调意见 ' + (index + 1));
        const input = text('textarea');
        input.value = note;
        input.rows = 2;
        input.maxLength = MAX_REFINEMENT_NOTE_LENGTH;
        input.placeholder = '写明要调整的位置和希望达到的效果';
        label.append(input);
        const remove = text('button', '删除', 'text-button');
        remove.type = 'button';
        remove.setAttribute?.('aria-label', '删除微调意见 ' + (index + 1));
        input.addEventListener('input', () => {
          notes[index] = input.value;
          submit.disabled = input.disabled || !notes.some(note => note.trim());
        });
        remove.addEventListener('click', () => {
          if (!same(context) || remove.disabled) return;
          notes.splice(index, 1);
          render();
          (refinementEditor?.controls[index]?.input ?? add).focus?.();
        });
        row.append(label, remove);
        return { row, input, remove };
      });
      list.replaceChildren(...controls.map(({ row }) => row));
      refinementEditor = { key, epoch: context.epoch, notes, length: notes?.length ?? 0, controls };
    }
    for (const { input, remove } of refinementEditor.controls) input.disabled = remove.disabled = !enabled;
  }
  const text = (tag, value, className) => {
    const element = document.createElement(tag);
    if (value !== undefined) element.textContent = String(value);
    if (className) element.className = className;
    return element;
  };
  const addText = (parent, heading, value) => {
    parent.append(text('h5', heading), text('p', value || '未提供', 'preserve-whitespace'));
  };
  const addList = (parent, heading, rows, ordered = false, fallback = '未提供') => {
    parent.append(text('h5', heading));
    const list = text(ordered ? 'ol' : 'ul');
    for (const row of Array.isArray(rows) ? rows : []) list.append(text('li', row));
    if (!list.children.length) list.append(text('li', fallback));
    parent.append(list);
  };

  function wholeScriptDetails(references, label) {
    if (!Array.isArray(references?.cases) || !references.cases.length) return null;
    const details = text('details'), list = text('ul');
    const version = Number.isInteger(references.release_sequence) ? ` · 剧本 WikiSkill V${references.release_sequence}` : '';
    details.append(text('summary', `${label}已提供 ${references.cases.length} 部整剧本案例${version}`));
    for (const entry of references.cases) {
      const name = entry.source_title || '原片剧本';
      const item = text('li');
      if (/^[a-f0-9]{32}$/.test(entry.source_id)) {
        const link = text('a', name, 'text-button');
        link.href = '/dev/scripts/?view=sources&id=' + entry.source_id;
        item.append(link);
      } else {
        item.append(text('span', name));
      }
      if (Array.isArray(entry.matched_goals) && entry.matched_goals.length) {
        item.append(text('p', '匹配目标 · ' + entry.matched_goals.join('、'), 'field-note'));
      }
      list.append(item);
    }
    details.append(list);
    return details;
  }

  function reviewObjective(parent, project, version, scene, editable) {
    const original = objectiveValues(scene.communication_objective);
    if (!editable) {
      if (scene.communication_objective) {
        for (const [field, label] of OBJECTIVE_FIELDS) addText(parent, label, original[field]);
      }
      return;
    }
    const key = versionKey(project, version);
    const group = text('section');
    group.append(text('h5', '镜头表达目标'));
    group.append(text('p', '旁白摘录须逐字对应本镜头的旁白。', 'field-note'));
    for (const [field, caption] of OBJECTIVE_FIELDS) {
      const label = text('label', caption), input = text('textarea');
      input.rows = 2;
      input.value = objectiveDrafts.get(key)?.updates.get(scene.segment_id)?.[field] ?? original[field];
      input.addEventListener('input', () => {
        const updates = objectiveDrafts.get(key)?.updates ?? new Map();
        const changed = { ...(updates.get(scene.segment_id) ?? original), [field]: input.value };
        if (OBJECTIVE_FIELDS.some(([name]) => changed[name] !== original[name])) updates.set(scene.segment_id, changed);
        else updates.delete(scene.segment_id);
        if (updates.size) objectiveDrafts.set(key, { projectId: project.id, updates });
        else objectiveDrafts.delete(key);
        $('confirm-joint-plan-adoption').checked = false;
        writeErrors.delete(project.id);
        render();
      });
      label.append(input);
      group.append(label);
      objectiveEditors.push(input);
    }
    parent.append(group);
  }

  function factDetails(fact, scenes, sourceTitles) {
    const details = text('details');
    details.append(text('summary', '核对依据'));
    const statement = fact.locked_fact?.statement;
    if (statement && statement !== fact.quote) details.append(text('p', statement, 'preserve-whitespace'));
    for (const source of fact.sources ?? []) {
      const location = source.kind === 'source_scene_narration'
        ? `原场景旁白 · ${sourceTitles.get(source.scene_id) ?? source.scene_id}`
        : '项目原稿';
      details.append(text('p', `来源 · ${location} · 字符 ${source.start + 1}–${source.end}`, 'field-note'));
    }
    if (!scenes.length) details.append(text('p', `剧本段落 · ${fact.segment_id}`, 'field-note'));
    for (const { scene, index } of scenes) {
      const section = text('section');
      section.append(text('h5', `第 ${index + 1} 段 · ${scene.title ?? scene.segment_id}`));
      if (scene.narration) addText(section, '旁白', scene.narration);
      const visual = [scene.visual_description, ...(scene.visual_steps ?? [])].filter(Boolean).join('\n');
      if (visual) addText(section, '画面', visual);
      if (scene.expression) addText(section, '表达方式', scene.expression);
      details.append(section);
    }
    return details;
  }

  function appendNarrationPreflight(panel, check, segments) {
    const section = text('section');
    const blocked = check.status === 'blocked';
    const positions = new Map(segments.map((s, i) => [s.segment_id, i + 1]));
    const issues = check.segments.filter(s => s.error).map(s => {
      const position = positions.get(s.segment_id);
      const label = position ? `第 ${position} 段` : s.segment_id;
      const reason = s.error === 'candidate_gpu_text_too_long' && Number.isFinite(s.spoken_length)
        ? `${s.spoken_length} 个字符，超出 ${s.spoken_length - check.limit} 个`
        : recordingErrorLabel(s.error) ?? '请检查播读文本。';
      return `${label} · ${reason}`;
    });
    section.append(text('h4', blocked ? '配音预检未通过' : '配音预检通过'));
    section.append(text('p', `${providerLabel(check.model)} · 按读音替换后的播读文本计数。${gpuTextGuide(check)}`, 'field-note'));
    const warnings = check.segments.filter(s => !s.error && s.warning === 'candidate_gpu_text_long')
      .map(s => positions.get(s.segment_id) ?? s.segment_id);
    if (warnings.length) section.append(text('p', longTextNotice(warnings, check.warning_threshold), 'field-note'));
    if (blocked) {
      section.append(text('p', '文稿编审检查内容。旁白还需满足配音引擎的要求才能确认。', 'explanation-read-error'));
      addList(section, `${issues.length} 段需要修改`, issues);
    }
    panel.append(section);
  }

  function appendDirection(panel, script) {
    addText(panel, '叙事主线', script.summary);
    addText(panel, '观众看完应理解什么', script.understanding_goal);
    addText(panel, '讲述顺序与段落衔接', script.continuity);
  }

  function directionDetails(script, label) {
    const detail = text('details', undefined, 'joint-plan-method');
    detail.append(text('summary', label),
      text('p', '逐镜核对观众何时看到关键信息。切换时间或场景时，画面能让观众跟上吗？', 'field-note'));
    appendDirection(detail, script);
    addList(detail, '各段作用', script.segments.map(row => row.title + ' · ' + row.understanding), true);
    return detail;
  }

  function appendCreativeStepResult(panel, step, result, titles, preflight, direction) {
    if (step === 'script') {
      if (direction) {
        panel.append(text('h4', '导演 · 全片叙事方案'));
        appendDirection(panel, direction);
        panel.append(text('p', '确认前请检查每段为什么放在这里，结尾是否回应了开头。调整主线或段落顺序时，请选择修改整个步骤。', 'field-note'));
      } else {
        panel.append(text('p', result.summary, 'preserve-whitespace'));
        addText(panel, '理解目标', result.understanding_goal);
      }
      addText(panel, '初始视觉偏好', result.visual_style);
      if (!direction) addText(panel, '段落衔接', result.continuity);
    } else if (direction && step === 'narration') {
      panel.append(text('p', '按播放顺序连读旁白。只凭前面听到的内容，观众能跟上接下来的转折或追问吗？', 'field-note'));
    }
    const rows = step === 'storyboard' ? result.shots ?? result.scenes : result.segments;
    for (const [index, row] of (rows ?? []).entries()) {
      const section = text('section');
      const title = row.title ?? titles.get(row.segment_id) ?? row.segment_id;
      const label = step === 'storyboard' ? `镜头 ${index + 1} · ${title}` : title;
      section.append(text('h5', label));
      if (step === 'script') {
        if (direction) addText(section, '本段作用', row.understanding);
        else section.append(text('p', row.understanding, 'preserve-whitespace'));
        addList(section, '关键点', row.key_points);
        addList(section, '来源摘录', row.source_quotes);
      } else if (step === 'narration') {
        const purpose = direction?.segments?.find(segment => segment.segment_id === row.segment_id)?.understanding;
        if (purpose) section.append(text('p', '本段作用 · ' + purpose, 'field-note'));
        section.append(text('p', row.narration, 'preserve-whitespace'));
        const segment = preflight?.segments.find(s => s.segment_id === row.segment_id);
        const info = [];
        if (Number.isFinite(row.duration_seconds)) info.push(`预计 ${row.duration_seconds} 秒`);
        if (Number.isFinite(segment?.spoken_length)) info.push(`播读 ${segment.spoken_length} / ${preflight.limit} 字符`);
        if (info.length) section.append(text('p', info.join(' · '), segment?.error ? 'explanation-read-error' : 'field-note'));
        if (row.recording_hint) {
          const plan = row.recording_hint.unit_plan === 'split' ? '需复核分段' : '整段录制';
          const shots = row.recording_hint.multi_shot_expected ? ' · 预计多镜头' : '';
          section.append(text('p', [plan + shots, row.recording_hint.reason].filter(Boolean).join(' · '), 'field-note'));
        }
        for (const [word, reading] of Object.entries(row.pronunciation ?? {})) {
          section.append(text('p', `${word} · ${reading}`, 'field-note'));
        }
      } else {
        section.append(text('p', row.visual_description, 'preserve-whitespace'));
        addList(section, '画面展开', row.visual_steps, true);
        const excerpt = row.cue?.excerpt ?? row.narration_excerpt;
        if (excerpt) addText(section, '旁白提示点', excerpt);
        if (row.visual_beats?.length) {
          const beats = row.visual_beats.map(beat => {
            const frames = (row.cues ?? []).filter(cue => cue.beat_id === beat.id).map(cue => cue.frame);
            const timing = `第 ${beat.start_frame} 至 ${beat.end_frame - 1} 帧`;
            const cues = frames.length ? ` · 提示帧 ${frames.join('、')}` : '';
            return `${beat.description} · ${timing}${cues}`;
          });
          addList(section, '镜头内视觉节拍（24 fps）', beats);
        }
        if (row.expression) addText(section, '表达方式', row.expression);
        if (row.change_reason) addText(section, '衔接调整', row.change_reason);
      }
      panel.append(section);
    }
  }

  function creativeStepActions(panel, operation, step, titles, enabled) {
    const key = JSON.stringify([current().project.id, operation.id, step.step, step.output_sha256]);
    const blocked = step.step === 'narration' && operation.staged.narration_preflight?.status === 'blocked';
    const draft = creativeStepDrafts.get(key) ?? { target: '', revising: blocked,
      note: blocked ? '只修正未通过配音预检的段落，精简超限文本，保留事实、语气和其他段落。' : '' };
    const apply = (action, extra) => updateCreativeStep(operation, step, action, extra, key);
    const confirm = text('button', operation.staged.recording_first && step.step === 'narration'
      ? '确认文稿，进入配音' : '确认并继续', 'button primary');
    confirm.type = 'button';
    confirm.disabled = !enabled || blocked || operation.script_review?.status === 'revision_required';
    confirm.addEventListener('click', () => apply('confirm'));
    if (step.step === 'storyboard' && expiredStoryboard(operation)) {
      confirm.textContent = '确认原分镜，继续技术策划';
      panel.append(text('p', '确认时限已过。继续将沿用当前分镜和已确认的配音。', 'field-note'), confirm);
      return;
    }
    const readyNarration = step.step === 'narration' && operation.staged.narration_preflight?.status === 'ready';
    if (readyNarration && !canReviseNarration(operation)) {
      panel.append(confirm);
      return;
    }
    const revise = text('details', undefined, 'joint-plan-method');
    revise.open = draft.revising;
    revise.append(text('summary', readyNarration ? '修改旁白稿' : '打回修改'));
    revise.addEventListener('toggle', () => {
      draft.revising = revise.open;
      creativeStepDrafts.set(key, draft);
    });
    const form = text('form');
    const targetLabel = text('label', '修改范围'), select = text('select');
    const targets = new Map([['', {}]]);
    const wholeStep = text('option', '整个步骤');
    wholeStep.value = '';
    select.append(wholeStep);
    const rows = step.result.segments ?? step.result.shots ?? step.result.scenes ?? [];
    const segmentIds = [...new Set(rows.map(row => row.segment_id))];
    const addTarget = (value, label, fields) => {
      const option = text('option', label);
      option.value = value;
      select.append(option);
      targets.set(value, fields);
    };
    for (const segment_id of segmentIds) {
      if (expiredNarrationAction(operation) === 'revise'
          && !operation.staged.narration_preflight.segments.some(s => s.segment_id === segment_id && s.error)) continue;
      addTarget('segment:' + segment_id, `段落 · ${titles.get(segment_id) ?? segment_id}`, { segment_id });
    }
    for (const [index, row] of (step.result.shots ?? []).entries()) {
      addTarget('shot:' + row.shot_id, `镜头 ${index + 1} · ${titles.get(row.segment_id) ?? row.segment_id}`,
        { shot_id: row.shot_id });
    }
    select.value = targets.has(draft.target) ? draft.target : '';
    select.disabled = !enabled;
    select.addEventListener('change', () => {
      draft.target = select.value;
      creativeStepDrafts.set(key, draft);
    });
    targetLabel.append(select);
    const noteLabel = text('label', '修改意见'), note = text('textarea');
    note.rows = 3;
    note.required = true;
    note.value = draft.note;
    note.disabled = !enabled;
    noteLabel.append(note);
    const send = text('button', '提交修改意见', 'button secondary');
    send.type = 'submit';
    const update = () => {
      send.disabled = !enabled || !note.value.trim() || [...note.value.trim()].length > MAX_REFINEMENT_NOTE_LENGTH;
    };
    update();
    note.addEventListener('input', () => {
      draft.note = note.value;
      creativeStepDrafts.set(key, draft);
      update();
    });
    if (blocked) form.append(text('p', '提交后，系统会附上预检结果并重新生成旁白稿。', 'field-note'));
    form.append(targetLabel, noteLabel, send);
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (send.disabled || !targets.has(select.value)) return;
      return apply('revise', { notes: [note.value.trim()], ...targets.get(select.value) });
    });
    revise.append(form);
    panel.append(confirm, revise);
  }

  function renderPlanningSteps(context, operation, enabled, retryStep, direction) {
    const target = $('joint-plan-creative-steps');
    const staged = operation?.staged;
    const rows = [];
    if (staged) {
      const active = isActiveOperation(operation);
      const independent = staged.mode === 'independent';
      const steps = new Map((staged.creative_steps ?? []).map(row => [row.step, row]));
      const partial = staged.creative_partial;
      for (const step of Object.keys(CREATIVE_STEP_LABELS)) {
        const completed = staged.creative_result_sha256 || partial?.completed_steps?.includes(step);
        const status = independent ? 'pending' : completed ? 'completed'
          : partial?.blocked_step === step ? 'stopped' : active ? 'grouped' : 'unproduced';
        rows.push(steps.get(step) ?? { step, status });
      }
      let technicalStatus = 'pending';
      if (operation.version_id || staged.technical_result_sha256) {
        technicalStatus = 'completed';
      } else if (staged.phase === 'technical') {
        technicalStatus = operation.status;
      }
      rows.push({ step: 'technical', status: technicalStatus, job_id: staged.technical_job_id
        ?? (staged.phase === 'technical' ? operation.job_id : null) });
    } else if (!operation && context.configured && context.stagedPlanning && !context.readOnly) {
      const skipNarration = context.project.workflow_brief_audio_mode === 'silent';
      rows.push(...Object.keys(REFINEMENT_STEP_LABELS).map(step => ({
        step, status: step === 'narration' && skipNarration ? 'skipped' : 'pending',
      })));
    }
    const stage = context.planningStep;
    const showDesign = stage === 'visuals' && !context.readOnly && Boolean(visualPlanning(context.project));
    const key = JSON.stringify([context.project.id, operation?.id, staged?.awaiting_step, stage, context.readOnly, enabled, showDesign, retryStep,
      Boolean(direction), operation?.script_review?.report_sha256, operation?.script_review?.status, operation?.editorial_review?.review_kind,
      staged?.narration_preflight, staged?.narration_duration_mentions, expiredNarrationAction(operation), expiredStoryboard(operation), canReviseNarration(operation), context.planningHistory,
      rows.map(row => [row.step, row.status, row.output_sha256, row.job_id, row.error, Boolean(row.result)])]);
    if (creativeReviewKey === key) return;
    creativeReviewKey = key;
    target.replaceChildren();
    target.hidden = !rows.length || stage === 'recording';
    const narration = rows.find(row => row.step === 'narration' && row.status === 'validated');
    const preflight = stage !== 'visuals' && narration?.result?.segments && staged?.narration_preflight;
    if (preflight) appendNarrationPreflight(target, preflight, narration.result.segments);
    if (stage !== 'visuals' && narration && staged?.narration_duration_mentions?.length) {
      target.append(text('p', '第 ' + staged.narration_duration_mentions.join('、') +
        ' 段可能提到了本片时长。成片长度还会变化，建议删去相关表述或换个比喻。', 'field-note'));
    }
    if (stage !== 'visuals' && operation?.editorial_review?.review_kind === 'script') {
      target.append(text('p', preflight?.status === 'blocked' ? '文稿编审进行中，完成后可修改旁白。'
        : '文稿编审进行中，完成后可确认或修改。', 'field-note'));
    }
    if (stage !== 'visuals' && operation?.script_review?.report) {
      const review = operation.script_review;
      const section = text('section');
      section.append(text('h4', review.status === 'approved' ? '文稿编审已通过' : '文稿编审要求修改'));
      section.append(text('p', review.report.summary, 'preserve-whitespace'));
      for (const finding of review.report.findings ?? []) {
        const title = finding.severity === 'blocking' ? '必须修改' : '修改建议';
        section.append(text('h5', title));
        addText(section, '文稿依据', finding.evidence);
        addText(section, '对观众的影响', finding.impact);
        addText(section, '建议改法', finding.recommendation);
      }
      if (review.skill?.content_version) section.append(text('p', '编审 Skill 版本 ' + review.skill.content_version, 'field-note'));
      target.append(section);
    }
    const script = rows.find(row => row.step === 'script')?.result;
    const titles = new Map((script?.segments ?? []).map(row => [row.segment_id, row.title]));
    if (direction && stage === 'visuals') {
      target.append(directionDetails(direction, '导演 · 全片叙事方案'));
    }
    for (const row of rows) {
      if (stage === 'writing' && !['script', 'narration'].includes(row.step)) continue;
      if (stage === 'visuals' && ['script', 'narration'].includes(row.step)) continue;
      const label = (showDesign && VISUAL_STEP_LABELS[row.step]) || REFINEMENT_STEP_LABELS[row.step];
      const awaiting = row.step === staged?.awaiting_step && row.status === 'validated';
      const headline = `${label} · ${retryStep === row.step ? '待重试'
        : row === narration && preflight?.status === 'blocked' ? '待修改' : planningStepStatus(row)}`;
      if (row.status === 'skipped' || (!row.result && !row.error)) {
        target.append(text('p', headline, 'joint-plan-method'));
        continue;
      }
      const detail = text('details', undefined, 'joint-plan-method');
      detail.open = awaiting;
      detail.append(text('summary', headline));
      if (row.error) detail.append(text('p', jointPlanErrorLabel(row.error), 'field-note'));
      if (row.result) {
        appendCreativeStepResult(detail, row.step, row.result, titles, preflight, direction);
        if (awaiting && row.output_sha256 && !context.readOnly && !(stage && context.planningHistory)) {
          creativeStepActions(detail, operation, row, titles, enabled);
        }
      }
      target.append(detail);
    }
  }

  function review(project, version, key, editable, returnedPlan, allowPauses, versionDirection) {
    if (reviewKey === key) return;
    reviewKey = key;
    objectiveEditors = [];
    tailEditors = [];
    const target = $('joint-plan-review'); target.replaceChildren();
    if (!version) return;
    const result = version.result ?? {}, estimate = jointPlanEstimate(version);
    const editorial = version.editorial_review;
    const passed = !editorial || editorial.status === 'approved';
    const adaptation = version.staged_adaptation;
    const adaptationPending = adaptation?.mapping?.status === 'pending_adaptation';
    target.append(text('h3', passed && !adaptationPending ? '整片方案' : '联合策划草案'));
    if (versionDirection) target.append(directionDetails(versionDirection, '导演 · 本版叙事方案'));
    if (adaptationPending) {
      const section = text('section', undefined, 'joint-plan-method');
      section.append(text('strong', '待制作适配'),
        text('p', '拆开的镜头需要共享同一条录音。可微调分镜让场景独立制作，或等待共享录音区间映射可用。'));
      if (adaptation.confirmation) {
        section.append(text('p', '策划稿已确认'));
      } else if (!current().readOnly) {
        const button = text('button', '确认策划稿');
        button.type = 'button';
        button.addEventListener('click', () => confirmDraft(version));
        section.append(button);
      }
      target.append(section);
    }
    if (version.fact_review) {
      const facts = version.fact_review;
      const panel = text('details', undefined, 'joint-plan-method');
      panel.open = facts.status === 'pending';
      panel.append(text('summary', facts.status === 'pending' ? '待人工确认的事实' : '事实已确认'));
      const form = text('form');
      const inputs = [];
      const sourceTitles = new Map((project.scenes ?? []).map(scene => [scene.id, scene.title]));
      const scriptSegments = new Map((adaptation?.mapping?.scenes ?? [])
        .map(row => [row.scene_segment_id, row.segment_id]));
      const scenesBySegment = new Map();
      for (const [index, scene] of (result.scenes ?? []).entries()) {
        const segmentId = scriptSegments.get(scene.segment_id) ?? scene.segment_id;
        const scenes = scenesBySegment.get(segmentId) ?? [];
        scenes.push({ scene, index });
        scenesBySegment.set(segmentId, scenes);
      }
      for (const fact of facts.facts) {
        const row = text('div');
        const label = text('label');
        if (!fact.confirmation && !current().readOnly && passed && !version.stale) {
          const input = text('input');
          input.type = 'checkbox';
          input.value = fact.id;
          inputs.push(input);
          label.append(input);
        }
        label.append(text('span', fact.quote));
        if (fact.confirmation) label.append(text('small', fact.confirmation.basis === 'editorial' ? '编审已确认' : '人工已确认'));
        row.append(label, factDetails(fact, scenesBySegment.get(fact.segment_id) ?? [], sourceTitles));
        form.append(row);
      }
      if (inputs.length) {
        const submit = text('button', '确认所选事实');
        submit.type = 'submit';
        form.append(submit);
        form.addEventListener('submit', event => {
          event.preventDefault();
          return confirmFacts(version, inputs.filter(input => input.checked).map(input => input.value));
        });
      }
      panel.append(form);
      target.append(panel);
    }
    if (version.refinement?.notes?.length) {
      const receipt = text('details', undefined, 'joint-plan-method');
      receipt.append(text('summary', '本版收到的微调意见'));
      const notes = text('ol');
      notes.append(...version.refinement.notes.map(note => text('li', note, 'preserve-whitespace')));
      receipt.append(notes);
      target.append(receipt);
    }
    if (version.segment_revision) {
      const events = text('details');
      events.append(text('summary', '本段保留的必要事件与录音词点'));
      for (const event of version.segment_revision.required_events) {
        events.append(text('p', `${event.cue.at_seconds} 秒 · ${event.cue.excerpt} · ${event.visual_relation}`));
      }
      target.append(events);
    }
    const scriptCases = wholeScriptDetails(version.whole_script_references, '本方案');
    if (scriptCases) target.append(scriptCases);
    if (editorial) {
      const section = text('section');
      section.append(text('h4', version.script_review ? '画面策划合稿编审' : '剧本与分镜评审'));
      const report = editorial.report;
      if (report) {
        section.append(text('p', passed ? '已通过评审' : '修改后重新提交'));
        section.append(text('p', report.summary, 'preserve-whitespace'));
        const shotLabels = new Map((result.scenes ?? []).map((shot, index) =>
          [shot.segment_id, `第 ${index + 1} 镜 · ${shot.title}`]));
        for (const finding of report.findings ?? []) {
          const heading = finding.severity === 'blocking' ? '必须修改' : '修改建议';
          const row = text('article');
          row.append(text('h5', `${heading} · ${shotLabels.get(finding.shot_id) ?? '整片'}`));
          addText(row, '草案依据', finding.evidence);
          addText(row, '对观众的影响', finding.impact);
          addText(row, '建议改法', finding.recommendation);
          section.append(row);
        }
        if (editorial.human_edited_result_sha256) {
          section.append(text('p', '评审依据为人工编辑表达目标之前的草案。', 'field-note'));
        }
      } else {
        section.append(text('p', editorial.status === 'pending'
          ? '独立评审进行中。' : '评审未完成。可重新统筹后再评审。'));
      }
      if (editorial.skill?.content_version) {
        section.append(text('p', `评审 Skill 版本 ${editorial.skill.content_version}`, 'field-note'));
      }
      if (returnedPlan) {
        const form = text('form');
        const label = text('label', '确需修改已录正文时，请填写修改意见');
        const note = text('textarea');
        Object.assign(note, { rows: 3, maxLength: 600, required: true });
        const send = text('button', '退回旁白稿并重新编审', 'button');
        send.type = 'submit';
        send.disabled = true;
        note.addEventListener('input', () => { send.disabled = !note.value.trim(); });
        form.addEventListener('submit', event => {
          event.preventDefault();
          if (note.value.trim()) void updateRecording(project.id, returnedPlan, 'revise_narration',
            { notes: [note.value.trim()] });
        });
        label.append(note);
        form.append(label, text('p', '保留未变更段的录音。重新确认文稿后再录制改动段，并复核时间轴与分镜。', 'field-note'), send);
        section.append(form);
      }
      target.append(section);
      if (editorial.status === 'pending') return;
    }
    target.append(text('p', result.summary ?? '', 'preserve-whitespace'));
    if (version.library_binding) target.append(text('p', version.library_binding.use_wikiskill === false
      ? '本方案关闭剧本、分镜和动效 WikiSkill。平台运行规范仍提供。'
      : version.library_binding.release_id
      ? `本方案及后续制作固定使用动效 WikiSkill V${version.library_binding.release_sequence}。`
      : '本方案及后续制作使用空动效 WikiSkill 目录。', 'field-note'));
    if (result.skill_decisions?.length) {
      const details = text('details'), list = text('ul');
      details.append(text('summary', '查看统筹的技能选择'));
      details.append(text('p', '以下是已读取技能的规划意图，画面效果仍需结合实际作品审阅。', 'field-note'));
      for (const decision of result.skill_decisions) list.append(text('li', `${({ apply: '采用', adapt: '调整使用', reject: '本次不使用' })[decision.action] ?? '规划'}：${decision.reason}`));
      details.append(list); target.append(details);
    }
    addText(target, '希望观众理解什么', result.understanding_goal);
    const overview = text('div', undefined, 'joint-plan-overview');
    const style = text('section'), continuity = text('section');
    addText(style, '全片视觉方向', result.visual_style);
    addText(continuity, '段落之间如何衔接', result.continuity);
    overview.append(style, continuity); target.append(overview);
    target.append(text('p', `${result.scenes?.length ?? 0} 个表达段落${estimate === null ? '' : ` · 预计 ${estimate} 秒`}。时长为文本估算，实际以配音录音为准。全片沿用项目统一音色。`, 'field-note'));
    if (version.resource_planning) {
      const section = text('section', undefined, 'joint-plan-resources');
      section.append(text('h4', '制作前需要准备的资源'));
      const planning = version.resource_planning;
      const selection = planning.image_selection?.status;
      if (selection === 'selected') {
        const limit = planning.image_selection.max_images;
        const count = planning.image_selection.image_count;
        section.append(text('p', limit && count
          ? `本片计划配图 ${count} 张，上限 ${limit} 张。每张可另重绘 1 次，跨镜头复用不占名额。`
          : '已自动选出需要配图的镜头。采用方案后再准备图片。'));
      }
      if (selection === 'empty') section.append(text('p', '本次自动选图没有发现需要生成图片的镜头。'));
      if (selection === 'unavailable') section.append(text('p', '自动选图暂不可用，本次沿用已有资源方案。'));
      if (planning.status !== 'completed') {
        section.append(text('p', planning.status === 'pending' || planning.status === 'running'
          ? '正在根据整片方案规划资源，完成后再一起确认。'
          : '资源规划尚未完成，暂不能采用这份方案。'));
      } else {
        const nodes = version.resource_plan?.nodes ?? [];
        const segments = new Map((result.scenes ?? []).map((scene, index) => [scene.segment_id, `段落 ${index + 1} · ${scene.title}`]));
        section.append(text('p', nodes.length
          ? '采用整份方案后，先按依赖准备这些资源，再编排视频。讲解部分以实际配音时长为准。'
          : '本方案未安排预制资源，将在视频编排时绘制画面。', 'field-note'));
        for (const node of nodes) {
          const row = text('article');
          if (node.producer === 'generated-image' || node.kind === 'image') {
            const reference = node.inputs?.reference_node_id;
            row.append(text('h5', reference ? `参考图编辑 · ${node.id}` : `生成图片 · ${node.id}`));
            if (reference) row.append(text('p', `参考图片 · ${reference}`));
            const processing = imageProcessingLabel(node.inputs?.postprocess);
            if (processing) row.append(text('p', `计划处理 · ${processing}`, 'field-note'));
            const uses = (node.placement?.placements ?? []).map(use => {
              const key = use.scene_segment_id ?? use.segment_id;
              return `${segments.get(key) ?? key} · 镜头 ${use.shot_id} · ${use.fit === 'cover' ? '裁切铺满' : '完整显示'}`;
            });
            if (uses.length) addList(row, '使用位置', uses);
          } else {
            row.append(text('h5', `${node.producer === 'manim' ? 'Manim 动画' : node.producer} · ${segments.get(node.placement?.segment_id) ?? '待核对段落'}`));
          }
          row.append(text('p', node.objective, 'preserve-whitespace'));
          if (node.key_effects?.length) addList(row, '需要保留的效果', node.key_effects);
          section.append(row);
        }
        if (nodes.length) section.append(text('p', `本次资源最多执行 ${version.resource_plan.budget?.max_attempts ?? nodes.length} 次。`, 'field-note'));
        const explanation = planning.raw_result;
        if (explanation?.reason) section.append(text('p', explanation.reason, 'preserve-whitespace'));
        if (explanation?.warnings?.length) addList(section, '资源说明', explanation.warnings);
      }
      target.append(section);
    }
    // Recommendations appear only when this exact candidate contains a decision.
    if (result.method_decision != null) {
      const decision = text('details', undefined, 'joint-plan-method');
      decision.append(text('summary', '本方案的表达方法建议'));
      if (typeof result.method_decision === 'string') decision.append(text('p', result.method_decision, 'preserve-whitespace'));
      else {
        const segments = new Map((result.scenes ?? []).map((scene, index) => [scene.segment_id, `段落 ${index + 1} · ${scene.title}`]));
        for (const [index, row] of (result.method_decision.decisions ?? []).entries()) {
          const label = { apply: '使用', adapt: '调整后使用', reject: '本片不使用' }[row.action] ?? '待核对';
          addText(decision, `方法建议 ${index + 1} · ${label}`, row.reason);
          const targets = (row.segment_ids ?? []).map(id => segments.get(id)).filter(Boolean);
          if (targets.length) decision.append(text('p', `用于：${targets.join('；')}`, 'field-note'));
        }
      }
      target.append(decision);
    }
    const warnings = text('div', undefined, 'explanation-warnings');
    addList(warnings, '内容核对', result.warnings, false, '请核对事实、数字和术语。');
    warnings.append(text('p', '来源摘录用于核对策划中的事实和条件。', 'field-note'));
    target.append(warnings);
    for (const [index, scene] of (result.scenes ?? []).entries()) {
      const details = text('details', undefined, 'explanation-scene');
      details.append(text('summary', `段落 ${index + 1} · ${scene.title ?? ''}${validEstimate(scene.duration_seconds) ? ` · 预计 ${scene.duration_seconds} 秒` : ''}`));
      const content = text('div', undefined, 'joint-plan-segment');
      addText(content, '旁白', scene.narration);
      reviewObjective(content, project, version, scene, editable);
      addText(content, '用什么画面讲清楚', scene.visual_description);
      const proposedChoices = scene.rendering_choices;
      const admittedChoices = version.rendering_admission?.scene_choices;
      const choices = admittedChoices?.[scene.segment_id]
        ?? (version.rendering_admission?.compatible === false ? null : proposedChoices);
      const hasRenderingChoices = choices?.preferred_engine || proposedChoices?.preferred_engine;
      if (!hasRenderingChoices) addText(content, '表达方式', scene.expression);
      addList(content, '关键点', scene.key_points);
      addList(content, '画面如何展开', scene.visual_steps, true);
      if (scene.delivery_note) addText(content, '讲述建议', scene.delivery_note);
      if (Object.keys(scene.pronunciation ?? {}).length) addText(content, '读音修正', Object.entries(scene.pronunciation).map(([word, spoken]) => `${word} = ${spoken}`).join('\n'));
      addList(content, '来源摘录', scene.source_quotes);
      if (hasRenderingChoices) {
        const rendering = text('details', undefined, 'joint-plan-method');
        rendering.append(text('summary', '制作选型'));
        if (choices?.preferred_engine) {
          addText(rendering, '绘制引擎', engineLabel(choices.preferred_engine));
          const engines = (choices.options ?? []).map(option => option.engine);
          const alternatives = engines.filter(engine => engine !== choices.preferred_engine);
          if (alternatives.length) addText(rendering, '备选引擎', alternatives.map(engineLabel).join('、'));
          const unavailable = (proposedChoices?.options ?? []).map(option => option.engine)
            .filter(engine => !engines.includes(engine));
          if (unavailable.length) addText(rendering, '暂不可用的引擎', unavailable.map(engineLabel).join('、'));
        }
        addText(rendering, '画面技法与选型理由', scene.expression);
        content.append(rendering);
      }
      details.append(content); target.append(details);
    }
    const recording = version.staged?.recording_first;
    if (allowPauses && recording?.status === 'confirmed' && recording.units?.length) {
      const pauses = text('details', undefined, 'joint-plan-method');
      const heading = text('summary', '段尾留白（可选）');
      pauses.append(heading, text('p', '在录音结束后保留画面，给观众留出思考时间。每段最多 10 秒，原录音和词点保持不变。', 'field-note'));
      const titles = new Map(result.scenes.map(scene => [scene.segment_id, scene.title]));
      const showDuration = () => {
        const frames = tailEditors.reduce((sum, { unit, input, otherHolds }) =>
          sum + Math.ceil((unit.duration_seconds + otherHolds + Number(input.value)) * 24), 0);
        heading.textContent = '段尾留白 · 制作总时长 ' + (frames / 24).toFixed(2) + ' 秒';
      };
      for (const [index, unit] of recording.units.entries()) {
        const row = text('label', '第 ' + (index + 1) + ' 段 · ' + (titles.get(unit.segment_id) || unit.segment_id) + ' · 段尾留白（秒）');
        const input = text('input');
        const initial = recording.holds?.find(h => h.segment_id === unit.segment_id &&
          h.event_id === 'trailing' && h.position === 'after')?.seconds ?? version.trailing_seconds_by_segment?.[unit.segment_id] ?? 0;
        Object.assign(input, { type: 'number', min: '0', max: '10', step: 'any', value: String(initial) });
        const otherHolds = (recording.holds || []).filter(h => h.segment_id === unit.segment_id &&
          !(h.event_id === 'trailing' && h.position === 'after')).reduce((total, h) => total + h.seconds, 0);
        tailEditors.push({ unit, input, initial, otherHolds });
        input.addEventListener('input', () => {
          $('confirm-joint-plan-adoption').checked = false;
          $('adopt-joint-plan').disabled = true;
          showDuration();
        });
        row.append(input);
        pauses.append(row);
      }
      if (version.trailing_seconds_by_segment || recording.holds?.length) showDuration();
      target.append(pauses);
    }
  }

  const visualForm = $('visual-planning'), visualStyle = $('visual-planning-style');
  const visualSubmit = $('visual-planning-submit');
  const visualCast = $('visual-planning-cast');
  function renderVisualPlanning(context) {
    const project = context.project, design = visualPlanning(project);
    const visible = design && !context.readOnly && context.planningStep === 'visuals';
    visualForm.hidden = !visible;
    visualSubmit.disabled = true;
    if (!visible) return;
    const draft = visualDrafts.get(project.id);
    const style = draft && draft.token === design.token ? draft.value : design.style;
    if (visualStyle.value !== style) visualStyle.value = style;
    visualStyle.readOnly = !design.token || !recordingAvailable(context) || busy.has(project.id);
    visualCast.value = draft?.token === design.token ? (draft.visualCast ?? project.workflow_brief_visual_cast ?? 'auto')
      : project.workflow_brief_visual_cast ?? 'auto';
    visualCast.disabled = visualStyle.readOnly;
    const blocked = context.unsaved || context.projectBusy || readErrors.has(project.id);
    visualSubmit.hidden = !design.token || !recordingAvailable(context);
    visualSubmit.disabled = visualStyle.readOnly || blocked || !style.trim() || style.length > 1200;
    visualSubmit.textContent = design.requires_grant ? '授权复用 7 天并重新策划画面' : '确认表现方式并生成分镜';
    const hint = design.requires_grant
      ? '提交后只重新策划画面，并授权新方案在本项目复用已确认的录音和时间轴 7 天。'
      : '分镜将沿用已确认的文稿、配音和词级时间轴。';
    $('visual-planning-note').textContent = hint
      + (context.projectBusy ? '请等待当前制作停止后再提交。' : context.unsaved ? '请先保存项目修改。' : '');
  }
  visualStyle.addEventListener('input', () => {
    const context = current(), design = visualPlanning(context.project);
    if (!design?.token || visualForm.hidden || visualStyle.readOnly) return;
    visualDrafts.set(context.project.id, { token: design.token, value: visualStyle.value, visualCast: visualCast.value });
    renderVisualPlanning(context);
  });
  visualCast.addEventListener('change', () => {
    const context = current(), design = visualPlanning(context.project);
    if (!design?.token || visualCast.disabled) return;
    visualDrafts.set(context.project.id, { token: design.token, value: visualStyle.value, visualCast: visualCast.value });
    renderVisualPlanning(context);
  });
  visualForm.addEventListener('submit', async event => {
    event.preventDefault();
    const context = current(), project = context.project, design = visualPlanning(project);
    if (!design?.token || visualForm.hidden || visualSubmit.disabled) return;
    renderVisualPlanning(context);
    if (visualSubmit.disabled) return;
    const data = dataFor(project.id), token = design.token, style = visualStyle.value.trim();
    const path = '/api/v1/joint-plan-operations/' + encodeURIComponent(data.operation.id) + '/visual-planning';
    const body = { token, style };
    if (visualCast.value !== (project.workflow_brief_visual_cast ?? 'auto')) body.visual_cast = visualCast.value;
    await mutate(context, () => request(path, { method: 'POST', body }), updated => {
      visualDrafts.delete(project.id);
      selections.delete(project.id);
      if (updated?.id && visualPlanning(project)?.token === token) {
        cache.set(project.id, { ...data, operation: updated });
      }
      onSuccess('已提交画面策划，保留已确认的文稿、录音和时间轴。');
    }, error => error?.status === 409 ? '方案或录音状态已变化，请刷新后确认视觉表现。' : mutationErrorLabel(error));
  });

  function renderRecordingModels(data, draft, available, disabled) {
    const select = $('joint-plan-recording-model');
    const models = available ? data?.recording_models : null;
    const selected = draft.recording_model;
    const retired = Boolean(available && selected && !models?.some(choice => choice.model === selected));
    $('joint-plan-recording-model-field').hidden = !models?.length && !retired;
    select.disabled = disabled || (!models?.length && !retired);
    if (models?.length || retired) {
      const previous = data?.operation?.staged?.recording_first?.model;
      const inherit = text('option', previous ? '沿用上次选择 · ' + providerLabel(previous) : '使用默认引擎');
      inherit.value = '';
      select.replaceChildren(inherit);
      for (const choice of models ?? []) {
        const limit = choice.limit ? ` · ${gpuTextGuide(choice)}` : '';
        const option = text('option', providerLabel(choice.model) + limit);
        option.value = choice.model;
        select.append(option);
      }
      if (retired) {
        const option = text('option', providerLabel(selected) + ' 暂不可用，请重新选择');
        option.value = selected;
        option.disabled = true;
        select.append(option);
      }
      select.value = selected ?? '';
    }
    return retired;
  }

  function render() {
    const context = current(), project = context.project, existing = dataFor(project?.id);
    $('joint-plan-panel').hidden = !project || (!context.configured && !existing?.operation && !existing?.versions?.length);
    if (!project) {
      recordingReview.render(null, null, null, false, false);
      return;
    }
    const data = dataFor(project.id), draft = draftFor(project.id);
    const silent = project.workflow_brief_audio_mode === 'silent';
    $('joint-plan-summary').textContent = silent
      ? '按画面节拍策划，再审阅整份方案' : '先策划剧本、旁白与画面，再审阅整份方案';
    const briefNote = silent
      ? '补充观众、理解目标和制作要求。Agent 根据主题和参考资料安排剧本、画面节拍和衔接。'
      : '补充观众、理解目标和必须遵守的要求。Agent 根据主题和参考资料原创剧本与旁白，并安排画面和衔接。';
    const minutes = data?.planning_timeout_seconds / 60;
    $('joint-plan-brief-note').textContent = briefNote + (minutes > 0
      ? `新建策划的总时限为 ${minutes} 分钟。` + (!silent && recordingAvailable(context)
        ? '等待文稿和时间轴确认会计时，等待 GPU 配音时暂停计时。' : '') : '');
    const fresh = Boolean(data && revisions.get(project.id) === project.revision);
    const operation = data?.operation, active = isActiveOperation(operation), unresolved = isUnresolvedProductionOperation(operation), submitting = busy.has(project.id);
    const blocked = Boolean(context.unsaved || context.projectBusy);
    const available = recordingAvailable(context) && !context.readOnly;
    const resume = fresh && resumableTechnicalPlan(operation);
    const retryStep = fresh ? resumableCreativeStep(operation) : null;
    const narrationAction = fresh && expiredNarrationAction(operation);
    const boardResume = fresh && expiredStoryboard(operation);
    const recordingResume = fresh && expiredRecording(operation);
    const mode = $('joint-plan-duration-mode');
    const duration = $('joint-plan-duration-seconds');
    $('joint-plan-recording-options').hidden = !available;
    mode.disabled = !available || unresolved || submitting;
    const retiredModel = renderRecordingModels(data, draft, available && !context.planningHistory,
      mode.disabled || !fresh || Boolean(context.planningHistory));
    mode.value = draft.duration_mode ?? '';
    duration.disabled = mode.disabled || !mode.value;
    duration.required = !duration.disabled;
    duration.value = draft.duration_seconds ?? '';
    const recording = operation?.staged?.recording_first;
    if (recording || available) $('joint-plan-summary').textContent = '文稿策划 · 配音与对齐 · 画面策划';
    const design = visualPlanning(project);
    renderVisualPlanning(context);
    $('joint-plan-form').hidden = Boolean(context.planningStep && unresolved || resume || retryStep || narrationAction || recordingResume || design?.pending);
    const capabilities = data?.rendering_capabilities;
    const noEngines = Boolean(capabilities && !capabilities.available_engines?.length);
    for (const field of ['audience', 'goal', 'tone', 'instruction']) {
      const input = $(`joint-plan-${field}`);
      if (input.value !== draft[field]) input.value = draft[field];
      input.disabled = !context.configured;
    }
    const releaseSelect = $('joint-plan-library-release');
    const useWikiSkill = draft.use_wikiskill !== false;
    $('joint-plan-use-wikiskill').checked = useWikiSkill;
    $('joint-plan-use-wikiskill').disabled = !context.configured || unresolved || submitting;
    const narrativeReleases = fresh ? data.planning_narrative_releases : undefined;
    for (const domain of ['script', 'storyboard']) {
      const release = narrativeReleases?.[domain];
      const display = $('joint-plan-' + domain + '-release');
      if (!useWikiSkill) {
        display.textContent = '本次关闭';
      } else if (narrativeReleases === null) {
        display.textContent = '学习库暂不可用';
      } else if (release === undefined) {
        display.textContent = '发布版信息待读取';
      } else if (release === null) {
        display.textContent = '暂无发布版';
      } else {
        const counts = [`当前发布版 V${release.sequence}`, `${release.technique_count} 条技法`];
        if (domain === 'script' && Number.isInteger(release.whole_script_count)) {
          counts.push(`${release.whole_script_count} 部整剧本案例`);
        }
        display.textContent = counts.join(' · ');
      }
    }
    const retiredSelection = Boolean(useWikiSkill && library && draft.library_release_id
      && !(library.releases ?? []).some(row => row.id === draft.library_release_id));
    const releaseOptions = [text('option', useWikiSkill ? '当前正式版（默认）' : '本次关闭'), ...(library?.releases ?? []).map(release => {
      const option = text('option', `版本 ${release.sequence}${release.id === library.active_release_id ? ' · 当前正式版' : ''}${release.summary ? ` · ${release.summary}` : ''}`);
      option.value = release.id; return option;
    })];
    releaseOptions[0].value = '';
    if (retiredSelection) {
      const retired = text('option', '此历史版已退出可选范围，请重新选择');
      retired.value = draft.library_release_id; retired.disabled = true; releaseOptions.push(retired);
    }
    releaseSelect.replaceChildren(...releaseOptions); releaseSelect.value = draft.library_release_id;
    releaseSelect.disabled = !useWikiSkill || !context.configured || unresolved || submitting || libraryUnavailable;
    $('joint-plan-library-note').textContent = !useWikiSkill
      ? '平台工具和 HyperFrames 运行规范仍提供。'
      : libraryUnavailable
      ? '暂时无法读取动效 WikiSkill 的可选版本，可重新读取方案。'
      : '新任务按表达目标从剧本和分镜的当前发布版匹配。动效版本从统筹固定到画面制作和打磨。';
    $('generate-joint-plan').disabled = !context.configured || !fresh || !project.script?.trim() || unresolved || submitting || resume || Boolean(retryStep)
      || blocked || retiredSelection || retiredModel || Boolean(narrationAction) || noEngines || Boolean(design?.pending);
    const dispatching = ['queued', 'submitting'].includes(operation?.status);
    $('generate-joint-plan').textContent = dispatching ? planningStepStatus(operation)
      : active || submitting ? '正在规划整片…' : unresolved ? '正在确认任务状态…'
      : available ? '生成文稿' : project.joint_plan?.version_id ? '重新统筹整片方案' : '生成整片方案';
    $('reload-joint-plan').disabled = submitting;
    const error = writeErrors.get(project.id) ?? readErrors.get(project.id);
    $('joint-plan-read-error').hidden = !error; $('joint-plan-read-error').textContent = error ?? '';
    $('joint-plan-form-note').textContent = !context.configured ? '暂未开放新方案，已有方案仍可查看。'
      : context.unsaved ? '请先保存或重新载入未保存的项目修改。你的草稿会保留。'
      : context.projectBusy ? '项目中还有正在处理的任务，请等待结束后再规划或采用。'
      : !project.script?.trim() ? '请先保存想讲清的主题。'
      : noEngines ? '当前暂无可用渲染引擎，请重新读取状态。'
      : draft.dirty ? '制作要求已修改，切换项目或读取进度会保留这些输入。'
      : '请先审阅整片方案，再整体确认。';
    const banner = $('joint-plan-status'); banner.hidden = !operation;
    banner.classList.toggle('active', active);
    banner.classList.toggle('failed', !boardResume && !recordingResume && narrationAction !== 'confirm'
      && ['failed', 'rejected', 'timed_out', 'needs_input'].includes(operation?.status));
    const elapsed = operationElapsedLabel(Number.isFinite(operation?.retry_started_at)
      ? { ...operation, created_at: operation.retry_started_at } : operation);
    const blockedStep = CREATIVE_STEP_LABELS[operation?.staged?.creative_partial?.blocked_step];
    const awaitingStep = CREATIVE_STEP_LABELS[operation?.staged?.awaiting_step];
    const unfinished = operation?.staged?.creative_steps?.find(row => !row.result && row.status === operation.status);
    const taskName = operation?.staged?.phase === 'technical' ? '技术策划' : CREATIVE_STEP_LABELS[unfinished?.step];
    const stageLabel = resume ? (operation.status === 'timed_out' ? '技术策划超时' : '技术策划失败')
      : design?.pending && operation.status === 'cancelled' ? '画面策划已取消，文稿和录音已保留'
      : boardResume ? '原分镜待确认'
      : narrationAction === 'confirm' ? '旁白稿待确认'
      : narrationAction === 'revise' ? '旁白稿待修改，配音预检未通过'
      : dispatching || ['timed_out', 'failed', 'cancelled', 'cancelling'].includes(operation?.status)
        ? [taskName, planningStepStatus(operation)].filter(Boolean).join(' · ')
      : design && operation.staged.awaiting_step === 'visual_planning' ? '请确认视觉表现方式'
      : active && operation.staged?.phase === 'technical' && !operation.version_id ? '技术策划进行中'
      : blockedStep ? blockedStep + '暂停'
      : operation?.editorial_review?.review_kind === 'script' ? '文稿编审进行中'
      : operation?.script_review?.status === 'revision_required' ? '文稿待修改'
      : operation?.staged?.awaiting_step === 'narration' && operation.staged.narration_preflight?.status === 'blocked'
        ? '旁白稿待修改，配音预检未通过'
      : awaitingStep ? awaitingStep + '待确认'
      : unfinished?.status === 'running' ? taskName + ' · ' + planningStepStatus(unfinished)
      : recording && recording.status !== 'confirmed' ? recordingLabel(recording)
      : operation?.editorial_review && ['pending', 'submitting', 'running', 'submission_unknown'].includes(operation.editorial_review.status)
        ? (operation?.script_review ? '画面策划合稿编审中' : '正在评审剧本与分镜') : statusLabel(operation?.status);
    const operationLabel = operation?.refinement ? '方案微调' : '整片方案';
    $('joint-plan-status-text').textContent = resume ? stageLabel + '。已保留文稿、配音时间轴和分镜。'
      : recordingResume ? '配音确认已超时，文稿和录音已保留。提交下一步操作即可继续。'
      : boardResume ? '原分镜待确认。请核对镜头内容，确认后将沿用原录音继续技术策划。'
      : narrationAction === 'confirm' && canReviseNarration(operation) ? stageLabel + '。配音预检已通过，可修改旁白稿或确认原稿进入配音。'
      : narrationAction === 'confirm' ? stageLabel + '。配音预检已通过，可确认原稿后进入配音。'
      : narrationAction === 'revise' ? stageLabel + '。确认已超时，仍可打回修改旁白。'
      : retryStep ? blockedStep + (operation.error === 'creative_step_timed_out' ? '生成超时' : '生成额度已用完')
        + '。可沿用原稿和已提交的修改意见，只重试这一步。'
      : operation ? `${operationLabel} · ${stageLabel}${elapsed ? ` · ${elapsed}` : ''}${operation.error ? ` · ${jointPlanErrorLabel(operation.error)}` : ''}` : '';
    const retryCreative = $('retry-creative-step');
    retryCreative.hidden = !showCreativeRetry(context, retryStep);
    retryCreative.disabled = retryCreative.hidden || blocked || submitting || readErrors.has(project.id);
    if (retryStep) retryCreative.textContent = '重试' + CREATIVE_STEP_LABELS[retryStep];
    const retry = $('retry-technical-plan');
    retry.hidden = !resume || !available || context.planningStep !== 'visuals' || Boolean(context.planningHistory);
    retry.disabled = retry.hidden || blocked || submitting || readErrors.has(project.id);
    $('cancel-joint-plan').hidden = !active;
    $('cancel-joint-plan').disabled = submitting || ['cancelling', 'cancel_requested'].includes(operation?.status);
    $('cancel-joint-plan').textContent = ['cancelling', 'cancel_requested'].includes(operation?.status) ? '已申请取消' : '申请取消';
    const selected = selectedPlan(context, data), versions = orderedJointPlanVersions(data);
    const direction = operation?.staged?.whole_film_direction?.schema === WHOLE_FILM_DIRECTION
      && (!selected || selected.id === operation.version_id || !context.readOnly && active)
      ? operation.staged.creative_steps?.find(row => row.step === 'script')?.result : null;
    const versionDirection = selected?.whole_film_direction?.schema === WHOLE_FILM_DIRECTION
      && (!direction || selected.id !== operation.version_id) ? selected.whole_film_direction : null;
    renderPlanningSteps(context, operation, fresh && !blocked && !submitting
      && (operation?.status === 'running' || (narrationAction || boardResume) && available), retryStep, direction);
    const linked = recording && selected?.id && selected.id === operation.version_id;
    const selectedRecording = linked ? recording : selected?.staged?.recording_first;
    const activeRecording = !context.readOnly && (active || recordingResume) && recording;
    const visibleRecording = context.readOnly ? selectedRecording : context.planningStep === 'writing'
      ? null : (resume || retryStep || design?.pending || (design && context.planningStep === 'recording')
        ? recording : activeRecording || selectedRecording || recording);
    const canRevoke = Boolean(recording && visibleRecording === recording && recordingAvailable(context)
      && (linked || !context.readOnly && active) && recording.status !== 'recording');
    // Never borrow cue times from another candidate, even if its segment IDs match.
    let preview = null;
    if (visibleRecording && context.planningStep === 'visuals') {
      const live = visibleRecording === recording;
      const board = live && operation.staged.creative_steps?.find(row => row.step === 'storyboard');
      const version = !live || linked ? selected : null;
      preview = {
        source: version?.id ?? operation?.id,
        shots: board?.result?.shots ?? version?.staged_adaptation?.mapping?.storyboard_shots ?? [],
        onViewRecording,
      };
    }
    recordingReview.render(project.id, operation, visibleRecording,
      Boolean(activeRecording && (operation.status === 'running' || recordingResume) && available && !context.planningHistory),
      Boolean((activeRecording || canRevoke) && fresh && !blocked && !submitting && recording.sha256), canRevoke, preview,
      visibleRecording === recording ? direction : null);
    const operationReferences = selected?.whole_script_references && selected.id === operation?.version_id
      ? null : operation?.whole_script_references;
    const caseKey = JSON.stringify([operation?.id, operationReferences]);
    if (operationCasesKey !== caseKey) {
      operationCasesKey = caseKey;
      const container = $('joint-plan-operation-script-cases');
      const details = wholeScriptDetails(operationReferences, '最近一次任务');
      container.replaceChildren(...(details ? [details] : []));
      container.hidden = !details;
    }
    wikiskillUsage.render(project, selected, versions);
    if (selected && !prefersCurrentPlan(context, data)) choosePlan(context, selected.id, false);
    const options = versions.map((version, index) => {
      const stage = version.editorial_review;
      const state = version.id === data.head_version_id ? '已采用'
        : version.staged_adaptation?.mapping?.status === 'pending_adaptation' ? '待制作适配'
        : version.fact_review?.status === 'pending' && (!stage || stage.status === 'approved') ? '待人工确认'
        : !stage || stage.status === 'approved' ? '候选'
        : stage.status === 'revision_required' ? '草案待修改' : stage.status === 'pending' ? '草案评审中' : '草案评审未完成';
      const option = text('option', `方案 ${index + 1} · ${state}${version.stale ? ' · 内容已变化' : ''}`);
      option.value = version.id; return option;
    });
    if (!selected && options.length) {
      const placeholder = text('option', '当前方案尚未生成，可切换查看旧方案');
      placeholder.value = '';
      options.unshift(placeholder);
    }
    $('joint-plan-version').replaceChildren(...(options.length ? options : [text('option', '尚无整片方案')]));
    $('joint-plan-version').disabled = !versions.length || submitting;
    $('joint-plan-version').value = selected?.id ?? '';
    $('joint-plan-empty').hidden = Boolean(selected);
    const admission=selected?.rendering_admission, intent=selected?.result?.rendering_intent;
    const incompatible=admission?.compatible===false;
    const renderAdmission=$('joint-plan-rendering-admission');
    renderAdmission.hidden=!admission||(!intent&&!incompatible);
    const rendererKey = JSON.stringify([project.id, selected?.id, admission, intent?.engine]);
    if (rendererKey!==admissionKey) {
      admissionKey=rendererKey;
      renderAdmission.replaceChildren();
    }
    if (admission && (intent || incompatible) && !renderAdmission.children.length) {
      renderAdmission.dataset.blocked=String(incompatible);
      const engine=intent ? engineLabel(intent.engine) : null;
      const decision=engine ? (incompatible ? `${engine} 无法执行当前方案` : `${engine} 可执行当前方案`)
        : '有镜头缺少可用的主引擎';
      renderAdmission.append(text('strong',decision));
      const missing=featureLabels(admission.missing_features);
      if (missing) renderAdmission.append(text('p',`缺少${missing}。`,'field-note'));
      if (incompatible) renderAdmission.append(text('p', '重新规划时会按镜头匹配可用能力。', 'field-note'));
    }
    const grantBlocked = invalidRecordingGrant(selectedRecording);
    const binding = JSON.stringify([project.id, project.revision, selected?.id, data?.head_version_id, selected?.stale, selected?.adoptable,incompatible,grantBlocked]);
    if (confirmationKey !== binding) { confirmationKey = binding; $('confirm-joint-plan-adoption').checked = false; }
    const adopted = selected?.id === data?.head_version_id;
    const eligible = !context.readOnly && context.configured && fresh && selected?.adoptable === true
      && !selected.stale && !adopted && !incompatible && !grantBlocked;
    const returnedPlan = linked && !context.readOnly && !context.planningHistory && fresh && !blocked && !submitting
      && operation?.status === 'needs_input' && selected?.script_review?.status === 'approved'
      && selected?.editorial_review?.status === 'revision_required' && recording.status === 'confirmed'
      ? operation : null;
    review(project, selected, JSON.stringify([project.id, project.revision, selected?.id, admission?.scene_choices,
      returnedPlan?.id, returnedPlan?.staged?.recording_first?.sha256, selected?.trailing_seconds_by_segment,
      selected?.whole_script_references, versionDirection?.sha256, selected?.staged_adaptation?.draft_sha256,
      selected?.staged_adaptation?.confirmation?.confirmed_at, selected?.fact_review,
      context.readOnly,
      selected?.editorial_review?.status, selected?.editorial_review?.report_sha256,
      selected?.resource_planning?.status, selected?.resource_planning?.result_sha256, eligible]),
      eligible && !selected?.staged_adaptation, returnedPlan, eligible, versionDirection);
    renderRefinement(context, selected, fresh && !blocked && !unresolved && !submitting && !noEngines);
    for (const input of objectiveEditors) input.disabled = blocked || unresolved || submitting;
    for (const { input } of tailEditors) input.disabled = blocked || unresolved || submitting;
    $('joint-plan-adoption').hidden = !selected;
    $('joint-plan-adoption-note').textContent = !context.configured ? '当前仅能查看已有方案。'
      : context.unsaved ? '先处理未保存的项目修改，再采用方案。你的输入不会被覆盖。'
      : grantBlocked ? '录音复用授权已撤销或过期，不能继续采用或启动制作。'
      : selected?.staged_adaptation?.mapping?.status === 'pending_adaptation'
        ? '制作适配通过后，才可正式采用方案并继续制作。'
      : incompatible ? '这份方案缺少可执行的镜头选型，请重新规划。'
      : adopted && (selected?.stale || data?.head_stale) ? '这份方案曾被采用，项目之后已有变化；可生成新的整片方案。'
      : adopted && selectedRecording ? '这份方案及已确认录音已采用，可继续镜头制作。'
      : adopted ? '这份方案已采用。段落已保存，可继续制作画面与配音。'
      : selected?.stale ? '项目内容已变化，这份历史方案仅供查看。请重新生成。'
      : selected?.editorial_review && selected.editorial_review.status !== 'approved'
        ? '草案通过评审后才可采用。'
      : selected?.fact_review?.status === 'pending' ? '事实确认完成后，方案才能继续推进。'
      : !eligible ? '这份方案当前不能采用，请重新读取状态。'
      : selectedRecording ? '整体采用将绑定已确认的录音与时间轴，并替换当前镜头结构。'
      : `一次确认整份方案，将${project.scenes?.length ? '替换现有镜头结构并保存旧镜头备份' : '创建全部表达段落'}。采用后可使用项目统一音色制作画面与配音。`;
    $('confirm-joint-plan-adoption').disabled = !eligible || blocked || unresolved || submitting;
    $('adopt-joint-plan').disabled = !eligible || blocked || unresolved || submitting || !$('confirm-joint-plan-adoption').checked;
    $('joint-plan-new-candidate').hidden = !selected || versions.at(-1)?.id === selected.id;
  }

  async function load(projectId, epoch) {
    const context = current();
    if (context.project?.id !== projectId || context.epoch !== epoch) return;
    const read = ++sequence; readSequences.set(projectId, read);
    try {
      const result = await request(`/api/v1/projects/${encodeURIComponent(projectId)}/joint-plan`);
      if (!same(context) || readSequences.get(projectId) !== read) return;
      const authoritativeRevision = Number.isInteger(result.project_revision)
        ? result.project_revision : context.project.revision;
      if (authoritativeRevision > current().project.revision) {
        await refresh();
        if (!same(context) || readSequences.get(projectId) !== read) return;
      }
      cache.set(projectId, result); revisions.set(projectId, authoritativeRevision); readErrors.delete(projectId);
      if (visualDrafts.get(projectId)?.token !== result.operation?.visual_planning?.token) visualDrafts.delete(projectId);
      const refined = refinementSubmissions.get(projectId);
      if (refined && refined.operationId === result.operation?.id && !isUnresolvedProductionOperation(result.operation)) {
        if (result.versions?.some(row => row.id === result.operation.version_id)) {
          refinementDrafts.delete(versionKey(context.project, { id: refined.sourceId }));
          refinementScopes.delete(versionKey(context.project, { id: refined.sourceId }));
          refinementScopeKey = null;
          if (!context.readOnly && selectedPlan(context, result)?.id === refined.sourceId) {
            choosePlan(context, result.operation.version_id);
          }
        }
        refinementSubmissions.delete(projectId);
      }
      const saved = savedSelections.get(projectId);
      if (saved && saved === result.head_version_id) {
        choosePlan({ project: context.project, readOnly: false }, saved, false);
        savedSelections.delete(projectId);
      }
      if (!restored.has(projectId)) {
        const draft = draftFor(projectId);
        if (!draft.dirty) {
          for (const [field, max] of [['audience', 300], ['goal', 1200]]) {
            if (typeof result.brief?.[field] === 'string' && result.brief[field].length <= max) draft[field] = result.brief[field];
          }
          if (TONES.has(result.brief?.tone)) draft.tone = result.brief.tone;
          if (typeof result.instruction === 'string' && result.instruction.length <= 2000) draft.instruction = result.instruction;
        }
        restored.add(projectId);
      }
      render();
    } catch (error) {
      if (!same(context) || readSequences.get(projectId) !== read) return;
      readErrors.set(projectId, '整片方案暂时无法读取，已有项目和未保存输入会保留。可点击「重新读取方案」重试。');
      render(); if (error?.status === 401) onError(error);
    }
  }

  async function mutate(context, action, accepted, errorLabel = mutationErrorLabel) {
    const id = context.project.id;
    if (busy.has(id)) return;
    busy.add(id); render();
    try {
      const result = await action();
      if (same(context)) { writeErrors.delete(id); accepted?.(result); }
    } catch (error) {
      if (same(context)) {
        const message = errorLabel(error); writeErrors.set(id, message);
        onError(error instanceof Error && Number.isInteger(error.status) ? error : new Error(message));
      }
    } finally {
      busy.delete(id);
      if (same(context)) {
        // An uncertain response must discover the original operation, never repeat POST.
        try { await refresh(); } catch (error) { onError(error); }
        render();
      }
    }
  }

  async function retryPlan(kind) {
    const context = current(), project = context.project;
    const op = dataFor(project?.id)?.operation;
    if (!project || context.readOnly || context.planningHistory || context.unsaved || context.projectBusy
        || busy.has(project.id) || readErrors.has(project.id) || revisions.get(project.id) !== project.revision) return;
    if (kind === 'creative') {
      if (!showCreativeRetry(context, resumableCreativeStep(op))) return;
    } else if (!recordingAvailable(context) || context.planningStep !== 'visuals' || !resumableTechnicalPlan(op)) return;
    const path = '/api/v1/joint-plan-operations/' + encodeURIComponent(op.id) + '/retry-' + kind;
    const field = kind + '_retry_token', token = op[field];
    await mutate(context, () => request(path, { method: 'POST', body: { [field]: token } }),
      updated => {
        const data = dataFor(project.id);
        if (updated?.id === op.id && data?.operation?.id === op.id && data.operation[field] === token) {
          cache.set(project.id, { ...data, operation: updated });
        }
      }, error => error?.status === 409 ? jointPlanErrorLabel('joint_plan_' + kind + '_retry_unavailable') : mutationErrorLabel(error));
  }

  async function generate() {
    const context = current(), project = context.project;
    if (!project || context.readOnly || !context.configured || context.unsaved || context.projectBusy || busy.has(project.id)
        || revisions.get(project.id) !== project.revision || isUnresolvedProductionOperation(dataFor(project.id)?.operation)
        || visualPlanning(project)?.pending || resumableTechnicalPlan(dataFor(project.id)?.operation)
        || resumableCreativeStep(dataFor(project.id)?.operation) || expiredNarrationAction(dataFor(project.id)?.operation)
        || expiredRecording(dataFor(project.id)?.operation)
        || !$('joint-plan-form').reportValidity()) return;
    const capabilities = dataFor(project.id)?.rendering_capabilities;
    if (capabilities && !capabilities.available_engines?.length) {
      onError(new Error('当前暂无可用渲染引擎，请重新读取状态。'));
      return;
    }
    if (draftFor(project.id).use_wikiskill !== false && library && draftFor(project.id).library_release_id
        && !(library.releases ?? []).some(row => row.id === draftFor(project.id).library_release_id)) {
      onError(new Error('此历史技能版已退出最近五版，请重新选择。')); return;
    }
    let intent;
    const draft = { ...draftFor(project.id), recording_first: recordingAvailable(context) };
    if (draft.recording_first && draft.recording_model
        && !dataFor(project.id)?.recording_models?.some(choice => choice.model === draft.recording_model)) {
      onError(new Error('所选配音引擎暂不可用，请重新选择。'));
      return;
    }
    if (context.recordingFirst && project.workflow_brief_audio_mode !== 'silent' && !draft.recording_first) {
      onError(new Error('当前任务不能使用分镜前配音，请刷新制作需求。'));
      return;
    }
    try { intent = createJointPlanRequest(project, draft); } catch (error) { onError(error); return; }
    await mutate(context, () => request(intent.path, { method: 'POST', body: intent.body }), operation => {
      cache.set(project.id, { ...(dataFor(project.id) ?? { versions: [], head_version_id: null }), operation });
      const draft = draftFor(project.id), body = intent.body;
      if (draft.audience.trim() === body.brief.audience && draft.goal.trim() === body.brief.goal
          && draft.tone === body.brief.tone && draft.instruction.trim() === body.instruction
          && (draft.use_wikiskill !== false) === body.use_wikiskill
          && draft.library_release_id === (body.library_release_id ?? '')) draft.dirty = false;
      onSuccess(body.recording_first ? '已开始文稿策划。' : '整片方案已开始生成。完成后查看旁白、画面与衔接，再一次确认整份方案。');
    });
  }

  async function refine() {
    const context = current(), project = context.project, data = dataFor(project?.id);
    if (!project || $('joint-plan-refinement').hidden || $('joint-plan-refinement-submit').disabled) return;
    const version = selectedPlan(context, data);
    const key = versionKey(project, version);
    const notes = refinementDrafts.get(key).map(note => note.trim()).filter(Boolean);
    let intent;
    try {
      const draft = { ...jointPlanDraft(), use_wikiskill: version.library_binding?.use_wikiskill !== false };
      let stagedRevision;
      if (version.staged_revision_available === true) {
        const scope = refinementScopes.get(key) ?? { restart_step: 'script', target: '' };
        stagedRevision = { restart_step: scope.restart_step };
        if (scope.target.startsWith('segment:')) stagedRevision.segment_id = scope.target.slice('segment:'.length);
        if (scope.target.startsWith('shot:')) stagedRevision.shot_id = scope.target.slice('shot:'.length);
        if ($('joint-plan-restructure-segment').checked) stagedRevision.restructure_segment = true;
      }
      intent = createJointPlanRequest(project, draft, { version_id: version.id, notes }, stagedRevision);
    } catch (error) {
      onError(error);
      return;
    }
    await mutate(context, () => request(intent.path, { method: 'POST', body: intent.body }), operation => {
      cache.set(project.id, { ...dataFor(project.id), operation });
      refinementSubmissions.set(project.id, { operationId: operation.id, sourceId: version.id });
      onSuccess('微调已提交。新候选生成后可以切换版本对照审阅。');
    });
  }

  async function confirmFacts(version, factIds) {
    const context = current(), project = context.project, data = dataFor(context.project?.id);
    if (!factIds.length || !project || context.readOnly || context.unsaved || context.projectBusy
        || revisions.get(project.id) !== project.revision || selectedPlan(context, data)?.id !== version.id
        || version.stale || version.fact_review?.status !== 'pending') return;
    const path = `/api/v1/projects/${encodeURIComponent(project.id)}/joint-plan/${encodeURIComponent(version.id)}/confirm-facts`;
    await mutate(context, () => request(path, { method: 'POST', body: {
      expected_revision: project.revision, review_sha256: version.fact_review.review_sha256, fact_ids: factIds,
    } }), () => onSuccess('已保存所选事实的确认记录。'));
  }

  async function updateCreativeStep(operation, step, action, extra, draftKey) {
    const context = current(), project = context.project;
    const latest = dataFor(project?.id)?.operation, staged = latest?.staged;
    if (!project || context.readOnly || context.planningHistory || context.unsaved || context.projectBusy || busy.has(project.id)
        || (action === 'confirm' && (latest?.script_review?.status === 'revision_required'
          || (step.step === 'narration' && staged?.narration_preflight?.status === 'blocked')))
        || revisions.get(project.id) !== project.revision || latest?.id !== operation.id
        || (step.step === 'narration' && action === 'revise' && !canReviseNarration(latest))
        || (latest.status !== 'running'
          && !(step.step === 'storyboard' && action === 'confirm' && recordingAvailable(context) && expiredStoryboard(latest))
          && !(step.step === 'narration' && recordingAvailable(context)
          && (action === 'revise' || action === expiredNarrationAction(latest))))
        || staged?.mode !== 'independent' || staged.awaiting_step !== step.step
        || !staged.creative_steps?.some(row => row.step === step.step && row.status === 'validated'
          && row.output_sha256 === step.output_sha256)) return;
    const path = `/api/v1/joint-plan-operations/${encodeURIComponent(operation.id)}/creative-step/${encodeURIComponent(step.step)}`;
    await mutate(context, () => request(path, { method: 'POST', body: {
      expected_output_sha256: step.output_sha256, action, ...extra,
    } }), updated => {
      if (updated?.id === operation.id && dataFor(project.id)?.operation?.id === operation.id) {
        cache.set(project.id, { ...dataFor(project.id), operation: updated });
      }
      creativeStepDrafts.delete(draftKey);
      onSuccess(action === 'confirm' ? '已确认此步骤。' : '已提交此步骤的修改意见。');
    }, error => recordingErrorLabel(error?.code) ?? mutationErrorLabel(error));
  }

  async function updateRecording(projectId, operation, action, fields) {
    const context = current(), project = context.project, data = dataFor(projectId);
    const expected = operation?.staged?.recording_first?.sha256;
    const latest = data?.operation;
    if (!expected || project?.id !== projectId
        || !recordingAvailable(context) || context.unsaved || context.projectBusy || busy.has(projectId)
        || revisions.get(projectId) !== project.revision || latest?.id !== operation.id
        || latest.staged?.recording_first?.sha256 !== expected) return;
    if (action === 'revoke') {
      const linked = latest.version_id && latest.version_id === selectedPlan(context, data)?.id;
      if (!linked && (context.readOnly || !isActiveOperation(latest))) return;
      const state = latest.staged.recording_first;
      if (state.status === 'recording' || !state.units.some(u => u.recording_unit_id === fields.recording_unit_id
          && u.grant_id && !u.grant_revoked)) return;
    } else if (context.readOnly || context.planningHistory || (latest.status !== 'running'
        && !(expiredRecording(latest) && ['start', 'confirm_timeline', 'revise_narration'].includes(action))
        && !(action === 'revise_narration' && latest.status === 'needs_input'
          && latest.editorial_review?.status === 'revision_required'
          && latest.version_id === selectedPlan(context, data)?.id))) return;
    const path = '/api/v1/joint-plan-operations/' + encodeURIComponent(operation.id) + '/recording-first';
    await mutate(context, () => request(path, { method: 'POST', body: {
      action, expected_sha256: expected, ...fields,
    } }), updated => {
      const fresh = dataFor(projectId);
      if (updated?.id === operation.id && fresh?.operation?.id === operation.id
          && fresh.operation.staged?.recording_first?.sha256 === expected) {
        cache.set(projectId, { ...fresh, operation: updated });
      }
    });
  }

  async function confirmDraft(version) {
    const context = current(), project = context.project, data = dataFor(context.project?.id);
    if (!project || context.readOnly || context.unsaved || context.projectBusy
        || revisions.get(project.id) !== project.revision || selectedPlan(context, data)?.id !== version.id
        || version.stale || version.staged_adaptation?.mapping?.status !== 'pending_adaptation') return;
    const path = `/api/v1/projects/${encodeURIComponent(project.id)}/joint-plan/${encodeURIComponent(version.id)}/confirm-draft`;
    await mutate(context, () => request(path, { method: 'POST', body: {
      expected_revision: project.revision, draft_sha256: version.staged_adaptation.draft_sha256,
    } }), () => onSuccess('策划稿已确认。制作适配通过后可正式采用。'));
  }

  async function adopt() {
    const context = current(), project = context.project, data = dataFor(project?.id);
    if (!project || context.readOnly || !context.configured || context.projectBusy || busy.has(project.id) || revisions.get(project.id) !== project.revision
        || isUnresolvedProductionOperation(data?.operation) || !$('confirm-joint-plan-adoption').checked) return;
    const version = selectedPlan(context, data);
    const key = version && versionKey(project, version);
    const changes = objectiveDrafts.get(key)?.updates;
    let intent;
    try {
      intent = createJointPlanAdoption(project, data, version, {
        ...context, communicationObjectives: changes && Object.fromEntries(changes),
      });
      const tails = {};
      for (const { unit, input, otherHolds } of tailEditors) {
        const seconds = Number(input.value);
        if (input.validity?.badInput || !Number.isFinite(seconds) || seconds < 0 || seconds > 10
            || unit.duration_seconds + otherHolds + seconds > 60) {
          throw new Error('段尾留白应为 0 至 10 秒，录音与留白合计不能超过 60 秒。');
        }
        if (seconds) tails[unit.segment_id] = seconds;
      }
      const design = data.operation?.visual_planning;
      if (tailEditors.some(({ input, initial }) => Number(input.value) !== initial) && design?.requires_grant) {
        if (!design.token || !design.style || data.operation.version_id !== version.id || changes?.size) {
          throw new Error('请在最新方案中单独调整留白，先处理其他未保存的修改。');
        }
        const confirmed_holds = (version.staged.recording_first.holds || []).filter(
          h => h.event_id !== 'trailing' || h.position !== 'after');
        for (const [segment_id, seconds] of Object.entries(tails)) {
          confirmed_holds.push({ segment_id, seconds, event_id: 'trailing', position: 'after' });
        }
        if (!globalThis.confirm('确认新时间表并授权本项目复用原录音 7 天？将重新生成分镜并编审，旧方案保留。新方案需再次采用。')) return;
        const path = '/api/v1/joint-plan-operations/' + encodeURIComponent(data.operation.id) + '/visual-planning';
        await mutate(context, () => request(path, { method: 'POST', body: {
          token: design.token, style: design.style, confirmed_holds,
        } }), updated => {
          selections.delete(project.id);
          cache.set(project.id, { ...data, operation: updated });
          onSuccess('新时间表已确认，正在复用原录音重新策划画面。');
        }, mutationErrorLabel);
        return;
      }
      if (!design?.requires_grant && (Object.keys(tails).length || version.trailing_seconds_by_segment)) {
        intent = { ...intent, body: { ...intent.body, trailing_seconds_by_segment: tails } };
      }
    } catch (error) {
      writeErrors.set(project.id, error.message);
      render();
      return;
    }
    await mutate(context, () => request(intent.path, { method: 'POST', body: intent.body }), result => {
      objectiveDrafts.delete(key);
      const saved = result?.joint_plan?.version_id;
      if (saved && saved !== version.id) savedSelections.set(project.id, saved);
      $('confirm-joint-plan-adoption').checked = false;
      onSuccess(version.staged?.recording_first ? '整份方案及录音已采用。接下来可制作镜头。'
        : '整份方案已采用，全部表达段落已保存。接下来可制作画面与配音。');
    });
  }

  async function cancel() {
    const context = current(), operation = dataFor(context.project?.id)?.operation;
    if (!context.project || context.readOnly || !isActiveOperation(operation) || ['cancelling', 'cancel_requested'].includes(operation.status)) return;
    await mutate(context, () => request(`/api/v1/joint-plan-operations/${encodeURIComponent(operation.id)}/cancel`, { method: 'POST', body: {} }), result => {
      cache.set(context.project.id, { ...dataFor(context.project.id), operation: result });
      onSuccess('已申请取消，将继续查询真实任务状态。');
    });
  }

  for (const field of ['audience', 'goal', 'tone', 'instruction']) {
    $(`joint-plan-${field}`).addEventListener('input', event => {
      const id = current().project?.id; if (!id) return;
      Object.assign(draftFor(id), { [field]: event.target.value, dirty: true }); render();
    });
  }
  for (const field of ['duration-mode', 'duration-seconds', 'recording-model']) {
    const element = $('joint-plan-' + field);
    element.addEventListener(field === 'duration-seconds' ? 'input' : 'change', () => {
      const context = current(), id = context.project?.id;
      if (!id || element.disabled || context.readOnly || !recordingAvailable(context)) return;
      Object.assign(draftFor(id), { [field.replace('-', '_')]: element.value, dirty: true });
      render();
    });
  }
  $('joint-plan-library-release').addEventListener('change', event => {
    const id = current().project?.id; if (!id) return;
    Object.assign(draftFor(id), { library_release_id: event.target.value, dirty: true }); render();
  });
  $('joint-plan-use-wikiskill').addEventListener('change', event => {
    const id = current().project?.id; if (!id) return;
    Object.assign(draftFor(id), {use_wikiskill: event.target.checked,
      ...(event.target.checked ? {} : {library_release_id: ''}), dirty: true}); render();
  });
  $('joint-plan-library-options').addEventListener('toggle', async () => {
    if (!$('joint-plan-library-options').open) return;
    const context = current();
    try {
      const catalogue = await request('/api/v1/wikiskill/releases');
      if (!same(context)) return;
      library = catalogue; libraryUnavailable = false;
    } catch {
      if (!same(context)) return;
      libraryUnavailable = true;
    }
    render();
  });
  $('joint-plan-form').addEventListener('submit', event => { event.preventDefault(); generate(); });
  $('retry-creative-step').addEventListener('click', () => retryPlan('creative'));
  $('retry-technical-plan').addEventListener('click', () => retryPlan('technical'));
  $('joint-plan-refinement-add').addEventListener('click', () => {
    if ($('joint-plan-refinement').hidden || $('joint-plan-refinement-add').disabled) return;
    const context = current(), { project } = context;
    const key = versionKey(project, selectedPlan(context, dataFor(project.id)));
    if (!refinementDrafts.has(key)) refinementDrafts.set(key, []);
    refinementDrafts.get(key).push('');
    render();
    refinementEditor.controls.at(-1)?.input.focus?.();
  });
  $('joint-plan-refinement').addEventListener('submit', event => {
    event.preventDefault();
    return refine();
  });
  for (const [field, element] of [['restart_step', $('joint-plan-refinement-restart')],
    ['target', $('joint-plan-refinement-target')]]) {
    element.addEventListener('change', () => {
      const context = current(), project = context.project;
      const version = selectedPlan(context, dataFor(project?.id));
      if (!project || version?.staged_revision_available !== true || element.disabled) return;
      const key = versionKey(project, version);
      const scope = refinementScopes.get(key) ?? { restart_step: 'script', target: '' };
      if (field === 'restart_step') scope.target = '';
      scope[field] = element.value;
      refinementScopes.set(key, scope);
      render();
    });
  }
  $('adopt-joint-plan').addEventListener('click', adopt);
  $('cancel-joint-plan').addEventListener('click', cancel);
  $('confirm-joint-plan-adoption').addEventListener('change', render);
  $('joint-plan-version').addEventListener('change', event => {
    choosePlan(current(), event.target.value); render();
  });
  $('joint-plan-new-candidate').addEventListener('click', () => {
    const context = current();
    choosePlan(context, orderedJointPlanVersions(dataFor(context.project?.id)).at(-1)?.id);
    render();
  });
  $('reload-joint-plan').addEventListener('click', async () => { try { await refresh(); } catch (error) { onError(error); } });
  return { render, load, generate, adopt, cancel, refreshElapsed: render,
    pause: recordingReview.pause, visualPlanning,
    technicalRetryAvailable: project => Boolean(project && revisions.get(project.id) === project.revision
      && resumableTechnicalPlan(dataFor(project.id)?.operation)),
    creativeRetryStage: project => project && revisions.get(project.id) === project.revision
      ? creativeStage(resumableCreativeStep(dataFor(project.id)?.operation)) : null,
    recordingFirst: project => {
      if (!project || revisions.get(project.id) !== project.revision) return null;
      const data = dataFor(project.id);
      const operation = data?.operation;
      if (project.workflow_brief_audio_mode === 'silent') {
        const steps = operation?.staged?.creative_steps ?? [];
        return steps.some(row => row.step === 'storyboard') || operation?.version_id
          ? { status: 'skipped' } : null;
      }
      if (visualPlanning(project) || isActiveOperation(operation) || resumableTechnicalPlan(operation)
          || resumableCreativeStep(operation) || expiredNarrationAction(operation)
          || expiredRecording(operation)) return operation.staged?.recording_first;
      const candidate = jointPlanSelection(data, null, { preferCurrent: true });
      return !candidate?.stale && candidate?.staged?.recording_first;
    },
    hasHistory: projectId => Boolean(dataFor(projectId)?.versions?.length),
    hasStaleHead: projectId => dataFor(projectId)?.head_stale === true,
    adoptedGrantBlocked: project => {
      const id = project?.joint_plan?.version_id;
      if (!id) return false;
      const data = dataFor(project.id);
      const current = data?.operation?.version_id === id ? data.operation : data?.versions?.find(v => v.id === id);
      return invalidRecordingGrant(current?.staged?.recording_first);
    },
    adoptedRenderingAdmission: project => {
      if (!project?.id || revisions.get(project.id) !== project.revision) return null;
      const data = dataFor(project.id);
      if (!data?.rendering_capabilities) return undefined;
      return data.versions?.find(row => row.id === project.joint_plan?.version_id)?.rendering_admission ?? null;
    },
    hasDrafts: () => visualDrafts.size > 0 || objectiveDrafts.size > 0 || [...drafts.values()].some(draft => draft.dirty),
    hasProjectDrafts: id => visualDrafts.has(id) || Boolean(drafts.get(id)?.dirty)
      || [...objectiveDrafts.values()].some(draft => draft.projectId === id),
    hasActiveOperation: (id = current().project?.id) => isActiveOperation(dataFor(id)?.operation),
    hasRefreshableOperation: (id = current().project?.id) => operationNeedsRefresh(dataFor(id)?.operation),
    hasUnresolvedOperation: (id = current().project?.id) => isUnresolvedProductionOperation(dataFor(id)?.operation),
  };
}
