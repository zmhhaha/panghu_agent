import {renderAestheticReview} from './aesthetic-review.mjs';
import {VIDEO_API, MAX_REFERENCE_BYTES, buildVideoProject, buildVideoExperiment, validateReferenceFile,
  videoAssetUrl, videoCandidates, latestVideoExperiment, videoProjectState, videoState,
  videoIsActive, videoDefaultCandidate, videoCandidateRole,
  videoStopReason, videoRequestPath, videoArtifactPath, videoId, rows, text} from './video-model.mjs';
import {readLearningControls, restoreLearningControls, updateLearningControls, renderLearningProgress, renderInternalAttempts} from './learning-controls.mjs';
import {REMOTE_VIDEO_SOURCE, remoteReferenceBody, validRemoteReferenceBody, isRemoteReference, sourcePageUrl,
  renderRemoteReference, remoteReferenceErrorMessage} from './remote-reference.mjs';

const PENDING_KEY = 'video.video-learning.pending.v1';
const ownerKey = value => typeof value === 'string' && value.length > 0 && value.length <= 300;
const pendingKey = owner => PENDING_KEY + ':' + encodeURIComponent(owner);
export function videoPendingStorage(indexedDB = globalThis.indexedDB) {
  let opened;
  const database = () => opened ??= new Promise((resolve, reject) => {
    if (!indexedDB?.open) { reject(Error('浏览器不支持保存原请求，请启用网站存储后再提交')); return; }
    let request;
    try { request = indexedDB.open('video.video-learning', 1); }
    catch { reject(Error('无法打开本地请求存储，请启用网站存储后再提交')); return; }
    request.onupgradeneeded = () => { if (!request.result.objectStoreNames.contains('pending')) request.result.createObjectStore('pending'); };
    request.onsuccess = () => {
      request.result.onversionchange = () => request.result.close(); resolve(request.result);
    };
    request.onerror = () => reject(Error('无法打开本地请求存储，请启用网站存储后再提交'));
    request.onblocked = () => reject(Error('本地请求存储正在更新，请关闭其他视频学习页面后重试'));
  });
  const transaction = async (mode, operation) => {
    const db = await database();
    return new Promise((resolve, reject) => {
      let tx, result;
      try {
        tx = db.transaction('pending', mode);
        const request = operation(tx.objectStore('pending'));
        request.onsuccess = () => { result = request.result; };
        tx.oncomplete = () => resolve(result);
        tx.onabort = tx.onerror = () => reject(Error('无法保存或读取原请求，请检查网站存储空间后重试'));
      } catch { reject(Error('无法使用本地请求存储，请刷新后重试')); }
    });
  };
  const compareAndSetItem = async (key, previous, value) => {
    const db = await database();
    return new Promise((resolve, reject) => {
      let conflict = false;
      const tx = db.transaction('pending', 'readwrite'), store = tx.objectStore('pending'), request = store.get(key);
      request.onsuccess = () => {
        if ((request.result ?? null) !== previous) { conflict = true; tx.abort(); return; }
        if (value === null) store.delete(key); else store.put(value, key);
      };
      tx.oncomplete = () => resolve();
      tx.onabort = tx.onerror = () => {
        const error = Error(conflict ? '另一个页面保存了待核对请求，请刷新核对后再提交' : '无法保存原请求，请检查网站存储空间后重试');
        if (conflict) error.code = 'pending_conflict'; reject(error);
      };
    });
  };
  return {getItem: key => transaction('readonly', store => store.get(key)), compareAndSetItem,
    setItem: (key, value) => transaction('readwrite', store => store.put(value, key)),
    removeItem: key => transaction('readwrite', store => store.delete(key))};
}
const browserStorage = () => videoPendingStorage();
const ERROR_MESSAGES = {
  video_learning_unavailable: '视频学习执行器尚未配置。', video_reference_invalid: '参考视频无法读取，请选择有效的 MP4 或 WebM。',
  video_project_active: '项目仍在运行，请先停止或等待本次实验结束。', video_budget_exhausted: '本次实验预算已用完。',
  video_reference_too_large: '参考视频超过大小上限，请缩小后再上传。', video_request_conflict: '同一请求编号的内容不一致，请核对原请求。',
  video_learning_baseline_not_rendered: '这份作品尚未生成视频，请技术重试或从零重做。',
  video_learning_candidate_not_rendered: '这份作品尚未生成视频，暂时不能采用为默认作品。',
  video_learning_retry_input_frozen: '技术重试沿用原始需求和预算；需要更改时，请继续优化或从零重做。',
  picture_learning_transfer_approval_required: '请先选择并明确认可一份已出片的复现作品，再单独开始换内容验证。',
  picture_learning_transfer_approval_changed: '所选作品或方法发生变化，请重新选择并认可要验证的版本。',
  picture_learning_transfer_candidate_required: '请选择同项目的复现作品，再开始换内容验证。',
  picture_learning_transfer_candidate_not_rendered: '这份作品尚未实际出片，请先完成复现。',
  picture_learning_transfer_method_required: '这份作品尚未形成可验证的方法，请先继续学习。',
  picture_learning_transfer_rounds_invalid: '换内容验证每次只进行一轮，请单独设置本次时间预算。',
  picture_learning_transfer_retry_requires_approval: '这次历史换内容验证没有用户认可记录，请选中认可的复现作品后单独发起验证。',
};
const MODE_NAMES = {continue: '继续优化', fresh: '从零重做', retry: '重试失败的实验', transfer: '换内容验证'};
function errorMessage(error) {
  return remoteReferenceErrorMessage(error) ?? ERROR_MESSAGES[error?.code] ?? (error?.status === 403 ? '登录或页面授权已失效，请重新登录后刷新。'
    : error?.status === 413 ? '提交内容过大，请缩小参考视频后重试。' : text(error?.message) || '请求未完成，请刷新核对。');
}
function pendingOperation(value) {
  const valid = value && value.schema === 'video.video-learning-pending.v1'
    && ownerKey(value.owner_key)
    && typeof value.path === 'string' && /^api\/video-lab\/(?:references(?:\/[A-Za-z0-9_.:%-]+\/analyses(?:\/[A-Za-z0-9_.:%-]+\/stop)?)?|projects(?:\/[A-Za-z0-9_.:%-]+\/(?:experiments|adopt|stop))?)$/.test(value.path)
    && typeof value.body === 'object' && value.body !== null && !Array.isArray(value.body);
  if (!valid) return null;
  if (value.path === VIDEO_API + 'references') {
    if (![VIDEO_API + 'projects', VIDEO_API + 'references/pending/analyses'].includes(value.continuation?.path) || !value.continuation?.body?.request_id
      || !(value.body.source_type === REMOTE_VIDEO_SOURCE ? validRemoteReferenceBody(value.body)
        : typeof value.body.content_base64 === 'string' && value.body.content_base64.length <= Math.ceil(MAX_REFERENCE_BYTES / 3) * 4)) return null;
  } else if (value.continuation !== undefined) return null;
  return value;
}
export async function referenceBody(file, requestId) {
  const description = validateReferenceFile(file), bytes = new Uint8Array(await file.arrayBuffer());
  if (bytes.byteLength !== file.size || bytes.byteLength > MAX_REFERENCE_BYTES) throw Error('参考文件在读取时发生变化，请重新选择');
  let binary = '';
  for (let i = 0; i < bytes.length; i += 32768) binary += String.fromCharCode(...bytes.subarray(i, i + 32768));
  return {request_id: requestId, ...description, content_base64: btoa(binary)};
}
export async function analyzeVideoSelection(controller, fields, file, onReference) {
  const success = await controller.analyze(fields, file);
  if (success && controller.state.analysis?.reference_id) onReference(videoId(controller.state.analysis.reference_id));
  return success;
}
function videoCatalogPath(filters) {
  const params = new URLSearchParams(Object.entries(filters ?? {}).filter(([, value]) =>
    value !== null && value !== undefined && value !== ''));
  return VIDEO_API + 'catalog' + (params.size ? '?' + params : '');
}

function pendingCatalogFilters(pending) {
  if (!pending) return {};
  const project = /^api\/video-lab\/projects\/([^/]+)\//.exec(pending.path);
  const analysis = /^api\/video-lab\/references\/[^/]+\/analyses\/([^/]+)\/stop$/.exec(pending.path);
  return {
    request_id: pending.body.request_id,
    project_id: project ? decodeURIComponent(project[1]) : undefined,
    analysis_id: analysis ? decodeURIComponent(analysis[1]) : undefined,
  };
}

