import {renderAestheticReview} from './aesthetic-review.mjs';
import {extendCraft, mountCraft} from './visual-craft.mjs';
import {createMethodComparison} from './method-comparison.mjs';
import {mountAuthoringControls, renderCapabilityLabels, matchesAuthoringTool, matchesVisualCreation,
  toolSearchText, resourceAuthoringRequest, DRAWING_LABELS, usesInkLandscape} from './authoring-tools.mjs';
import {createPromptInspection} from './prompt-inspection.mjs';
import {renderExactSkillPublication} from './skill-publication.mjs';
import {mountEffectRecycleBin, renderRemovalActions} from './effect-recycle-bin.mjs';

const API = 'api/method-lab/';
const ACTIVE = new Set(['queued', 'running', 'cancelling', 'submission_unknown', 'planning', 'creating', 'reviewing', 'rendering']);
const STATES = {queued: '等待制作', running: '正在探索', planning: '正在整理目标', creating: '正在创作',
  reviewing: '正在评审', rendering: '正在生成样片', cancelling: '正在取消', submission_unknown: '提交待核对',
  completed: '本次实验结束 · 待评价', stopped: '本次实验结束 · 待评价', cancelled: '已取消', failed: '本次执行失败',
  candidate: '待评价', review: '待评价', accepted: '已认可', published: '方法已发布'};
const STOP_REASONS = {goal_met: '已达到本次目标', objective_met: '已达到本次目标', budget_exhausted: '本次预算已用完',
  review_complete: '独立审阅已完成，等待人工判断', needs_evidence: '证据不足，待复核',
  no_progress: '多种尝试后暂无明显改进', stalled: '多种尝试后暂无明显改进', cancelled: '开发者已取消',
  failed: '本次执行未完成', deadline: '已到本次时间上限', deadline_exceeded: '已到本次时间上限'};
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const text = value => typeof value === 'string' ? value : '';
const rows = value => Array.isArray(value) ? value : [];
const identity = value => text(value?.version_id) || text(value?.id);
const ENGINE_LABELS = {'html-svg': 'HTML/SVG', canvas: 'Canvas 2D', three: 'Three.js', unknown: '待确认'};
const ENGINE_ALIASES = {'html-svg': 'html svg html/svg html-svg 矢量', canvas: 'canvas canvas2d canvas 2d 2d 画布',
  three: 'three three.js threejs three js webgl 3d 三维', unknown: '待确认 待验证 尚无样片'};
function actualEngine(value) {
  return value?.engine_status === 'rendered' && Object.hasOwn(ENGINE_LABELS, value?.engine) && value.engine !== 'unknown'
    ? value.engine : 'unknown';
}
function engineLabel(value, noSample = false) {
  const engine = actualEngine(value);
  if (!noSample && engine === 'canvas' && usesInkLandscape(value)) return ENGINE_LABELS.canvas + ' · ink-landscape';
  return engine !== 'unknown' ? ENGINE_LABELS[engine] : value?.engine_status === 'unverified' ? '待验证'
    : noSample ? '尚无样片' : ENGINE_LABELS.unknown;
}
function engineAvailability(value) {
  if (!Array.isArray(value?.allowed_engines)) return '当前可生成技术待确认。';
  const allowed = value.allowed_engines.filter(engine => engine !== 'unknown' && Object.hasOwn(ENGINE_LABELS, engine));
  const closed = ['canvas', 'three'].filter(engine => !allowed.includes(engine)).map(engine => ENGINE_LABELS[engine]);
  return (allowed.length ? '当前可生成：' + allowed.map(engine => ENGINE_LABELS[engine]).join('、') : '当前暂无可生成的渲染技术')
    + (closed.length ? '；' + closed.join('、') + ' 暂未开放。' : '。');
}

export function methodStateLabel(value) { return STATES[value] ?? '状态待核对'; }
export function methodStopLabel(value) { return STOP_REASONS[typeof value === 'object' ? value?.code : value] ?? ''; }
const EVIDENCE_REASONS = {
  review_timeout: '自动审阅超时，原样片已保留，尚未得到审阅结论。',
  review_error: '自动审阅未完成，原样片已保留，尚未得到审阅结论。',
  input_unavailable: '无法核实原样片或审阅输入，请先恢复原始资源。',
  no_new_frames: '没有可补充的有效画面，请播放样片核对未决项。',
  budget_exhausted: '本次剩余预算不足以补审，原样片已保留。',
  first_insufficient: '首审缺少有效证据，原样片已保留。',
  still_insufficient: '补审后仍缺少有效证据，请播放样片核对未决项。',
  recheck_used: '这版样片已有补审记录，请在版本与实验记录中查看。'
};
const REVIEW_REJECTIONS = {
  effect_review_parent_changed: '原审阅记录或输入已变化，请刷新核对原实验及补审记录。',
  effect_review_recheck_unavailable: '当前无法补审这份样片，请刷新核对补审资格和已有记录。',
  effect_review_retry_blocked: '当前无法重试审阅，请核对已有重试、剩余额度和原始资源。',
  animation_method_media_changed: '样片与原记录不符，请先恢复原始媒体。',
  animation_method_frame_changed: '画面与原记录不符，请先恢复原始画面。'
};
function evidenceLabel(run) {
  if (run.evidence_state === 'needs_evidence') return '证据不足，待复核';
  if (run.evidence_state === 'supplementing') return '正在补审原样片';
  if (run.evidence_state === 'waiting_for_review') {
    if (run.error === 'animation_method_review_model_error') return '已出片，审阅模型调用失败';
    if (run.evidence_reason === 'review_timeout' || run.error === 'animation_method_review_timeout') return '已出片，审阅超时';
    return run.evidence_reason === 'review_error' ? '已出片，审阅未完成' : '已出片，待审阅';
  }
  return '';
}
function canRecheck(detail) {
  return detail?.can_recheck_evidence === true && detail.evidence_state === 'needs_evidence'
    && !ACTIVE.has(detail.state) && !detail.ui_preview;
}
export function methodAssetUrl(value, root) {
  if (typeof value !== 'string' || !value || /[\u0000-\u0020\\]/.test(value)) return null;
  try {
    const base = new URL(root), prefix = new URL(API, base).pathname;
    let url = new URL(value, base);
    if (url.origin === base.origin && !url.username && !url.password && url.pathname.startsWith('/api/method-lab/')) {
      url = new URL(url.pathname.slice(1) + url.search + url.hash, base);
    }
    if (!['http:', 'https:'].includes(url.protocol) || url.origin !== base.origin || url.username || url.password
      || !url.pathname.startsWith(prefix) || url.pathname === prefix || url.hash || url.search
      || /%(?:2f|5c|00|0a|0d)/i.test(url.pathname)) return null;
    return url.href;
  } catch { return null; }
}
export function commissionCandidates(detail) {
  const candidates = rows(detail?.candidates);
  return candidates.length ? candidates : detail?.best_candidate ? [detail.best_candidate] : [];
}
function adoptableCandidates(detail) {
  const baseline = detail?.baseline_candidate?.candidate ?? detail?.baseline_candidate;
  return rows(detail?.candidates).filter(row => row.media_url && (row.commission_id
    ? row.commission_id === detail?.id : row.id !== baseline?.id));
}
export function selectedCandidate(detail) {
  const candidates = commissionCandidates(detail);
  return candidates.find(row => row.id === detail?.best_candidate_id) ?? detail?.best_candidate ?? candidates.at(-1) ?? null;
}
export function continuationFeedback(detail, candidateId, draft = '') {
  const comments = rows(detail?.feedback).filter(row => !row.withdrawn && row.kind !== 'preference'
    && row.candidate_id === candidateId && text(row.comment).trim());
  const saved = comments.map(row => (Number.isFinite(row.start_seconds) ? '[' + row.start_seconds + '–' + row.end_seconds + ' 秒] ' : '') + row.comment.trim());
  const current = text(draft).trim();
  if (current && !comments.some(row => row.comment.trim() === current)) saved.push(current);
  return saved.join('\n\n');
}
export function continuationDuration(detail, candidateId) {
  const candidate = commissionCandidates(detail).find(row => row.id === candidateId) ?? selectedCandidate(detail);
  return [candidate?.media?.duration_seconds, candidate?.duration_seconds, detail?.duration_seconds,
    detail?.constraints?.duration_seconds, detail?.frozen?.duration_seconds]
    .find(value => typeof value === 'number' && Number.isFinite(value) && value >= 2 && value <= 60) ?? 24;
}
export function publicationSelection(detail) {
  const methodIds = Array.isArray(detail?.publication_method_version_ids) ? detail.publication_method_version_ids
    : rows(detail?.method_version_ids).length ? detail.method_version_ids
      : rows(selectedCandidate(detail)?.method_version_ids).length ? selectedCandidate(detail).method_version_ids
        : rows(detail?.methods).map(identity).filter(Boolean);
  const explicit = rows(detail?.demonstration_ids), best = selectedCandidate(detail);
  const validations = rows(detail?.validations).filter(row => methodIds.includes(row.method_version_id)
    && row.outcome !== 'failed' && ['reference', 'transfer'].includes(row.role));
  const demoIds = explicit.length ? explicit : Array.isArray(detail?.validations)
    ? validations.map(row => row.demonstration_version_id) : [
    ...commissionCandidates(detail).filter(row => row.id === best?.id).map(row => row.demonstration_id),
    ...rows(detail?.transfers).map(row => row.demonstration_id ?? row.demonstration_version_id),
  ].filter(value => typeof value === 'string' && value);
  return {method_version_ids: [...new Set(methodIds.filter(value => typeof value === 'string' && value))],
    demonstration_ids: [...new Set(demoIds.filter(value => typeof value === 'string' && value))]};
}
export function methodsPublished(detail) {
  if (detail?.state === 'published' || detail?.publication === 'published') return true;
  const ids = publicationSelection(detail).method_version_ids;
  return ids.length > 0 && ids.every(id => rows(detail?.methods).some(row => identity(row) === id && row.status === 'published'));
}
function displayState(detail) {
  return !ACTIVE.has(detail?.state) && methodsPublished(detail) ? 'published' : detail?.state;
}
export function canPublish(detail) {
  const selected = publicationSelection(detail);
  return !ACTIVE.has(detail?.state) && !methodsPublished(detail) && (detail?.publishable === true || detail?.publication_ready === true)
    && rows(detail?.publication_blockers).length === 0
    && selected.method_version_ids.length > 0 && selected.demonstration_ids.length > 1;
}
export function needsAudioVerification(detail) { return detail?.requires_audio_verification !== false; }
export function publicationApprovalBinding(detail) {
  return {commission_id: detail?.id, ...publicationSelection(detail),
    requires_audio_verification: needsAudioVerification(detail)};
}
function number(value, minimum, maximum, label, integer = false) {
  const result = value === '' || value == null ? NaN : Number(value);
  if (!Number.isFinite(result) || result < minimum || result > maximum || (integer && !Number.isInteger(result))) throw Error(label);
  return result;
}
export function buildCommissionRequest(fields, requestId) {
  if (!UUID.test(requestId ?? '')) throw Error('无法生成有效请求编号');
  const retryOf = text(fields.retry_of_commission_id).trim();
  if (fields.review_of_commission_id !== undefined) {
    const source = text(fields.review_of_commission_id).trim();
    if (!source || retryOf || fields.transfer_commission_id) throw Error('补审需要单独指定原实验');
    return {request_id: requestId, review_of_commission_id: source, budget: {max_rounds: 1, max_seconds: 1200}};
  }
  if (retryOf) return {request_id: requestId, retry_of_commission_id: retryOf,
    budget: {max_rounds: fields.collaboration_inherited === true ? 1
      : number(fields.max_rounds ?? 1, 1, 8, '本次探索轮数应为 1 至 8', true),
      max_seconds: number(fields.max_minutes ?? 15, 1, 60, '本次时间上限应为 1 至 60 分钟', true) * 60}};
  const creationMode = fields.creation_mode ?? (fields.base_commission_id ? 'continue' : 'new');
  if (!['new', 'continue', 'fresh'].includes(creationMode)) throw Error('请选择有效的创作方式');
  if (creationMode === 'fresh' && !text(fields.effect_id).trim()) throw Error('从零重做需要明确所属效果');
  if (fields.use_wikiskill !== undefined && ![true, false, 'on'].includes(fields.use_wikiskill)) throw Error('请明确是否加载动效 WikiSkill');
  const title = text(fields.title).trim(), goal = text(fields.goal).trim(), feedback = text(fields.feedback).trim();
  if (!title || title.length > 200 || !goal || goal.length > 8000 || feedback.length > 8000) throw Error('请填写效果名称和表达目标，并缩短过长的内容');
  let reference = null;
  const referenceUrl = text(fields.reference_url).trim();
  if (referenceUrl) {
    let url; try { url = new URL(referenceUrl); } catch { throw Error('参考链接格式不正确'); }
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) throw Error('请使用有效的 HTTP 或 HTTPS 参考链接');
    const hasStart = fields.reference_start !== '' && fields.reference_start != null;
    const hasEnd = fields.reference_end !== '' && fields.reference_end != null;
    if (hasStart !== hasEnd) throw Error('指定片段时，请同时填写开始和结束时间');
    const start = hasStart ? number(fields.reference_start, 0, 86400, '片段开始时间不正确') : null;
    const end = hasEnd ? number(fields.reference_end, 0, 86400, '片段结束时间不正确') : null;
    if (hasStart && end <= start) throw Error('片段结束时间需要大于开始时间');
    reference = {url: url.href, start_seconds: start, end_seconds: end};
  } else if ((fields.reference_start !== '' && fields.reference_start != null) || (fields.reference_end !== '' && fields.reference_end != null)) {
    throw Error('填写片段时间前，请先提供参考链接');
  }
  const body = {request_id: requestId, title, goal, reference, creation_mode: creationMode,
    use_wikiskill: fields.use_wikiskill !== false,
    duration_seconds: number(fields.duration_seconds ?? 24, 2, 60, '样片时长应为 2 至 60 秒'),
    budget: {max_rounds: number(fields.max_rounds ?? 3, 1, 8, '本次探索轮数应为 1 至 8', true),
      max_seconds: number(fields.max_minutes ?? 15, 1, 60, '本次时间上限应为 1 至 60 分钟', true) * 60},
    base_commission_id: text(fields.base_commission_id) || null, feedback};
  if (fields.effect_id) body.effect_id = text(fields.effect_id).trim();
  if (creationMode === 'fresh') {
    delete body.base_commission_id;
    delete body.feedback;
    const problems = text(fields.problem_summary_text).split(/\r?\n/).map(value => value.trim()).filter(Boolean);
    if (problems.length > 16 || problems.some(value => [...value].length > 4000)) throw Error('问题摘要最多 16 项，每项不超过 4000 字');
    if (problems.length) {
      body.problem_summary = problems.map(value => ({text: value, source: 'developer'}));
      if (new TextEncoder().encode(JSON.stringify(body.problem_summary)).length > 24 * 1024) throw Error('问题摘要整体过长，请保留最关键的问题');
    }
  } else {
    if (body.base_commission_id && !feedback) throw Error('继续优化时，请说明本次修改意见');
    if (fields.base_candidate_id) body.base_candidate_id = text(fields.base_candidate_id);
  }
  Object.assign(body, resourceAuthoringRequest(fields, body.duration_seconds));
  // An edited continuation must distinguish clearing the choices from asking
  // the API to inherit omitted fields from its baseline.
  if (body.base_commission_id) body.capability_selection ??= {creation: [], motion: []};
  const explicitCollaboration = fields.collaboration_enabled === true || fields.collaboration_enabled === 'on';
  if (explicitCollaboration || fields.collaboration_inherited === true) {
    if (fields.transfer_commission_id) throw Error('按职责分工创作目前不支持迁移验证');
    if (body.resource_authoring) throw Error('Manim 预制资源暂未接入协作创作，请先选择一种创作方式');
    if (explicitCollaboration) body.collaboration = {max_components: 3};
    body.budget.max_rounds = 1;
  }
  const criteria = text(fields.criteria_text).split(/\r?\n/).map(value => value.trim()).filter(Boolean);
  if (criteria.length > 16 || criteria.some(value => value.length > 1200)) throw Error('验收标准最多 16 项，每项不超过 1200 字');
  if (criteria.length) body.criteria = criteria.map((description, index) => {
    const original = creationMode === 'fresh' ? null : rows(fields.criteria_metadata)[index];
    return original ? {...original, description} : {id: 'criterion-' + (index + 1), description, requires_motion: true};
  });
  return (creationMode === 'new' || creationMode === 'fresh') && !fields.transfer_commission_id
    ? extendCraft(body, fields, true) : body;
}
export function buildTransferRequest(fields, requestId) {
  if (fields.review_of_commission_id !== undefined) throw Error('补审不能同时进行迁移验证');
  if (fields.retry_of_commission_id) throw Error('技术重试不能同时进行迁移验证');
  const skills = fields.transfer_protocol === 'skills';
  const body = buildCommissionRequest({...fields, base_commission_id: null,
    ...(skills ? {reference_url: '', reference_start: '', reference_end: ''} : {})}, requestId);
  const dimension = text(fields.transfer_dimension), beforeText = text(fields.transfer_before).trim(), afterText = text(fields.transfer_after).trim();
  if (!['relations', 'data_structure', 'staging', 'explanation_problem', 'object_count', 'timing', 'task'].includes(dimension)
    || !beforeText || !afterText || beforeText.length > 2000 || afterText.length > 2000 || beforeText === afterText) {
    throw Error('请说明迁移任务中真正改变的条件，以及变化前后有什么不同');
  }
  const before = dimension === 'object_count' ? number(beforeText, 0, 100000, '对象数量需要是有效整数', true) : beforeText;
  const after = dimension === 'object_count' ? number(afterText, 0, 100000, '对象数量需要是有效整数', true) : afterText;
  if (before === after) throw Error('迁移任务需要有实质变化');
  delete body.base_commission_id;
  delete body.creation_mode;
  delete body.criteria;
  body.structural_changes = {[dimension]: {before, after}};
  if (skills) {
    const originalGoal = text(fields.transfer_original_goal);
    if (!originalGoal.trim()) throw Error('当前样片缺少确切的原始目标，请打开该样片所属的原实验后再迁移');
    if (originalGoal.trim() === body.goal) throw Error('迁移需要新的表达目标，请同时改变讲解内容与结构');
    if (!['relations', 'task', 'staging', 'data_structure', 'explanation_problem'].includes(dimension)) {
      throw Error('只改数量或时长不足以验证迁移，请说明真实的关系结构、任务、布局或讲解问题变化');
    }
    body.content_changes = {before: originalGoal, after: body.goal,
      reason: '开发者指定的结构变化：' + beforeText + ' → ' + afterText};
  }
  return body;
}

