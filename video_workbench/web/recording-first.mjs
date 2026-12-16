/** Candidate recordings never use a production run's audio checkpoint. */
export const recordingStatus = {
  writing: '文稿策划', ready: '等待开始配音', needs_segmentation: '需重新分段',
  recording: '正在配音与对齐', alignment_required: '等待逐词对齐',
  failed: '配音未完成', duration_exceeded: '未达到制作时长要求，需修改文稿或重录',
  awaiting_confirmation: '录音与时间轴待确认', confirmed: '时间轴已确认',
};
const unitStatus = { pending: '待录制', recording: '录制中', waiting_alignment: '待对齐', aligning: '对齐中', aligned: '已对齐',
  manual_required: '待人工处理', failed: '未完成', confirmed: '已确认' };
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
  const mode = draft.duration_mode;
  if (!mode) return { recording_first: true };
  const value = Number(draft.duration_seconds);
  if (!['target', 'maximum'].includes(mode) || !Number.isInteger(value) || value < 1 || value > 3600) {
    throw new Error('请填写 1 至 3600 的整秒时长。');
  }
  return { recording_first: true, duration_policy: Object.freeze({ mode, seconds: value }) };
}

export function createRecordingReview({ document, submit, onError }) {
  const panel = document.getElementById('joint-plan-recording');
  const players = [];
  let signature;
  function pause() { for (const player of players) player.pause?.(); }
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
  function render(projectId, operation, recording, editable, enabled, canRevoke = false) {
    const invalidGrant = invalidRecordingGrant(recording);
    const key = JSON.stringify([projectId, operation?.id, recording?.sha256, recording?.status,
      editable, enabled, canRevoke, invalidGrant]);
    if (signature === key) return;
    signature = key;
    pause();
    players.length = 0;
    panel.replaceChildren();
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
    panel.append(node('h3', '配音与对齐 · ' + (recordingStatus[status] ?? '等待更新')));
    const stats = [];
    if (Number.isFinite(total)) stats.push('全片 ' + seconds(total));
    if (Number.isFinite(policy?.seconds)) {
      stats.push((policy.mode === 'maximum' ? '上限 ' : '目标 ') + seconds(policy.seconds));
      const difference = total - policy.seconds;
      if (Number.isFinite(total)) stats.push('差额 ' + (difference > 0 ? '+' : '') + seconds(difference));
    }
    if (recording.voice) stats.push(recording.voice + ' · ' + (recording.speed ?? 1) + ' 倍速');
    if (stats.length) panel.append(node('p', stats.join(' · '), 'field-note'));
    const balance = Math.max(0, 54 - (recording.calls ?? 0));
    const sampleBalance = Math.min(balance, 6 - (recording.sample_calls ?? 0));
    if (editable && ['ready', 'failed', 'alignment_required', 'awaiting_confirmation', 'duration_exceeded'].includes(status)) {
      const rerun = status !== 'ready';
      const keepReused = !rerun && units.some(u => u.grant_id);
      const group = node(rerun ? 'details' : 'div', null, 'recording-settings');
      if (rerun) group.append(node('summary', '调整音色或语速，重新录制全片'));
      const settings = node('div', null, 'explanation-brief-grid');
      const voice = field(settings, '正式配音音色', node('select'));
      const available = [...new Set([recording.voice, ...voices].filter(Boolean))];
      for (const name of available) {
        const option = node('option', name);
        option.value = name;
        voice.append(option);
      }
      voice.value = available[0] ?? '';
      const speed = field(settings, '语速（倍）', node('input'));
      Object.assign(speed, { type: 'number', min: '0.5', max: '2', step: '0.05', value: String(recording.speed ?? 1) });
      voice.disabled = speed.disabled = !enabled || keepReused;
      group.append(settings);
      if (voices.length >= 2) {
        const choice = node('details', null, 'joint-plan-method');
        choice.append(node('summary', '音色小样 · 选 2 至 3 种（剩余 ' + sampleBalance + ' 次，计入语音额度）'));
        const options = node('div', null, 'recording-actions');
        const inputs = voices.map(name => {
          const box = node('input');
          Object.assign(box, { type: 'checkbox', value: name, disabled: !enabled });
          return field(options, name, box);
        });
        choice.append(options);
        const chosen = () => inputs.filter(box => box.checked).map(box => box.value);
        const sample = command(choice, '生成小样', 'sample', () => ({ voices: chosen() }));
        const update = () => {
          const count = chosen().length;
          sample.disabled = !enabled || count < 2 || count > Math.min(3, sampleBalance);
        };
        for (const box of inputs) box.addEventListener('change', update);
        update();
        group.append(choice);
      }
      for (const sample of samples) {
        group.append(node('strong', '小样 · ' + sample.voice + (sample.error ? ' · 生成失败' : '')));
        player(group, sample.audio_url, '试听 ' + sample.voice);
      }
      const usage = node('p', null, 'field-note');
      group.append(usage);
      // An explicit change of speed or voice invalidates every bound recording on the server.
      const start = command(group, rerun ? '重录全片' : keepReused ? '仅录制待录段落' : '开始配音',
        'start', () => keepReused ? {} : ({
        ...(voice.value ? { voice: voice.value } : {}), speed: Number(speed.value),
      }), true);
      const validate = () => {
        const changed = !keepReused && (voice.value !== recording.voice || Number(speed.value) !== recording.speed);
        const pending = changed ? units.length : units.filter(u => u.status === 'pending').length;
        usage.textContent = '预计录制 ' + pending + ' 段 · 剩余语音额度 ' + balance + ' 次';
        start.disabled = !enabled || pending > balance || (rerun && !changed) || (keepReused && invalidGrant)
          || !(Number(speed.value) >= .5 && Number(speed.value) <= 2);
      };
      voice.addEventListener('change', validate);
      speed.addEventListener('input', validate);
      validate();
      panel.append(group);
    }
    for (const [index, unit] of units.entries()) {
      const row = node('section', null, 'recording-unit');
      const info = [`第 ${index + 1} 段`, unitStatus[unit.status] ?? '待处理'];
      if (Number.isFinite(unit.estimated_seconds)) info.push('估时 ' + seconds(unit.estimated_seconds));
      if (Number.isFinite(unit.duration_seconds)) info.push('实录 ' + seconds(unit.duration_seconds));
      if (unit.warning) info.push('估时偏差超过 15%');
      if (unit.status === 'aligned' || unit.status === 'confirmed') info.push(unit.manual ? '人工导入' : '自动对齐');
      const transcript = node('p', unit.narration, 'preserve-whitespace');
      row.append(node('strong', info.join(' · ')), transcript);
      if (unit.recording_hint?.unit_plan === 'split') {
        row.append(node('p', '需重新分段 · ' + (unit.recording_hint.reason || '独立录制'), 'field-note'));
      }
      if (unit.error) row.append(node('p', unit.error, 'explanation-read-error'));
      const audio = player(row, unit.audio_url, '试听第 ' + (index + 1) + ' 段');
      markOnsets(transcript, audio, unit);
      showNarrationReview(row, audio, unit);
      if (unit.grant_id) {
        const until = Number.isFinite(unit.grant_expires_at)
          ? ' · 到期时间 ' + new Date(unit.grant_expires_at * 1000).toLocaleString('zh-CN', { hour12: false }) : '';
        const invalid = unit.grant_revoked || expired(unit);
        const label = unit.grant_revoked ? '复用授权已撤销' : invalid ? '复用授权已过期' : '已授权复用';
        row.append(node('p', label + until, invalid ? 'explanation-read-error' : 'field-note'));
        if (canRevoke && !unit.grant_revoked && unit.recording_unit_id && status !== 'recording') {
          consent(row, '我确认撤销此段授权，停止后续采用与制作', '撤销复用授权', 'revoke',
            { recording_unit_id: unit.recording_unit_id });
        }
      } else if (editable && status === 'ready' && unit.status === 'pending' && unit.recording_unit_id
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
      if (editable && unit.recording_unit_id && !['recording', 'ready', 'needs_segmentation', 'confirmed'].includes(status)) {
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
    if (editable && status === 'awaiting_confirmation' && units.length && !invalidGrant
      && units.every(unit => ['aligned', 'confirmed'].includes(unit.status))
      && !(policy?.mode === 'maximum' && !(Number.isFinite(total) && total <= policy.seconds))) {
      command(panel, '确认录音并生成分镜', 'confirm_timeline', undefined, true);
    }
    if (editable && !['recording', 'confirmed'].includes(status)) {
      const revise = node('details', null, 'joint-plan-method');
      revise.open = status === 'needs_segmentation';
      revise.append(node('summary', '退回文稿修改'));
      const input = field(revise, '修改意见', node('textarea'));
      Object.assign(input, { maxLength: 600, rows: 2, disabled: !enabled });
      const actions = node('div', null, 'recording-actions');
      const notes = () => ({ notes: [input.value.trim()] });
      const script = command(actions, '重划剧本分段', 'revise_script', notes);
      const narration = command(actions, '修改旁白稿', 'revise_narration', notes);
      const update = () => { script.disabled = narration.disabled = !enabled || !input.value.trim(); };
      input.addEventListener('input', update);
      update();
      revise.append(actions);
      panel.append(revise);
    }
  }
  return { render, pause };
}
