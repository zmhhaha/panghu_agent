const FPS = 24, MAX_FRAMES = FPS * 12;
const STATUS = { queued: '排队中', rendering: '渲染中', cancelling: '取消中',
  completed: '可播放', failed: '渲染失败', cancelled: '已取消' };
const ACTIVE = new Set(['queued', 'rendering', 'cancelling']);

const gpuStages = new Map(Object.entries({
  input: '校验输入', startup: '启动渲染器', audio: '混音', capture: '采集画面',
  encode: '编码', verify: '校验结果', export: '导出',
}));
const gpuReasons = new Map(Object.entries({
  claim_timeout: '未及时领取', render_timeout: '渲染超时', lease_expired: '执行租约过期',
  deadline_exceeded: '超过截止时间', input_invalid: '输入无效', result_invalid: '结果无效',
  render_transport_failed: '传输失败', render_failed: '渲染失败',
}));

export function gpuFallbackLabel(failure) {
  if (typeof failure?.job_id !== 'string' || !/^[a-f0-9]{32}$/.test(failure.job_id)) return '';
  const parts = [`GPU ${gpuReasons.get(failure.error) ?? '渲染失败'}，已转交服务器`];
  const d = failure.diagnostic;
  if (d?.schema === 'video.render-failure.v1' && gpuStages.has(d.stage)
      && typeof d.code === 'string' && /^[a-z][a-z0-9_]{0,95}$/.test(d.code)) {
    parts.push(gpuStages.get(d.stage));
    if (d.comparison === 'repeat') parts.push('重新绘制结果不一致');
    if (d.comparison === 'idle') parts.push('静置后画面仍有变化');
    const valid = (v, max) => Number.isInteger(v) && v >= 0 && v <= max;
    if (valid(d.frame, 14399)) parts.push(`全片第 ${d.frame} 帧`);
    if (valid(d.changed_pixels, 2073600)) parts.push(`差异 ${d.changed_pixels} 像素`);
    if (valid(d.max_delta, 255)) parts.push(`最大通道差 ${d.max_delta}/255`);
    parts.push(d.code);
  }
  return [...parts, `GPU 任务 ${failure.job_id}`].join(' · ');
}

export function appendShotPipeline(text, node, pipeline, index) {
  const candidate = pipeline?.candidate;
  if (candidate?.index === index) {
    const status = { queued: '排队中', running: '创作中', ready: '候选已生成，等待前段确认',
      discarding: '正在撤回候选', discarded: '已撤回候选', failed: '未完成' };
    node.append(text('span', `提前创作 · ${status[candidate.status] ?? '状态待确认'}${candidate.error ? ' · '+candidate.error : ''}`));
  }
  const handoff = pipeline?.handoffs?.find(row => row.index === index);
  if (!handoff) return;
  const label = { check: '请核对跨场素材', shared: `跨场复用 ${handoff.shared_count} 项素材`,
    transition: '转场承接，待目视复核' }[handoff.status];
  if (label) node.append(text('span', [label, handoff.detail].filter(Boolean).join(' · '),
    handoff.status === 'check' ? 'shot-handoff-check' : 'shot-handoff'));
}