export function layoutPreviewDetail() {
  return {id: 'layout-preview', ui_preview: true, title: '样片详情 · 界面示意',
    goal: '此页展示功能布局，不是已生成的动画或已验证的方法。', state: 'review',
    best_candidate_id: 'layout-best', baseline_candidate: {id: 'layout-original', title: '优化前样片的位置'},
    candidates: [{id: 'layout-original', title: '优化前样片的位置', technical_status: 'unverified'},
      {id: 'layout-best', title: '当前最佳样片的位置', technical_status: 'unverified'}],
    criteria: [{id: 'layout-standard', description: '这里展示每个目标的具体评价标准，由 Agent 提议，也可由你调整。'}],
    methods: [], transfers: [], feedback: [], reviews: [],
    remaining_issues: ['这里展示最佳结果仍未解决的问题，以及为何结束本次实验。'],
    publication_ready: false, publication_blockers: ['界面示意没有真实样片、迁移证据或可发布方法。'],
    summary: '实际制作完成后，可在这里比较完整样片、保存意见并继续优化。'};
}

export class MethodGalleryController {
  constructor({root, request, storage, uuid = () => crypto.randomUUID(), onChange = () => {},
    schedule = (fn, ms) => setTimeout(fn, ms), unschedule = timer => clearTimeout(timer)}) {
    Object.assign(this, {root: new URL(root), request, storage, uuid, onChange, schedule, unschedule});
    this.state = {catalog: null, detail: null, loading: false, busy: false, error: '', notice: '', pending: null};
    this.epoch = 0; this.timer = null; this.closed = false;
  }
  get snapshot() { return {...this.state}; }
  emit() { if (!this.closed) this.onChange(this.snapshot); }
  key() { return 'animation-method-commission:' + this.root.href; }
  readPending() {
    if (!this.storage) throw Error('浏览器无法保存请求，暂不能启动实验');
    const raw = this.storage.getItem(this.key());
    if (!raw) return null;
    let pending; try { pending = JSON.parse(raw); } catch { throw Error('保存的请求无法读取，请先核对原任务'); }
    if (!UUID.test(pending?.request_id ?? '')) throw Error('保存的请求编号不完整，请先核对原任务');
    return pending;
  }
  savePending(body) {
    if (!this.storage?.setItem) throw Error('浏览器无法保存请求，暂不能启动实验');
    this.storage.setItem(this.key(), JSON.stringify(body));
  }
  clearPending() { this.storage.removeItem(this.key()); }
  clearTimer() { if (this.timer !== null) this.unschedule(this.timer); this.timer = null; }
  queueRead() {
    this.clearTimer();
    if (this.closed || this.state.loading || this.state.busy || this.state.error || this.state.pending) return;
    const active = ACTIVE.has(this.state.detail?.state) || rows(this.state.catalog?.commissions).some(row => ACTIVE.has(row.state));
    if (active) this.timer = this.schedule(() => { this.timer = null; void this.refresh(); }, 3000);
  }
  async refresh() {
    if (this.closed || this.state.loading) return;
    this.clearTimer(); this.state.loading = true; this.emit();
    try {
      const catalog = await this.request(API + 'catalog');
      if (!catalog || !Array.isArray(catalog.effects) || !Array.isArray(catalog.commissions)
        || typeof catalog.availability?.enabled !== 'boolean') throw Error('效果库状态不完整，请稍后刷新');
      if (this.closed) return;
      this.state.catalog = catalog; this.state.error = '';
      let pending = this.readPending(), restored = false;
      if (pending) {
        const found = catalog.commissions.find(row => row.request_id === pending.request_id);
        if (found) {
          this.clearPending(); pending = null; restored = true;
          this.state.notice = '已找回原实验，后续只读取进度。';
          await this.select(found.id);
        } else this.state.notice = '本次请求结果尚待核对。请刷新查找原任务；不会自动重新提交。';
      }
      this.state.pending = pending;
      if (!pending && !restored && this.state.detail) await this.select(this.state.detail.id);
    } catch (error) { if (!this.closed) this.state.error = error.message; }
    finally { if (!this.closed) { this.state.loading = false; this.emit(); this.queueRead(); } }
  }
  async select(id) {
    const epoch = ++this.epoch;
    try {
      const detail = await this.request(API + 'commissions/' + encodeURIComponent(id));
      if (!detail || detail.id !== id || !Array.isArray(detail.candidates)) throw Error('实验详情与所选记录不符');
      if (this.closed || epoch !== this.epoch) return;
      this.state.detail = detail; this.state.error = ''; this.emit(); this.queueRead();
    } catch (error) { if (!this.closed && epoch === this.epoch) { this.state.error = error.message; this.emit(); } }
  }
  deselect() { this.epoch++; this.state.detail = null; this.emit(); }
  async start(fields) {
    if (this.closed || this.state.busy || this.state.loading || !this.state.catalog?.availability.enabled) return false;
    let body;
    try {
      if (fields.review_of_commission_id !== undefined && (!canRecheck(this.state.detail)
        || fields.review_of_commission_id !== this.state.detail.id)) throw Error('请刷新核对这版样片是否可以补审');
      if (this.readPending()) throw Error('上次提交尚未核对，先刷新查找原任务');
      body = fields.transfer_commission_id ? buildTransferRequest(fields, this.uuid()) : buildCommissionRequest(fields, this.uuid());
      if ((body.collaboration || fields.collaboration_inherited === true) && this.state.catalog?.availability.collaboration !== true) {
        throw Error('按职责分工创作尚未启用，请使用普通创作或等待启用');
      }
      this.savePending(body); this.state.pending = body;
    } catch (error) { this.state.error = error.message; this.emit(); return false; }
    this.clearTimer(); ++this.epoch;
    this.state.busy = true; this.state.error = ''; this.state.notice = '正在提交本次实验…'; this.emit();
    try {
      const path = fields.transfer_commission_id ? API + 'commissions/' + encodeURIComponent(fields.transfer_commission_id) + '/transfer' : API + 'commissions';
      const detail = await this.request(path, {method: 'POST', body: JSON.stringify(body)});
      if (this.closed) return false;
      if (!detail?.id || detail.request_id !== body.request_id || !Array.isArray(detail.candidates)) throw Error('提交回执与本次请求不符');
      this.clearPending(); this.state.pending = null; this.state.detail = detail;
      const catalog = this.state.catalog;
      catalog.commissions = [detail, ...catalog.commissions.filter(row => row.id !== detail.id)];
      this.state.notice = body.review_of_commission_id ? '已提交原样片补审，可以稍后查看结论。'
        : '实验已提交。可以离开页面，稍后回来查看最佳结果。';
      // Group membership belongs to the server. A failed read must never turn a
      // confirmed submission into an uncertain one or cause a second POST.
      try {
        const refreshed = await this.request(API + 'catalog');
        if (!refreshed || !Array.isArray(refreshed.effects) || !Array.isArray(refreshed.commissions)
          || typeof refreshed.availability?.enabled !== 'boolean') throw Error('效果库状态不完整');
        if (!this.closed) this.state.catalog = refreshed;
      } catch {
        this.state.notice += ' 效果库列表暂未更新，请刷新查看；本次实验已确认提交。';
      }
      return true;
    } catch (error) {
      if ((body.review_of_commission_id || body.retry_of_commission_id) && error.status === 409
          && Object.hasOwn(REVIEW_REJECTIONS, error.code)) {
        this.clearPending(); this.state.pending = null; this.state.notice = '';
        this.state.error = REVIEW_REJECTIONS[error.code]; return false;
      }
      this.state.error = '尚未确认提交结果：' + error.message + '。请刷新核对，不会自动重发。'; return false;
    } finally { this.state.busy = false; this.emit(); this.queueRead(); }
  }
  async mutate(action, body) {
    const detail = this.state.detail;
    if (!detail || detail.ui_preview || this.state.busy) return false;
    this.clearTimer();
    this.state.busy = true; this.state.error = ''; this.emit();
    try {
      const value = await this.request(API + 'commissions/' + encodeURIComponent(detail.id) + '/' + action,
        {method: 'POST', body: JSON.stringify(body)});
      if (this.state.detail?.id === detail.id && value?.id === detail.id && Array.isArray(value.candidates)) this.state.detail = value;
      else if (this.state.detail?.id === detail.id) await this.select(detail.id);
      if (action === 'feedback') this.state.notice = '意见已保存。选择“继续优化这版”时才会开始下一次实验。';
      else if (action === 'withdraw_feedback') this.state.notice = '意见已撤回，原记录保留供核对。不会开始新的制作。';
      else if (action === 'publish') this.state.notice = '验收与发布请求已提交，状态以服务器结果为准。';
      else if (action === 'adopt') {
        this.state.notice = '默认展示样片已更新。历史和知识库发布版本保持独立。';
        await this.refresh();
      }
      else this.state.notice = '取消请求已提交，已开始的工作会保留记录。';
      return true;
    } catch (error) { this.state.error = '请求结果待核对：' + error.message + '。请刷新查看，没有自动重试。'; return false; }
    finally { this.state.busy = false; this.emit(); this.queueRead(); }
  }
  cancel() { return ACTIVE.has(this.state.detail?.state) ? this.mutate('cancel', {}) : Promise.resolve(false); }
  adoptCandidate(candidateId) {
    const detail = this.state.detail, effectId = detail?.effect_id ?? detail?.effect?.id;
    const revision = detail?.representative_revision ?? detail?.effect?.representative_revision;
    if (!effectId || !Number.isInteger(revision) || ACTIVE.has(detail?.state)
        || !adoptableCandidates(detail).some(row => row.id === candidateId)) {
      this.state.error = '请重新读取效果与候选样片，再设置默认展示。'; this.emit(); return Promise.resolve(false);
    }
    return this.mutate('adopt', {request_id: this.uuid(), effect_id: effectId,
      candidate_id: candidateId, expected_revision: revision});
  }
  saveFeedback({candidate_id, comment, start_seconds, end_seconds}) {
    if (!commissionCandidates(this.state.detail).some(row => row.id === candidate_id) || !text(comment).trim()) {
      this.state.error = '请选择实际样片，并填写修改意见'; this.emit(); return Promise.resolve(false);
    }
    const body = {request_id: this.uuid(), candidate_id, comment: text(comment).trim()};
    if (body.comment.length > 8000) { this.state.error = '请将意见缩短至 8000 字以内'; this.emit(); return Promise.resolve(false); }
    if (start_seconds !== '' && start_seconds != null || end_seconds !== '' && end_seconds != null) {
      try {
        body.start_seconds = number(start_seconds, 0, 3600, '意见开始时间不正确');
        body.end_seconds = number(end_seconds, 0, 3600, '意见结束时间不正确');
        if (body.end_seconds < body.start_seconds) throw Error('意见结束时间不能早于开始时间');
      } catch (error) { this.state.error = error.message; this.emit(); return Promise.resolve(false); }
    }
    return this.mutate('feedback', body);
  }
  savePreference({left_candidate_id, right_candidate_id, preference}) {
    const ids = new Set(commissionCandidates(this.state.detail).map(row => row.id));
    if (!ids.has(left_candidate_id) || !ids.has(right_candidate_id) || left_candidate_id === right_candidate_id
      || !['left', 'right', 'equal', 'neither'].includes(preference)) {
      this.state.error = '请选择两个不同版本再记录比较偏好'; this.emit(); return Promise.resolve(false);
    }
    return this.mutate('feedback', {request_id: this.uuid(), kind: 'preference', left_candidate_id, right_candidate_id, preference});
  }
  withdrawFeedback(feedback_id) {
    const row = rows(this.state.detail?.feedback).find(value => value.id === feedback_id);
    if (!row || row.withdrawn) return Promise.resolve(false);
    return this.mutate('withdraw_feedback', {request_id: this.uuid(), feedback_id});
  }
  publish(acknowledged, expected = null) {
    if (!acknowledged || !canPublish(this.state.detail)) return Promise.resolve(false);
    if (expected && JSON.stringify(expected) !== JSON.stringify(publicationApprovalBinding(this.state.detail))) {
      this.state.error = '样片或关联方法已经更新，请核对当前版本后重新认可'; this.emit(); return Promise.resolve(false);
    }
    return this.mutate('publish', {request_id: this.uuid(), ...publicationSelection(this.state.detail),
      human_verification: {motion_watched: true, audio_listened: needsAudioVerification(this.state.detail)}});
  }
  close() { this.closed = true; this.epoch++; this.clearTimer(); }
}