export class VideoLibraryController {
  constructor({request, root, storage = null, uuid = () => globalThis.crypto.randomUUID(),
    schedule = (fn, ms) => setTimeout(fn, ms), unschedule = id => clearTimeout(id), onChange = () => {},
    catalogFilters = () => null, onCatalog = () => {}, detailVisible = () => true}) {
    this.request = request; this.root = root; this.storage = storage; this.uuid = uuid;
    this.schedule = schedule; this.unschedule = unschedule; this.onChange = onChange; this.timer = null; this.closed = false;
    this.catalogFilters = catalogFilters; this.onCatalog = onCatalog; this.detailVisible = detailVisible;
    this.readEpoch = 0; this.detailEpoch = 0; this.ownerEpoch = 0; this.ownerLoad = null; this.writeReady = false;
    this.state = {catalog: null, detail: null, busy: false, message: '', pending: null, pendingInvalid: false, pendingLoading: false, owner_key: null, lastRead: null};
  }
  changed() { this.onChange(this.state); }
  enabled() { return this.writeReady && this.state.catalog?.availability?.enabled === true; }
  locked() { return this.state.busy || Boolean(this.state.pending) || this.state.pendingInvalid || this.state.pendingLoading; }
  setMessage(value) { this.state.message = value; this.changed(); }
  clearAnalysis() { this.state.analysis = null; this.changed(); }
  async useOwner(owner) {
    if (this.state.owner_key === owner && !this.state.pendingInvalid) return this.ownerLoad;
    const epoch = ++this.ownerEpoch;
    this.writeReady = false;
    this.state.owner_key = owner; this.state.detail = null; this.detailEpoch++;
    this.state.analysis = null;
    this.state.pending = null; this.state.pendingInvalid = false; this.state.pendingLoading = true;
    this.ownerLoad = (async () => {
      try {
        const raw = await this.storage?.getItem(pendingKey(owner));
        if (epoch !== this.ownerEpoch || this.closed) return;
        if (raw !== null && raw !== undefined) {
          const saved = pendingOperation(JSON.parse(raw));
          if (!saved || saved.owner_key !== owner) throw Error('invalid');
          this.state.pending = saved;
        }
      } catch {
        if (epoch === this.ownerEpoch && !this.closed) {
          this.state.pendingInvalid = true;
          this.state.message = '本浏览器保存的原请求无法读取。请先核对原实验并检查网站存储，当前不会创建新任务。';
        }
      } finally { if (epoch === this.ownerEpoch) this.state.pendingLoading = false; }
    })();
    return this.ownerLoad;
  }
  async setPending(operation, owner = this.state.owner_key) {
    if (!ownerKey(owner)) throw Error('请先刷新，取得当前账号的授权与身份');
    const epoch = this.ownerEpoch;
    const previous = this.state.pending?.owner_key === owner ? JSON.stringify(this.state.pending) : null;
    const save = async value => {
      try {
        if (this.storage?.compareAndSetItem) await this.storage.compareAndSetItem(pendingKey(owner), previous, value);
        else if (value === null) await this.storage?.removeItem(pendingKey(owner));
        else await this.storage?.setItem(pendingKey(owner), value);
      } catch (error) {
        if (error?.code === 'pending_conflict') {
          if (owner === this.state.owner_key && epoch === this.ownerEpoch) this.state.pendingInvalid = true;
          throw error;
        }
        throw Error('无法保存本次请求，请释放浏览器存储空间后再提交');
      }
    };
    if (operation) {
      const value = {schema: 'video.video-learning-pending.v1', owner_key: owner, ...structuredClone(operation)};
      await save(JSON.stringify(value));
      if (owner === this.state.owner_key && epoch === this.ownerEpoch && !this.closed) this.state.pending = value;
    } else {
      await save(null);
      if (owner === this.state.owner_key && epoch === this.ownerEpoch && !this.closed) this.state.pending = null;
    }
    return owner === this.state.owner_key && epoch === this.ownerEpoch && !this.closed;
  }
  poll() {
    if (this.timer !== null) this.unschedule(this.timer);
    this.timer = null;
    if (!this.closed && (Number(this.state.catalog?.active_count) > 0 || videoIsActive(this.state.detail) || rows(this.state.catalog?.projects).some(videoIsActive)
      || rows(this.state.catalog?.analyses).some(row => !['completed', 'failed', 'cancelled'].includes(row.state)) || this.state.pending)) {
      this.timer = this.schedule(() => { this.timer = null; return this.refresh({polling: true}); }, 5000);
    }
  }
  async refresh({polling = false} = {}) {
    const epoch = ++this.readEpoch;
    const filters = this.catalogFilters();
    const pending = this.state.pending;
    const path = videoCatalogPath(filters);
    try {
      const catalog = await this.request(videoCatalogPath(filters ? {...filters, ...pendingCatalogFilters(pending)} : null));
      if (epoch !== this.readEpoch || this.closed) return this.state.catalog;
      if (!ownerKey(catalog?.owner_key) || !text(catalog?.csrf_token)) throw Error('目录缺少当前账号的授权信息，请刷新核对');
      await this.useOwner(catalog.owner_key);
      if (epoch !== this.readEpoch || this.closed) return this.state.catalog;
      this.state.catalog = catalog; this.state.catalogPath = path; this.writeReady = !this.state.pendingInvalid;
      const detailId = this.state.detail?.id, detailEpoch = this.detailEpoch;
      if (detailId && this.detailVisible()) {
        const detail = await this.request(videoRequestPath(detailId));
        if (epoch !== this.readEpoch || this.closed) return this.state.catalog;
        if (detailEpoch === this.detailEpoch && this.state.detail?.id === detailId) this.state.detail = detail;
      }
      let lookup = catalog.lookup;
      if (catalog.pagination && this.state.pending && pending !== this.state.pending) {
        const recovery = await this.request(videoCatalogPath({view: filters?.view ?? 'projects', limit: 1,
          ...pendingCatalogFilters(this.state.pending)}));
        if (epoch !== this.readEpoch || this.closed) return this.state.catalog;
        if (recovery.owner_key === this.state.owner_key) lookup = recovery.lookup;
      }
      const recovered = await this.reconcilePending(lookup);
      if (epoch !== this.readEpoch || this.closed) return this.state.catalog;
      if (recovered && !Array.isArray(recovered.experiments)) {
        const detailEpoch = this.detailEpoch, owner = this.state.owner_key;
        const detail = await this.request(videoRequestPath(recovered.id));
        if (epoch === this.readEpoch && detailEpoch === this.detailEpoch && owner === this.state.owner_key) this.state.detail = detail;
      }
      this.state.lastRead = new Date();
      if (!this.state.pending && !this.state.pendingInvalid) this.state.message = '';
      this.changed();
      await this.onCatalog(catalog, () => epoch === this.readEpoch && !this.closed, polling);
      if (epoch !== this.readEpoch || this.closed) return this.state.catalog;
      this.poll();
      return this.state.catalog;
    } catch (error) {
      if (epoch !== this.readEpoch || this.closed) return this.state.catalog;
      this.writeReady = false; if (this.state.catalog) this.state.catalog = {...this.state.catalog, csrf_token: ''};
      this.state.message = errorMessage(error);
    }
    this.changed(); this.poll(); return this.state.catalog;
  }
  async reconcilePending(lookup) {
    if (this.state.busy) return;
    const pending = this.state.pending, requestId = pending?.body?.request_id;
    if (pending?.path === VIDEO_API + 'references') {
      const reference = lookup?.reference;
      if (reference && requestId && (reference.request_id === requestId || lookup.request_id === requestId)) {
        const next = structuredClone(pending.continuation);
        if (next.path === VIDEO_API + 'references/pending/analyses') {
          next.path = VIDEO_API + 'references/' + encodeURIComponent(videoId(reference.id)) + '/analyses';
        } else next.body.reference_ids = [videoId(reference.id)];
        await this.setPending(next);
      }
      return;
    }
    const projects = [lookup?.project, ...rows(this.state.catalog?.projects), this.state.detail].filter(Boolean);
    if (pending && !requestId) {
      const match = /^api\/video-lab\/projects\/([^/]+)\/(stop|adopt)$/.exec(pending.path);
      const project = match && projects.find(row => row.id === decodeURIComponent(match[1]));
      if (project && (match[2] === 'stop' && !videoIsActive(project)
        || match[2] === 'adopt' && project.adopted_candidate_id === pending.body.candidate_id)) await this.setPending(null);
      if (match) return;
    }
    if (/^api\/video-lab\/references\/[^/]+\/analyses/.test(pending?.path ?? '')) {
      const found = [lookup?.analysis, ...rows(this.state.catalog?.analyses)].filter(Boolean).find(row => requestId
        ? row.request_id === requestId || row === lookup?.analysis && lookup.request_id === requestId
        : pending.path.endsWith('/' + row.id + '/stop') && ['completed', 'failed', 'cancelled'].includes(row.state));
      if (found) {
        if (await this.setPending(null)) this.state.analysis = found;
        return;
      }
    }
    if (!requestId) return;
    const found = projects.find(project => project.request_id === requestId || project.latest_experiment_request_id === requestId
      || project === lookup?.project && (lookup.request_id === requestId || lookup.experiment?.request_id === requestId)
      || rows(project.experiments).some(experiment => experiment.request_id === requestId));
    if (found) {
      const owner = this.state.owner_key, epoch = this.ownerEpoch;
      await this.setPending(null);
      if (owner !== this.state.owner_key || epoch !== this.ownerEpoch || this.closed) return;
      if (!this.state.detail) this.state.detail = found; return found;
    }
  }
  async open(projectId) {
    const epoch = ++this.detailEpoch, owner = this.state.owner_key;
    try {
      const detail = await this.request(videoRequestPath(projectId));
      if (epoch !== this.detailEpoch || owner !== this.state.owner_key || this.closed) return null;
      this.state.detail = detail; this.state.message = '';
    } catch (error) { if (epoch === this.detailEpoch) this.state.message = errorMessage(error); }
    this.changed(); this.poll(); return this.state.detail;
  }
  async send(path, body, continuation) {
    if (!this.writeReady || this.locked()) return false;
    this.state.busy = true; this.changed();
    let saved;
    try { saved = await this.setPending({path, body, ...(continuation ? {continuation} : {})}); }
    finally { this.state.busy = false; this.changed(); }
    return saved && this.writeReady ? this.replayPending() : false;
  }
  async replayPending() {
    if (!this.writeReady || this.state.busy || !this.state.pending || this.state.pending.owner_key !== this.state.owner_key) return false;
    let operation = structuredClone(this.state.pending);
    const epoch = this.ownerEpoch, current = () => epoch === this.ownerEpoch && operation.owner_key === this.state.owner_key && !this.closed;
    this.state.busy = true; this.state.message = ''; this.changed();
    try {
      let result = await this.request(operation.path, {method: 'POST', body: JSON.stringify(operation.body)});
      if (!current()) return false;
      if (operation.path === VIDEO_API + 'references') {
        const referenceId = result?.reference?.id ?? result?.reference_id ?? result?.id;
        videoId(referenceId);
        const next = structuredClone(operation.continuation);
        if (next.path === VIDEO_API + 'references/pending/analyses') next.path = VIDEO_API + 'references/' + encodeURIComponent(referenceId) + '/analyses';
        else next.body.reference_ids = [referenceId];
        if (!await this.setPending(next, operation.owner_key) || !current() || !this.writeReady) return false;
        operation = structuredClone(this.state.pending);
        this.changed();
        result = await this.request(operation.path, {method: 'POST', body: JSON.stringify(operation.body)});
        if (!current()) return false;
      }
      if (/^api\/video-lab\/references\/[^/]+\/analyses/.test(operation.path)) {
        await this.setPending(null, operation.owner_key);
        if (current()) { this.state.analysis = result; void this.refresh(); }
        return true;
      }
      const projectId = result?.project?.id ?? result?.project_id ?? result?.id;
      videoId(projectId);
      await this.setPending(null, operation.owner_key);
      if (!current()) return false;
      const detailEpoch = ++this.detailEpoch;
      const detail = result?.project ?? (Array.isArray(result?.experiments) ? result : await this.request(videoRequestPath(projectId)));
      if (!current() || detailEpoch !== this.detailEpoch) return false;
      this.state.detail = detail;
      return true;
    } catch (error) {
      if (!current()) return false;
      // Only definitive client rejection clears the immutable paid-operation key.
      if (Number.isInteger(error?.status) && error.status >= 400 && error.status < 500 && error.status !== 408) await this.setPending(null, operation.owner_key);
      if (!current()) return false;
      this.state.message = errorMessage(error) + (this.state.pending ? ' 原请求已保留，请核对或重送，勿重新提交。' : '');
      return false;
    } finally {
      this.state.busy = false; this.changed(); this.poll();
    }
  }
  async start(fields, file) {
    if (!this.enabled() || this.locked()) return false;
    // Validate the inexpensive form before uploading any pixels.
    const project = buildVideoProject(fields, ['reference-validation'], this.uuid());
    if (fields.reference_id) {
      project.reference_ids = [videoId(fields.reference_id)];
      return this.send(VIDEO_API + 'projects', project);
    }
    if ((fields.reference_source ?? fields.source_type) === REMOTE_VIDEO_SOURCE || !fields.reference_source && fields.source_url) {
      const body = remoteReferenceBody(fields, this.uuid());
      project.reference_ids = [];
      return this.send(VIDEO_API + 'references', body, {path: VIDEO_API + 'projects', body: project});
    }
    const owner = this.state.owner_key, epoch = this.ownerEpoch;
    this.state.busy = true; this.state.message = '正在保存参考视频…'; this.changed();
    let body;
    try { body = await referenceBody(file, this.uuid()); }
    catch (error) { this.state.message = errorMessage(error); return false; }
    finally { this.state.busy = false; this.changed(); }
    if (owner !== this.state.owner_key || epoch !== this.ownerEpoch || !this.enabled()) { this.setMessage('当前登录身份或授权已变化，请刷新后重新提交'); return false; }
    project.reference_ids = [];
    return this.send(VIDEO_API + 'references', body, {path: VIDEO_API + 'projects', body: project});
  }
  async analyze(fields, file) {
    if (!this.enabled() || this.locked()) return false;
    this.clearAnalysis();
    const goal = text(fields.goal).trim() || '识别适合学习的画面技法、运动机制与节奏片段。';
    const minutes = Number(fields.analysis_minutes ?? 60);
    if (goal.length > 8000 || !Number.isInteger(minutes) || minutes < 1 || minutes > 60) throw Error('分析预算应为 1–60 分钟，目标不超过 8000 字');
    const body = {request_id: this.uuid(), goal, max_seconds: minutes * 60};
    if (fields.analysis_mode === 'incremental') {
      if (!fields.reference_id) throw Error('增量分析需要已保存的原片');
      body.mode = 'incremental';
    }
    if (fields.reference_id) return this.send(VIDEO_API + 'references/' + encodeURIComponent(videoId(fields.reference_id)) + '/analyses', body);
    if ((fields.reference_source ?? fields.source_type) === REMOTE_VIDEO_SOURCE || !fields.reference_source && fields.source_url) {
      return this.send(VIDEO_API + 'references', remoteReferenceBody(fields, this.uuid()),
        {path: VIDEO_API + 'references/pending/analyses', body});
    }
    const owner = this.state.owner_key, epoch = this.ownerEpoch;
    this.state.busy = true; this.changed();
    let upload;
    try { upload = await referenceBody(file, this.uuid()); }
    finally { this.state.busy = false; this.changed(); }
    if (owner !== this.state.owner_key || epoch !== this.ownerEpoch) return false;
    return this.send(VIDEO_API + 'references', upload, {path: VIDEO_API + 'references/pending/analyses', body});
  }
  async stopAnalysis(analysis) {
    if (this.locked() || !analysis?.id || !analysis.reference_id) return false;
    return this.send(VIDEO_API + 'references/' + encodeURIComponent(videoId(analysis.reference_id)) + '/analyses/'
      + encodeURIComponent(videoId(analysis.id)) + '/stop', {});
  }
  async experiment(fields) {
    const detail = this.state.detail;
    if (!detail?.id || !this.enabled() || this.locked() || videoIsActive(detail)) return false;
    if (fields.mode === 'transfer') {
      const approved = videoCandidates(detail).find(row => row.id === fields.base_candidate_id);
      if ((fields.approved_project_id && fields.approved_project_id !== detail.id) || !videoCanTransfer(approved, detail, this.root)) {
        this.setMessage('请选择同项目中已实际出片并形成方法的复现作品。'); return false;
      }
    }
    const base = videoDefaultCandidate(detail, fields.base_candidate_id);
    if ((fields.mode ?? 'continue') === 'continue'
      && (!videoMediaUrl(base, detail, this.root) || (base?.role ?? base?.work_kind) === 'transfer')) {
      this.setMessage('请先选择一份已实际生成视频的复现作品。只有源码时，可以技术重试或从零重做。'); return false;
    }
    return this.send(videoRequestPath(detail.id, 'experiments'), buildVideoExperiment(fields, this.uuid()));
  }
  async stop() {
    if (!this.state.detail?.id || this.locked() || !videoIsActive(this.state.detail)) return false;
    return this.send(videoRequestPath(this.state.detail.id, 'stop'), {});
  }
  async adopt(candidateId) {
    if (!this.state.detail?.id || this.locked() || videoIsActive(this.state.detail)) return false;
    videoId(candidateId);
    const candidate = videoCandidates(this.state.detail).find(row => row.id === candidateId);
    if (!candidate || !videoMediaUrl(candidate, this.state.detail, this.root)
      || (candidate.role ?? candidate.work_kind) === 'transfer') return false;
    return this.send(videoRequestPath(this.state.detail.id, 'adopt'), {candidate_id: candidateId});
  }
  destroy() { this.closed = true; if (this.timer !== null) this.unschedule(this.timer); this.timer = null; }
}

