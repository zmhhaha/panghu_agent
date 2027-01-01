/** Candidate recordings never use a production run's audio checkpoint. */
export const recordingStatus = {
  writing: '文稿策划', ready: '等待开始配音', needs_segmentation: '需重新分段',
  recording: '正在配音与对齐', alignment_required: '等待逐词对齐',
  failed: '配音未完成', duration_exceeded: '未达到制作时长要求，需修改文稿或重录',
  awaiting_confirmation: '录音与时间轴待确认', confirmed: '时间轴已确认',
};
const unitStatus = { pending: '待录制', recording: '录制中', waiting_alignment: '待对齐', aligning: '对齐中', aligned: '已对齐',
  manual_required: '待人工处理', failed: '未完成', confirmed: '已确认' };
const qwen = 'Qwen3-TTS-12Hz-1.7B-CustomVoice';
const maxFilmSeconds = 600;
const styles = new Map([['conversational', '自然讲述'], ['neutral', '平稳解说'], ['lively', '活泼讲述']]);
const warningLabels = new Map([
  ['pitch_shift', '音高变化较大'], ['spectrum_shift', '音色变化较大'],
  ['quiet_signal', '录音电平偏低'], ['peak_limited', '峰值限制了响度调整'],
  ['unmeasured', '本段未完成声音测量'],
]);
const gpuTextLimit = 240;
const gpuWarningThreshold = 160;
export function gpuTextGuide({ limit = gpuTextLimit, warning_threshold = gpuWarningThreshold }) {
  return `每段超过 ${warning_threshold} 个字符仅提醒，最多 ${limit} 个字符，单段音频最长 60 秒。`;
}

export function longTextNotice(positions, threshold = gpuWarningThreshold) {
  return `第 ${positions.join('、')} 段超过 ${threshold} 个字符，仍可录制。建议试听时检查句尾和语速。`;
}
const speakers = new Map([
  ['Vivian', '明亮女声'], ['Serena', '温柔女声'], ['Uncle_Fu', '低沉男声'],
  ['Dylan', '北京男声'], ['Eric', '成都男声'], ['Ryan', '英语男声'],
  ['Aiden', '美式男声'], ['Ono_Anna', '日语女声'], ['Sohee', '韩语女声'],
]);
export const providerLabel = model => model === qwen ? 'Qwen3-TTS · 本地 GPU' : model === 'kokoro-rk3588' ? 'Kokoro · 集群' : model;
const voiceLabel = name => speakers.has(name) ? name + ' · ' + speakers.get(name) : name;
const pendingLabel = unit => unit.status !== 'waiting_gpu' ? unitStatus[unit.status] ?? '待处理'
  : ({ queued: '等待 GPU 接单', running: 'GPU 正在合成', offline: '等待 GPU 队列恢复' })[unit.gpu_state] ?? '等待 GPU 回传';
export function recordingLabel(recording) {
  const waiting = [...(recording.samples ?? []), ...(recording.units ?? [])].find(u => u.status === 'waiting_gpu');
  return recording.status === 'recording' && waiting ? pendingLabel(waiting) : recordingStatus[recording.status] ?? '配音与对齐';
}
const errors = {
  candidate_gpu_text_too_long: `每段播读文本最多 ${gpuTextLimit} 个字符，请先精简超限段落。`,
  candidate_gpu_text_invalid: '播读文本含有不支持的字符，请检查后重新提交。',
  speech_invalid_input: '请检查旁白内容和读音标注。',
  candidate_gpu_instruction_invalid: '请检查语气要求，每段最多 300 个字符。',
  candidate_gpu_settings_invalid: '请重新选择 Qwen3-TTS 音色，语速固定为 1 倍。',
  candidate_speech_unavailable: '配音服务暂时不可用，请稍后查看进度。',
  candidate_gpu_failed: 'GPU 配音未完成，请检查工作端后重试。',
};
export const recordingErrorLabel = code => Object.hasOwn(errors, code) ? errors[code] : undefined;
const seconds = n => Math.round(n * 100) / 100 + ' 秒';
const expired = unit => Number.isFinite(unit.grant_expires_at) && unit.grant_expires_at * 1000 <= Date.now();
export const invalidRecordingGrant = recording => recording?.units?.some(unit =>
  unit.grant_id && (unit.grant_revoked || expired(unit))) ?? false;
export const hasRecordingAdoption = project =>
  project?.joint_plan?.recording_first === true || Boolean(project?.joint_plan?.recording_adoption);

export function recordingAvailable(context) {
  return context.configured && context.stagedPlanning && context.recordingFirst === true
    && context.project?.workflow_mode === 'manual' && context.project.workflow_brief_audio_mode !== 'silent';
}

export function recordingOptions(draft) {
  if (!draft.recording_first) return {};
  const options = { recording_first: true };
  if (draft.recording_model) options.recording_model = draft.recording_model;
  const mode = draft.duration_mode;
  if (!mode) return options;
  const value = Number(draft.duration_seconds);
  if (!['target', 'maximum'].includes(mode) || !Number.isInteger(value) || value < 1 || value > maxFilmSeconds) {
    throw new Error('请填写 1 至 600 的整秒时长。');
  }
  return { ...options, duration_policy: Object.freeze({ mode, seconds: value }) };
}