function element(doc, tag, className, value) {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = String(value);
  return node;
}
function button(doc, label, handler, className = 'button secondary') {
  const node = element(doc, 'button', className, label); node.type = 'button'; node.addEventListener('click', handler); return node;
}
function renderEngineBadge(doc, value, noSample = false) {
  const badge = element(doc, 'span', 'engine-badge engine-' + actualEngine(value), engineLabel(value, noSample));
  badge.dataset.renderEngine = actualEngine(value);
  badge.setAttribute('title', '渲染技术：' + engineLabel(value, noSample));
  return badge;
}
function list(doc, values, className = '') {
  const node = element(doc, 'ul', className);
  for (const row of rows(values)) node.append(element(doc, 'li', '', typeof row === 'string' ? row : text(row.description) || text(row.message) || text(row.issue)));
  return node;
}
export function renderMethodMedia(doc, candidate, root, emptyText = '尚未生成可播放样片') {
  const stage = element(doc, 'div', 'media-stage'), url = methodAssetUrl(candidate?.media_url ?? candidate?.media?.url, root);
  if (url) {
    const video = element(doc, 'video'); video.controls = true; video.preload = 'metadata'; video.playsInline = true;
    video.src = url; video.setAttribute('aria-label', text(candidate?.title) || '完整效果样片');
    video.addEventListener('error', () => {
      stage.replaceChildren(element(doc, 'p', 'muted', '样片暂时无法播放，请刷新核对媒体状态。'));
    });
    stage.append(video);
  } else {
    stage.classList.add('media-empty'); stage.append(element(doc, 'span', '', '◈'), element(doc, 'p', '', emptyText));
  }
  return stage;
}
function renderCardPreview(doc, candidate, root, observer) {
  const url = methodAssetUrl(candidate.media_url ?? candidate.media?.url, root);
  if (!url) return null;
  const stage = element(doc, 'div', 'media-stage');
  const title = text(candidate.title) || '完整效果样片';
  let poster;
  // Keep the video URL off the DOM until explicit playback; preload is only a hint.
  const play = button(doc, '', () => {
    if (poster) observer?.unobserve(poster);
    const video = element(doc, 'video');
    video.controls = true; video.playsInline = true;
    video.setAttribute('aria-label', title);
    video.addEventListener('error', () => {
      play.title = '播放失败，重新播放';
      play.setAttribute('aria-label', play.title + '：' + title);
      stage.replaceChildren(play);
    }, {once: true});
    stage.replaceChildren(video);
    video.src = url;
    video.focus();
    video.play().catch(() => {}); // Keep native controls if playback is blocked.
  }, 'effect-preview');
  play.title = '播放样片';
  play.setAttribute('aria-label', play.title + '：' + title);
  if (url.endsWith('/media')) {
    poster = element(doc, 'img');
    poster.alt = ''; poster.decoding = 'async';
    poster.dataset.poster = url.replace(/\/media$/, '/poster');
    poster.addEventListener('error', () => { poster.hidden = true; });
    play.append(poster);
    if (observer) observer.observe(poster);
    else { poster.loading = 'lazy'; poster.src = poster.dataset.poster; }
  }
  stage.append(play);
  return stage;
}
function defaultCommission(effect) {
  return effect?.latest_commission_id ?? effect?.open_commission_id ?? effect?.commission_id ?? effect?.id;
}
function statusBadge(doc, run, state = run.state) {
  const label = evidenceLabel(run);
  const color = label ? (ACTIVE.has(run.state) ? 'reviewing' : 'review') : Object.hasOwn(STATES, state) ? state : '';
  return element(doc, 'span', 'badge ' + color, label || methodStateLabel(state));
}
export function renderMethodCard(doc, effect, root, onOpen, posterObserver) {
  const card = element(doc, 'article', 'effect-card');
  card.dataset.effectId = text(effect.effect_id) || text(effect.id);
  const candidate = effect.best_candidate ?? {media_url: effect.media_url, title: effect.title};
  card.append(renderCardPreview(doc, candidate, root, posterObserver)
    ?? renderMethodMedia(doc, null, root, ACTIVE.has(effect.state) ? '正在制作，完成后展示实际样片' : '打开实验，查看样片与尚存问题'));
  const body = element(doc, 'div', 'card-body'), heading = element(doc, 'h3');
  heading.append(button(doc, text(effect.title) || '未命名效果', () => onOpen(defaultCommission(effect)), 'effect-title'));
  const engine = renderCapabilityLabels(doc, effect, !text(candidate?.media_url) && !text(candidate?.media?.url));
  body.append(heading, engine, element(doc, 'p', 'card-goal', text(effect.goal)));
  const meta = element(doc, 'div', 'card-meta');
  const latest = rows(effect.commissions).find(run => run.id === defaultCommission(effect));
  meta.append(statusBadge(doc, latest ?? effect, displayState(effect)));
  if (rows(effect.methods).length) meta.append(element(doc, 'span', '', effect.methods.length + ' 项关联方法'));
  if (rows(effect.commissions).length > 1) meta.append(element(doc, 'span', '', effect.commissions.length + ' 次实验'));
  if (effect.relationship_status === 'needs_review') meta.append(element(doc, 'span', '', '关系待核对'));
  body.append(meta); card.append(body); return card;
}
function panel(doc, title) {
  const section = element(doc, 'section', 'panel'); section.append(element(doc, 'h3', '', title)); return section;
}
function details(doc, title, value) {
  const section = element(doc, 'details', 'technical-details'); section.append(element(doc, 'summary', '', title));
  if (value) section.append(element(doc, 'pre', '', typeof value === 'string' ? value : JSON.stringify(value, null, 2)));
  return section;
}
const STAGES = {creator: '创作', review: '审阅', render: '渲染'};
const AGENT_STATES = {queued: 'Agent 排队中', starting: 'Agent 启动中', running: 'Agent 运行中',
  quarantined: 'Agent 已隔离', needs_input: 'Agent 等待补充输入',
  cancelling: 'Agent 取消中', cancelled: 'Agent 已取消', timed_out: 'Agent 已超时', failed: 'Agent 执行失败', completed: 'Agent 已完成'};