function el(doc, tag, className = '', content = null) {
  const result = doc.createElement(tag); if (className) result.className = className;
  if (content !== null) result.textContent = String(content); return result;
}
function button(doc, label, handler, {className = 'button secondary', disabled = false} = {}) {
  const result = el(doc, 'button', className, label); result.type = 'button'; result.disabled = disabled;
  result.addEventListener('click', handler); return result;
}
function externalArtifactLink(doc, label, value, root, download = false) {
  const url = videoAssetUrl(value, root); if (!url) return null;
  const link = el(doc, 'a', 'button secondary', label); link.href = url;
  if (download) link.download = ''; else { link.target = '_blank'; link.rel = 'noopener'; }
  return link;
}
function candidateArtifact(candidate, kind, projectId) {
  const direct = candidate?.[kind + '_url'];
  if (direct) return direct;
  const row = candidate?.artifacts?.[kind];
  if (typeof row === 'string') return videoArtifactPath(projectId, row);
  if (row?.url) return row.url;
  if (row?.id) return videoArtifactPath(projectId, row.id);
  const id = candidate?.[kind + '_artifact_id'];
  return id ? videoArtifactPath(projectId, id) : null;
}
export function videoMediaUrl(candidate, project, root) {
  return videoAssetUrl(candidateArtifact(candidate, 'media', project?.id)
    ?? candidate?.media_url, root);
}
export function videoCanTransfer(candidate, project, root) {
  return Boolean(candidate && ['rendered', 'reviewed'].includes(candidate.status)
    && (candidate.role ?? candidate.work_kind) !== 'transfer' && videoMediaUrl(candidate, project, root)
    && candidate.method && typeof candidate.method === 'object' && !Array.isArray(candidate.method) && Object.keys(candidate.method).length > 0);
}
function referenceUrl(reference, root) {
  if (isRemoteReference(reference)) return null;
  return videoAssetUrl(reference?.media_url ?? reference?.image_url ?? reference?.url
    ?? (reference?.id ? VIDEO_API + 'references/' + encodeURIComponent(videoId(reference.id)) + '/media' : null), root);
}
const viewKey = (...parts) => JSON.stringify(parts);
const stateKey = (node, key) => { node.setAttribute('data-video-view-key', key); return node; };
function videoFigure(doc, title, url, note, root, segment = null, key = null) {
  const figure = el(doc, 'figure', 'video-figure'), caption = el(doc, 'figcaption', '', title), well = el(doc, 'div', 'video-image-well');
  if (url) {
    const player = el(doc, 'video'); player.src = url; player.controls = true; player.preload = 'metadata'; player.playsInline = true;
    if (key) stateKey(player, key);
    player.setAttribute('aria-label', title);
    if (segment) {
      player.addEventListener('loadedmetadata', () => { player.currentTime = segment.start; });
      player.addEventListener('timeupdate', () => {
        if (player.currentTime >= segment.end) player.pause();
      });
      player.addEventListener('play', () => { if (player.currentTime >= segment.end || player.currentTime < segment.start) player.currentTime = segment.start; });
    }
    well.append(player); const open = externalArtifactLink(doc, '打开完整媒体', url, root); if (open) caption.append(open);
  } else well.append(el(doc, 'p', '', '视频尚未生成。完成后会展示实际渲染的完整片段。'));
  figure.append(caption, well); if (note) figure.append(el(doc, 'footer', '', note)); return figure;
}
function comparisonControls(doc, referenceFigure, outputFigure, segment, key = null) {
  const reference = referenceFigure.querySelector('video'), output = outputFigure.querySelector('video');
  if (!reference || !output || !segment || !(segment.end > segment.start)) return null;
  const group = el(doc, 'div', 'video-comparison-controls'), status = el(doc, 'span', 'small muted', '以片段起点对齐；可分别播放原音轨。');
  const timeline = el(doc, 'input'); timeline.type = 'range'; timeline.min = '0'; timeline.max = String(segment.end - segment.start); timeline.step = String(1/24); timeline.value = '0'; timeline.setAttribute('aria-label', '共同片段时间');
  if (key) stateKey(timeline, key);
  const pause = () => { reference.pause(); output.pause(); };
  const seek = seconds => { reference.currentTime = segment.start + seconds; output.currentTime = seconds; timeline.value = String(seconds); };
  const play = button(doc, '同时播放画面对照', async () => {
    pause(); seek(Number(timeline.value) >= segment.end - segment.start - .05 ? 0 : Number(timeline.value));
    reference.muted = true; output.muted = true;
    try { await Promise.all([reference.play(), output.play()]); }
    catch { pause(); status.textContent = '请等待视频加载，或使用各自播放器查看。'; }
  });
  timeline.addEventListener('input', () => { pause(); seek(Number(timeline.value)); });
  output.addEventListener('timeupdate', () => {
    if (output.paused) return;
    const time = Math.min(segment.end - segment.start, output.currentTime); timeline.value = String(time);
    if (Math.abs(reference.currentTime - segment.start - time) > .2) reference.currentTime = segment.start + time;
    if (time >= segment.end - segment.start - .03) pause();
  });
  output.addEventListener('ended', pause);
  group.append(play, button(doc, '暂停对照', pause), timeline, status); return group;
}
function jsonSection(doc, title, value, open = false, key = null) {
  const section = el(doc, 'details', 'technical-details'); section.open = open;
  if (key) stateKey(section, key);
  section.append(el(doc, 'summary', '', title), el(doc, 'pre', 'video-json', JSON.stringify(value, null, 2))); return section;
}
function reviewPanel(doc, review, key = null, admission = null) {
  const panel = el(doc, 'section', 'panel'); panel.append(el(doc, 'h3', '', '独立比较与剩余问题'));
  if (Number.isInteger(admission?.minimum_score)) {
    const notices = {
      eligible: '已达 WikiSkill 入库线，可纳入下一次发布。',
      below_threshold: '待优化 · WikiSkill 入库线为 ' + admission.minimum_score + ' 分。',
      unreviewed: '完成评审后可检查 WikiSkill 入库资格。',
      invalid_review: '当前评分缺少可核对的评审记录，入库资格待确认。',
    };
    if (Object.hasOwn(notices, admission.status)) {
      panel.append(el(doc, 'p', 'small muted', notices[admission.status]));
    }
  }
  if (!review) { panel.append(el(doc, 'p', 'muted', '尚无评审结果。视频存在不代表效果已达标。')); return panel; }
  const summary = text(review.summary) || text(review.verdict) || text(review.conclusion);
  if (summary) panel.append(el(doc, 'p', '', summary));
  if (Number.isFinite(review.score)) panel.append(el(doc, 'p', 'small muted', '模型对照评分：' + review.score + ' / 100；不代替开发者验收。'));
  for (const [key, label] of [['strengths', '实际观察到的进展'], ['issues', '仍需改善'], ['limitations', '尚未验证']]) {
    const items = rows(review[key]); if (!items.length) continue;
    panel.append(el(doc, 'h4', '', label)); const list = el(doc, 'ul');
    for (const item of items) list.append(el(doc, 'li', '', typeof item === 'string' ? item : text(item.description) || text(item.issue) || JSON.stringify(item)));
    panel.append(list);
  }
  const aesthetics = renderAestheticReview(doc, review.aesthetics);
  if (aesthetics) panel.append(key ? stateKey(aesthetics, viewKey(key, 'aesthetics')) : aesthetics);
  panel.append(jsonSection(doc, '查看完整评审记录', review, false, key)); return panel;
}
export function renderVideoCard(doc, project, {root, onOpen, filmTitle}) {
  const article = el(doc, 'article', 'effect-card video-card'), candidate = videoDefaultCandidate(project), url = videoAssetUrl(candidateArtifact(candidate, 'poster', project.id) ?? project.poster_url ?? project.preview_url, root);
  if (url) { const image = el(doc, 'img', 'video-card-image'); image.src = url; image.alt = text(project.title); image.loading = 'lazy'; article.append(image); }
  else article.append(el(doc, 'div', 'video-card-placeholder', '▧'));
  const body = el(doc, 'div', 'card-body'); body.append(button(doc, project.title || '未命名学习项目', () => onOpen(project.id), {className: 'effect-title'}));
  const segment = [filmTitle, browseClip(project)].filter(Boolean).join(' · ');
  if (segment) body.append(el(doc, 'p', 'small muted', segment));
  body.append(el(doc, 'p', 'card-goal', project.goal), el(doc, 'span', 'badge', videoState(videoProjectState(project))));
  if (project.adopted_candidate_id) body.append(el(doc, 'span', 'badge', '已选默认作品'));
  body.append(el(doc, 'div', 'card-meta', (project.experiments_count ?? rows(project.experiments).length) + ' 次实验'
    + (videoCandidates(project).length ? ' · ' + videoCandidates(project).length + ' 份作品' : ''))); article.append(body); return article;
}
const analysisCandidates = analysis => rows(analysis?.candidates ?? analysis?.candidate_segments);
const analysisCandidateCount = analysis => analysis.candidate_count ?? analysisCandidates(analysis).length;
const analysisLabel = analysis => analysis.mode === 'incremental' ? '增量分析' : '全片分析';
const analysisCreatedAt = analysis => typeof analysis?.created_at === 'number' && Number.isFinite(analysis.created_at)
  ? analysis.created_at : -Infinity;
export function groupVideoAnalyses(analyses) {
  const groups = new Map();
  for (const [index, analysis] of rows(analyses).entries()) {
    if (!analysis || typeof analysis !== 'object') continue;
    const referenceId = text(analysis.reference_id).trim() ? analysis.reference_id : null;
    // A missing reference cannot establish that two attempts concern the same video.
    const key = referenceId === null ? viewKey('unknown-reference', index) : viewKey('reference', referenceId);
    if (!groups.has(key)) groups.set(key, {reference_id: referenceId, entries: []});
    groups.get(key).entries.push({analysis, index});
  }
  const newestFirst = (a, b) => {
    const first = analysisCreatedAt(a.analysis), second = analysisCreatedAt(b.analysis);
    return first === second ? a.index - b.index : first > second ? -1 : 1;
  };
  return [...groups.values()].map(group => {
    group.entries.sort(newestFirst);
    return {...group, latest: group.entries[0]};
  }).sort((a, b) => newestFirst(a.latest, b.latest)).map(group => ({reference_id: group.reference_id,
    latest: group.latest.analysis, history: group.entries.map(entry => entry.analysis)}));
}
const analysisDate = analysis => Number.isFinite(analysisCreatedAt(analysis))
  ? new Date(analysis.created_at * 1000).toLocaleString() : '创建时间未记录';
const analysisHistoryKey = analysis => text(analysis.reference_id).trim()
  ? viewKey('analysis-history', 'reference', analysis.reference_id)
  : viewKey('analysis-history', 'unknown-reference', analysis.id);
const analysisIsActive = analysis => analysis && !['completed', 'failed', 'cancelled'].includes(analysis.state);
function analysisState(analysis) {
  return ({queued: '等待分析', running: '正在分析', observing_reference: '正在补充参考画面', stopping: '正在停止分析', failed: '分析失败',
    cancelled: '分析已停止', submission_unknown: '提交结果待核对'})[analysis.state]
    ?? (analysis.state === 'completed' ? analysisCandidateCount(analysis) ? '待选学习片段' : '分析已结束' : videoState(analysis.state));
}

const VIDEO_BROWSE_PAGE_SIZE = {films: 15, samples: 12};
const VIDEO_REFERENCE_PAGE_SIZE = 12;
const browseText = value => text(value).trim().toLocaleLowerCase();
const browseTime = value => typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
const browseDuration = seconds => {
  const [integer, decimal] = seconds.toFixed(3).split('.');
  const whole = Number(integer);
  const minutes = Math.floor(whole / 60);
  const remainder = String(whole % 60).padStart(2, '0');
  const fraction = decimal?.replace(/0+$/, '');
  return minutes + ':' + remainder + (fraction ? '.' + fraction : '');
};
function browseClip(project) {
  const frozen = rows(project.experiments)[0]?.frozen;
  const start = browseTime(project.start_seconds ?? frozen?.start_seconds);
  const end = browseTime(project.end_seconds ?? frozen?.end_seconds);
  return start !== null && end !== null && end > start ? browseDuration(start) + '–' + browseDuration(end) : '';
}

function videoBrowseIndex(catalog, analyses, root) {
  const byReference = new Map(), films = new Map(), samples = [];
  const getFilm = key => {
    if (!films.has(key)) films.set(key, {key, references: [], projects: [], analyses: [], updated: -1});
    return films.get(key);
  };
  for (const reference of rows(catalog?.references)) {
    const identity = isRemoteReference(reference) && text(reference.source_id).trim();
    const hash = text(reference.sha256);
    const key = identity ? viewKey('remote', identity) : /^[a-f0-9]{64}$/.test(hash)
      ? viewKey('upload', hash) : viewKey('reference', reference.id);
    const film = getFilm(key);
    film.references.push(reference);
    film.updated = Math.max(film.updated, browseTime(reference.created_at) ?? -1);
    byReference.set(reference.id, film);
  }
  for (const group of analyses) {
    const key = group.reference_id ? viewKey('reference', group.reference_id) : viewKey('analysis', group.latest.id);
    const film = byReference.get(group.reference_id) ?? getFilm(key);
    film.analyses.push(group);
    film.updated = Math.max(film.updated, analysisCreatedAt(group.latest));
  }
  for (const project of rows(catalog?.projects)) {
    const refId = rows(project.reference_ids)[0] ?? rows(project.references)[0]?.id;
    const film = byReference.get(refId) ?? getFilm(refId ? viewKey('reference', refId) : viewKey('project', project.id));
    const hasSample = Boolean(videoAssetUrl(project.preview_url ?? project.poster_url, root)
      || videoMediaUrl(videoDefaultCandidate(project), project, root));
    film.projects.push({project, hasSample});
    film.updated = Math.max(film.updated, browseTime(project.created_at) ?? -1);
    if (hasSample) samples.push({project, film});
  }
  for (const film of films.values()) {
    film.title = film.references[0]?.file_name || film.references[0]?.source_id
      || film.projects[0]?.project.title || film.analyses[0]?.latest.title || '未命名原片';
    film.sourceUrl = film.references.map(reference => sourcePageUrl(reference.source_url)).find(Boolean)
      ?? film.references.filter(reference => !isRemoteReference(reference))
        .map(reference => videoAssetUrl(reference.media_url ?? reference.url, root)).find(Boolean);
    film.previewUrl = film.references.map(reference => videoAssetUrl(reference.original_frame_url, root)).find(Boolean);
    const description = film.references.find(reference => reference.description_source === 'source' && text(reference.description).trim())
      ?? film.references.find(reference => text(reference.description).trim());
    film.description = text(description?.description).trim();
    film.descriptionSource = description?.description_source;
    film.projects.sort((a, b) => (browseTime(a.project.start_seconds) ?? Infinity) - (browseTime(b.project.start_seconds) ?? Infinity));
  }
  const filmRows = [...films.values()];
  if (!catalog?.pagination) filmRows.sort((a, b) => b.updated - a.updated);
  return {films: filmRows, samples};
}

