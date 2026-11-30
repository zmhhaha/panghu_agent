const SOURCE_NAMES = {
  provider_native: '语音服务原生时间',
  forced_alignment: '强制对齐',
};

const seconds = value => String(Number(value.toFixed(3)));
const interval = unit => seconds(unit.start) + '–' + seconds(unit.end) + ' 秒';

function readAlignment(result, selection) {
  if (result?.project_id !== selection.projectId || result.scene_id !== selection.sceneId
      || result.audio_version_id !== selection.versionId || result.audio_sha256 !== selection.sha256) {
    throw new Error('word_alignment_recording_mismatch');
  }
  if (selection.stale || result.status === 'stale') return { status: 'stale' };
  if (result.status === 'unavailable') return { status: 'unavailable' };
  const alignment = result.alignment;
  const spoken = result.beats?.spoken_text;
  if (result.status !== 'available' || !alignment || alignment.audio_sha256 !== selection.sha256
      || typeof spoken !== 'string' || !Number.isFinite(alignment.audio_seconds) || alignment.audio_seconds <= 0
      || !Array.isArray(alignment.units) || !alignment.units.length || alignment.units.length > 10000
      || !Object.hasOwn(SOURCE_NAMES, alignment.source?.kind)) {
    throw new Error('word_alignment_invalid');
  }
  const characters = Array.from(spoken);
  let lastCharacter = 0, lastTime = 0;
  for (const unit of alignment.units) {
    if (!Number.isInteger(unit.spoken_start) || !Number.isInteger(unit.spoken_end)
        || unit.spoken_start < lastCharacter || unit.spoken_end <= unit.spoken_start || unit.spoken_end > characters.length
        || unit.text !== characters.slice(unit.spoken_start, unit.spoken_end).join('')
        || !Number.isFinite(unit.start) || !Number.isFinite(unit.end) || unit.start < lastTime
        || unit.end <= unit.start || unit.end > alignment.audio_seconds) {
      throw new Error('word_alignment_invalid');
    }
    lastCharacter = unit.spoken_end;
    lastTime = unit.end;
  }
  return { status: 'available', characters, units: alignment.units, source: alignment.source,
    pendingReview: alignment.review_status === 'pending' };
}

function activeUnit(units, time) {
  if (!Number.isFinite(time)) return -1;
  let low = 0, high = units.length;
  while (low < high) {
    const middle = Math.floor((low + high) / 2);
    if (units[middle].start <= time) low = middle + 1;
    else high = middle;
  }
  return low && time < units[low - 1].end ? low - 1 : -1;
}