const LOCAL_STATES = {reserved: '已预留', submitting: '正在投递', submitted: '已投递，Agent 状态未知',
  submission_unknown: '投递结果待核对', running: '执行中', completed: '已完成', failed: '执行失败', cancelled: '已取消', released: '已释放'};
function seconds(value) {
  return Number.isFinite(value) && value >= 0 ? (Math.round(value * 10) / 10) + ' 秒' : '未知';
}
function stageStatus(row) {
  const label = STAGES[row.stage] ?? '任务';
  const state = AGENT_STATES[row.agent_state] ?? LOCAL_STATES[row.status] ?? '状态未知';
  const reason = {model_error: '模型调用出错', animation_method_review_model_error: '模型调用出错',
    animation_method_creator_timeout: '创作超时', animation_method_review_timeout: '审阅超时',
    animation_method_creator_output_invalid: '创作结果校验失败', animation_method_review_output_invalid: '审阅结果校验失败',
    worker_output_invalid: '输出校验失败'}[row.error_code];
  return label + ' · ' + state + (reason ? ' · ' + reason : '');
}
function appendDispatch(doc, heading, dispatch, disclosure) {
  const waiting = dispatch?.waiting, stages = rows(dispatch?.stages);
  if (waiting) {
    heading.append(element(doc, 'p', '', (STAGES[waiting.stage] ?? '任务') + ' · 在效果库等待投递，已等待 '
      + seconds(waiting.wait_seconds)));
  }
  if (!stages.length) return;
  const latest = stages.at(-1);
  if (!waiting) heading.append(element(doc, 'p', '', stageStatus(latest)));
  const timings = disclosure('stage-timing', '各阶段耗时与模型请求');
  const items = element(doc, 'ol');
  for (const row of stages) {
    const item = element(doc, 'li', '', stageStatus(row));
    const measures = ['阶段用时 ' + seconds(row.elapsed_seconds)];
    if (row.stage !== 'render') {
      const count = row.model_request_count;
      measures.push('等待投递 ' + seconds(row.wait_seconds), 'Agent 排队 ' + seconds(row.queue_seconds),
        '启动 ' + seconds(row.startup_seconds), '运行 ' + seconds(row.runtime_seconds),
        '模型请求 ' + (Number.isInteger(count) && count >= 0 ? count + ' 次' : '未知'),
        '取回结果 ' + seconds(row.retrieval_seconds));
      if (Number.isInteger(row.last_request_status)) measures.push('末次请求 HTTP ' + row.last_request_status);
      else if (row.last_request_state === 'admitted') measures.push('末次模型请求未记录完成状态');
      if (Number.isFinite(row.max_poll_interval_seconds)) measures.push('最长轮询间隔 ' + seconds(row.max_poll_interval_seconds));
    } else if (Number.isFinite(row.render_blocked_seconds)) {
      measures.push('占用调度线程 ' + seconds(row.render_blocked_seconds));
    }
    item.append(element(doc, 'p', 'small muted', measures.join(' · '))); items.append(item);
  }
  timings.append(items); heading.append(timings);
}
export function renderCollaborationProgress(doc, detail) {
  const progress = detail?.collaboration;
  if (progress?.enabled !== true) return null;
  const section = panel(doc, '协作创作进度');
  section.classList.add('collaboration-progress');
  const stages = {plan: '统筹规划', component: '部件创作', integrate: '整合作品', render: '生成完整样片',
    review: '检查完整样片', completed: '协作已完成', failed: '协作未完成', cancelled: '协作已取消',
    cancelling: '正在取消协作', stopping: '正在停止协作'};
  section.append(element(doc, 'p', '', '当前阶段：' + (stages[progress.stage] ?? '等待核对')));
  const count = value => Number.isInteger(value) && value >= 0;
  if (count(progress.completed) && count(progress.total)) {
    section.append(element(doc, 'p', 'small muted', '已完成部件：' + progress.completed + ' / ' + progress.total));
  }
  if (rows(progress.components).length) {
    const components = element(doc, 'ul', 'collaboration-components');
    const statuses = {pending: '等待制作', queued: '等待制作', ready: '等待制作', waiting: '等待前置部件',
      reserved: '已预留任务', submitting: '正在提交', submission_unknown: '提交待核对', submitted: '已提交',
      running: '制作中', completed: '已完成', failed: '未完成', cancelled: '已取消', released: '额度已释放', skipped: '未执行'};
    for (const component of progress.components) {
      const item = element(doc, 'li');
      item.dataset.componentId = text(component.id);
      item.append(element(doc, 'span', '', text(component.title) || '部件'),
        element(doc, 'span', 'small muted', statuses[component.status] ?? '状态待核对'));
      components.append(item);
    }
    section.append(components);
  }
  if (count(progress.author_calls_used) && count(progress.author_calls_max)) {
    section.append(element(doc, 'p', 'small muted', '已占用创作任务额度：' + progress.author_calls_used + ' / ' + progress.author_calls_max));
    if (progress.author_calls_scope === 'reserved_creator_operations_not_provider_model_requests') {
      section.append(element(doc, 'p', 'small muted', '包含已预留的创作任务，不代表实际模型请求次数。'));
    }
  }
  const counters = [['render', '样片渲染'], ['review', '完整样片评审']];
  const actual = counters.filter(([key]) => count(detail.usage?.[key]) && count(detail.budget?.[key]));
  if (actual.length) section.append(element(doc, 'p', 'small muted', actual.map(([key, label]) =>
    label + '：' + detail.usage[key] + ' / ' + detail.budget[key]).join('；')));
  section.append(element(doc, 'p', 'small muted', '部件属于这条完整作品的内部制作过程，不作为独立效果发布。'));
  return section;
}