export function createRecordingReview({ document, submit, refresh, onError }) {
  const panel = document.getElementById('joint-plan-recording');
  const players = [];
  let signature, draft, stopPreview;
  function pause() {
    stopPreview?.();
    for (const player of players) player.pause?.();
  }
  function node(tag, content, className) {
    const element = document.createElement(tag);
    if (content != null) element.textContent = content;
    if (className) element.className = className;
    return element;
  }
  function field(parent, label, control) {
    const wrapper = node('label', label, control.type === 'checkbox' ? 'checkbox-label' : '');
    wrapper.append(control);
    parent.append(wrapper);
    return control;
  }
  function select(parent, label, values, selected, format, disabled) {
    const input = field(parent, label, node('select'));
    for (const value of values) {
      const option = node('option', format(value));
      option.value = value;
      input.append(option);
    }
    input.value = selected;
    input.disabled = disabled;
    return input;
  }
  function player(parent, src, title) {
    if (typeof src !== 'string' || !src.startsWith('/api/v1/')) return;
    const audio = node('audio');
    audio.controls = true;
    audio.preload = 'none';
    audio.src = src;
    audio.setAttribute('aria-label', title);
    audio.addEventListener('play', () => {
      for (const other of players) if (other !== audio) other.pause?.();
    });
    players.push(audio);
    parent.append(audio);
    return audio;
  }
  function markOnsets(transcript, audio, unit) {
    if (!audio || !Array.isArray(unit.anchors) || !unit.anchors.length || !Number.isFinite(unit.duration_seconds)) return;
    const chars = Array.from(unit.narration);
    const parts = [], targets = [];
    let last = 0, previous = -1;
    for (const { start, end, start_seconds: time } of unit.anchors) {
      if (!Number.isInteger(start) || !Number.isInteger(end) || start < last || end <= start || end > chars.length
        || !Number.isFinite(time) || time < 0 || time <= previous || time >= unit.duration_seconds) return;
      if (start > last) parts.push(node('span', chars.slice(last, start).join('')));
      const word = node('button', chars.slice(start, end).join(''), 'recording-word');
      word.type = 'button';
      word.title = '从 ' + seconds(time) + ' 试听';
      word.addEventListener('click', async () => {
        if (!players.includes(audio)) return;
        try {
          audio.currentTime = time;
          await audio.play();
        } catch (error) {
          if (error.name !== 'AbortError' && players.includes(audio)) onError(new Error('此段录音暂时无法播放。'));
        }
      });
      parts.push(word);
      targets.push({ word, time });
      previous = time;
      last = end;
    }
    if (last < chars.length) parts.push(node('span', chars.slice(last).join('')));
    transcript.replaceChildren(...parts);
    let current;
    const sync = () => {
      const active = audio.ended ? null : targets.findLast(t => t.time <= audio.currentTime);
      if (active === current) return;
      current?.word.classList.toggle('audio-word-current', false);
      active?.word.classList.toggle('audio-word-current', true);
      current = active;
    };
    for (const event of ['timeupdate', 'seeking', 'play', 'ended']) audio.addEventListener(event, sync);
  }
  function showNarrationReview(row, audio, unit) {
    const review = unit.narration_review;
    const report = review?.result;
    if (report?.mode !== 'objective_only' || review.source?.audio_sha256 !== unit.audio_sha256
      || review.source?.recording_unit_id !== unit.recording_unit_id || !Array.isArray(report.objective)) return;
    const details = node('details', null, 'joint-plan-method');
    const stats = candidate => {
      const values = report.objective.filter(item => item.candidate === candidate);
      const metric = name => values.find(item => item.metric === name)?.value;
      const info = [];
      if (Number.isFinite(metric('duration'))) info.push(seconds(metric('duration')));
      if (Number.isFinite(metric('integrated_loudness'))) info.push('响度 ' + metric('integrated_loudness') + ' LUFS');
      if (Number.isFinite(metric('true_peak'))) info.push('真峰值 ' + metric('true_peak') + ' dBTP');
      if (Number.isFinite(metric('quiet_region_count'))) info.push('低电平区间 ' + metric('quiet_region_count') + ' 处');
      else info.push('仅取得时长');
      return info.join(' · ');
    };
    details.append(node('summary', '旁白客观检测 · 未进行听评'),
      node('p', '本次录音 · ' + stats('X'), 'field-note'));
    const note = {measurement_timeout: '本次音频测量超时，已保留录音。',
      measurement_unavailable: '本次音频测量不可用，已保留录音。',
      retained: '已复用同一录音和同一版本评价规则的测量记录。'}[review.measurement_status];
    if (note) details.append(node('p', note, 'field-note'));
    if (review.baseline) details.append(node('p', '同文上次录音 · ' + stats('Y'), 'field-note'));
    details.append(node('p', '评价规则 v' + report.skill_version
      + ' · 低电平区间可能包含正常换气和停顿。自然度、读音和节奏需试听确认。', 'field-note'));
    const jumps = node('div', null, 'recording-actions');
    for (const start of report.objective.filter(item => item.candidate === 'X' && item.metric === 'quiet_start')) {
      const end = report.objective.find(item => item.candidate === 'X' && item.metric === 'quiet_end'
        && item.scope === start.scope)?.value;
      if (!audio || !Number.isFinite(start.value) || !Number.isFinite(end)
        || start.value < 0 || end <= start.value || end > unit.duration_seconds) continue;
      const jump = node('button', '试听 ' + seconds(start.value) + ' 至 ' + seconds(end), 'button secondary');
      jump.type = 'button';
      jump.addEventListener('click', async () => {
        if (!players.includes(audio)) return;
        try {
          audio.currentTime = Math.max(0, start.value - .35);
          await audio.play();
        } catch (error) {
          if (error.name !== 'AbortError' && players.includes(audio)) onError(new Error('此段录音暂时无法播放。'));
        }
      });
      jumps.append(jump);
    }
    if (jumps.children.length) details.append(node('p', '可定位试听最多 8 个较长区间，播放从区间前约 0.35 秒开始。', 'field-note'), jumps);
    row.append(details);
  }
  function renderPreview(recording, { shots, onViewRecording }, key) {
    const { units = [], total_seconds: total } = recording;
    const bar = node('div', null, 'recording-actions');
    const stats = [recordingLabel(recording), units.length + ' 段录音'];
    if (Number.isFinite(total)) stats.push(seconds(total));
    if (shots.length) stats.push(shots.length + ' 个分镜');
    bar.append(node('h3', '分镜试听'), node('span', stats.join(' · '), 'field-note'));
    if (onViewRecording) {
      const back = node('button', '返回配音与对齐', 'text-button');
      back.type = 'button';
      back.addEventListener('click', () => { if (signature === key) onViewRecording(); });
      bar.append(back);
    }
    panel.append(bar);
    if (!shots.length || recording.status !== 'confirmed') {
      panel.append(node('p', '时间轴确认并生成分镜后，可按镜头试听。', 'field-note'));
      return;
    }
    const choices = node('div', null, 'recording-shots');
    const selectShot = select(choices, '选择镜头', shots.map((_, index) => String(index)), '0', index => {
      const excerpt = shots[index].cue?.excerpt;
      return '镜头 ' + (Number(index) + 1) + (excerpt ? ' · ' + excerpt : '');
    }, false);
    const detail = node('div', null, 'recording-shot-detail');
    detail.setAttribute('aria-live', 'polite');
    choices.append(detail);
    panel.append(choices);
    function showShot() {
      if (signature !== key) return;
      stopPreview?.();
      stopPreview = null;
      detail.replaceChildren();
      const shot = shots[selectShot.value];
      if (!shot) return;
      const { start_seconds: start, end_seconds: end, cue } = shot;
      const matches = units.filter(unit => shot.segment_id && unit.segment_id === shot.segment_id);
      const unit = matches.length === 1 && matches[0];
      if (unit?.status !== 'confirmed' || !Number.isFinite(start) || !Number.isFinite(end)
          || !Number.isFinite(unit.duration_seconds) || start < 0 || end <= start || end > unit.duration_seconds
          || typeof unit.audio_url !== 'string' || !unit.audio_url.startsWith('/api/v1/')) {
        detail.append(node('p', '本镜没有可核对的录音区间，请查看配音与对齐。', 'field-note'));
        return;
      }
      const validCue = cue?.excerpt && Number.isFinite(cue.at_seconds)
        && start <= cue.at_seconds && cue.at_seconds < end
        && unit.anchors?.some(anchor => anchor.start === cue.start && anchor.start_seconds === cue.at_seconds);
      const info = ['第 ' + (units.indexOf(unit) + 1) + ' 段', unit.voice,
        '段内 ' + start + '–' + seconds(end),
        validCue ? '动作词点「' + cue.excerpt + '」' + seconds(cue.at_seconds) : '暂无可定位的动作词点'];
      detail.append(node('p', info.filter(Boolean).join(' · ')));
      const controls = node('div', null, 'recording-actions');
      detail.append(controls);
      stopPreview = clipControls(unit.audio_url, controls, start, end, validCue ? cue.at_seconds : null);
    }
    selectShot.addEventListener('change', showShot);
    showShot();
  }

  function clipControls(url, controls, start, end, cueTime) {
    let current, buffer;
    const stop = node('button', '停止试听', 'text-button');
    stop.type = 'button';
    stop.disabled = true;
    function finish() {
      const previous = current;
      current = null;
      stop.disabled = true;
      if (!previous) return;
      previous.controller.abort();
      if (previous.source) {
        previous.source.onended = null;
        previous.source.stop();
        previous.source.disconnect();
      }
      previous.context?.close();
    }
    function listen(label, time) {
      const button = node('button', label, 'button secondary');
      button.type = 'button';
      button.addEventListener('click', async () => {
        if (stopPreview !== finish) return;
        finish();
        const attempt = { controller: new AbortController() };
        current = attempt;
        stop.disabled = false;
        try {
          // WAV responses can be non-seekable. Schedule the exact interval on
          // the decoded recording, independent of HTML media seek support.
          const view = document.defaultView;
          const context = new view.AudioContext();
          attempt.context = context;
          await context.resume();
          if (current !== attempt) return;
          if (!buffer) {
            const response = await view.fetch(url, { signal: attempt.controller.signal, mode: 'same-origin' });
            if (!response.ok) throw new Error('Recording unavailable');
            const decoded = await context.decodeAudioData(await response.arrayBuffer());
            if (current !== attempt) return;
            buffer = decoded;
          }
          if (time >= buffer.duration || end > buffer.duration + .001) throw new Error('Invalid recording window');
          const source = context.createBufferSource();
          source.buffer = buffer;
          source.connect(context.destination);
          source.onended = () => { if (current === attempt) finish(); };
          source.start(0, time, end - time);
          attempt.source = source;
        } catch (error) {
          if (current !== attempt) return;
          finish();
          if (error.name !== 'AbortError') onError(new Error('本镜录音暂时无法播放。'));
        }
      });
      controls.append(button);
    }
    listen('试听本镜', start);
    if (cueTime !== null) listen('从词点试听', cueTime);
    stop.addEventListener('click', finish);
    controls.append(stop);
    return finish;
  }

  function listeningGuide(script, recording) {
    const { preview_clock: clock, units } = recording;
    panel.append(node('p', '请连续试听，判断停顿、重音和情绪能否让人听懂故事的转折。自动检测不能判断这些听感。', 'field-note'));
    // Show boundaries from this exact preview. A WAV stream may not support seeking.
    const byId = new Map(script.segments.map(row => [row.segment_id, row]));
    if (!Number.isInteger(clock?.fps) || clock.fps <= 0 || !Array.isArray(clock.segments)
        || clock.segments.length !== units.length || !clock.segments.every((row, i) =>
          row.segment_id === units[i].segment_id && byId.has(row.segment_id)
          && Number.isInteger(row.start_frame) && Number.isInteger(row.end_frame) && row.end_frame > row.start_frame
          && row.start_frame === (i ? clock.segments[i - 1].end_frame : 0))
        || clock.segments.at(-1)?.end_frame / clock.fps !== recording.total_seconds) return;
    const time = frame => {
      const ms = Math.round(frame * 1000 / clock.fps);
      return String(Math.floor(ms / 60000)).padStart(2, '0') + ':' + (ms % 60000 / 1000).toFixed(3).padStart(6, '0');
    };
    const guide = node('details', null, 'joint-plan-method');
    guide.append(node('summary', '导演 · 全片叙事与段落时码（含停顿）'),
      node('p', script.continuity, 'preserve-whitespace'));
    for (const [i, row] of clock.segments.entries()) {
      const segment = byId.get(row.segment_id);
      guide.append(node('h5', `${time(row.start_frame)}–${time(row.end_frame)} · 第 ${i + 1} 段 · ${segment.title}`),
        node('p', segment.understanding, 'preserve-whitespace'));
    }
    panel.append(guide);
  }

  function render(projectId, operation, recording, editable, enabled, canRevoke = false, preview = null, direction = null) {
    const invalidGrant = invalidRecordingGrant(recording);
    const resuming = operation?.status === 'timed_out' && operation.staged?.recording_resume_available;
    const targeted = operation?.staged?.recorded_revision_available;
    const key = JSON.stringify([projectId, operation?.id, recording?.sha256, recording?.status, recording?.providers,
      recording?.preview_url, recording?.preview_clock, direction, recording?.narration_style, recording?.duration_check,
      editable, enabled, canRevoke, invalidGrant, preview?.source, resuming, targeted,
      preview?.shots.map(s => [s.shot_id, s.segment_id, s.start_seconds, s.end_seconds, s.cue])]);
    if (signature === key) return;
    signature = key;
    pause();
    stopPreview = null;
    players.length = 0;
    panel.replaceChildren();
    panel.setAttribute('aria-label', preview ? '分镜试听' : '配音与对齐');
    panel.hidden = !recording || recording.status === 'writing';
    if (panel.hidden) return;
    const { status, units = [], voices = [], samples = [], duration_policy: policy, total_seconds: total } = recording;
    const send = (action, fields = {}) => {
      if (enabled && (action === 'revoke' ? canRevoke : editable) && signature === key) {
        return submit(projectId, operation, action, fields);
      }
    };
    function command(parent, label, action, fields = () => ({}), primary = false) {
      const button = node('button', label, primary ? 'button primary' : 'button secondary');
      button.type = 'button';
      button.disabled = !enabled;
      button.dataset.recordingAction = action;
      if (resuming && !['start', 'confirm_timeline', 'revise_narration'].includes(action)) button.hidden = true;
      button.addEventListener('click', () => {
        if (!button.disabled) return send(action, fields());
      });
      parent.append(button);
      return button;
    }
    function consent(parent, agreement, label, action, fields) {
      const controls = node('div', null, 'recording-actions');
      const checkbox = node('input');
      Object.assign(checkbox, { type: 'checkbox', checked: false, disabled: !enabled });
      field(controls, agreement, checkbox);
      const button = command(controls, label, action, () => fields);
      button.disabled = true;
      checkbox.addEventListener('change', () => { button.disabled = !enabled || !checkbox.checked; });
      parent.append(controls);
    }
    function showGrant(row, unit) {
      const until = Number.isFinite(unit.grant_expires_at)
        ? ' · 到期时间 ' + new Date(unit.grant_expires_at * 1000).toLocaleString('zh-CN', { hour12: false }) : '';
      const invalid = unit.grant_revoked || expired(unit);
      const label = unit.grant_revoked ? '复用授权已撤销' : invalid ? '复用授权已过期' : '已授权复用';
      row.append(node('p', label + until, invalid ? 'explanation-read-error' : 'field-note'));
      if (canRevoke && !unit.grant_revoked && unit.recording_unit_id && status !== 'recording') {
        consent(row, '我确认撤销此段授权，停止后续采用与制作', '撤销复用授权', 'revoke',
          { recording_unit_id: unit.recording_unit_id });
      }
    }
    if (preview) {
      renderPreview(recording, preview, key);
      const reused = units.filter(unit => unit.grant_id);
      if (reused.length) {
        const grants = node('details', null, 'joint-plan-method');
        grants.open = invalidGrant;
        grants.append(node('summary', '录音复用授权 · ' + reused.length + ' 段' + (invalidGrant ? ' · 授权失效' : '')));
        for (const unit of reused) {
          const label = '第 ' + (units.indexOf(unit) + 1) + ' 段';
          const row = node('div', null, 'recording-reuse-option');
          row.append(node('strong', label));
          if (!preview.shots.length) player(row, unit.audio_url, '试听' + label);
          showGrant(row, unit);
          grants.append(row);
        }
        panel.append(grants);
      }
      return;
    }
    panel.append(node('h3', '配音与对齐 · ' + recordingLabel(recording)));
    if (status === 'recording' && [...units, ...samples].some(u => u.status === 'waiting_gpu')) {
      const bar = node('div', null, 'recording-actions');
      const text = node('p', '工作台会自动接收录音。请保持本地 GPU 工作端运行，无需重复提交。', 'field-note');
      text.setAttribute('role', 'status');
      bar.append(text);
      if (editable) {
        const check = node('button', '刷新配音进度', 'button secondary');
        check.type = 'button';
        check.addEventListener('click', async () => {
          if (check.disabled || signature !== key) return;
          check.disabled = true;
          try { await refresh(); } catch (error) { onError(error); }
          finally { check.disabled = false; }
        });
        bar.append(check);
      }
      panel.append(bar);
    }
    const stats = [];
    const check = recording.duration_check;
    const rangeMax = check?.mode === 'hard' ? check.range_seconds?.[1] : null;
    const maxSeconds = Math.min(maxFilmSeconds, Number.isFinite(rangeMax) ? rangeMax : maxFilmSeconds,
      policy?.mode === 'maximum' ? policy.seconds : maxFilmSeconds);
    const exceedsMaximum = Number.isFinite(total) && total > maxSeconds;
    if (Number.isFinite(total)) stats.push('全片 ' + seconds(total) + '（含停顿）');
    if (Number.isFinite(policy?.seconds)) {
      stats.push((policy.mode === 'maximum' ? '上限 ' : '目标 ') + seconds(policy.seconds));
      const difference = total - policy.seconds;
      if (Number.isFinite(total)) stats.push('差额 ' + (difference > 0 ? '+' : '') + seconds(difference));
    }
    if (recording.voice && status !== 'ready') stats.push(recording.model === qwen
      ? 'Qwen3-TTS · 默认音色 ' + recording.voice : recording.voice + ' · ' + (recording.speed ?? 1) + ' 倍速');
    if (recording.model === qwen && styles.has(recording.narration_style)) stats.push(styles.get(recording.narration_style));
    if (stats.length) panel.append(node('p', stats.join(' · '), 'field-note'));
    if (exceedsMaximum) {
      panel.append(node('p', '全片含停顿超过 ' + seconds(maxSeconds) + ' 的硬性上限，请缩短文稿或重录。', 'explanation-read-error'));
    } else if (status !== 'duration_exceeded' && check?.target_warning && policy?.mode !== 'maximum') {
      const target = Number.isFinite(check.target_seconds) ? '（' + seconds(check.target_seconds) + '）' : '';
      panel.append(node('p', '比目标时长' + target + '多出 30 秒以上，试听后仍可确认时间轴。', 'field-note'));
    }
    const previewPath = '/api/v1/joint-plan-operations/' + encodeURIComponent(operation?.id) +
      '/recording-preview/' + recording.sha256;
    if (!invalidGrant && recording.preview_url === previewPath && ['awaiting_confirmation', 'duration_exceeded', 'confirmed'].includes(status)) {
      panel.append(node('h4', '全片连续试听'), node('p', '可听完整的段落衔接和音量变化，也可以在下方逐段试听。', 'field-note'));
      player(panel, previewPath, '全片连续试听');
      if (direction) listeningGuide(direction, recording);
    } else if (direction) {
      panel.append(node('p', '当前没有可用的全片试听。预览就绪后，可对照各段时码连续试听。', 'field-note'));
    }
    const balance = Math.max(0, 54 - (recording.calls ?? 0));
    const sampleBalance = Math.min(balance, 6 - (recording.sample_calls ?? 0));
    let revisionEngine = null, refreshRevision;
    if (editable && ['ready', 'failed', 'alignment_required', 'awaiting_confirmation', 'duration_exceeded'].includes(status)) {
      const rerun = status !== 'ready';
      const keepReused = !rerun && units.some(u => u.grant_id);
      const group = node(rerun ? 'details' : 'div', null, 'recording-settings');
      if (rerun) group.append(node('summary', '调整配音设置，重录有变化的段落'));
      // Samples change the recording digest but must not wipe unsent role choices.
      const source = JSON.stringify([projectId, operation.id, recording.model, recording.voice, recording.speed, recording.narration_style,
        units.map(u => [u.recording_unit_id, u.voice, u.instruction, u.grant_id])]);
      const providers = new Map(recording.providers?.map(item => [item.model, item]));
      if (!recording.providers) providers.set(recording.model, { voice: recording.voice, voices });
      if (draft?.source !== source) draft = { source, model: recording.model, choices: new Map() };
      // Keep unavailable selections visible. A refresh must never choose another engine for the user.
      const engines = [...new Set([...providers.keys(), recording.model, draft.model])];
      const locked = !enabled || keepReused;
      const controls = node('div', null, 'recording-controls');
      if (engines.length > 1) {
        const engine = select(group, '配音引擎', engines, draft.model, providerLabel, locked);
        engine.addEventListener('change', () => {
          if (locked || signature !== key || !engines.includes(engine.value)) return;
          draft.model = engine.value;
          settings();
        });
      }
      function settings() {
        controls.replaceChildren();
        revisionEngine = null;
        const model = draft.model;
        const isGpu = model === qwen;
        const active = model === recording.model;
        const provider = providers.get(model);
        if (!provider) {
          controls.append(node('p', providerLabel(model) + ' 暂不可用。已保留配音选择，请等待恢复或手动切换引擎。', 'explanation-read-error'));
          refreshRevision?.();
          return;
        }
        const available = [...new Set(provider.voices)];
        const withSelection = value => value && !available.includes(value) ? [value, ...available] : available;
        const existingStyle = active && isGpu && styles.has(recording.narration_style) ? recording.narration_style : '';
        const legacy = active && isGpu && !existingStyle && units.some(unit =>
          unit.status !== 'pending' || unit.instruction || unit.audio_url);
        if (!draft.choices.has(model)) {
          draft.choices.set(model, { voice: (active && recording.voice) || provider.voice || available[0] || '', speed: active && !isGpu ? recording.speed ?? 1 : 1,
            style: legacy ? '' : existingStyle || 'conversational',
            parts: units.map(u => active && isGpu && u.voice && u.voice !== recording.voice ? u.voice : '') });
        }
        const choice = draft.choices.get(model);
        const grid = node('div', null, 'explanation-brief-grid');
        const voice = select(grid, isGpu ? '默认音色' : '正式配音音色', withSelection(choice.voice), choice.voice, voiceLabel, locked);
        const speed = field(grid, '语速（倍）', node('input'));
        Object.assign(speed, { type: 'number', min: '0.5', max: '2', step: '0.05', value: String(choice.speed),
          disabled: locked || isGpu });
        controls.append(grid);
        const overLimit = [];
        if (isGpu) {
          const limit = provider.limit ?? gpuTextLimit;
          const threshold = provider.warning_threshold ?? gpuWarningThreshold;
          const warnings = [];
          const style = select(grid, '全片讲述风格', legacy ? ['', ...styles.keys()] : [...styles.keys()],
            choice.style, value => styles.get(value) ?? '保留原有语气', locked);
          style.addEventListener('change', () => { choice.style = style.value; validate(); });
          controls.append(node('p', gpuTextGuide(provider) + '全片统一讲述风格与语速。只有不同角色需要单独选音色。', 'field-note'));
          if (legacy) controls.append(node('p', '保留原有语气时沿用分段设置。切换到统一风格后，提交时会重录受影响的段落。', 'field-note'));
          const parts = node('details', null, 'joint-plan-method');
          parts.open = choice.parts.some(Boolean);
          parts.append(node('summary', '高级设置 · 分配角色音色（' + units.length + ' 段）'));
          units.forEach((unit, i) => {
            const role = choice.parts[i];
            const title = '第 ' + (i + 1) + ' 段';
            if (unit.spoken_length > limit) overLimit.push(i + 1);
            else if (unit.spoken_length > threshold) warnings.push(i + 1);
            const row = node('div', null, 'recording-role');
            row.append(node('p', title + ' · ' + unit.narration, 'preserve-whitespace'));
            const actor = select(row, title + '音色', ['', ...withSelection(role)], role,
              name => name ? voiceLabel(name) : '使用默认音色', locked);
            actor.addEventListener('change', () => { choice.parts[i] = actor.value; validate(); });
            parts.append(row);
          });
          controls.append(parts);
          if (warnings.length) controls.append(node('p', longTextNotice(warnings, threshold), 'field-note'));
          if (overLimit.length) controls.append(node('p', '第 ' + overLimit.join('、') +
            ` 段播读文本超过 ${limit} 个字符，请退回文稿精简超限段落。`, 'explanation-read-error'));
        }
        const explicit = () => ({
          ...(!active || isGpu ? { model } : {}),
          ...(isGpu && choice.style ? { narration_style: choice.style } : {}),
        });
        if (available.length >= 2) {
          const picker = node('details', null, 'joint-plan-method');
          picker.append(node('summary', '音色小样 · 选 2 至 3 种（剩余 ' + sampleBalance + ' 次，计入语音额度）'));
          const options = node('div', null, 'recording-actions');
          const inputs = available.map(name => {
            const box = node('input');
            Object.assign(box, { type: 'checkbox', value: name, disabled: !enabled });
            return field(options, voiceLabel(name), box);
          });
          picker.append(options);
          const chosen = () => inputs.filter(box => box.checked).map(box => box.value);
          const sample = command(picker, '生成小样', 'sample', () => ({ ...explicit(), voices: chosen() }));
          const update = () => {
            const count = chosen().length;
            sample.disabled = !enabled || count < 2 || count > Math.min(3, sampleBalance);
          };
          for (const box of inputs) box.addEventListener('change', update);
          update();
          controls.append(picker);
        }
        const usage = node('p', null, 'field-note'), voiceError = node('p', null, 'explanation-read-error');
        controls.append(usage, voiceError);
        const overrides = () => Object.fromEntries(units.flatMap((unit, i) =>
          choice.parts[i] ? [[unit.segment_id, choice.parts[i]]] : []));
        const start = command(controls, rerun ? '重录有变化的段落' : keepReused ? '仅录制待录段落' : '开始配音',
          'start', () => keepReused ? {} : ({ ...explicit(), ...(voice.value ? { voice: voice.value } : {}),
            speed: isGpu ? 1 : Number(speed.value),
            ...(isGpu ? { segment_voices: overrides() } : {}),
          }), true);
        function validate() {
          if (draft.model !== model) return;
          choice.voice = voice.value;
          choice.speed = Number(speed.value);
          if (isGpu && !active && overLimit.length && !rerun && !keepReused
              && !recording.calls && units.every(unit => unit.status === 'pending')) {
            revisionEngine = { model, voice: available.includes(choice.voice) ? choice.voice : null };
          }
          refreshRevision?.();
          const invalidVoice = !available.includes(choice.voice)
            || choice.parts.some(role => role && !available.includes(role));
          voiceError.textContent = invalidVoice ? '所选音色暂不可用，请检查默认音色和各段音色。' : '';
          const pending = units.filter((u, i) => u.status === 'pending' || !keepReused && (!active
            || choice.speed !== recording.speed || (choice.parts[i] || choice.voice) !== (u.voice || recording.voice)
            || isGpu && choice.style !== existingStyle)).length;
          usage.textContent = '预计录制 ' + pending + ' 段 · 剩余语音额度 ' + balance + ' 次';
          start.disabled = !enabled || invalidVoice || pending > balance || (rerun && !pending) || (keepReused && invalidGrant)
            || !(choice.speed >= .5 && choice.speed <= 2) || overLimit.length > 0;
        }
        voice.addEventListener('change', validate);
        speed.addEventListener('input', validate);
        validate();
      }
      settings();
      group.append(controls);
      panel.append(group);
    }
    for (const sample of samples) {
      const label = ['小样', sample.model && providerLabel(sample.model), sample.voice,
        sample.error ? '生成失败' : !sample.audio_url && pendingLabel(sample)].filter(Boolean);
      panel.append(node('strong', label.join(' · ')));
      player(panel, sample.audio_url, '试听 ' + sample.voice);
    }
    for (const [index, unit] of units.entries()) {
      const row = node('section', null, 'recording-unit');
      const info = [`第 ${index + 1} 段`, pendingLabel(unit)];
      if (recording.model === qwen && unit.voice) info.push(unit.voice);
      if (Number.isFinite(unit.estimated_seconds)) info.push('估时 ' + seconds(unit.estimated_seconds));
      if (Number.isFinite(unit.duration_seconds)) info.push('实录 ' + seconds(unit.duration_seconds));
      if (Number.isFinite(unit.pause_before_seconds) && unit.pause_before_seconds > 0) info.push('段前补停顿 ' + seconds(unit.pause_before_seconds));
      if (Number.isFinite(unit.pause_after_seconds) && unit.pause_after_seconds > 0) info.push('段后补停顿 ' + seconds(unit.pause_after_seconds));
      if (Number.isFinite(unit.mix_gain_db)) info.push('混音增益 ' + (unit.mix_gain_db > 0 ? '+' : '') +
        Math.round(unit.mix_gain_db * 100) / 100 + ' dB');
      if (unit.warning) info.push('估时偏差超过 15%');
      if (unit.status === 'aligned' || unit.status === 'confirmed') info.push(unit.manual ? '人工导入' : '自动对齐');
      const transcript = node('p', unit.narration, 'preserve-whitespace');
      row.append(node('strong', info.join(' · ')), transcript);
      if (unit.recording_hint?.unit_plan === 'split') {
        row.append(node('p', '需重新分段 · ' + (unit.recording_hint.reason || '独立录制'), 'field-note'));
      }
      if (unit.instruction && !recording.narration_style) row.append(node('p', '语气 · ' + unit.instruction, 'field-note'));
      if (Array.isArray(unit.voice_warnings) && unit.voice_warnings.length) {
        const issues = [...new Set(unit.voice_warnings.map(code => warningLabels.get(code) ?? '声音可能不一致'))];
        const retry = editable && balance && status !== 'confirmed' && status !== 'recording' ? '，必要时可重录此段' : '';
        row.append(node('p', issues.join('、') + '。建议与前后段对比试听' + retry + '。', 'field-note'));
      }
      if (unit.error) row.append(node('p', recordingErrorLabel(unit.error) ?? unit.error, 'explanation-read-error'));
      const audio = player(row, unit.audio_url, '试听第 ' + (index + 1) + ' 段');
      markOnsets(transcript, audio, unit);
      showNarrationReview(row, audio, unit);
      if (unit.grant_id) {
        showGrant(row, unit);
      } else if (editable && !resuming && status === 'ready' && unit.status === 'pending' && unit.recording_unit_id
        && unit.reuse_options?.length) {
        const choices = node('details', null, 'joint-plan-method');
        choices.append(node('summary', '本项目已有录音 · 默认从头录制'));
        for (const option of unit.reuse_options) {
          if (!option.source_unit_id || !option.recording_version || !Number.isFinite(option.duration_seconds)) continue;
          const version = '版本 ' + option.recording_version + ' · ' + seconds(option.duration_seconds);
          const preview = node('div', null, 'recording-reuse-option');
          preview.append(node('strong', version));
          if (!player(preview, option.audio_url, '试听第 ' + (index + 1) + ' 段 · ' + version)) continue;
          consent(preview, '本人同意在本项目中复用该版本 7 天', '授权复用此段（7 天）', 'reuse',
            { recording_unit_id: unit.recording_unit_id, source_unit_id: option.source_unit_id });
          choices.append(preview);
        }
        if (choices.children.length > 1) row.append(choices);
      }
      if (editable && !resuming && unit.recording_unit_id && !['recording', 'ready', 'needs_segmentation', 'confirmed'].includes(status)) {
        const controls = node('div', null, 'recording-actions');
        const identify = () => ({ recording_unit_id: unit.recording_unit_id });
        if (unit.audio_url && !unit.grant_id && ['manual_required', 'aligned'].includes(unit.status)) {
          const retry = command(controls, '仅重试对齐', 'retry_alignment', identify);
          if (unit.attempts >= 3) retry.disabled = true;
          const file = field(controls, '导入逐词对齐（JSON）', node('input'));
          Object.assign(file, { type: 'file', accept: '.json,application/json', disabled: !enabled });
          file.addEventListener('change', async () => {
            const upload = file.files?.[0];
            if (!upload || file.disabled) return;
            try {
              if (upload.size > 4 * 1024 * 1024) throw new Error('文件过大');
              const alignment = JSON.parse(await upload.text());
              if (!alignment || typeof alignment !== 'object' || Array.isArray(alignment)) throw new Error('格式错误');
              await send('import_alignment', { ...identify(), alignment });
            } catch {
              onError(new Error('请选择不超过 4 MB 的逐词对齐 JSON 对象。'));
            } finally { file.value = ''; }
          });
        }
        const rerecord = command(controls, '重录此段', 'rerecord', identify);
        if (!balance || unit.status === 'pending') rerecord.disabled = true;
        row.append(controls);
      }
      panel.append(row);
    }
    if (editable && status === 'awaiting_confirmation' && units.length && !invalidGrant && !exceedsMaximum
      && units.every(unit => ['aligned', 'confirmed'].includes(unit.status))
      && !(policy?.mode === 'maximum' && !(Number.isFinite(total) && total <= policy.seconds))) {
      command(panel, '确认时间轴，进入画面策划', 'confirm_timeline', () => ({ await_visuals: true }), true);
    }
    if (editable && !['recording', 'confirmed'].includes(status)) {
      const revise = node('details', null, 'joint-plan-method');
      revise.open = status === 'needs_segmentation';
      revise.append(node('summary', '退回文稿修改'));
      const hint = node('p', null, 'field-note');
      revise.append(hint);
      const target = targeted ? select(revise, '试听后定向修改一次，其他段保持不变',
        ['', ...units.map(unit => unit.segment_id)], '', id => {
          if (!id) return '请选择要修改的段落';
          const i = units.findIndex(unit => unit.segment_id === id);
          return '第 ' + (i + 1) + ' 段 · ' + units[i].narration.slice(0, 30);
        }, !enabled) : null;
      const input = field(revise, '修改意见', node('textarea'));
      Object.assign(input, { maxLength: 600, rows: 2, disabled: !enabled });
      const actions = node('div', null, 'recording-actions');
      const notes = () => ({ notes: [input.value.trim()] });
      const script = command(actions, '重划剧本分段', 'revise_script', notes);
      const narration = command(actions, '修改旁白稿', 'revise_narration', () => ({
        ...notes(), ...(target ? {segment_id: target.value} : revisionEngine),
      }));
      refreshRevision = () => {
        script.disabled = !enabled || !input.value.trim();
        narration.disabled = script.disabled || (target ? !target.value : revisionEngine !== null && !revisionEngine.voice);
        if (revisionEngine && hint.hidden) revise.open = true;
        hint.hidden = !revisionEngine;
        hint.textContent = !revisionEngine ? '' : revisionEngine.voice
          ? `点击「修改旁白稿」后将按 Qwen3-TTS 本地 GPU 的字数限制修订，默认音色为 ${revisionEngine.voice}。未提交的分段音色和讲述风格不会保留。`
          : '请先选择可用的默认音色，再按 Qwen3-TTS 的字数限制修订旁白。';
      };
      hint.hidden = true;
      input.addEventListener('input', refreshRevision);
      target?.addEventListener('change', refreshRevision);
      refreshRevision();
      revise.append(actions);
      panel.append(revise);
    }
  }
  return { render, pause };
}