function videoPageControls(doc, pagination, name, onPage) {
  if (!pagination || pagination.total <= pagination.limit) return null;
  const {total, limit, offset} = pagination;
  const nav = el(doc, 'nav', 'video-pagination');
  nav.setAttribute('aria-label', name);
  const prev = button(doc, '上一页', () => onPage(Math.max(0, offset - limit)), {className: 'button secondary'});
  prev.disabled = offset === 0;
  const next = button(doc, '下一页', () => onPage(offset + limit), {className: 'button secondary'});
  next.disabled = offset + limit >= total;
  nav.append(prev, el(doc, 'span', 'small muted', '第 ' + (Math.floor(offset / limit) + 1) + ' / ' + Math.ceil(total / limit) + ' 页'), next);
  return nav;
}

function renderVideoFilmRow(doc, film, {open, onToggle, onProject, onAnalysis, bodyId, pages, onPage}) {
  const row = el(doc, 'article', 'video-film-row');
  const summaryRef = film.references[0];
  const sampleCount = summaryRef?.sample_count ?? film.projects.filter(entry => entry.hasSample).length;
  const projectCount = summaryRef?.project_count ?? film.projects.length;
  const analysisCount = summaryRef?.analysis_count ?? film.analyses.reduce((count, group) => count + group.history.length, 0);
  const duration = browseTime(film.references[0]?.duration_seconds);
  const meta = [duration !== null ? browseDuration(duration) : '',
    pages && summaryRef?.sample_count === undefined ? projectCount + ' 个项目' : sampleCount + ' 支样片',
    (!pages || summaryRef?.sample_count !== undefined) && projectCount > sampleCount ? (projectCount - sampleCount) + ' 个无样片项目' : '',
    analysisCount ? analysisCount + ' 次分析' : ''].filter(Boolean);
  const summary = el(doc, 'div', 'video-film-header');
  const placeholder = () => {
    const frame = el(doc, 'span', 'video-film-preview', '▷');
    frame.setAttribute('aria-hidden', 'true');
    return frame;
  };
  if (film.previewUrl) {
    const image = el(doc, 'img', 'video-film-preview');
    image.src = film.previewUrl; image.alt = ''; image.loading = 'lazy'; image.decoding = 'async';
    image.addEventListener('error', () => image.replaceWith(placeholder()), {once: true});
    summary.append(image);
  } else {
    summary.append(placeholder());
  }
  const intro = el(doc, 'span', 'video-film-summary');
  const title = el(doc, film.sourceUrl ? 'a' : 'strong', 'video-film-name', film.title);
  if (film.sourceUrl) {
    title.href = film.sourceUrl;
    title.target = '_blank';
    title.rel = 'noopener noreferrer';
    title.setAttribute('aria-description', '打开原视频（新标签页）');
  }
  intro.append(title);
  if (film.description) {
    const description = (film.descriptionSource === 'analysis' ? '分析摘要 · ' : '') + film.description;
    intro.append(el(doc, 'span', 'video-film-description', description));
  }
  const body = el(doc, 'div', 'video-film-contents');
  body.id = bodyId;
  const toggle = button(doc, '', () => {
    setExpanded(body.hidden);
    return onToggle(!body.hidden);
  }, {className: 'button secondary video-film-toggle'});
  toggle.setAttribute('aria-controls', bodyId);
  function setExpanded(expanded) {
    body.hidden = !expanded;
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.textContent = expanded ? '收起片段' : '查看片段';
  }
  setExpanded(open);
  const actions = el(doc, 'div', 'video-film-actions');
  actions.append(el(doc, 'span', 'video-film-meta', meta.join(' · ')), toggle);
  summary.append(intro, actions);
  row.append(summary);
  if (film.projects.length) {
    const projects = el(doc, 'ul', 'video-film-projects');
    for (const {project} of film.projects) {
      const item = el(doc, 'li', 'video-film-project');
      const clip = browseClip(project);
      if (clip) item.append(el(doc, 'span', 'small muted', clip));
      item.append(button(doc, project.title || '未命名学习项目', () => onProject(project.id), {className: 'effect-title'}),
        el(doc, 'span', 'badge', videoState(videoProjectState(project))));
      projects.append(item);
    }
    body.append(projects);
  }
  const projectsPage = videoPageControls(doc, pages?.projects?.pagination, '片段项目分页', offset => onPage('projects', offset));
  if (projectsPage) body.append(projectsPage);
  for (const group of film.analyses) {
    const analysis = group.latest;
    const reference = film.references.find(ref => ref.id === group.reference_id);
    body.append(renderVideoAnalysisCard(doc, analysis, {history: group.history, reference, onOpen: onAnalysis}));
  }
  const analysesPage = videoPageControls(doc, pages?.analyses?.pagination, '参考分析分页', offset => onPage('analyses', offset));
  if (analysesPage) body.append(analysesPage);
  if (!film.projects.length && !film.analyses.length) {
    const loading = pages && (projectCount > 0 && !pages.projects || analysisCount > 0 && !pages.analyses);
    body.append(el(doc, 'p', 'small muted', loading ? '正在读取学习项目和分析…' : '已登记参考视频，尚无学习项目或分析。'));
  }
  row.append(body);
  return row;
}
export function renderVideoAnalysisCard(doc, analysis, {reference = null, history = [analysis], onOpen = () => {}} = {}) {
  const article = el(doc, 'article', 'effect-card video-card video-analysis-card');
  article.setAttribute('data-analysis-id', analysis.id);
  if (text(analysis.reference_id).trim()) article.setAttribute('data-reference-id', analysis.reference_id);
  const image = el(doc, 'div', 'video-card-placeholder');
  image.append(el(doc, 'span', '', '▷'), el(doc, 'small', '', analysisLabel(analysis))); article.append(image);
  const body = el(doc, 'div', 'card-body');
  body.append(button(doc, reference?.file_name || '参考视频分析', () => onOpen(analysis.id), {className: 'effect-title'}),
    el(doc, 'p', 'card-goal', text(analysis.goal).slice(0, 160) || '分析参考视频中的可学习效果片段。'),
    el(doc, 'span', 'badge', analysisState(analysis)));
  const count = analysisCandidateCount(analysis);
  if (analysis.error) body.append(el(doc, 'p', 'small muted', '分析执行信息：' + (analysis.error.code ?? analysis.error)));
  body.append(el(doc, 'div', 'card-meta', history.length + ' 次分析 · ' + analysisLabel(analysis) + ' · '
    + (count ? count + ' 个候选片段' : analysis.state === 'completed' ? '本次无候选片段' : '候选片段尚未生成')),
    button(doc, '查看分析与候选', () => onOpen(analysis.id)));
  article.append(body); return article;
}
function motionDetails(doc, parent, label, report) {
  if (!report) return;
  const panel = el(doc, 'details', 'technical-details');
  panel.append(el(doc, 'summary', '', label + ' · 运动与节奏'));
  const line = value => panel.append(el(doc, 'p', 'small muted', value));
  const seconds = value => Number(value).toFixed(2) + ' 秒';
  if (report.status === 'sampled') {
    line('仅比较已抽取的画面。时间为原片时间，区间内的运动和声音未验证。');
    for (const pair of rows(report.pairs)) {
      const [x, y] = rows(pair.focus);
      const focus = Number.isFinite(x) && Number.isFinite(y)
        ? '，变化中心位于画面宽 ' + Math.round(x*100) + '%、高 ' + Math.round(y*100) + '% 处' : '';
      line(seconds(pair.start_seconds) + ' 至 ' + seconds(pair.end_seconds)
        + ' · 差异强度 ' + Number(pair.energy).toFixed(4) + focus + '，变化区域 ' + pair.regions + ' 个');
    }
  } else if (report.status === 'measured') {
    const coord = report.coordination || {};
    line('从 ' + seconds(report.start_seconds) + ' 起分析 ' + seconds(report.duration_seconds)
      + '，下列时间相对片段起点。多区域同时变化 ' + seconds(coord.simultaneous_seconds)
      + '，靠近 ' + coord.converging_frames + ' 帧，分离 ' + coord.separating_frames + ' 帧。');
    const phases = {hold:'停顿', build:'增强', release:'减弱', sustain:'持续'};
    line('节奏变化　' + rows(report.curve).map(p => seconds(p.t) + ' ' + (phases[p.phase] || '变化')).join(' · '));
    const events = {onset:'启动', hold:'停顿', abrupt_change:'画面急变', multiple_regions:'多区域运动',
      possible_overlap:'可能重叠', focus_shift:'重心转移', direction_reversal:'运动反向'};
    if (rows(report.events).length) line('复核时点　' + report.events.map(e => seconds(e.t)
      + ' ' + (events[e.kind] || '变化')).join(' · '));
    const audio = report.audio_sync || {};
    if (audio.status === 'measured') {
      line('声音起点 ' + audio.onsets + ' 处，其中 ' + audio.aligned
        + ' 处附近有画面变化峰值。正值表示声音较晚，负值表示声音较早。');
      for (const match of rows(audio.matches)) line('声音 ' + seconds(match.audio)
        + (Number.isFinite(match.visual) ? ' · 画面 ' + seconds(match.visual)
          + ' · ' + match.audio_minus_visual_ms + ' 毫秒' : ' · 附近无可配对的画面变化'));
    } else line(({silent:'未检测到明显声音。', no_audio:'没有音轨。', not_requested:'未分析音轨。'})[audio.status]
      || '音频证据不足。');
    for (const note of rows(report.limitations)) line(note);
  } else line('没有足够的可测画面。');
  parent.append(panel);
}