export function renderMethodDetail(doc, detail, root, {onBack, onContinue, onCancel, onFeedback, onPublish,
  onRecheck = () => {},
  onTransfer = () => {}, onRetry = () => {}, onSelectCommission = () => {}, feedbackDraft = null, onDraftChange = () => {},
  onPreference = () => {}, onWithdraw = () => {}, comparisonSelection = null,
  onComparisonReady = () => {}, onComparisonChange = () => {}, disclosureState = null, publicationServices = {},
  onRemove = null, onFresh = () => {}, onAdopt = () => {}, removalLocked = false, promptInspection = null}) {
  const disclosure = (key, title, value) => {
    const section = details(doc, title, value); section.dataset.methodDisclosure = key;
    if (Object.hasOwn(disclosureState ?? {}, key)) section.open = disclosureState[key] === true;
    return section;
  };
  const fragment = doc.createDocumentFragment(), head = element(doc, 'header', 'detail-heading'), heading = element(doc, 'div');
  heading.append(button(doc, '← 返回效果库', onBack), element(doc, 'h1', '', text(detail.title) || '效果实验'),
    element(doc, 'p', 'muted', text(detail.goal)), statusBadge(doc, detail, displayState(detail)));
  heading.children[1].id = 'detail-title';
  appendDispatch(doc, heading, detail.agent_dispatch, disclosure);
  const effect = detail.effect, reviewId = effect?.review_commission_id;
  if (reviewId && reviewId !== detail.id && detail.id === effect.open_commission_id) {
    heading.append(button(doc, '查看代表样片最新审阅', () => onSelectCommission(reviewId), 'button secondary'));
  }
  const fresh = button(doc, '在此效果下从零重做', () => onFresh(detail), 'button secondary');
  fresh.disabled = detail.ui_preview === true || ACTIVE.has(detail.state);
  heading.append(fresh);
  const history = rows(detail.effect?.commissions);
  const recheck = history.find(item => item.id === detail.id && item.kind === 'evidence_review');
  const mode = detail.creation_mode ?? detail.frozen?.creation_mode;
  const modeLabel = {new: '新建实验', continue: '继续优化', fresh: '从零重做'}[mode];
  if (recheck) {
    heading.append(element(doc, 'p', 'small muted', '本次仅补审原样片，沿用原标准。'));
    if (recheck.base_commission_id && history.some(item => item.id === recheck.base_commission_id)) {
      heading.append(button(doc, '查看原审阅', () => onSelectCommission(recheck.base_commission_id)));
    }
  } else if (modeLabel) heading.append(element(doc, 'p', 'small muted', '本次创作：' + modeLabel));
  if (Object.hasOwn(DRAWING_LABELS, detail.drawing_library)
      && (detail.drawing_library !== 'auto' || detail.capability_selection?.creation?.includes('canvas'))) {
    heading.append(element(doc, 'p', 'small muted', 'Canvas 绘图库设置：' + DRAWING_LABELS[detail.drawing_library]));
  }
  const knowledge = detail.use_wikiskill ?? detail.frozen?.use_wikiskill;
  if (typeof knowledge === 'boolean') heading.append(element(doc, 'p', 'small muted',
    knowledge ? '动效 WikiSkill：加载（实际版本与读取记录见本次输入）' : '动效 WikiSkill：关闭；保留平台运行规范'));
  head.append(heading); fragment.append(head);
  const collaboration = renderCollaborationProgress(doc, detail);
  if (collaboration) fragment.append(collaboration);
  const resource = detail.resource_authoring;
  if (resource?.kind === 'manim') {
    const section = panel(doc, 'Manim 资源');
    section.dataset.resourceAuthoringStatus = text(resource.status);
    const states = {awaiting_plan: '等待规划是否采用 Manim，尚未开始资源制作。',
      not_adopted: '规划未采用 Manim，本次未制作该资源。',
      not_started: '本次实验已结束，未开始资源制作。',
      pending: '等待资源制作', queued: '等待资源制作', running: '资源制作中',
      completed: '资源已制作', failed: '资源制作失败', blocked: '资源制作受阻',
      timed_out: '资源制作已超时', cancelled: '资源制作已取消',
      cancelling: '正在取消资源制作', unavailable: '资源制作能力暂不可用'};
    section.append(element(doc, 'p', '', states[resource.status] ?? '资源状态待核对'));
    const attempts = resource.usage?.attempts;
    if (Number.isInteger(attempts) && attempts >= 0) {
      section.append(element(doc, 'p', 'small muted', '资源制作次数：' + attempts));
    }
    if (resource.status === 'completed') {
      section.append(element(doc, 'p', 'small muted', '资源已制作不代表完整样片已完成或效果已获认可。'));
    }
    fragment.append(section);
  }
  const referenceUrl = text(detail.reference?.url).trim();
  if (referenceUrl) {
    const section = panel(doc, '参考视频与片段'), source = element(doc, 'p', 'method-reference-link');
    let url; try { url = new URL(referenceUrl); } catch {}
    if (url && ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) {
      const link = element(doc, 'a', '', referenceUrl);
      link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer'; source.append(link);
    } else source.textContent = referenceUrl;
    section.append(source);
    const start = detail.reference.start_seconds, end = detail.reference.end_seconds;
    if (Number.isFinite(start) && start >= 0 && Number.isFinite(end) && end > start) {
      section.append(element(doc, 'p', 'small muted', '参考片段：' + start + '–' + end + ' 秒'));
    }
    fragment.append(section);
  }
  if (history.length) {
    const section = disclosure('effect-history', '版本与实验记录（' + history.length + '）');
    section.classList.add('effect-history');
    if (detail.effect.title && detail.effect.title !== detail.title) section.append(element(doc, 'p', 'small muted', '所属效果：' + detail.effect.title));
    if (detail.effect.relationship_status === 'needs_review') section.append(element(doc, 'p', 'small muted', '关系待核对'));
    const items = element(doc, 'ol', 'effect-history-list');
    const labels = {original: '原作', continuation: '继续优化', fresh: '从零重做', transfer: '迁移验证', retry: '技术重试',
      evidence_review: '原样片补审', historical_attempt: '早期执行'};
    for (const run of history) {
      const item = element(doc, 'li', 'effect-history-item'), label = labels[run.kind] ?? '实验记录';
      const open = button(doc, text(run.title) || label, () => {
        if (run.id !== detail.id) onSelectCommission(run.id);
      }, 'effect-history-title');
      if (run.id === detail.id) open.setAttribute('aria-current', 'true');
      const meta = element(doc, 'div', 'effect-history-meta');
      meta.append(element(doc, 'span', '', label), renderEngineBadge(doc, run), statusBadge(doc, run));
      if (run.id === detail.id) meta.append(element(doc, 'span', '', '正在查看'));
      const roles = [];
      if (run.id === effect.latest_commission_id) roles.push('最新执行');
      if (run.id === effect.open_commission_id) roles.push('代表样片');
      else if (run.id === reviewId) roles.push('代表样片最新审阅');
      if (roles.length) meta.append(element(doc, 'span', '', roles.join(' · ')));
      item.append(open, meta); items.append(item);
    }
    section.append(items); fragment.append(section);
  }
  const candidates = commissionCandidates(detail), best = selectedCandidate(detail);
  const baseline = detail.baseline_candidate ?? detail.baseline ?? null, original = baseline?.candidate ?? baseline ?? candidates[0];
  const latestAttempt = candidates.findLast(candidate => candidate.id !== best?.id);
  const preferences = element(doc, 'div', 'comparison-preferences detail-actions');
  let comparison;
  const updatePreferenceButtons = selection => {
    for (const child of preferences.children) child.disabled = detail.ui_preview === true || !selection.left || !selection.right;
    if (comparison) {
      const selected = [selection.left, selection.right].filter(Boolean);
      for (const [index, card] of [...comparison.element.querySelectorAll('article')].entries()) {
        const header = card.querySelectorAll('header')[0], candidate = candidates.find(row => row.id === selected[index]);
        if (!header) continue;
        let badge = [...header.children].find(row => row.dataset.renderEngine !== undefined);
        if (!badge) { badge = renderEngineBadge(doc, candidate); header.append(badge); }
        else {
          badge.textContent = engineLabel(candidate); badge.className = 'engine-badge engine-' + actualEngine(candidate);
          badge.dataset.renderEngine = actualEngine(candidate); badge.setAttribute('title', '渲染技术：' + engineLabel(candidate));
        }
      }
    }
    onComparisonChange(selection);
  };
  comparison = createMethodComparison(doc, {candidates, bestId: best?.id, baselineId: original?.id, root,
    assetUrl: methodAssetUrl,
    selection: comparisonSelection ?? {left: original?.id ?? best?.id,
      right: original?.id !== best?.id ? best?.id : latestAttempt?.id ?? ''},
    onSelectionChange: updatePreferenceButtons, onTimeChange: (_time, selection) => onComparisonChange(selection)});
  for (const [value, label] of [['left', '左侧更好'], ['right', '右侧更好'], ['equal', '差不多'], ['neither', '都需改进']]) {
    preferences.append(button(doc, label, () => {
      const selection = comparison.getSelection();
      if (!detail.ui_preview) void onPreference({left_candidate_id: selection.left, right_candidate_id: selection.right, preference: value});
    }));
  }
  updatePreferenceButtons(comparison.getSelection()); onComparisonReady(comparison);
  comparison.element.append(preferences, element(doc, 'p', 'small muted', '快捷比较只记录当前两版的偏好，不会自动更换最佳样片或发布方法。'));
  fragment.append(comparison.element);
  const effectId = detail.effect_id ?? detail.effect?.id;
  const representativeRevision = detail.representative_revision ?? detail.effect?.representative_revision;
  if (mode === 'fresh' || Number.isInteger(representativeRevision)) {
    const adoption = panel(doc, '效果库默认展示');
    adoption.append(element(doc, 'p', 'small muted', '本次作品先作为候选保存。选择并设置默认后，效果卡片才会展示它；这不会发布 WikiSkill。'));
    const select = element(doc, 'select'); select.setAttribute('aria-label', '要设为默认展示的候选');
    const adopted = detail.adopted_candidate_id ?? detail.effect?.adopted_candidate_id;
    const available = adoptableCandidates(detail);
    for (const candidate of available) {
      const option = element(doc, 'option', '', (candidate.title || candidate.id)
        + (candidate.id === adopted ? ' · 当前默认' : ' · 候选'));
      option.value = candidate.id; select.append(option);
    }
    select.value = available.some(row => row.id === best?.id) ? best.id : available[0]?.id ?? '';
    const adopt = button(doc, '设为默认展示样片', () => onAdopt(select.value), 'button primary');
    const syncAdopt = () => { adopt.disabled = detail.ui_preview === true || ACTIVE.has(detail.state)
      || !effectId || !Number.isInteger(representativeRevision) || !select.value || select.value === adopted; };
    select.addEventListener('change', syncAdopt); syncAdopt(); adoption.append(select, adopt); fragment.append(adoption);
  }
  const evidence = evidenceLabel(detail);
  const reviewOnly = detail.evidence_state === 'waiting_for_review';
  const retryable = (!evidence || reviewOnly) && ['failed', 'cancelled'].includes(detail.state) && detail.can_retry !== false;
  if (detail.stop_reason || rows(detail.remaining_issues).length || detail.error || retryable || evidence) {
    const result = panel(doc, ACTIVE.has(detail.state) ? '当前进度与问题' : '本次结果');
    let reason = evidence ? EVIDENCE_REASONS[detail.evidence_reason] : methodStopLabel(detail.stop_reason);
    if (detail.evidence_state === 'needs_evidence' && detail.evidence_reason === 'review_error') {
      reason = '补审未完成，原审阅和样片已保留，仍有未决项。';
    } else if (canRecheck(detail) && detail.evidence_reason === 'still_insufficient') {
      reason = '原审阅仍有未决项，可按原标准补充检查。';
    }
    if (reason) result.append(element(doc, 'p', '', reason));
    if (detail.evidence_state === 'supplementing') {
      result.append(element(doc, 'p', '', '正在按原标准检查补充画面，原样片可继续播放。'));
    } else if (!evidence && (detail.stop_explanation || detail.summary)) {
      result.append(element(doc, 'p', 'muted', detail.stop_explanation || detail.summary));
    }
    const selection = rows(detail.reviews).at(-1)?.evidence?.selection_policy;
    if (selection?.schema === 'video.animation-quality-selection.v1') {
      const codes = rows(selection.reason_codes), notices = [];
      if (codes.includes('frozen_criteria_failed')) notices.push(
        selection.selected_candidate_id === detail.baseline_candidate?.id
          ? '新版本有明确未达标项，保留比较基线。' : '当前样片有明确未达标项，尚未证明达到目标。');
      if (codes.includes('developer_prefers_compared_baseline')) notices.push('依据已记录的比较意见，保留基线。');
      if (codes.includes('developer_and_reviewer_disagree')) notices.push('比较意见与自动审阅结论有分歧，请核对两版样片。');
      if (codes.includes('developer_reports_neither')) notices.push('已记录两版都需改进的意见。');
      if (codes.includes('developer_reports_equal')) notices.push('已记录两版效果相近的意见。');
      if (codes.includes('criteria_evidence_incomplete') || codes.includes('required_observation_unavailable')) {
        notices.push('部分判断证据不足。抽帧无法证明连续动作、节奏或声音效果。');
      }
      for (const notice of notices) result.append(element(doc, 'p', 'small muted', notice));
    }
    if (detail.error && !evidence) result.append(element(doc, 'p', 'muted', '本次执行未完成，记录已保留。可在执行详情中核对原因。'));
    if (rows(detail.remaining_issues).length) result.append(list(doc, detail.remaining_issues));
    if (canRecheck(detail)) {
      const recheck = button(doc, '补审原样片', () => onRecheck(detail.id), 'button primary');
      recheck.dataset.recheckSource = detail.id;
      result.append(element(doc, 'p', 'small muted', '沿用原样片和原标准，另开 1 轮补审，时间上限 20 分钟。保留原审阅记录，不重新创作或渲染。'), recheck);
    } else if (retryable) {
      const retry = button(doc, reviewOnly ? '重试审阅' : '技术重试', () => onRetry(detail), 'button primary');
      retry.disabled = detail.ui_preview === true;
      const recovery = detail.creator_recovery;
      const hint = reviewOnly ? '校验原样片和原标准后，仅重试未完成的审阅。' : recovery?.stage === 'plan'
        ? '策划未交付完整结果。重试会沿用已保存的创作输入，重新完成策划，再制作样片。'
        : recovery?.stage === 'create'
          ? '已保留通过校验的策划和本轮创作输入。重试从本轮画面创作继续，未完成的代码不会进入渲染。'
          : '保留原需求、标准、知识选择和已完成方案，只恢复或修复失败环节。想换创作方向，请继续优化或从零重做。';
      result.append(retry, element(doc, 'p', 'small muted', hint));
    }
    fragment.append(result);
  }
  for (const item of rows(detail.motion_reviews)) {
    const motion = item.candidate;
    if (motion?.status !== 'measured') continue;
    const section = panel(doc, '运动与节奏 · ' + motion.sample_count + ' 帧');
    const label = {hold:'停顿', onset:'起动', multiple_regions:'多区域同时变化', possible_overlap:'可能重叠',
      direction_reversal:'方向反转', abrupt_change:'变化突增', focus_shift:'重心转移'};
    const phase = {hold:'停',build:'升',release:'降',sustain:'稳'};
    section.append(element(doc, 'p', 'small', '变化强度　' + rows(motion.curve).map(x => phase[x.phase]).join(' ')));
    section.append(element(doc, 'p', 'small', '多区域同时变化 ' + motion.coordination.simultaneous_seconds + ' 秒，靠近 '
      + motion.coordination.converging_frames + ' 帧，分离 ' + motion.coordination.separating_frames + ' 帧。'));
    section.append(element(doc, 'p', 'small', rows(motion.events).map(e => e.t + 's ' + (label[e.kind] || e.kind)).join(' · ')));
    section.append(element(doc, 'p', 'small muted', '变化中心仅为视线线索，重叠、反向和急变需结合原片复核。'));
    fragment.append(section);
  }
  rows(detail.reviews).forEach((review, index) => {
    const candidate = candidates.findIndex(item => item.id === review?.candidate_id);
    const context = '第 ' + (index + 1) + ' 次审阅' + (candidate < 0 ? '' : ' · 版本 ' + (candidate + 1));
    const aesthetics = renderAestheticReview(doc, review?.evidence?.aesthetics, context);
    if (!aesthetics) return;
    const key = 'aesthetics-' + (review.operation_id ?? index);
    aesthetics.dataset.methodDisclosure = key;
    aesthetics.open = disclosureState?.[key] === true;
    fragment.append(aesthetics);
  });
  const criteria = panel(doc, '本次想让观众看懂什么');
  if (rows(detail.criteria).length) criteria.append(list(doc, detail.criteria, 'criteria-list'));
  else criteria.append(element(doc, 'p', 'muted', '验收标准尚在整理。可以通过后续修改意见调整目标。'));
  const adjust = button(doc, '调整标准并继续', () => onContinue(detail, best?.id, continuationFeedback(detail, best?.id)));
  adjust.disabled = !best || ACTIVE.has(detail.state); criteria.append(adjust); fragment.append(criteria);
  if (detail.comparison) fragment.append(disclosure('comparison', '优化对比与判断依据', detail.comparison));
  const transfers = panel(doc, '换一种任务，方法还能成立吗？');
  const startTransfer = button(doc, '验证不同结构', () => onTransfer(detail, best?.id), 'button secondary');
  startTransfer.disabled = !best || ACTIVE.has(detail.state); transfers.append(startTransfer);
  if (!rows(detail.transfers).length) transfers.append(element(doc, 'p', 'muted', '尚未形成迁移验证结果。先打磨代表片段，再在里程碑验证不同结构的任务。'));
  const transferGrid = element(doc, 'div', 'transfer-grid');
  const transferGroups = new Map();
  for (const transfer of rows(detail.transfers)) {
    const demonstration = text(transfer.demonstration_id), mediaUrl = text(transfer.media_url) || text(transfer.media?.url);
    const key = demonstration ? 'demonstration:' + demonstration : mediaUrl ? 'media:' + mediaUrl : transfer;
    if (!transferGroups.has(key)) transferGroups.set(key, []);
    transferGroups.get(key).push(transfer);
  }
  for (const validations of transferGroups.values()) {
    const transfer = validations[0];
    const item = element(doc, 'article', 'transfer-item');
    item.append(element(doc, 'h4', '', text(transfer.title) || '迁移样片'),
      renderEngineBadge(doc, transfer),
      element(doc, 'p', 'muted', text(transfer.goal) || text(transfer.requirement)),
      renderMethodMedia(doc, transfer, root, '尚无可播放的迁移样片'));
    if (transfer.structural_changes) item.append(element(doc, 'p', 'small muted',
      typeof transfer.structural_changes === 'string' ? transfer.structural_changes : JSON.stringify(transfer.structural_changes)));
    for (const validation of validations) {
      const status = validation.status ?? validation.outcome, result = element(doc, 'p', 'small');
      result.dataset.validationId = text(validation.id);
      result.dataset.methodVersionId = text(validation.method_version_id);
      if (validation.method_version_id) {
        const method = rows(detail.methods).find(row => identity(row) === validation.method_version_id);
        result.append(element(doc, 'span', '', (text(method?.title) || validation.method_version_id) + '：'));
      }
      result.append(element(doc, 'span', 'badge', validation.accepted === true || validation.acceptance ? '开发者已认可'
        : status === 'passed' ? '检查通过 · 待认可' : status === 'incomplete' ? '部分证据待人工核对'
          : status === 'failed' ? '尚未通过目标标准' : '迁移结果待核对'));
      item.append(result);
    }
    transferGrid.append(item);
  }
  transfers.append(transferGrid);
  const feedback = panel(doc, '指出问题，继续打磨');
  const form = element(doc, 'form', 'feedback-form'), selectLabel = element(doc, 'label', '', '这条意见针对哪版样片');
  const select = element(doc, 'select'); select.setAttribute('aria-label', '意见对应样片');
  for (const candidate of candidates) {
    const option = element(doc, 'option', '', text(candidate.title) || (candidate.id === detail.best_candidate_id ? '当前最佳样片' : '样片 ' + (candidates.indexOf(candidate) + 1)));
    option.value = candidate.id; select.append(option);
  }
  if (best) select.value = best.id;
  if (feedbackDraft && candidates.some(row => row.id === feedbackDraft.candidate_id)) select.value = feedbackDraft.candidate_id;
  selectLabel.append(select);
  const commentLabel = element(doc, 'label', '', '哪里不清楚，或希望怎样改善'), comment = element(doc, 'textarea');
  comment.rows = 3; comment.maxLength = 8000; comment.placeholder = '例如：对象被筛掉之后数字突然变化，没看清两者的关系。';
  comment.value = text(feedbackDraft?.comment); commentLabel.append(comment);
  const rangeDetails = disclosure('feedback-range', '定位到具体时间（可选）'), rangeFields = element(doc, 'div', 'form-row');
  const startLabel = element(doc, 'label', '', '开始（秒）'), endLabel = element(doc, 'label', '', '结束（秒）');
  const start = element(doc, 'input'), end = element(doc, 'input');
  for (const input of [start, end]) { input.type = 'number'; input.min = '0'; input.step = '0.001'; }
  start.setAttribute('aria-label', '意见开始秒数'); end.setAttribute('aria-label', '意见结束秒数');
  start.value = feedbackDraft?.start_seconds ?? ''; end.value = feedbackDraft?.end_seconds ?? '';
  if (!Object.hasOwn(disclosureState ?? {}, 'feedback-range')) rangeDetails.open = start.value !== '' || end.value !== '';
  startLabel.append(start); endLabel.append(end); rangeFields.append(startLabel, endLabel);
  const draft = () => ({candidate_id: select.value, comment: comment.value, start_seconds: start.value, end_seconds: end.value});
  const rememberDraft = () => onDraftChange(draft());
  const rangeNotice = element(doc, 'p', 'small muted'); rangeNotice.setAttribute('role', 'status');
  const capture = button(doc, '用当前画面时间', () => {
    const time = comparison.getTime(select.value);
    if (time == null) { rangeNotice.textContent = '先在上方选中这版样片，等待媒体加载后再定位。'; return; }
    start.value = end.value = time.toFixed(3); rememberDraft(); rangeNotice.textContent = '已记录当前画面时间，可调整结束时间标注一段。';
  });
  capture.disabled = detail.ui_preview === true || !candidates.length;
  const clearRange = button(doc, '清除时间', () => { start.value = end.value = ''; rememberDraft(); rangeNotice.textContent = ''; });
  rangeDetails.append(rangeFields, capture, clearRange, rangeNotice);
  start.addEventListener('input', rememberDraft); end.addEventListener('input', rememberDraft);
  select.addEventListener('change', () => {
    start.value = end.value = ''; rangeNotice.textContent = '已切换样片，请按这版画面重新定位时间。'; rememberDraft();
  });
  comment.addEventListener('input', rememberDraft);
  const actions = element(doc, 'div', 'detail-actions'), save = element(doc, 'button', 'button secondary', '保存意见'); save.type = 'submit'; save.disabled = detail.ui_preview === true || !candidates.length;
  const continueButton = button(doc, '继续优化这版', () => onContinue(detail, select.value, continuationFeedback(detail, select.value, comment.value)), 'button primary');
  continueButton.disabled = !candidates.length || ACTIVE.has(detail.state);
  actions.append(save, continueButton); form.append(selectLabel, commentLabel, rangeDetails, actions);
  form.addEventListener('submit', event => { event.preventDefault(); if (!detail.ui_preview) void onFeedback(draft()); });
  feedback.append(form, element(doc, 'p', 'small muted', '保存意见不会开始制作。继续优化时，会把这版尚未撤回的文字意见带入表单供你核对，再按新预算开始实验。累计打磨次数不限。'));
  if (rows(detail.feedback).length) {
    const history = disclosure('feedback-history', '已记录意见（' + detail.feedback.filter(row => !row.withdrawn).length + ' 条有效）');
    const items = element(doc, 'ul', 'feedback-history');
    const candidateName = id => { const index = candidates.findIndex(row => row.id === id); return index < 0 ? '原样片' : '版本 ' + (index + 1) + ' · ' + (text(candidates[index].title) || '样片'); };
    for (const row of detail.feedback) {
      const item = element(doc, 'li', row.withdrawn ? 'withdrawn' : '');
      if (row.kind === 'preference') {
        const labels = {left: '左侧更好', right: '右侧更好', equal: '差不多', neither: '都需改进'};
        item.append(element(doc, 'strong', '', '比较偏好：' + (labels[row.preference] ?? '待核对')),
          element(doc, 'small', '', '左侧：' + candidateName(row.left_candidate_id) + '；右侧：' + candidateName(row.right_candidate_id)));
      } else item.append(element(doc, 'small', '', candidateName(row.candidate_id)));
      if (row.comment) item.append(element(doc, 'p', '', row.comment));
      const controls = element(doc, 'div', 'detail-actions');
      if (row.candidate_id && Number.isFinite(row.start_seconds)) {
        controls.append(button(doc, row.start_seconds + '–' + row.end_seconds + ' 秒 · 跳到画面', () => {
          comparison.seek(row.candidate_id, row.start_seconds); comparison.element.scrollIntoView?.({behavior: 'smooth', block: 'start'});
        }));
      }
      if (row.withdrawn) controls.append(element(doc, 'span', 'small muted', '已撤回 · 保留原记录'));
      else if (row.id) { const withdraw = button(doc, '撤回意见', () => { if (!detail.ui_preview) void onWithdraw(row.id); }); withdraw.disabled = detail.ui_preview === true; controls.append(withdraw); }
      item.append(controls); items.append(item);
    }
    history.append(items); feedback.append(history);
  }
  fragment.append(feedback);
  fragment.append(transfers);
  fragment.append(renderExactSkillPublication(doc, detail, root));
  const methods = disclosure('methods', '关联创作方法（' + rows(detail.methods).length + '）');
  for (const method of rows(detail.methods)) {
    const article = element(doc, 'article', 'method-item');
    article.append(element(doc, 'h4', '', text(method.title) || text(method.problem) || '创作方法'),
      element(doc, 'p', 'muted', text(method.problem)), element(doc, 'pre', '', text(method.guidance)));
    if (method.applicability) article.append(element(doc, 'p', 'small muted', '适用条件：' + (typeof method.applicability === 'string' ? method.applicability : JSON.stringify(method.applicability))));
    if (rows(method.limitations).length) article.append(list(doc, method.limitations));
    methods.append(article);
  }
  fragment.append(methods);
  if (promptInspection && !detail.ui_preview) fragment.append(promptInspection.render(doc, detail, disclosureState));
  fragment.append(disclosure('execution', '候选、技术检查与执行记录', {candidates, budget: detail.budget, operations: detail.operations ?? detail.execution,
    events: detail.events, stop_reason: detail.stop_reason, error: detail.error, agent_dispatch: detail.agent_dispatch,
    evidence_state: detail.evidence_state, evidence_reason: detail.evidence_reason, review_of_commission_id: detail.review_of_commission_id}));
  if (ACTIVE.has(detail.state)) fragment.append(button(doc, '取消本次实验', onCancel, 'button secondary danger'));
  if (onRemove) fragment.append(renderRemovalActions(doc, detail, onRemove, removalLocked));
  return fragment;
}