// Keep the player's DOM and the user's unsubmitted range independent of run refreshes.
export function createLocalPreview({text, run, index, request, makeRequestKey, current, onPlay}) {
  const path = `/api/v1/production-runs/${encodeURIComponent(run.id)}/local-previews`;
  const version_id = run.items[index].module_version_id;
  const segment = run.production_timeline?.segments?.[index];
  const earliest = run.production_timeline?.segments?.[Math.max(0, index-1)]?.start_frame;
  const root = text('details', null, 'local-preview'), summary = text('summary', '局部预览');
  const bar = text('div', null, 'local-preview-actions');
  const note = text('span'), result = text('span'), video = text('video');
  result.setAttribute('role', 'status');
  video.controls = true;
  video.preload = 'none';
  video.hidden = true;
  video.setAttribute('aria-label', `段落 ${index+1} 的局部预览`);
  video.addEventListener('play', () => current() && root.open ? onPlay(video) : video.pause());
  video.addEventListener('error', () => { if (!video.hidden) note.textContent = '视频暂不可用，请刷新预览状态。'; });
  const button = label => {
    const control = text('button', label, 'button secondary');
    control.type = 'button';
    return control;
  };
  const cut = button(index ? '预览与上段衔接' : '预览开头 6 秒');
  const range = button('预览所选区间'), cancel = button('取消局部预览'), reload = button('刷新状态');
  const field = (label, value) => {
    const wrapper = text('label', label), input = text('input');
    input.type = 'number';
    input.step = '1';
    input.min = String(earliest);
    input.max = String(segment.end_frame);
    input.value = String(value);
    wrapper.append(input);
    bar.append(wrapper);
    return input;
  };
  root.append(summary, text('span', '仅供检查画面和衔接，不计入正式预演、验收或交付。'));
  let start, end;
  if (segment && Number.isInteger(earliest)) {
    root.append(text('span', `本段 [${segment.start_frame}, ${segment.end_frame}) · 全片帧号，24 帧/秒 · 最长 12 秒`));
    start = field('起始帧', segment.start_frame);
    end = field('结束帧（不含）', Math.min(segment.end_frame, segment.start_frame + 6*FPS));
    bar.append(range);
  }
  bar.append(cut, cancel, reload);
  root.append(bar, result, note, video);

  let timer, job, busy = false, disposed = false, loaded = false, source;
  const matches = row => row?.run_id === run.id && row.index === index && row.version_id === version_id
    && Array.isArray(row.versions) && row.versions.length === index+1
    && row.versions.every((version,i) => version === run.items[i].module_version_id)
    && typeof row.id === 'string' && !!row.id && Object.hasOwn(STATUS, row.status);
  function update() {
    const active = ACTIVE.has(job?.status);
    cut.disabled = range.disabled = busy || !loaded || active;
    reload.disabled = busy;
    cancel.hidden = !active;
    cancel.disabled = busy || !active || job.status === 'cancelling';
    summary.textContent = job ? `局部预览 · ${STATUS[job.status]}` : '局部预览';
    const window = job?.frame_window;
    result.textContent = job ? [job.mode === 'cut' ? (index ? '跨场衔接' : '开头') : '自选区间',
      window && `[${window.start_frame}, ${window.end_frame})`, STATUS[job.status], job.error,
      gpuFallbackLabel(job.gpu_failure)].filter(Boolean).join(' · ') : '';
    const next = job?.status === 'completed' && job.video_url ? job.id : null;
    if (source !== next) {
      video.pause();
      source = next;
      video.hidden = !next;
      if (next) video.src = `${path}/${encodeURIComponent(next)}/video`;
      else video.removeAttribute('src');
    }
  }
  async function fetchJob(action, body) {
    if (disposed || busy || !current() || !root.open) return;
    clearTimeout(timer);
    const submit = action === 'start' || action === 'cancel';
    const single = action === 'poll' || action === 'cancel';
    const url = single ? path + '/' + encodeURIComponent(job.id) + (submit ? '/cancel' : '') : path;
    busy = true;
    note.textContent = submit ? '正在提交…' : action === 'list' ? '正在读取预览…' : '';
    update();
    try {
      const response = await request(url, submit ? {method:'POST', body, idempotencyKey:makeRequestKey()} : {});
      if (disposed || !current()) return;
      if (action === 'list') job = response.items.find(matches);
      else {
        if (!matches(response) || (single && response.id !== job.id)) throw new Error('preview_mismatch');
        job = response;
      }
      loaded = true;
      note.textContent = '';
    } catch (error) {
      if (disposed || !current()) return;
      loaded = false;
      note.textContent = (error?.status ? error.message : '暂时无法确认局部预览状态。') + ' 请刷新状态后重试。';
    } finally {
      busy = false;
      if (!disposed && current()) {
        update();
        if (loaded && root.open && ACTIVE.has(job?.status)) timer = setTimeout(() => fetchJob('poll'), 2500);
      }
    }
  }
  range.addEventListener('click', () => {
    if (range.disabled || !start || !end) return;
    const a = Number(start.value), b = Number(end.value);
    if (!start.value || !end.value || !Number.isInteger(a) || !Number.isInteger(b) || a < earliest || b > segment.end_frame
        || b <= a || b-a > MAX_FRAMES || b <= segment.start_frame || a >= segment.end_frame) {
      note.textContent = `请填写 [${earliest}, ${segment.end_frame}) 内的整数帧号，区间须覆盖本段，长度为 1 至 288 帧。`;
      return;
    }
    return fetchJob('start', {index, version_id, mode:'range', start_frame:a, end_frame:b});
  });
  cut.addEventListener('click', () => !cut.disabled && fetchJob('start', {index, version_id, mode:'cut'}));
  cancel.addEventListener('click', () => !cancel.disabled && fetchJob('cancel', {}));
  reload.addEventListener('click', () => fetchJob('list'));
  root.addEventListener('toggle', () => {
    if (root.open) return fetchJob('list');
    clearTimeout(timer);
    video.pause();
  });
  update();
  return {root, video, destroy() {
    disposed = true;
    clearTimeout(timer);
    video.pause();
    video.removeAttribute('src');
  }};
}