export function renderVideoAnalysisDetail(doc, analysis, {root, reference = null, locked = false,
  history = [analysis], historyPage = null, onHistoryPage = () => {}, onSelectAnalysis = () => {},
  onBack = () => {}, onStop = () => {}, onConfigure = null, onChoose = () => {}, backLabel = '返回视频学习库'} = {}) {
  reference = analysis.reference_observation ?? reference;
  const fragment = doc.createDocumentFragment(), header = el(doc, 'div', 'detail-heading'), intro = el(doc, 'div');
  intro.append(el(doc, 'p', 'eyebrow', '参考视频分析'), el(doc, 'h1', '', reference?.file_name || '参考视频分析'),
    el(doc, 'p', 'muted', analysis.goal)); header.append(intro);
  fragment.append(button(doc, backLabel, onBack), header);
  motionDetails(doc, fragment, '参考分析', analysis.motion_evidence);
  const attempts = stateKey(el(doc, 'details', 'technical-details video-analysis-history'), analysisHistoryKey(analysis));
  attempts.append(el(doc, 'summary', '', '分析历史（' + (historyPage?.total ?? history.length) + ' 次）'));
  const historyList = el(doc, 'ol', 'video-history');
  for (const [index, attempt] of history.entries()) {
    const item = el(doc, 'li'), content = el(doc, 'div');
    content.append(el(doc, 'strong', '', (index === 0 && !historyPage?.offset ? '最新分析' : '历史分析') + ' · '
      + analysisLabel(attempt) + ' · ' + analysisState(attempt)),
      el(doc, 'p', 'small muted', analysisDate(attempt)), el(doc, 'p', 'small muted', text(attempt.goal).slice(0, 160)));
    if (attempt.error) content.append(el(doc, 'p', 'small muted', '分析执行信息：' + (attempt.error.code ?? attempt.error)));
    const select = button(doc, attempt.id === analysis.id ? '正在查看' : '查看这次分析',
      () => onSelectAnalysis(attempt.id, attempt.reference_id));
    select.setAttribute('aria-pressed', String(attempt.id === analysis.id));
    select.setAttribute('data-analysis-id', attempt.id);
    item.append(content, select); historyList.append(item);
  }
  attempts.append(historyList);
  const pages = videoPageControls(doc, historyPage, '分析历史分页', onHistoryPage);
  if (pages) attempts.append(pages);
  fragment.append(attempts);
  const status = el(doc, 'div', 'video-status'); status.append(el(doc, 'strong', '', analysisState(analysis)),
    el(doc, 'p', 'small muted', (!historyPage?.offset && history[0]?.id === analysis.id ? '最新分析' : '正在查看分析') + ' · ' + analysisDate(analysis)),
    el(doc, 'p', 'small muted', analysisLabel(analysis)));
  if (analysis.mode === 'incremental' && analysis.incremental) {
    const stats = analysis.incremental;
    status.append(el(doc, 'p', 'small', '此前 ' + stats.previous_analyses + ' 次分析 · 已观察 ' + stats.observed_points
      + ' 个采样点 · 已学习 ' + stats.learned_ranges + ' 个时段 · 原有 ' + stats.previous_candidates + ' 个候选'));
    if (!analysisIsActive(analysis) || stats.new_points > 0) {
      status.append(el(doc, 'p', 'small', analysis.stop_reason === 'no_new_frames'
        ? '无新增画面，本次未调用模型。' : '本次新增 ' + stats.new_points + ' 个采样点'));
    }
    const windows = rows(stats.focus_windows);
    if (windows.length) {
      const focus = stateKey(el(doc, 'details', 'technical-details'), viewKey('analysis', analysis.id, 'focus'));
      focus.append(el(doc, 'summary', '', '重点时段（' + windows.length + '）'));
      for (const window of windows) focus.append(el(doc, 'p', 'small', window.start_seconds + '–' + window.end_seconds
        + ' 秒 · 画面变化强度 ' + window.score));
      status.append(focus);
    }
  }
  if (onConfigure && analysis.reference_id && !analysisIsActive(analysis)) {
    status.append(button(doc, '设置下一次分析', onConfigure, {disabled: locked}));
  }
  if (!['completed', 'failed', 'cancelled'].includes(analysis.state)) status.append(button(doc, '停止本次分析', onStop,
    {disabled: locked || analysis.state === 'stopping'}));
  if (analysis.error) status.append(el(doc, 'p', 'small muted', '分析执行信息：' + (analysis.error.code ?? analysis.error)));
  fragment.append(status);
  if (reference) fragment.append(isRemoteReference(reference)
    ? renderRemoteReference(doc, reference, {frameUrl: videoAssetUrl(reference.frame_url, root)})
    : videoFigure(doc, '完整参考视频', referenceUrl(reference, root),
      reference.file_name + ' · ' + Number(reference.duration_seconds).toFixed(1) + ' 秒', root, null,
      viewKey('analysis', analysis.id, reference.id, 'reference')));
  const aesthetics = renderAestheticReview(doc, analysis.result?.analysis?.aesthetics, '原片采样');
  if (aesthetics) fragment.append(stateKey(aesthetics, viewKey('analysis', analysis.id, 'aesthetics')));
  const candidates = analysisCandidates(analysis), section = el(doc, 'section', 'video-analysis-candidates');
  const merged = rows(analysis.merged_candidates), list = el(doc, 'div');
  section.append(el(doc, 'h2', '', '候选学习片段' + (!merged.length && candidates.length ? '（' + candidates.length + '）' : '')));
  const renderCandidates = combined => {
    list.replaceChildren();
    const entries = combined ? merged : candidates.map((segment, segment_index) => ({analysis_id: analysis.id, segment_index, segment}));
    if (!entries.length) list.append(el(doc, 'p', 'muted', analysis.state === 'completed'
      ? '本次没有产生候选片段。' : '本次尚无候选片段。'));
    for (const {analysis_id: source, segment_index: index, segment: candidate} of entries) {
      const row = el(doc, 'article', 'panel video-analysis-candidate');
      if (combined) {
        const attempt = history.find(item => item.id === source);
        const origin = source === analysis.id ? '本次分析' : attempt ? analysisDate(attempt) : '历史分析 ' + source.slice(0, 8);
        row.append(el(doc, 'p', 'small muted', origin + ' · 片段 ' + (index + 1)));
      }
      row.append(el(doc, 'h3', '', candidate.title), el(doc, 'p', 'badge', candidate.start_seconds + '–' + candidate.end_seconds + ' 秒'),
        el(doc, 'p', '', candidate.learning_goal));
      if (candidate.learning_value) {
        const values = el(doc, 'dl', 'video-learning-value');
        for (const [key, label] of [['aesthetic', '美感'], ['technical', '技法'], ['transfer', '迁移'], ['novelty', '新意']]) {
          const value = text(candidate.learning_value[key]).trim();
          if (value) values.append(el(doc, 'dt', '', label), el(doc, 'dd', '', value));
        }
        row.append(values);
      }
      if (candidate.difficulty) {
        const difficulty = stateKey(el(doc, 'details', 'technical-details'), viewKey('analysis', source, index, 'difficulty'));
        difficulty.append(el(doc, 'summary', '', '难点与核对重点'), el(doc, 'p', 'small muted', candidate.difficulty)); row.append(difficulty);
      }
      row.append(button(doc, '选择这个片段', () => onChoose(index, source), {disabled: locked})); list.append(row);
    }
  };
  if (merged.length) {
    const tabs = el(doc, 'div', 'video-analysis-buttons');
    const choose = combined => {
      current.setAttribute('aria-pressed', String(!combined));
      all.setAttribute('aria-pressed', String(combined));
      renderCandidates(combined);
    };
    const current = button(doc, '本次候选（' + candidates.length + '）', () => choose(false));
    const all = button(doc, '合并去重（' + merged.length + '）', () => choose(true));
    tabs.append(current, all); section.append(tabs); choose(!candidates.length);
  } else renderCandidates(false);
  section.append(list);
  fragment.append(section, jsonSection(doc, '实际观察范围与完整分析', analysis, false, viewKey('analysis', analysis.id, 'record')));
  return fragment;
}
export function renderVideoDetail(doc, project, {root, selection = null, onSelect = () => {}, onBack = () => {}, onStop = () => {}, onExperiment = () => {}, onAdopt = () => {}, onInspect = null, locked = false}) {
  const fragment = doc.createDocumentFragment(), header = el(doc, 'div', 'detail-heading');
  const intro = el(doc, 'div'); intro.append(el(doc, 'p', 'eyebrow', '视频学习项目'), el(doc, 'h1', '', project.title), el(doc, 'p', 'muted', project.goal));
  header.append(intro); fragment.append(button(doc, '返回视频学习库', onBack), header);
  const current = latestVideoExperiment(project), active = videoIsActive(project), candidate = videoDefaultCandidate(project, selection);
  const selectedMediaUrl = videoMediaUrl(candidate, project, root);
  const toolbar = el(doc, 'div', 'video-details-toolbar');
  if (active) toolbar.append(button(doc, ['stopping', 'cancelling'].includes(videoProjectState(project)) ? '正在核实停止' : '停止本次实验', onStop,
    {className: 'button danger', disabled: locked || ['stopping', 'cancelling'].includes(videoProjectState(project))}));
  else {
    if (candidate && selectedMediaUrl && (candidate.role ?? candidate.work_kind) !== 'transfer') toolbar.append(button(doc, '继续优化', () => onExperiment('continue'), {className: 'button primary', disabled: locked}));
    toolbar.append(button(doc, '从零重做', () => onExperiment('fresh'), {disabled: locked}));
    if (videoCanTransfer(candidate, project, root)) toolbar.append(button(doc, '认可并验证换内容', () => onExperiment('transfer', candidate.id), {disabled: locked}));
    const unapprovedTransfer = !current?.frozen?.transfer_approval && (current?.work_kind === 'transfer' || current?.stage === 'transfer_plan');
    if (videoProjectState(project) === 'failed' && !unapprovedTransfer) toolbar.append(button(doc, '技术重试', () => onExperiment('retry'), {disabled: locked}));
  }
  const status = el(doc, 'div', 'video-status'); status.append(el(doc, 'strong', '', videoState(videoProjectState(project))));
  const reason = videoStopReason(current?.stop_reason ?? project.stop_reason); if (reason) status.append(el(doc, 'p', 'small muted', reason));
  status.append(el(doc, 'p', 'small muted', active ? '本次需求、参考和知识版本已经冻结。运行中只查看或停止，新的意见用于下一次实验。'
    : '默认只复现和优化。你认可选定作品的效果后，可单独发起换内容验证；内部评分不代替你的认可。'));
  if (typeof current?.frozen?.use_wikiskill === 'boolean') status.append(el(doc, 'p', 'small muted',
    current.frozen.use_wikiskill === false ? '本次未加载已发布 WikiSkill。'
      : current.frozen.library_binding?.release_id ? '本次固定 WikiSkill 版本：' + current.frozen.library_binding.release_id
        : '本次选择加载 WikiSkill，但尚无可用发布版，未注入技法正文。'));
  const failure = text(current?.error_code) || text(current?.error?.code) || text(current?.error);
  if (failure) status.append(el(doc, 'p', 'small muted', '执行信息：' + failure));
  fragment.append(toolbar, status);
  const progress = renderLearningProgress(doc, current); if (progress) fragment.append(progress);
  const candidates = videoCandidates(project), versions = el(doc, 'div', 'video-versions');
  for (let i = 0; i < candidates.length; i++) {
    const row = candidates[i], labels = [videoCandidateRole(row) + ' ' + (i + 1)];
    if (!videoMediaUrl(row, project, root)) labels.push('视频未完成');
    if (row.id === project.best_candidate_id) labels.push('内部最佳');
    if (row.id === project.adopted_candidate_id) labels.push('默认作品');
    const choice = button(doc, labels.join(' · '), () => onSelect(row.id)); choice.setAttribute('aria-pressed', String(candidate?.id === row.id)); versions.append(choice);
  }
  if (candidates.length) fragment.append(versions);
  const references = rows(project.references), reference = references[0] ?? (rows(project.reference_ids)[0] ? {id: project.reference_ids[0]} : null);
  const work = el(doc, 'div', 'video-workspace');
  const frozen = current?.frozen ?? {}, segment = {start: Number(frozen.start_seconds ?? project.start_seconds ?? 0), end: Number(frozen.end_seconds ?? project.end_seconds ?? reference?.duration_seconds ?? 0)};
  const candidateKey = candidate?.id ?? null, referenceMediaUrl = referenceUrl(reference, root);
  const sectionKey = name => viewKey(project.id, candidateKey, name);
  const playbackKey = role => viewKey(project.id, candidateKey, referenceMediaUrl, selectedMediaUrl, segment.start, segment.end, role);
  const referenceFigure = isRemoteReference(reference)
    ? renderRemoteReference(doc, reference, {frameUrl: videoAssetUrl(reference.frame_url, root), title: '源视频参考 · ' + segment.start + '–' + segment.end + ' 秒'})
    : videoFigure(doc, '参考片段', referenceMediaUrl,
      (reference?.file_name ?? '') + ' · ' + segment.start + '–' + segment.end + ' 秒', root, segment,
      playbackKey('reference'));
  const videoUrl = selectedMediaUrl;
  const outputFigure = videoFigure(doc, candidate ? videoCandidateRole(candidate) : '实际动画结果', videoUrl,
    videoUrl ? '由 Agent 源码经 HyperFrames 渲染的完整片段。' : '源码与视频分别保存；尚未渲染的源码不能作为画面验收结果。', root,
    null, playbackKey('output'));
  work.append(referenceFigure, outputFigure); fragment.append(work);
  motionDetails(doc, fragment, '参考片段', current?.frozen?.reference_motion);
  motionDetails(doc, fragment, '当前作品', candidate?.motion_evidence);
  const comparison = comparisonControls(doc, referenceFigure, outputFigure, segment, playbackKey('comparison-time')); if (comparison) fragment.append(comparison);
  if (candidate) {
    const actions = el(doc, 'div', 'video-result-links');
    if (videoUrl) { const link = externalArtifactLink(doc, '下载视频', videoUrl, root, true); if (link) actions.append(link); }
    for (const [kind, label] of [['source', '下载绘制源码'], ['receipt', '下载渲染回执']]) {
      const link = externalArtifactLink(doc, label, candidateArtifact(candidate, kind, project.id), root, true); if (link) actions.append(link);
    }
    if (!active && videoUrl && (candidate.role ?? candidate.work_kind) !== 'transfer') actions.append(button(doc, candidate.id === project.adopted_candidate_id ? '已作为默认作品' : '采用为默认作品',
      () => onAdopt(candidate.id), {disabled: locked || candidate.id === project.adopted_candidate_id}));
    fragment.append(actions);
  }
  const evidence = el(doc, 'div', 'video-evidence-grid'); evidence.append(reviewPanel(doc, candidate?.review ?? candidate?.assessment, sectionKey('review'), candidate?.wikiskill_admission));
  const scope = el(doc, 'section', 'panel'); scope.append(el(doc, 'h3', '', '本次验证范围'));
  const transfer = candidates.filter(row => (row.role ?? row.work_kind) === 'transfer');
  const transferRequested = current?.mode === 'transfer' || current?.work_kind === 'transfer' || ['planning', 'running', 'reviewed'].includes(current?.transfer_status);
  scope.append(el(doc, 'p', 'muted', '实际抽帧支持画面与关键状态对照；连续运动、声音与音画配合须实际观看或听审，不能由静帧补签。'),
    el(doc, 'p', '', transfer.length ? '已有换内容验证作品，请切换作品查看实际结果与评审。' : transferRequested ? '本次换内容验证已发起，实际产物和评审尚未完成。' : '尚未发起换内容验证。先打磨复现效果，认可选定作品后再单独验证；复现进展不代表迁移通过。'));
  if (current?.transfer_status === 'not_requested') scope.append(el(doc, 'p', 'small muted', '当前实验未发起换内容验证。'));
  if (!active && current?.transfer_status === 'awaiting_approval') scope.append(el(doc, 'p', 'small muted', '本次复现已结束，换内容验证等待你认可作品后单独发起。'));
  if ((candidate?.role ?? candidate?.work_kind) === 'transfer') {
    const experiment = rows(project.experiments).find(row => rows(row.candidates).some(item => item.id === candidate.id));
    if (experiment?.transfer_task) scope.append(jsonSection(doc, '本次换内容验证的任务', experiment.transfer_task, true, sectionKey('transfer')));
  }
  if (candidate?.observation) scope.append(jsonSection(doc, '实际帧时间与覆盖', candidate.observation, false, sectionKey('observation')));
  if (candidate?.evidence_scope) scope.append(jsonSection(doc, '验证范围记录', candidate.evidence_scope, false, sectionKey('scope')));
  if (candidate?.method) scope.append(jsonSection(doc, '查看本次形成的方法', candidate.method, false, sectionKey('method')));
  if (candidate?.observation_receipts) scope.append(jsonSection(doc, '参考与结果的实际输入记录', candidate.observation_receipts, false, sectionKey('receipts')));
  evidence.append(scope); fragment.append(evidence);
  const history = stateKey(el(doc, 'details', 'technical-details'), viewKey(project.id, 'history')); history.append(el(doc, 'summary', '', '实验历史与冻结需求（' + rows(project.experiments).length + '）'));
  const historyList = el(doc, 'ol', 'video-history');
  for (const experiment of rows(project.experiments)) {
    const item = el(doc, 'li'), content = el(doc, 'div');
    content.append(el(doc, 'strong', '', (MODE_NAMES[experiment.mode] ?? '首次学习') + ' · ' + videoState(experiment.state)));
    const feedback = experiment.frozen?.feedback ?? experiment.feedback;
    if (feedback) content.append(el(doc, 'p', 'small muted', feedback));
    const submitted = experiment.frozen ?? experiment.input ?? experiment.request ?? experiment;
    content.append(jsonSection(doc, '查看本次提交与冻结输入', submitted, false, viewKey(project.id, experiment.id, 'submitted')));
    const attempts = renderInternalAttempts(doc, experiment, attempt => {
      const section = el(doc, 'section', 'panel');
      section.append(videoFigure(doc, '内部小样：' + (attempt.probe_id || attempt.id), videoMediaUrl(attempt, project, root), '内部技法验证；不是完整作品。', root,
        null, viewKey(project.id, experiment.id, attempt.id, 'internal-player')));
      for (const [kind, label] of [['source', '下载小样源码'], ['receipt', '下载小样渲染回执']]) {
        const link = externalArtifactLink(doc, label, candidateArtifact(attempt, kind, project.id), root, true); if (link) section.append(link);
      }
      section.append(reviewPanel(doc, attempt.review, viewKey(project.id, experiment.id, attempt.id, 'internal-review'), attempt.wikiskill_admission)); return section;
    });
    if (attempts) { stateKey(attempts, viewKey(project.id, experiment.id, 'internal-attempts')); content.append(attempts); }
    if (onInspect) {
      const inspection = stateKey(el(doc, 'details', 'technical-details'), viewKey(project.id, experiment.id, 'inspection')); inspection.append(el(doc, 'summary', '', '查看实际 Agent 输入'));
      inspection.append(el(doc, 'p', 'small muted', '展开时只读取已保存的本次角色输入；不代表完整系统提示词，也不会启动创作。'));
      let loaded = false;
      inspection.addEventListener('toggle', async () => {
        if (!inspection.open || loaded) return;
        loaded = true; const output = el(doc, 'pre', 'video-json', '正在读取…'); inspection.append(output);
        try { output.textContent = JSON.stringify(await onInspect(experiment.id), null, 2); }
        catch (error) { output.textContent = errorMessage(error); loaded = false; }
      }); content.append(inspection);
    }
    item.append(content, el(doc, 'small', '', typeof experiment.created_at === 'number'
      ? new Date(experiment.created_at * 1000).toLocaleString() : experiment.created_at ?? experiment.id)); historyList.append(item);
  }
  history.append(historyList); fragment.append(history); return fragment;
}