export function createWordAlignmentPanel({ document, request,
  requestFrame = callback => globalThis.requestAnimationFrame?.(callback),
  cancelFrame = frame => globalThis.cancelAnimationFrame?.(frame) }) {
  const $ = name => document.getElementById(name);
  const panel = $('audio-word-alignment'), player = $('audio-preview');
  const status = $('audio-word-status'), sourceLabel = $('audio-word-source');
  const transcript = $('audio-word-transcript'), seek = $('audio-word-seek');
  const seekField = $('audio-word-seek-field'), inspected = $('audio-word-inspected'), reload = $('audio-word-reload');
  let selection = null, read = null, model = null, words = [], highlighted = -1, frame = null;

  function updateHighlight() {
    if (!model || !panel.open) return;
    const next = activeUnit(model.units, player.currentTime);
    if (next === highlighted) return;
    words[highlighted]?.classList.toggle('audio-word-current', false);
    words[next]?.classList.toggle('audio-word-current', true);
    highlighted = next;
  }
  function stopFrames() {
    if (frame != null) cancelFrame(frame);
    frame = null;
  }
  function syncPlayback() {
    updateHighlight();
    if (panel.open && model && !player.paused && !player.ended) {
      if (frame == null) frame = requestFrame(() => { frame = null; syncPlayback(); });
    } else stopFrames();
  }

  function clear() {
    stopFrames();
    model = null;
    words = [];
    highlighted = -1;
    transcript.replaceChildren();
    transcript.hidden = sourceLabel.hidden = seekField.hidden = inspected.hidden = true;
    sourceLabel.textContent = '';
    inspected.textContent = '';
    seek.replaceChildren();
    reload.hidden = true;
  }
  function element(tag, text) {
    const item = document.createElement(tag);
    item.textContent = text;
    return item;
  }
  function show(result) {
    if (result.status !== 'available') {
      status.textContent = result.status === 'stale' ? '配音或旁白已更新，这条逐词时间已过期。' : '此录音暂无逐词时间。';
      reload.hidden = result.status === 'stale';
      return;
    }
    model = result;
    const { units, characters, source, pendingReview } = result;
    status.textContent = pendingReview ? '逐词时间待核对' : '已读取逐词时间';
    sourceLabel.textContent = [SOURCE_NAMES[source.kind], source.provider, source.model, source.version]
      .filter(value => typeof value === 'string' && value).join(' · ');
    sourceLabel.hidden = transcript.hidden = seekField.hidden = false;
    const chunks = [], selectFirst = element('option', '选择词或字');
    selectFirst.value = '';
    const options = [selectFirst];
    let offset = 0;
    for (const [index, unit] of units.entries()) {
      if (unit.spoken_start > offset) chunks.push(element('span', characters.slice(offset, unit.spoken_start).join('')));
      const word = element('span', unit.text);
      word.title = interval(unit);
      chunks.push(word);
      words.push(word);
      const option = element('option', unit.text + ' · ' + interval(unit));
      option.value = String(index);
      options.push(option);
      offset = unit.spoken_end;
    }
    if (offset < characters.length) chunks.push(element('span', characters.slice(offset).join('')));
    transcript.replaceChildren(...chunks);
    seek.replaceChildren(...options);
    seek.value = '';
    syncPlayback();
  }

  async function load(selectionToRead) {
    read?.abort();
    clear();
    if (!selectionToRead) return;
    const controller = new AbortController();
    read = controller;
    status.textContent = '正在读取逐词时间…';
    try {
      const path = '/api/v1/audio-versions/' + encodeURIComponent(selectionToRead.versionId) + '/word-alignment';
      const response = await request(path, { signal: controller.signal });
      if (read === controller) show(readAlignment(response, selectionToRead));
    } catch {
      if (read !== controller) return;
      status.textContent = '暂时无法读取逐词时间。';
      reload.hidden = false;
    }
  }

  function select(project, scene, version) {
    const key = version ? JSON.stringify([project.id, project.revision, scene.id, version.id, version.sha256, version.stale]) : null;
    if (selection?.key === key || (!selection && !key)) return;
    selection = key ? { key, projectId: project.id, sceneId: scene.id, versionId: version.id,
      sha256: version.sha256, stale: version.stale } : null;
    panel.hidden = !selection;
    if (selection && panel.open) return load(selection);
    read?.abort();
    read = null;
    clear();
    status.textContent = '';
  }

  panel.addEventListener('toggle', () => {
    if (panel.open && selection && !read) return load(selection);
    syncPlayback();
  });
  reload.addEventListener('click', () => { if (selection) return load(selection); });
  seek.addEventListener('change', event => {
    const index = event.target.value;
    if (index === '') return;
    const unit = model?.units[Number(index)];
    if (unit) {
      player.currentTime = unit.start;
      inspected.textContent = unit.text + ' · ' + interval(unit) + ' · 字符索引 [' + unit.spoken_start + ', ' + unit.spoken_end + ')';
      inspected.hidden = false;
      updateHighlight();
    }
    seek.value = '';
  });
  for (const event of ['loadedmetadata', 'play', 'pause', 'seeking', 'seeked', 'timeupdate', 'ended']) {
    player.addEventListener(event, syncPlayback);
  }
  return { select };
}