import {mountLearningTrials} from './learning-trials.mjs';

export function mountMethodGallery({document: doc = document, root = new URL('./', location.href), fetch: fetcher = fetch,
  storage = sessionStorage, uuid, schedule, unschedule,
  initialCommissionId = globalThis.location?.href ? new URL(globalThis.location.href).searchParams.get('commission') : null} = {}) {
  const $ = id => doc.getElementById(id), home = $('gallery-home'), detailHost = $('gallery-detail'), formPanel = $('gallery-form-panel');
  const authoringControls = mountAuthoringControls(doc, () => renderCards());
  const craft = mountCraft(doc, true);
  const Observer = doc.defaultView?.IntersectionObserver;
  const posterObserver = Observer && new Observer(entries => {
    for (const {target, isIntersecting} of entries) {
      if (!isIntersecting || !target.isConnected) continue;
      posterObserver.unobserve(target);
      target.src = target.dataset.poster;
    }
  });
  let continuation = null, controller, recycle, nextEffectAfterRemoval = null, renderedDetailId = null, renderedDetailSnapshot = null, comparison = null, replacing = false;
  let renderedCards = [];
  let collaborationBudget = null, promptInspection;
  const applyCollaborationBudget = () => {
    const checkbox = $('experiment-collaboration'), rounds = $('experiment-rounds'), minutes = $('experiment-seconds');
    if (!checkbox) return;
    if (checkbox.checked) {
      collaborationBudget ??= {rounds: rounds.value, minutes: minutes.value};
      rounds.value = '1'; rounds.readOnly = true;
      minutes.value = String(Math.max(30, Number(minutes.value) || 30));
    } else {
      rounds.readOnly = false;
      if (collaborationBudget) { rounds.value = collaborationBudget.rounds; minutes.value = collaborationBudget.minutes; }
      collaborationBudget = null;
    }
  };
  const updateCollaborationControl = () => {
    const checkbox = $('experiment-collaboration'), panel = $('experiment-collaboration-options'), unavailable = $('experiment-collaboration-unavailable');
    if (!checkbox || !panel || !unavailable) return;
    const available = controller.state.catalog?.availability.collaboration === true;
    const lockedContinuation = Boolean(continuation) && continuation.mode !== 'fresh';
    panel.hidden = lockedContinuation;
    checkbox.disabled = lockedContinuation || !available || controller.state.busy || Boolean(controller.state.pending) || Boolean(recycle?.locked);
    unavailable.hidden = available;
    if ((!available || lockedContinuation) && checkbox.checked) { checkbox.checked = false; applyCollaborationBudget(); }
    authoringControls.update(controller.state.catalog?.availability,
      controller.state.busy || Boolean(controller.state.pending) || Boolean(recycle?.locked) || continuation?.mode === 'retry',
      {collaboration: continuation?.collaboration_inherited === true || checkbox.checked});
    for (const id of ['title', 'goal', 'feedback', 'criteria', 'duration', 'problems', 'use-wikiskill']) {
      $('experiment-' + id).disabled = continuation?.mode === 'retry';
    }
  };
  const feedbackDrafts = new Map(), comparisonStates = new Map(), disclosureStates = new Map();
  const releaseComparison = () => {
    replacing = true;
    try {
      promptInspection?.releaseView();
      if (renderedDetailId) disclosureStates.set(renderedDetailId, Object.fromEntries(
        [...detailHost.querySelectorAll('details')].filter(section => section.dataset.methodDisclosure)
          .map(section => [section.dataset.methodDisclosure, section.open === true])));
      if (comparison && renderedDetailId) comparisonStates.set(renderedDetailId, {...comparison.getSelection(), playing: false});
      comparison?.destroy(); comparison = null;
      for (const video of detailHost.querySelectorAll('video')) video.pause();
    } finally { replacing = false; }
  };
  const request = async (path, options = {}) => {
    if (options.method === 'POST' && recycle?.locked
      && !/^api\/method-lab\/(?:(?:commissions|effects)\/[^/]+\/trash|trash\/[^/]+\/restore)$/.test(path)) {
      throw Error('请先核对回收站操作结果，再进行其他修改。');
    }
    const headers = {Accept: 'application/json', ...options.headers};
    if (options.method === 'POST') Object.assign(headers, {'Content-Type': 'application/json', 'X-Animation-Lab': '1',
      'X-Animation-Lab-Token': controller.state.catalog?.csrf_token ?? '', 'X-CSRF-Token': controller.state.catalog?.csrf_token ?? ''});
    const response = await fetcher(new URL(path, root), {...options, headers, credentials: 'same-origin', redirect: 'error', cache: 'no-store'});
    if (path === API + 'catalog' && !options.method && [404, 503].includes(response.status)) {
      return {effects: [], commissions: [], availability: {enabled: false,
        reason: '前端预览：生成服务尚未接通。可以先检查页面与功能，不会启动实验。'}};
    }
    if (!response.ok) {
      const error = Error('请求失败（HTTP ' + response.status + '），请刷新核对');
      error.status = response.status;
      try { const body = await response.json(); error.code = typeof body?.error === 'string' ? body.error : ''; } catch {}
      throw error;
    }
    return response.json();
  };
  promptInspection = createPromptInspection({request, root});
  mountLearningTrials(doc, request, () => controller?.state.catalog?.commissions || [],
    value => methodAssetUrl(value, root));
  const show = mode => {
    if (mode !== 'detail') promptInspection.releaseView();
    if (mode !== 'detail' && comparison) {
      releaseComparison(); renderedDetailId = renderedDetailSnapshot = null;
    }
    if (mode !== 'home') for (const video of home.querySelectorAll('video')) video.pause();
    home.hidden = mode !== 'home'; detailHost.hidden = mode !== 'detail'; formPanel.hidden = mode !== 'form';
  };
  const openForm = (detail = null, candidateId = null, feedback = '', mode = 'continue') => {
    if (recycle?.locked) return;
    recycle?.setScope('library');
    const isTransfer = Boolean(detail) && mode === 'transfer', isRetry = Boolean(detail) && mode === 'retry',
      isFresh = Boolean(detail) && mode === 'fresh';
    const reviewOnly = isRetry && detail.evidence_state === 'waiting_for_review';
    const transferCandidate = commissionCandidates(detail).find(row => row.id === candidateId) ?? selectedCandidate(detail);
    const transferSkills = isTransfer && rows(transferCandidate?.method_version_ids).some(version =>
      rows(detail.methods).some(method => identity(method) === version && method.schema === 'video.animation-method.v2'));
    continuation = detail ? {commission_id: detail.id, effect_id: detail.effect_id ?? detail.effect?.id ?? detail.id,
      candidate_id: candidateId, mode, criteria: isFresh ? [] : detail.criteria,
      collaboration_inherited: !isTransfer && !isFresh && detail.collaboration?.enabled === true,
      ui_preview: detail.ui_preview === true,
      ...(transferSkills ? {transfer_protocol: 'skills',
        // An inherited baseline belongs to another immutable brief. Its exact
        // demonstration goal is not exposed by this commission's detail.
        transfer_original_goal: transferCandidate.id === detail.baseline_candidate?.id ? '' : text(detail.goal)} : {})} : null;
    $('experiment-form').reset();
    craft?.(!detail || isFresh);
    if ($('experiment-collaboration')) $('experiment-collaboration').checked = false;
    collaborationBudget = null; $('experiment-rounds').readOnly = false;
    $('experiment-use-wikiskill').checked = isRetry ? detail.use_wikiskill !== false : true;
    $('experiment-problems-label').hidden = !isFresh;
    $('experiment-problems').value = '';
    authoringControls.resetExperiment(isFresh ? undefined : detail?.resource_authoring, isFresh ? undefined : detail?.capability_selection,
      {collaboration: continuation?.collaboration_inherited === true, drawing_library: isFresh ? undefined : detail?.drawing_library});
    if (detail) {
      $('experiment-duration').value = String(isRetry && Number.isFinite(detail.duration_seconds)
        && detail.duration_seconds >= 2 && detail.duration_seconds <= 60 ? detail.duration_seconds : continuationDuration(detail, candidateId));
      $('experiment-reference').value = isFresh ? '' : text(detail.reference?.url);
      $('experiment-reference-start').value = isFresh ? '' : detail.reference?.start_seconds ?? '';
      $('experiment-reference-end').value = isFresh ? '' : detail.reference?.end_seconds ?? '';
    }
    for (const id of ['reference', 'reference-start', 'reference-end']) {
      $('experiment-' + id).disabled = transferSkills || isRetry;
      if (transferSkills) $('experiment-' + id).value = '';
    }
    if (isRetry) {
      $('experiment-rounds').value = '1';
      $('experiment-rounds').readOnly = reviewOnly;
      $('experiment-rounds').closest('details').open = true;
      const seconds = Number(detail.retry_budget?.max_seconds ?? detail.budget?.seconds);
      $('experiment-seconds').value = String(Number.isFinite(seconds) && seconds > 0 ? Math.min(60, Math.max(1, Math.ceil(seconds / 60))) : 15);
    }
    if (continuation?.collaboration_inherited) {
      $('experiment-rounds').value = '1'; $('experiment-rounds').readOnly = true;
      const seconds = Number(detail.retry_budget?.max_seconds ?? detail.budget?.seconds);
      $('experiment-seconds').value = String(Number.isFinite(seconds) && seconds > 0 ? Math.min(60, Math.max(1, Math.ceil(seconds / 60))) : 30);
    }
    $('experiment-title').value = isTransfer ? (detail.title + ' · 迁移验证') : detail?.title ?? '';
    $('experiment-goal').value = isTransfer ? '' : detail?.goal ?? '';
    $('experiment-feedback').value = isRetry ? text(detail.feedback_text) : feedback;
    $('experiment-feedback').required = Boolean(detail) && !isTransfer && !isRetry && !isFresh;
    $('experiment-feedback-label').hidden = !detail || isTransfer || isFresh;
    $('experiment-criteria').value = isFresh ? '' : rows(detail?.criteria).map(row => typeof row === 'string' ? row : row.description).filter(Boolean).join('\n');
    $('experiment-form-title').textContent = isRetry ? '技术重试：恢复本次实验' : isFresh ? '在原效果下从零重做' : isTransfer ? '验证方法在不同任务中的表现' : detail ? '继续优化这版' : '新建实验';
    $('experiment-base-note').hidden = !detail;
    $('experiment-base-note').textContent = isRetry ? '需求、标准、技术选择、知识版本和已完成方案保持，只恢复或修复失败环节。这里仅设置新增尝试预算；想换方向请另开实验。'
      : isFresh ? '保留所属效果与历史，本次不继承旧源码、布局、专用方法或分工。标准可重新填写，留空由 Agent 拟定后继续；新作品先保存为候选，默认展示由你决定。'
      : transferSkills ? '使用选定方法，为内容与结构均不同的新目标创作；本次不携带参考素材。请观看迁移结果后再决定发布。'
      : isTransfer ? '将使用选定样片背后的方法，为新目标创作。请观看迁移结果后再决定发布。'
      : detail ? '将基于选定样片与本次意见开始新实验，已有结果和发布版本保持。' : '';
    if (continuation?.collaboration_inherited) $('experiment-base-note').textContent += ' 本次延续原协作分工与部件上限，只制作一版，共用本次总预算。';
    $('experiment-transfer-fields').hidden = !isTransfer;
    $('experiment-transfer-before').required = isTransfer; $('experiment-transfer-after').required = isTransfer;
    $('experiment-submit').textContent = isRetry ? '开始技术重试' : isFresh ? '开始从零重做' : isTransfer ? '开始迁移验证' : detail ? '开始本次优化' : '开始本次实验';
    if (reviewOnly) {
      $('experiment-form-title').textContent = '重试原样片审阅';
      $('experiment-base-note').textContent = '原样片和审阅标准保持不变。本次只重试审阅，提交前可设置新增时间上限。';
      $('experiment-submit').textContent = '开始重试审阅';
    }
    $('experiment-submit').disabled = detail?.ui_preview === true || controller.state.catalog?.availability.enabled !== true;
    $('experiment-unavailable').hidden = !($('experiment-submit').disabled);
    updateCollaborationControl();
    show('form'); $('experiment-title').focus();
  };
  const renderCards = () => {
    const catalog = controller.state.catalog;
    if (!catalog) return;
    const query = $('gallery-search').value.trim().toLocaleLowerCase(), filter = $('gallery-state').value,
      engine = $('gallery-engine').value, authoringTool = authoringControls.selected;
    const all = catalog.effects;
    const filtered = all.filter(row => (!query || (text(row.title) + ' ' + text(row.goal) + ' ' + ENGINE_ALIASES[actualEngine(row)] + ' ' + toolSearchText(row)).toLocaleLowerCase().includes(query))
      && matchesVisualCreation(row, engine)
      && matchesAuthoringTool(row, authoringTool)
      && (filter === 'all' || filter === 'active' && ACTIVE.has(row.state) || filter === 'published' && displayState(row) === 'published'
        || filter === 'review' && !ACTIVE.has(row.state) && displayState(row) !== 'published'));
    const grid = $('gallery-cards');
    const sameOrder = filtered.length === renderedCards.length && filtered.every((row, i) => row.id === renderedCards[i].id);
    if (!sameOrder) {
      posterObserver?.disconnect();
      for (const video of grid.querySelectorAll('video')) video.pause();
    }
    renderedCards = filtered.map((row, i) => {
      const previous = sameOrder && renderedCards[i];
      if (previous?.row === row) return previous;
      const snapshot = JSON.stringify(row);
      if (previous?.snapshot === snapshot) return {...previous, row};
      const card = renderMethodCard(doc, row, root, id => { show('detail'); void controller.select(id); }, posterObserver);
      if (previous) {
        for (const video of previous.card.querySelectorAll('video')) video.pause();
        for (const image of previous.card.querySelectorAll('img')) posterObserver?.unobserve(image);
        previous.card.replaceWith(card);
      }
      return {id: row.id, row, card, snapshot};
    });
    if (!sameOrder) grid.replaceChildren(...renderedCards.map(item => item.card));
    const constrained = Boolean(query) || filter !== 'all' || engine !== 'all' || authoringTool !== 'all';
    $('gallery-empty').hidden = all.length > 0 || constrained;
    $('gallery-no-results').hidden = filtered.length > 0 || !constrained;
    const unavailableEngine = ['canvas', 'three'].includes(engine) && !all.some(row => actualEngine(row) === engine);
    $('gallery-no-results-message').textContent = unavailableEngine
      ? '效果库中暂无 ' + ENGINE_LABELS[engine] + ' 实际样片。' + (!rows(catalog.availability.allowed_engines).includes(engine) ? '该技术暂未开放生成。' : '')
      : '没有匹配的效果，请调整搜索、状态、画面创作或动作编排。';
    $('gallery-count').textContent = (constrained ? filtered.length + ' / ' : '') + all.length + ' 个效果';
  };
  controller = new MethodGalleryController({root, request, storage, uuid, schedule, unschedule, onChange: state => {
    const message = $('gallery-message'), error = state.error || recycle?.state.error, notice = recycle?.state.notice || state.notice;
    message.hidden = !error && !notice;
    message.textContent = error || notice; message.className = 'message' + (error ? ' error' : '');
    const enabled = state.catalog?.availability.enabled === true;
    $('gallery-new').disabled = state.busy || Boolean(state.pending) || Boolean(recycle?.locked);
    $('gallery-empty-new').disabled = $('gallery-new').disabled;
    $('experiment-submit').disabled = !enabled || continuation?.ui_preview === true || state.busy || Boolean(state.pending) || Boolean(recycle?.locked);
    $('experiment-unavailable').hidden = enabled && continuation?.ui_preview !== true;
    $('gallery-preview-note').hidden = !state.catalog || enabled;
    $('gallery-refresh').disabled = state.loading || state.busy;
    const syncStatus = $('gallery-sync-status');
    if (syncStatus) {
      const activeIds = new Set(rows(state.catalog?.commissions).filter(row => ACTIVE.has(row.state)).map(row => row.id));
      if (ACTIVE.has(state.detail?.state)) activeIds.add(state.detail.id);
      const syncLabel = error ? '进度更新未完成，可手动刷新核对。'
        : state.pending || recycle?.state.pending ? '操作结果待核对，请手动刷新查找原记录。'
        : !state.catalog ? '正在读取效果库…'
        : activeIds.size ? activeIds.size + ' 个实验制作中 · 进度自动更新'
        : '当前没有运行中的实验';
      if (syncStatus.textContent !== syncLabel) syncStatus.textContent = syncLabel;
    }
    $('experiment-form-close').disabled = state.busy;
    $('gallery-availability').textContent = state.catalog ? enabled ? '按目标自主探索，完成后查看最佳样片、改进依据与尚存问题。'
      : state.catalog.availability.reason || '制作服务尚未就绪，可查看已有样片。' : '正在读取效果库…';
    $('gallery-engine-availability').textContent = state.catalog ? engineAvailability(state.catalog.availability) : '';
    updateCollaborationControl();
    renderCards();
    if (!formPanel.hidden) return;
    if (state.detail) {
      const isTyping = detailHost.contains(doc.activeElement) && ['TEXTAREA', 'INPUT', 'SELECT'].includes(doc.activeElement?.tagName);
      const isPlaying = [...detailHost.querySelectorAll('video')].some(video => !video.paused && !video.ended);
      const snapshot = JSON.stringify({detail: state.detail, removalLocked: Boolean(recycle?.locked) || state.busy || Boolean(state.pending)}), switched = renderedDetailId !== state.detail.id;
      if (!state.busy && (switched || !isTyping && !isPlaying && renderedDetailSnapshot !== snapshot)) {
        const detail = state.detail;
        releaseComparison();
        detailHost.replaceChildren(renderMethodDetail(doc, detail, root, {
          onBack: () => { controller.deselect(); show('home'); }, onContinue: openForm,
          onRetry: current => openForm(current, null, '', 'retry'),
          onRecheck: id => !recycle?.locked && controller.start({review_of_commission_id: id}),
          onFresh: current => openForm(current, null, '', 'fresh'),
          onAdopt: candidateId => controller.adoptCandidate(candidateId),
          onRemove: (current, scope) => recycle?.prepare(current, scope),
          removalLocked: Boolean(recycle?.locked) || state.busy || Boolean(state.pending),
          onSelectCommission: id => { show('detail'); void controller.select(id); },
          onTransfer: (current, candidateId) => openForm(current, candidateId, '', 'transfer'),
          onCancel: () => void controller.cancel(), onFeedback: async value => {
            const before = JSON.stringify(feedbackDrafts.get(detail.id));
            const saved = await controller.saveFeedback(value);
            if (saved && JSON.stringify(feedbackDrafts.get(detail.id)) === before) {
              feedbackDrafts.delete(detail.id);
              if (renderedDetailId === detail.id) { renderedDetailSnapshot = null; controller.emit(); }
            }
            return saved;
          },
          onPreference: value => controller.savePreference(value), onWithdraw: id => controller.withdrawFeedback(id),
          onPublish: (acknowledged, expected) => controller.publish(acknowledged, expected),
          publicationServices: {request, currentDetail: () => controller.state.detail,
            refresh: async id => {
              await controller.select(id);
              if (controller.state.error) throw Error(controller.state.error);
              if (controller.state.detail?.id !== id) throw Error('当前选择已变化，请重新打开这条效果');
            }, uuid: () => controller.uuid()},
          feedbackDraft: feedbackDrafts.get(detail.id),
          onDraftChange: value => feedbackDrafts.set(detail.id, value),
          disclosureState: disclosureStates.get(detail.id),
          promptInspection,
          comparisonSelection: comparisonStates.get(detail.id), onComparisonReady: value => { comparison = value; },
          onComparisonChange: value => comparisonStates.set(detail.id, value),
        }));
        renderedDetailId = detail.id; renderedDetailSnapshot = snapshot;
        const mountedComparison = comparison;
        for (const video of detailHost.querySelectorAll('video')) {
          video.addEventListener('pause', () => { if (!replacing && comparison === mountedComparison) controller.emit(); });
          video.addEventListener('ended', () => { if (!replacing && comparison === mountedComparison) controller.emit(); });
        }
      }
      for (const button of detailHost.querySelectorAll('button')) {
        if (button.dataset.recheckSource) button.disabled = !enabled || state.busy || state.loading || Boolean(state.pending)
          || Boolean(recycle?.locked) || !canRecheck(state.detail) || state.detail.id !== button.dataset.recheckSource;
      }
      if (!formPanel.hidden && !state.busy) return;
      show('detail');
    }
  }});
  recycle = mountEffectRecycleBin({document: doc, root, request, storage, uuid: () => controller.uuid(),
    getCatalog: () => controller.state.catalog,
    externalBusy: () => controller.state.busy || Boolean(controller.state.pending),
    refreshLibrary: async () => {
      await controller.refresh(); if (controller.state.error) throw Error(controller.state.error);
      const effectId = nextEffectAfterRemoval; nextEffectAfterRemoval = null;
      const next = defaultCommission(rows(controller.state.catalog?.effects).find(row => row.id === effectId));
      if (next) { show('detail'); await controller.select(next); }
    },
    afterTrash: entry => {
      nextEffectAfterRemoval = entry.scope === 'commission' ? controller.state.detail?.effect?.id ?? null : null;
      controller.deselect(); show('home');
    }, onChange: state => {
      if (state.scope === 'trash' && state.pending && !state.busy) { controller.deselect(); show('home'); }
      controller.emit();
    }});
  controller.recycleBin = recycle;
  $('gallery-new').addEventListener('click', () => openForm());
  $('gallery-empty-new').addEventListener('click', () => openForm());
  $('gallery-preview-detail').addEventListener('click', () => {
    controller.deselect();
    releaseComparison();
    const preview = layoutPreviewDetail();
    detailHost.replaceChildren(renderMethodDetail(doc, preview, root, {
      onBack: () => show('home'), onContinue: openForm,
      onRetry: current => openForm(current, null, '', 'retry'),
      onFresh: current => openForm(current, null, '', 'fresh'),
      onAdopt: candidateId => controller.adoptCandidate(candidateId),
      onTransfer: (current, candidateId) => openForm(current, candidateId, '', 'transfer'),
      onFeedback: () => Promise.resolve(false), onPublish: () => Promise.resolve(false), onCancel: () => {},
      disclosureState: disclosureStates.get(preview.id),
      comparisonSelection: comparisonStates.get(preview.id), onComparisonReady: value => { comparison = value; },
      onComparisonChange: value => comparisonStates.set(preview.id, value),
    }));
    renderedDetailId = preview.id; renderedDetailSnapshot = JSON.stringify(preview);
    for (const form of detailHost.querySelectorAll('form')) {
      for (const submit of form.querySelectorAll('[type="submit"]')) submit.disabled = true;
    }
    show('detail');
  });
  $('gallery-refresh').addEventListener('click', () => {
    if (recycle.state.scope === 'trash' || recycle.state.pending) void recycle.refresh();
    else void controller.refresh();
  });
  $('experiment-form-close').addEventListener('click', () => {
    show(controller.state.detail ? 'detail' : 'home');
    if (controller.state.detail) controller.emit();
  });
  $('experiment-collaboration')?.addEventListener('change', () => {
    updateCollaborationControl(); applyCollaborationBudget();
  });
  $('gallery-search').addEventListener('input', renderCards);
  $('gallery-state').addEventListener('change', renderCards);
  $('gallery-engine').addEventListener('change', renderCards);
  $('gallery-reset').addEventListener('click', () => {
    $('gallery-search').value = ''; $('gallery-state').value = 'all'; $('gallery-engine').value = 'all'; authoringControls.resetFilter(); renderCards();
  });
  detailHost.addEventListener('focusout', () => queueMicrotask(() => controller.emit()));
  $('experiment-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (continuation?.ui_preview || recycle.locked || controller.state.catalog?.availability.enabled !== true) return;
    const fields = Object.fromEntries(new FormData($('experiment-form')));
    Object.assign(fields, authoringControls.requestFields);
    fields.use_wikiskill = $('experiment-use-wikiskill').checked;
    if (continuation) Object.assign(fields, {criteria_metadata: continuation.criteria,
      collaboration_inherited: continuation.collaboration_inherited,
      ...(continuation.mode === 'retry' ? {retry_of_commission_id: continuation.commission_id}
        : continuation.mode === 'fresh' ? {creation_mode: 'fresh', effect_id: continuation.effect_id}
        : {base_candidate_id: continuation.candidate_id,
          ...(continuation.mode === 'transfer' ? {transfer_commission_id: continuation.commission_id,
            transfer_protocol: continuation.transfer_protocol, transfer_original_goal: continuation.transfer_original_goal}
            : {base_commission_id: continuation.commission_id})})});
    if (await controller.start(fields)) { show('detail'); controller.emit(); }
  });
  const closeController = controller.close.bind(controller);
  controller.close = () => { posterObserver?.disconnect(); recycle.close(); closeController(); releaseComparison(); promptInspection.close(); };
  void controller.refresh().then(async () => {
    if (typeof initialCommissionId !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$/.test(initialCommissionId)) return;
    await controller.select(initialCommissionId);
    if (controller.state.detail?.id === initialCommissionId) { show('detail'); controller.emit(); }
  });
  return controller;
}

if (typeof document !== 'undefined' && document.getElementById('method-gallery-app')) {
  let storage = null; try { storage = window.sessionStorage; } catch { /* Viewing remains available. */ }
  const controller = mountMethodGallery({document, root: new URL('./', location.href), storage});
  window.addEventListener('pagehide', () => controller.close(), {once: true});
}