const detailViews = new WeakMap();
export function updateVideoDetail(doc, host, project, options) {
  // Poll timestamps are not displayed. Stage, source, review and history changes still update the view.
  const signature = JSON.stringify({project, selection: options.selection, locked: options.locked},
    (key, value) => key === 'updated_at' ? undefined : value);
  return updateVideoView(host, viewKey(options.ownerKey ?? null, project.id), signature, () => renderVideoDetail(doc, project, options));
}
export function updateVideoAnalysisDetail(doc, host, analysis, options) {
  const signature = JSON.stringify({analysis, history: options.history, historyPage: options.historyPage,
    reference: options.reference, locked: options.locked, backLabel: options.backLabel},
    (key, value) => key === 'updated_at' ? undefined : value);
  return updateVideoView(host, viewKey(options.ownerKey ?? null, analysisHistoryKey(analysis)), signature,
    () => renderVideoAnalysisDetail(doc, analysis, options));
}
function updateVideoView(host, scope, signature, render) {
  const previous = detailViews.get(host);
  if (previous?.scope === scope && previous.signature === signature) return false;
  const generation = (previous?.generation ?? 0) + 1, details = new Map(), media = new Map(), timelines = new Map();
  if (previous?.scope === scope) {
    for (const node of host.querySelectorAll('details')) {
      const key = node.getAttribute('data-video-view-key'); if (key) details.set(key, node.open);
    }
    for (const node of host.querySelectorAll('video')) {
      const key = node.getAttribute('data-video-view-key');
      if (key) media.set(key, {src: node.src, time: node.currentTime, muted: node.muted,
        playing: !node.paused && !node.ended});
    }
    for (const node of host.querySelectorAll('input')) {
      const key = node.getAttribute('data-video-view-key'); if (key) timelines.set(key, node.value);
    }
  }
  // Detached players can otherwise keep playing their audio after a meaningful update.
  for (const node of host.querySelectorAll('video')) node.pause();
  const view = render();
  for (const node of view.querySelectorAll('details')) {
    const key = node.getAttribute('data-video-view-key'); if (details.has(key)) node.open = details.get(key);
  }
  for (const node of view.querySelectorAll('input')) {
    const key = node.getAttribute('data-video-view-key'); if (timelines.has(key)) node.value = timelines.get(key);
  }
  host.replaceChildren(view); detailViews.set(host, {scope, signature, generation});
  for (const node of host.querySelectorAll('video')) {
    const saved = media.get(node.getAttribute('data-video-view-key'));
    if (!saved || saved.src !== node.src) continue;
    node.muted = saved.muted;
    const restore = () => {
      if (detailViews.get(host)?.generation !== generation) return;
      if (Number.isFinite(saved.time)) {
        const end = Number.isFinite(node.duration) ? node.duration : saved.time;
        node.currentTime = Math.max(0, Math.min(saved.time, end));
      }
      if (saved.playing) { try { node.play()?.catch(() => {}); } catch {} }
    };
    if (node.readyState >= 1) restore(); else node.addEventListener('loadedmetadata', restore, {once: true});
  }
  return true;
}

export function mountVideoLibrary(doc, {root = new URL('./', globalThis.location?.href), fetcher = globalThis.fetch,
  storage = browserStorage(), uuid, schedule, unschedule, URLObject = globalThis.URL,
  location = doc.defaultView?.location} = {}) {
  const $ = id => doc.getElementById(id), app = $('video-library-app'); if (!app) return null;
  let formMode = null, shown = 'home', selectedId = null, transferCandidateId = null, transferProjectId = null, previewUrl = null, controller;
  let referencesSignature = '', renderedOwner = null, selectedAnalysisId = null, analysisReturnTo = 'home';
  let browseMode = 'films', indexedCatalog, indexedGroups, browseIndex, homeScroll = 0, visiblePageSignature;
  let selectedAnalysis = null, analysisEpoch = 0, historyReferenceId = null, selectionReference = null, searchTimer, pickerTimer;
  let pickerPage = null, pickerEpoch = 0, pickerLoaded = false, ownerPageChanged = false;
  const referenceEntries = new Map();
  const browseState = {films: {query: '', page: 1}, samples: {query: '', page: 1}};
  const expandedFilms = new Set();
  const currentCatalog = state => state.catalog?.owner_key === state.owner_key ? state.catalog : null;
  const catalogFilters = () => ({
    view: browseMode === 'films' ? 'references' : 'projects',
    limit: VIDEO_BROWSE_PAGE_SIZE[browseMode],
    offset: (browseState[browseMode].page - 1) * VIDEO_BROWSE_PAGE_SIZE[browseMode],
    q: browseState[browseMode].query.trim(),
  });
  const request = async (path, options = {}) => {
    const headers = {Accept: 'application/json'};
    if (options.method === 'POST') Object.assign(headers, {'Content-Type': 'application/json', 'X-Animation-Lab': '1',
      'X-Animation-Lab-Token': controller.state.catalog?.csrf_token ?? '', 'X-CSRF-Token': controller.state.catalog?.csrf_token ?? ''});
    const response = await fetcher(new URL(path, root), {...options, headers, credentials: 'same-origin', redirect: 'error', cache: 'no-store'});
    if (!response.ok) {
      const error = Error('请求未完成（HTTP ' + response.status + '）'); error.status = response.status;
      try { error.code = text((await response.json())?.error); } catch {} throw error;
    }
    return response.json();
  };
  const clearPreview = () => { if (previewUrl) URLObject.revokeObjectURL(previewUrl); previewUrl = null; };
  const syncReferenceSource = () => {
    const source = $('video-reference-source').value;
    const locked = Boolean(formMode) || controller?.locked();
    $('video-url-fields').hidden = source !== REMOTE_VIDEO_SOURCE;
    $('video-upload-fields').hidden = source !== 'upload';
    $('video-saved-fields').hidden = source !== 'saved';
    $('video-reference').required = !formMode && source === 'upload' && !$('video-reference-id').value;
    $('video-source-url').required = !formMode && source === REMOTE_VIDEO_SOURCE && !$('video-reference-id').value;
    $('video-saved-reference').required = !formMode && source === 'saved' && !$('video-reference-id').value;
    $('video-source-url').disabled = locked || source !== REMOTE_VIDEO_SOURCE;
    $('video-reference').disabled = locked || source !== 'upload';
    $('video-saved-reference').disabled = locked || source !== 'saved';
    $('video-reference-source').disabled = locked;
    const saved = source === 'saved' && Boolean($('video-reference-id').value);
    $('video-analyze-incremental').hidden = !saved;
    $('video-incremental-note').hidden = !saved;
    $('video-analyze-incremental').disabled = !saved || locked || !controller.enabled();
    $('video-analyze').disabled = locked || !controller.enabled();
  };
  const show = mode => {
    const leavingHome = mode !== shown && shown === 'home';
    if (leavingHome) homeScroll = doc.defaultView?.scrollY ?? 0;
    const returning = mode === 'home' && shown !== 'home';
    shown = mode; $('video-home').hidden = mode !== 'home'; $('video-detail').hidden = mode !== 'detail';
    $('video-analysis-detail').hidden = mode !== 'analysis'; $('video-form-panel').hidden = mode !== 'form';
    for (const id of ['video-detail', 'video-analysis-detail', 'video-form-panel']) if ($(id).hidden) {
      for (const player of $(id).querySelectorAll('video')) player.pause();
      const previous = detailViews.get($(id));
      if (previous) detailViews.set($(id), {...previous, generation: previous.generation + 1});
    }
    if (leavingHome || returning) doc.defaultView?.scrollTo(0, returning ? homeScroll : 0);
  };
  const recordsFrom = field => [
    ...rows(currentCatalog(controller.state)?.[field]), ...rows(pickerPage?.[field]),
    ...Array.from(referenceEntries.values()).flatMap(entry => [...rows(entry.projects?.[field]), ...rows(entry.analyses?.[field])]),
  ];
  const refreshAnalysis = async (id, referenceId, epoch) => {
    const analysis = await request(VIDEO_API + 'references/' + encodeURIComponent(videoId(referenceId))
      + '/analyses/' + encodeURIComponent(videoId(id)));
    if (epoch === analysisEpoch && shown === 'analysis' && analysis.id === id && analysis.reference_id === referenceId) {
      selectedAnalysis = analysis;
      render(controller.state);
    }
  };
  const openAnalysis = (id, origin = 'home', referenceId = null, historyId = referenceId) => {
    const analysis = recordsFrom('analyses').find(row => row.id === id);
    if (!analysis && !referenceId) return;
    const paged = Boolean(controller.state.catalog?.pagination);
    selectedAnalysisId = id; selectedAnalysis = paged ? null : analysis; analysisReturnTo = origin;
    historyReferenceId = historyId ?? analysis?.reference_id;
    show('analysis'); render(controller.state);
    if (paged) {
      const epoch = ++analysisEpoch;
      const ref = referenceId ?? analysis.reference_id;
      return Promise.all([refreshAnalysis(id, ref, epoch).catch(error => {
        if (epoch === analysisEpoch && shown === 'analysis') {
          show(analysisReturnTo);
          controller.setMessage(errorMessage(error));
        }
      }), ...(!referenceEntries.get(historyReferenceId)?.analyses
        ? [loadReferenceEntries(historyReferenceId, 'analyses')] : [])]);
    }
  };
  const openProject = async id => {
    selectedId = null;
    if ((await controller.open(id))?.id === id) { show('detail'); render(controller.state); }
  };
  const indexCatalog = catalog => {
    if (indexedCatalog === catalog && browseIndex) return;
    indexedCatalog = catalog;
    indexedGroups = groupVideoAnalyses(catalog?.analyses);
    browseIndex = videoBrowseIndex(catalog, indexedGroups, root);
  };
  const loadReferenceEntries = async (referenceId, mode, offset = 0) => {
    const owner = controller.state.owner_key;
    const entry = referenceEntries.get(referenceId) ?? {};
    referenceEntries.delete(referenceId);
    referenceEntries.set(referenceId, entry);
    if (referenceEntries.size > 45) referenceEntries.delete(referenceEntries.keys().next().value);
    const inFlight = entry[mode + 'Request'];
    if (inFlight?.offset === offset) return inFlight.promise;
    const token = {offset};
    entry[mode + 'Request'] = token;
    token.promise = request(videoCatalogPath({view: 'reference_entries', reference_id: referenceId, mode,
      limit: VIDEO_REFERENCE_PAGE_SIZE, offset})).then(page => {
      if (entry[mode + 'Request'] !== token || page.owner_key !== owner || controller.state.owner_key !== owner
          || controller.closed) return;
      entry[mode] = page;
      render(controller.state);
    }).catch(error => {
      if (entry[mode + 'Request'] === token && controller.state.owner_key === owner && !controller.closed) {
        controller.setMessage(errorMessage(error));
      }
    }).finally(() => {
      if (entry[mode + 'Request'] === token) delete entry[mode + 'Request'];
    });
    return token.promise;
  };
  const loadFilmEntries = (film, refresh = false, polling = false) => {
    const ref = film.references[0];
    if (!ref) return [];
    const entry = referenceEntries.get(ref.id);
    const counts = {projects: ref.project_count, analyses: ref.analysis_count};
    return ['projects', 'analyses'].filter(mode => {
      const page = entry?.[mode];
      if (!page) return counts[mode] !== 0;
      if (!refresh) return false;
      if (!polling) return true;
      return Number.isInteger(counts[mode]) && page.pagination?.total !== counts[mode]
        || rows(page[mode]).some(mode === 'projects' ? videoIsActive : analysisIsActive);
    }).map(mode => loadReferenceEntries(ref.id, mode, entry?.[mode]?.pagination?.offset ?? 0));
  };
  const renderCards = () => {
    const catalog = currentCatalog(controller.state);
    const paged = Boolean(catalog?.pagination);
    const matches = !paged || controller.state.catalogPath === videoCatalogPath(catalogFilters());
    indexCatalog(matches ? catalog : null);
    const {films, samples} = browseIndex;
    const byFilm = browseMode === 'films', state = browseState[browseMode], needle = browseText(state.query);
    const results = byFilm ? films.filter(film => [film.title, ...film.references.map(ref => ref.file_name)]
      .some(title => browseText(title).includes(needle)))
      : samples.filter(({project}) => browseText(project.title).includes(needle));
    const size = catalog?.pagination?.limit ?? VIDEO_BROWSE_PAGE_SIZE[browseMode];
    const total = paged ? catalog.pagination.total : results.length;
    const pages = Math.max(1, Math.ceil(total / size));
    if (!paged) state.page = Math.min(state.page, pages);
    const offset = (state.page - 1) * size;
    const page = paged ? byFilm ? films : samples : results.slice(offset, offset + size);
    const host = $(byFilm ? 'video-analyses' : 'video-cards');
    $('video-analyses-section').hidden = !byFilm || (!paged && !films.length);
    $('video-cards').hidden = byFilm || (!paged && !films.length);
    const displayPage = byFilm ? page.map(film => {
      const entry = paged && referenceEntries.get(film.references[0]?.id);
      if (!entry || !expandedFilms.has(film.key)) return film;
      const groups = groupVideoAnalyses(entry.analyses?.analyses);
      const linked = videoBrowseIndex({references: film.references, projects: entry.projects?.projects, pagination: {}}, groups, root);
      return {...film, projects: linked.films.flatMap(row => row.projects), analyses: groups};
    }) : page.map(({project, film}) => ({project, title: film.references.length ? film.title : null}));
    const signature = JSON.stringify([browseMode, state.page, matches, Boolean(films.length), Boolean(needle),
      displayPage, byFilm && displayPage.map(film => {
        const entry = referenceEntries.get(film.references[0]?.id);
        return [entry?.projects?.pagination, entry?.analyses?.pagination];
      })],
      (key, value) => key === 'updated_at' ? undefined : value);
    if (signature !== visiblePageSignature) {
      visiblePageSignature = signature;
      const nodes = byFilm ? displayPage.map((film, index) => renderVideoFilmRow(doc, film, {
        bodyId: 'video-film-contents-' + index,
        open: expandedFilms.has(film.key),
        onToggle: async open => {
          if (open) {
            expandedFilms.add(film.key);
            renderCards();
            if (paged) await Promise.all(loadFilmEntries(film));
          } else expandedFilms.delete(film.key);
        },
        pages: paged ? referenceEntries.get(film.references[0]?.id) ?? {} : null,
        onPage: (mode, index) => loadReferenceEntries(film.references[0]?.id, mode, index),
        onProject: openProject, onAnalysis: id => {
          const ref = film.analyses.find(group => group.latest.id === id)?.latest.reference_id;
          return openAnalysis(id, 'home', ref, film.references[0]?.id);
        },
      })) : displayPage.map(({project, title}) => renderVideoCard(doc, project, {root, onOpen: openProject, filmTitle: title}));
      if (!matches) nodes.push(el(doc, 'p', 'muted', '正在读取…'));
      else if ((paged ? catalog.counts?.references || catalog.counts?.projects || needle : films.length) && !nodes.length) {
        nodes.push(el(doc, 'p', 'muted', needle ? '没有符合条件的' + (byFilm ? '原片。' : '样片。') : '样片尚未生成。'));
      }
      host.replaceChildren(...nodes);
    }
    const analysesCount = catalog?.counts?.analyses ?? rows(catalog?.analyses).length;
    const filmCount = catalog?.counts?.references ?? films.length;
    const sampleCount = catalog?.counts?.samples ?? (paged ? (!byFilm && !needle ? total : null) : samples.length);
    const count = filmCount + ' 部原片' + (sampleCount === null ? '' : ' · ' + sampleCount + ' 支样片');
    $('video-count').textContent = catalog ? count + (analysesCount ? ' · ' + analysesCount + ' 次分析' : '') : '';
    $('video-empty').hidden = !catalog || filmCount > 0 || Boolean(needle);
    $('video-pagination').hidden = !matches || pages <= 1;
    $('video-prev').disabled = !matches || state.page <= 1;
    $('video-next').disabled = !matches || state.page >= pages;
    $('video-page').textContent = '第 ' + state.page + ' / ' + pages + ' 页';
  };
  const setBrowseMode = (mode, refresh = true) => {
    clearTimeout(searchTimer);
    browseMode = mode;
    const films = mode === 'films';
    $('video-search-label').textContent = films ? '查找原片' : '查找样片';
    $('video-search').placeholder = films ? '原片名称' : '样片名称';
    $('video-search').value = browseState[mode].query;
    $('video-browse-films').setAttribute('aria-pressed', String(films));
    $('video-browse-samples').setAttribute('aria-pressed', String(!films));
    renderCards();
    if (refresh && controller.state.catalog?.pagination) return controller.refresh();
  };
  const loadPickerPage = async (offset = 0) => {
    if (!controller.state.catalog?.pagination) return;
    const owner = controller.state.owner_key, epoch = ++pickerEpoch;
    const query = $('video-saved-search').value.trim();
    pickerLoaded = true;
    try {
      const page = await request(videoCatalogPath({view: 'saved_references', limit: VIDEO_REFERENCE_PAGE_SIZE,
        offset, q: query, reference_id: $('video-reference-id').value}));
      if (epoch !== pickerEpoch || owner !== page.owner_key || controller.closed) return;
      pickerPage = page;
      render(controller.state);
    } catch (error) {
      if (epoch === pickerEpoch && !controller.closed) {
        pickerLoaded = false;
        controller.setMessage(errorMessage(error));
      }
    }
  };
  const selectSavedReference = (referenceId, fallback = null) => {
    selectionReference = recordsFrom('references').find(row => row.id === referenceId)
      ?? (fallback?.id === referenceId ? fallback : null) ?? {id: referenceId};
    $('video-reference-id').value = referenceId;
    $('video-reference-source').value = 'saved';
    referencesSignature = '';
    render(controller.state);
    if (referenceId && controller.state.catalog?.pagination) {
      void loadReferenceEntries(referenceId, 'analyses');
      if (!pickerLoaded) void loadPickerPage();
    }
  };
  const onCatalog = async (catalog, stillCurrent, polling) => {
    if (!catalog.pagination || !stillCurrent()) return;
    if (ownerPageChanged) {
      ownerPageChanged = false;
      await controller.refresh();
      return;
    }
    const maxPage = Math.max(1, Math.ceil(catalog.pagination.total / catalog.pagination.limit));
    if (browseState[browseMode].page > maxPage) {
      browseState[browseMode].page = maxPage;
      await controller.refresh();
      return;
    }
    const liveLoads = [];
    if (shown === 'home' && browseMode === 'films') {
      for (const film of browseIndex.films) {
        if (expandedFilms.has(film.key)) liveLoads.push(...loadFilmEntries(film, true, polling));
      }
    }
    const referenceId = shown === 'analysis' ? historyReferenceId : $('video-reference-id').value;
    if (shown === 'analysis' && selectedAnalysis && (!polling || analysisIsActive(selectedAnalysis))) {
      liveLoads.push(refreshAnalysis(selectedAnalysisId, selectedAnalysis.reference_id, analysisEpoch).catch(error => {
        if (stillCurrent() && shown === 'analysis') controller.setMessage(errorMessage(error));
      }));
    }
    const history = referenceEntries.get(referenceId)?.analyses;
    if (shown !== 'home' && referenceId && (!history || !polling || rows(history.analyses).some(analysisIsActive))) {
      liveLoads.push(loadReferenceEntries(referenceId, 'analyses',
        history?.pagination?.offset ?? 0));
    }
    await Promise.all(liveLoads);
  };
  const render = state => {
    if (renderedOwner !== state.owner_key) {
      const previouslyRendered = renderedOwner !== null;
      renderedOwner = state.owner_key; referencesSignature = ''; selectedId = null; transferCandidateId = null; transferProjectId = null; selectedAnalysisId = null; analysisReturnTo = 'home'; formMode = null;
      selectedAnalysis = null; historyReferenceId = null; selectionReference = null;
      pickerPage = null; pickerLoaded = false;
      analysisEpoch++; pickerEpoch++; referenceEntries.clear();
      clearTimeout(searchTimer); clearTimeout(pickerTimer);
      clearPreview(); $('video-form').reset(); $('video-reference-id').value = ''; $('video-analysis-id').value = ''; $('video-segment-index').value = '';
      if (previouslyRendered) for (const view of Object.values(browseState)) { view.query = ''; view.page = 1; }
      $('video-cards').replaceChildren(); visiblePageSignature = undefined;
      expandedFilms.clear(); homeScroll = 0; setBrowseMode(previouslyRendered ? 'films' : browseMode, false);
      ownerPageChanged = previouslyRendered && Boolean(state.catalog?.pagination)
        && state.catalogPath !== videoCatalogPath(catalogFilters());
      $('video-reference-preview').replaceChildren(); $('video-reference-preview').hidden = true;
      show('home');
      for (const id of ['video-detail', 'video-analysis-detail']) { $(id).replaceChildren(); detailViews.delete($(id)); }
    }
    $('video-message').hidden = !state.message; $('video-message').textContent = state.message;
    $('video-pending').hidden = !state.pending; $('video-pending-retry').disabled = state.busy;
    $('video-new').disabled = !controller.enabled() || controller.locked(); $('video-empty-new').disabled = $('video-new').disabled;
    $('video-sync').textContent = state.busy ? '正在提交…' : state.lastRead ? '最近读取：' + state.lastRead.toLocaleTimeString() : '正在读取视频学习库…';
    $('video-availability').textContent = state.catalog?.availability?.enabled === false ? text(state.catalog.availability.reason) || '视频学习执行器尚未启用。' : '';
    $('video-submit').disabled = !controller.enabled() || controller.locked();
    for (const element of $('video-form').elements) element.disabled = state.busy || Boolean(state.pending)
      || formMode === 'retry' && element.id !== 'video-submit'
      || formMode === 'transfer' && element.id === 'video-rounds';
    $('video-submit').disabled = !controller.enabled() || controller.locked();
    updateLearningControls(doc, 'video', state.catalog, {locked: state.busy || Boolean(state.pending), retry: ['retry', 'transfer'].includes(formMode)});
    syncReferenceSource();
    renderCards();
    const catalog = currentCatalog(state), paged = Boolean(catalog?.pagination);
    const selectedReference = $('video-reference-id').value;
    const refs = paged ? rows(pickerPage?.references) : rows(catalog?.references);
    const chosen = refs.find(row => row.id === selectedReference) ?? pickerPage?.lookup?.reference
      ?? (selectionReference?.id === selectedReference ? selectionReference : null);
    const options = chosen?.id === selectedReference && !refs.some(ref => ref.id === chosen.id) ? [chosen, ...refs] : refs;
    const refSignature = JSON.stringify([selectedReference, options, pickerPage?.pagination]);
    if (referencesSignature !== refSignature) {
      referencesSignature = refSignature; const select = $('video-saved-reference'), previous = selectedReference;
      const blank = el(doc, 'option', '', '请选择参考'); blank.value = ''; select.replaceChildren(blank);
      for (const ref of options) {
        const duration = browseTime(ref.duration_seconds);
        const option = el(doc, 'option', '', (ref.file_name || ref.source_url || ref.id)
          + (duration === null ? '' : ' · ' + duration.toFixed(1) + ' 秒') + (isRemoteReference(ref) ? ' · 视频链接' : ''));
        option.value = ref.id; select.append(option);
      }
      if (options.some(ref => ref.id === previous)) select.value = previous;
      const controls = videoPageControls(doc, pickerPage?.pagination, '已保存参考分页', loadPickerPage);
      $('video-saved-pages').replaceChildren(...(controls ? [controls] : []));
    }
    $('video-saved-search').disabled = controller.locked();
    indexCatalog(catalog);
    const groups = indexedGroups;
    const getReference = id => [...refs, ...recordsFrom('references'), selectionReference].find(ref => ref?.id === id);
    if (shown === 'form') {
      const page = referenceEntries.get(selectedReference)?.analyses;
      const known = rows(page?.analyses);
      const immediate = state.analysis?.reference_id === selectedReference && !known.some(row => row.id === state.analysis.id)
        ? [state.analysis] : [];
      const formAnalyses = paged ? groupVideoAnalyses([...immediate, ...known])
        : selectedReference ? groups.filter(group => group.reference_id === selectedReference) : groups;
      $('video-form-analyses-section').hidden = !formAnalyses.length;
      $('video-form-analyses').replaceChildren(...formAnalyses.map(group => renderVideoAnalysisCard(doc, group.latest,
        {history: group.history, reference: getReference(group.reference_id),
          onOpen: id => openAnalysis(id, 'form', group.reference_id, selectedReference)})));
    }
    $('video-analyze').disabled = !controller.enabled() || controller.locked();
    if (shown === 'analysis') {
      const analysis = paged ? selectedAnalysis : rows(catalog?.analyses).find(row => row.id === selectedAnalysisId);
      if (!analysis && !paged) { selectedAnalysisId = null; show('home'); $('video-analysis-detail').replaceChildren(); }
      if (!analysis && paged) {
        $('video-analysis-detail').replaceChildren(button(doc, '返回视频学习库', () => show('home')),
          el(doc, 'p', 'muted', '正在读取参考分析…'));
      }
      if (analysis) {
        const page = referenceEntries.get(historyReferenceId)?.analyses;
        const history = paged ? rows(page?.analyses)
          : groups.find(group => group.history.includes(analysis))?.history;
        updateVideoAnalysisDetail(doc, $('video-analysis-detail'), analysis, {root, history: history?.length ? history : [analysis],
        historyPage: page?.pagination, onHistoryPage: offset => loadReferenceEntries(historyReferenceId, 'analyses', offset),
        reference: getReference(analysis.reference_id), onSelectAnalysis: (id, ref) => openAnalysis(id, analysisReturnTo, ref, historyReferenceId),
        ownerKey: state.owner_key, locked: controller.locked(), backLabel: analysisReturnTo === 'form' ? '返回填写需求' : '返回视频学习库',
        onBack: () => { show(analysisReturnTo); render(controller.state); }, onStop: () => void controller.stopAnalysis(analysis),
        onConfigure: () => {
          if (controller.locked() || selectedAnalysisId !== analysis.id) return;
          if (analysisReturnTo !== 'form' || formMode) openForm(); else show('form');
          selectSavedReference(analysis.reference_id, analysis.reference_observation);
          $('video-analysis-minutes').focus();
        },
        onChoose: (index, source) => {
          const current = controller.state.catalog?.pagination ? selectedAnalysis
            : rows(currentCatalog(controller.state)?.analyses).find(row => row.id === selectedAnalysisId);
          if (!current || current.id !== analysis.id || controller.locked()) return;
          const candidate = source === current.id ? analysisCandidates(current)[index]
            : rows(current.merged_candidates).find(row => row.analysis_id === source && row.segment_index === index)?.segment;
          if (!candidate) return;
          if (analysisReturnTo !== 'form' || formMode) openForm(); else show('form');
          controller.clearAnalysis();
          selectSavedReference(current.reference_id, current.reference_observation);
          $('video-reference').value = ''; $('video-reference').required = false; clearPreview();
          $('video-reference-preview').replaceChildren(); $('video-reference-preview').hidden = true;
          $('video-name').value = candidate.title; $('video-goal').value = candidate.learning_goal;
          $('video-start').value = candidate.start_seconds; $('video-end').value = candidate.end_seconds;
          $('video-analysis-id').value = source; $('video-segment-index').value = index;
          controller.setMessage('已选择候选片段。请核对目标和预算，再点击“开始视频学习”。');
        }});
      }
    }
    if (state.detail && shown === 'detail') {
      const projectId = state.detail.id;
      updateVideoDetail(doc, $('video-detail'), state.detail, {root, selection: selectedId, locked: controller.locked(), ownerKey: state.owner_key,
          onSelect: id => { selectedId = id; render(state); }, onBack: () => { renderCards(); show('home'); },
          onStop: () => void controller.stop(), onExperiment: (mode, candidateId) => openForm(mode, candidateId), onAdopt: id => void controller.adopt(id),
          onInspect: experimentId => request(videoRequestPath(projectId, 'experiments/' + encodeURIComponent(videoId(experimentId)) + '/input'))});
    }
  };
  const openForm = (mode = null, candidateId = null) => {
    if (controller.locked()) return;
    const approved = mode === 'transfer' ? videoCandidates(controller.state.detail).find(row => row.id === candidateId) : null;
    if (mode === 'transfer' && !videoCanTransfer(approved, controller.state.detail, root)) return;
    transferCandidateId = approved?.id ?? null; transferProjectId = approved ? controller.state.detail.id : null;
    controller.clearAnalysis();
    formMode = mode; clearPreview(); $('video-form').reset(); $('video-reference-preview').replaceChildren(); $('video-reference-preview').hidden = true;
    $('video-reference-id').value = ''; $('video-saved-reference').value = '';
    $('video-analysis-id').value = ''; $('video-segment-index').value = '';
    selectionReference = null; pickerPage = null; pickerLoaded = false; pickerEpoch++;
    $('video-new-fields').hidden = Boolean(mode); $('video-feedback-label').hidden = !mode || ['retry', 'transfer'].includes(mode);
    $('video-transfer-fields').hidden = mode !== 'transfer';
    $('video-transfer-source').textContent = mode === 'transfer' ? '所选复现作品：版本 ' + (videoCandidates(controller.state.detail).findIndex(row => row.id === transferCandidateId) + 1) : '';
    $('video-learning-options').hidden = mode === 'transfer'; $('video-wikiskill-field').hidden = mode === 'transfer';
    $('video-rounds-label').hidden = mode === 'transfer';
    if (mode === 'transfer') { $('video-rounds').value = '1'; $('video-minutes').value = '60'; }
    $('video-budget-help').textContent = mode === 'transfer' ? '本次单独进行一轮换内容验证，预算覆盖拟定新任务、创作、渲染和评审。'
      : '预算只用于本次复现、创作和评审。效果满意后，可以再单独发起换内容验证。';
    $('video-budget-fields').hidden = mode === 'retry';
    $('video-form-title').textContent = mode ? MODE_NAMES[mode] : '新建视频学习';
    $('video-submit').textContent = mode === 'transfer' ? '认可此版本并开始验证' : mode ? '开始' + MODE_NAMES[mode] : '开始视频学习';
    $('video-form-note').hidden = !mode;
    $('video-form-note').textContent = mode === 'fresh' ? '保留同一参考和学习目标，从零创作。旧源码、布局和专用方法不会作为起点；可在下方填写精简的问题。'
      : mode === 'transfer' ? '本次将独立验证你选定作品的方法能否用于不同内容。确认认可该作品的效果，再设置预算开始；原作品和原实验保持。'
      : mode === 'retry' ? '保留原来的目标、参考、标准、预算和确切知识版本，重试失败环节。需要改变要求或预算时，请发起继续优化或从零重做。'
        : '保留同一参考和学习目标，在已有作品上继续改善。下方意见会冻结进下一次实验，不修改历史需求。';
    for (const id of ['video-name', 'video-goal', 'video-width', 'video-height', 'video-start', 'video-end']) $(id).required = !mode;
    syncReferenceSource();
    $('video-feedback').required = mode === 'continue';
    $('video-use-wikiskill').checked = mode === 'retry' ? latestVideoExperiment(controller.state.detail)?.frozen?.use_wikiskill !== false : true;
    restoreLearningControls(doc, 'video', mode ? latestVideoExperiment(controller.state.detail)?.frozen : {});
    $('video-skill-help').hidden = ['retry', 'transfer'].includes(mode);
    show('form'); render(controller.state); (['transfer', 'retry'].includes(mode) ? $('video-submit') : mode ? $('video-feedback') : $('video-name')).focus();
  };
  controller = new VideoLibraryController({request, root, storage, uuid, schedule, unschedule, onChange: render,
    catalogFilters, onCatalog, detailVisible: () => shown === 'detail' || Boolean(formMode)});
  $('video-refresh').addEventListener('click', () => void controller.refresh());
  $('video-new').addEventListener('click', () => openForm()); $('video-empty-new').addEventListener('click', () => openForm());
  $('video-pending-retry').addEventListener('click', () => void controller.replayPending());
  $('video-form-close').addEventListener('click', () => { clearPreview(); show(formMode ? 'detail' : 'home'); render(controller.state); });
  $('video-browse-films').addEventListener('click', () => setBrowseMode('films'));
  $('video-browse-samples').addEventListener('click', () => setBrowseMode('samples'));
  $('video-search').addEventListener('input', () => {
    const state = browseState[browseMode];
    state.query = $('video-search').value;
    state.page = 1;
    renderCards();
    if (controller.state.catalog?.pagination) {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => void controller.refresh(), 200);
    }
  });
  $('video-prev').addEventListener('click', () => {
    const state = browseState[browseMode];
    state.page = Math.max(1, state.page - 1);
    renderCards();
    if (controller.state.catalog?.pagination) return controller.refresh();
  });
  $('video-next').addEventListener('click', () => {
    browseState[browseMode].page++; renderCards();
    if (controller.state.catalog?.pagination) return controller.refresh();
  });
  $('video-learning-options')?.addEventListener('change', () => updateLearningControls(doc, 'video', controller.state.catalog,
    {locked: controller.state.busy || Boolean(controller.state.pending), retry: ['retry', 'transfer'].includes(formMode)}));
  $('video-reference').addEventListener('change', () => {
    controller.clearAnalysis();
    $('video-reference-source').value = 'upload';
    $('video-reference-id').value = ''; $('video-saved-reference').value = ''; syncReferenceSource();
    clearPreview(); const host = $('video-reference-preview'); host.replaceChildren(); host.hidden = true;
    const file = $('video-reference').files?.[0]; if (!file) return;
    try {
      validateReferenceFile(file); previewUrl = URLObject.createObjectURL(file);
      const image = el(doc, 'video'); image.src = previewUrl; image.controls = true; image.preload = 'metadata'; image.setAttribute('aria-label', '待上传的参考视频');
      host.append(image, el(doc, 'p', 'small muted', file.name)); host.hidden = false; controller.setMessage('');
    } catch (error) { $('video-reference').value = ''; controller.setMessage(errorMessage(error)); }
  });
  $('video-saved-reference').addEventListener('change', () => {
    controller.clearAnalysis();
    $('video-analysis-id').value = ''; $('video-segment-index').value = '';
    const referenceId = $('video-saved-reference').value;
    selectSavedReference(referenceId);
    if (referenceId) { $('video-reference').value = ''; clearPreview(); $('video-reference-preview').hidden = true; }
    render(controller.state);
  });
  const changeRemoteSource = () => {
    controller.clearAnalysis(); $('video-reference-id').value = ''; $('video-saved-reference').value = '';
    $('video-analysis-id').value = ''; $('video-segment-index').value = '';
    clearPreview(); $('video-reference-preview').replaceChildren(); $('video-reference-preview').hidden = true;
    syncReferenceSource();
  };
  $('video-reference-source').addEventListener('change', () => {
    $('video-reference').value = ''; changeRemoteSource();
    if ($('video-reference-source').value === 'saved' && !pickerLoaded) return loadPickerPage();
  });
  $('video-saved-search').addEventListener('input', () => {
    clearTimeout(pickerTimer);
    pickerTimer = setTimeout(() => void loadPickerPage(), 200);
  });
  $('video-source-url').addEventListener('input', changeRemoteSource);
  for (const id of ['video-start', 'video-end', 'video-reference']) $(id).addEventListener('input', () => {
    $('video-analysis-id').value = ''; $('video-segment-index').value = '';
  });
  const analyze = async analysis_mode => {
    try {
      await analyzeVideoSelection(controller, {reference_id: $('video-reference-id').value, goal: $('video-goal').value,
        reference_source: $('video-reference-source').value, source_url: $('video-source-url').value,
        analysis_mode, analysis_minutes: $('video-analysis-minutes').value}, $('video-reference').files?.[0], referenceId => {
          selectSavedReference(referenceId, controller.state.analysis?.reference_observation);
        });
    } catch (error) {controller.setMessage(errorMessage(error));}
  };
  $('video-analyze').addEventListener('click', () => analyze('full'));
  $('video-analyze-incremental').addEventListener('click', () => analyze('incremental'));
  $('video-form').addEventListener('submit', async event => {
    event.preventDefault(); if (controller.locked()) return;
    const fields = Object.fromEntries(new FormData($('video-form')));
    if (formMode === 'transfer') Object.assign(fields, {base_candidate_id: transferCandidateId, approved_project_id: transferProjectId, approve_candidate: true});
    else {
      fields.use_wikiskill = $('video-use-wikiskill').checked; fields.learn_audio = $('video-learn-audio').checked;
      Object.assign(fields, readLearningControls(doc, 'video'));
      if (formMode === 'continue') fields.base_candidate_id = videoDefaultCandidate(controller.state.detail, selectedId)?.id;
    }
    try {
      const success = formMode ? await controller.experiment({...fields, mode: formMode}) : await controller.start(fields, $('video-reference').files?.[0]);
      if (success && controller.state.detail) { clearPreview(); show('detail'); selectedId = null; render(controller.state); void controller.refresh(); }
    } catch (error) { controller.setMessage(errorMessage(error)); }
  });
  const ready = controller.refresh().then(async () => {
    if (!location?.search || controller.closed) return;
    const params = new URLSearchParams(location.search);
    const projectId = params.get('project_id') ?? params.get('project');
    const analysisId = params.get('analysis_id') ?? params.get('analysis');
    const referenceId = params.get('reference_id') ?? params.get('reference');
    try {
      if (projectId) await openProject(videoId(projectId));
      else if (analysisId) {
        const found = referenceId ? null : await request(videoCatalogPath({view: 'references', limit: 1,
          analysis_id: videoId(analysisId)}));
        const id = referenceId ?? (found?.owner_key === controller.state.owner_key ? found?.lookup?.analysis?.reference_id : null);
        if (id) await openAnalysis(videoId(analysisId), 'home', videoId(id));
      }
    } catch (error) { controller.setMessage(errorMessage(error)); }
  });
  return {controller, ready, destroy: () => {
    clearPreview(); clearTimeout(searchTimer); clearTimeout(pickerTimer); controller.destroy();
  }};
}
if (typeof document !== 'undefined' && document.getElementById('video-library-app')) mountVideoLibrary(document);
