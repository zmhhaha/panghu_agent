import {candidateEvidence} from './sound-pause.mjs';

const endpoint = '/api/v1/sound-learning/reference-comparisons';
const sourceEndpoint = '/api/v1/sound-learning/sources';
const states = {queued: '排队中', generating: '合成中', completed: '已完成', failed: '未完成'};
const transcriptSources = {platform_subtitles: '平台字幕', video_subtitles: '画面字幕识别', audio_asr: '音频转写'};

export function referenceComparisonPath({id, sourceId, candidateIndex, create, revise} = {}) {
  const params = new URLSearchParams({view: 'validations', mode: 'reference'});
  if (id) params.set('id', id);
  else if (revise) params.set('revise', revise);
  else if (sourceId) {
    params.set('source_id', sourceId);
    if (Number.isInteger(candidateIndex)) params.set('candidate_index', String(candidateIndex));
  } else if (create) params.set('new', '1');
  return '/dev/sounds/?' + params;
}

export function originalPlaybackOffset(comparison, excerptOffset = 0) {
  const clipStart = comparison.source_observation?.evidence?.start_seconds;
  const selectionStart = comparison.source_start_seconds;
  return Number.isFinite(clipStart) && Number.isFinite(selectionStart) && Number.isFinite(excerptOffset)
    ? Math.max(0, selectionStart - clipStart + excerptOffset) : null;
}

function availableCandidates(source) {
  const results = source.results?.narration;
  if (source.archived || results?.state !== 'completed') return [];
  return (results.candidates || []).flatMap((candidate, index) => {
    const evidence = candidateEvidence(candidate, results.evidence);
    return evidence?.media_url && candidate.end_seconds > candidate.start_seconds ? [{candidate, evidence, index}] : [];
  });
}

function pending(row) {
  return row?.state === 'queued' || row?.state === 'generating';
}

export function mountReferenceComparisons(list, detail, tools) {
  const {element, request, originalLink, mediaSource, evidenceTime, notification, count} = tools;
  const query = new URLSearchParams(window.location.search);
  let selected = query.get('id');
  const revisionId = query.get('revise');
  let creating = !selected && (query.get('new') === '1' || query.has('source_id') || Boolean(revisionId));
  let rendered;
  let hasForm = false;
  let revision = 0;
  let timer;

  function button(text, action) {
    const control = element('button', text, 'button secondary');
    control.type = action ? 'button' : 'submit';
    if (action) control.addEventListener('click', action);
    return control;
  }

  function field(text, tag, options = {}) {
    const control = element(tag);
    Object.assign(control, options);
    const label = element('label', text);
    label.append(control);
    return {label, control};
  }

  function player(link, label, bounds = null) {
    const media = mediaSource(link, window.location.origin);
    if (!media) return null;
    const video = /\.(mp4|mov)$/i.test(media.pathname);
    const control = element(video ? 'video' : 'audio', '', 'sound-evidence-media');
    control.controls = true;
    control.preload = 'metadata';
    control.setAttribute('aria-label', label);
    if (video) control.playsInline = true;
    if (bounds) {
      media.hash = `t=${bounds.start},${bounds.end}`;
      control.addEventListener('loadedmetadata', () => {
        if (control.currentTime < bounds.start) control.currentTime = bounds.start;
      });
      control.addEventListener('seeking', () => {
        if (control.currentTime < bounds.start) control.currentTime = bounds.start;
        if (control.currentTime > bounds.end) control.currentTime = bounds.end;
      });
      control.addEventListener('timeupdate', () => {
        if (control.currentTime >= bounds.end) control.pause();
      });
    }
    control.src = media.href;
    return control;
  }

  function jump(control, other, offset) {
    other?.pause();
    control.currentTime = Number.isFinite(control.duration) ? Math.min(offset, control.duration) : offset;
    control.play()?.catch(() => {});
  }

  function listeningButton(text, control, other, offset) {
    return control && Number.isFinite(offset) ? button(text, () => jump(control, other, offset)) : null;
  }

  async function run(action, control, retry = true) {
    notification();
    if (control) control.disabled = true;
    try {
      await action();
    } catch (error) {
      if (detail.isConnected) {
        detail.setAttribute('aria-busy', 'false');
        notification(null, error, error.refreshPage ? () => window.location.reload()
          : retry ? () => run(action, control) : null);
      }
    } finally {
      if (control) control.disabled = false;
    }
  }

  function renderForm(sources, listing, previous) {
    const form = element('form', '', 'learning-card sound-study-form');
    const source = field('原片', 'select', {required: true});
    const candidate = field('旁白候选', 'select', {required: true});
    const preview = element('div');
    const start = field('原片起点（秒）', 'input', {type: 'number', step: 'any', required: true});
    const end = field('原片终点（秒）', 'input', {type: 'number', step: 'any', required: true});
    const transcript = field('校订后的原文', 'textarea', {rows: 5, maxLength: 4000, required: true});
    const feedback = element('p', '', 'learning-meta');
    feedback.setAttribute('aria-live', 'polite');
    const transcribe = button('获取原片字幕', readTranscript);
    const synthesize = button('用这段文字合成');
    let transcriptRevision = 0;
    let transcriptOrigin;

    function option(select, value, label) {
      const node = element('option', label);
      node.value = value;
      select.append(node);
    }

    option(source.control, '', '请选择原片');
    for (const row of sources) option(source.control, row.id, `${row.title || row.url} · ${row.sample_seconds ?? 12} 秒采样`);

    function selectedSource() { return sources.find(row => row.id === source.control.value); }
    function selectedClip() {
      const row = selectedSource();
      return row && availableCandidates(row).find(({index}) => String(index) === candidate.control.value);
    }

    function clipPayload() {
      const clip = selectedClip();
      if (!clip) throw new Error('请选择有原片证据的旁白候选。');
      const source_start_seconds = start.control.valueAsNumber;
      const source_end_seconds = end.control.valueAsNumber;
      if (!(clip.candidate.start_seconds <= source_start_seconds && source_start_seconds < source_end_seconds
          && source_end_seconds <= clip.candidate.end_seconds && source_end_seconds - source_start_seconds <= 60)) {
        throw new Error('请在候选片段内选择一分钟以内的原片区间。');
      }
      return {source_id: source.control.value, candidate_index: clip.index, source_start_seconds, source_end_seconds};
    }

    function setTranscriptOrigin(source, clip) {
      transcriptOrigin = Object.hasOwn(transcriptSources, source) ? {source, clip} : undefined;
    }

    function readTranscript() {
      run(async () => {
        const clip = clipPayload();
        const call = ++transcriptRevision;
        const previous = transcript.control.value;
        feedback.textContent = '正在获取原片字幕…';
        const result = await request(endpoint + '/transcript', clip, {includeRequestId: false}).catch(error => {
          if (call === transcriptRevision) feedback.textContent = '可回听原片并手动填写正文。';
          throw error;
        });
        if (!form.isConnected || call !== transcriptRevision) return;
        if (transcript.control.value !== previous) {
          feedback.textContent = '已保留正在编辑的文字。';
          return;
        }
        if (!result.text) {
          feedback.textContent = '未取得可用字幕或转写，可回听原片并手动填写。';
          return;
        }
        transcript.control.value = result.text;
        setTranscriptOrigin(result.transcript_source, clip);
        const label = transcriptOrigin ? `起稿来源 · ${transcriptSources[transcriptOrigin.source]}` : '已获取原文';
        const time = evidenceTime({start_seconds: clip.source_start_seconds, end_seconds: clip.source_end_seconds});
        feedback.textContent = `${label} · ${time}。请回听校订后再合成。`;
      }, transcribe, false).then(() => { transcribe.disabled = !listing.transcript_available || !selectedClip(); });
    }

    function updateClip() {
      transcriptRevision += 1;
      const clip = selectedClip();
      preview.replaceChildren();
      transcribe.disabled = !listing.transcript_available || !clip;
      synthesize.disabled = !clip;
      transcript.control.value = '';
      transcriptOrigin = undefined;
      feedback.textContent = listing.transcript_available ? '' : '暂无法自动获取字幕，可手动填写正文。';
      if (!clip) return;
      const {candidate: mark, evidence} = clip;
      start.control.min = end.control.min = mark.start_seconds;
      start.control.max = end.control.max = mark.end_seconds;
      start.control.value = mark.start_seconds;
      end.control.value = Math.min(mark.end_seconds, mark.start_seconds + 60);
      preview.append(originalLink(selectedSource().url, mark.start_seconds, '回听候选 · ' + evidenceTime(mark)));
      const audio = player(evidence.media_url, '原片采样');
      if (audio) preview.append(audio);
    }

    function updateCandidates(preselected) {
      const row = selectedSource();
      candidate.control.replaceChildren();
      option(candidate.control, '', '请选择旁白候选');
      for (const {candidate: mark, index} of row ? availableCandidates(row) : []) {
        option(candidate.control, index, `${mark.title} · ${evidenceTime(mark)}`);
      }
      if (row && preselected != null) candidate.control.value = String(preselected);
      updateClip();
    }

    source.control.addEventListener('change', () => updateCandidates());
    candidate.control.addEventListener('change', updateClip);
    for (const input of [start.control, end.control]) input.addEventListener('input', () => {
      transcriptRevision += 1;
      feedback.textContent = transcript.control.value ? '原片区间已更新，请核对文字。' : '可按新选区间获取字幕。';
    });
    const initialSource = previous?.source_id ?? query.get('source_id');
    const initialCandidate = previous?.candidate_index ?? query.get('candidate_index');
    if (sources.some(row => row.id === initialSource)) source.control.value = initialSource;
    updateCandidates(initialCandidate);
    if (previous) {
      if (selectedClip()) {
        start.control.value = previous.source_start_seconds;
        end.control.value = previous.source_end_seconds;
        setTranscriptOrigin(previous.transcript_source, clipPayload());
      }
      transcript.control.value = previous.text;
      feedback.textContent = transcriptOrigin ? `已载入上次的校订稿 · 起稿来源 ${transcriptSources[transcriptOrigin.source]}`
        : '已载入上次用于合成的文字。';
      const back = element('a', '查看上次对照', 'learning-content-link');
      back.href = referenceComparisonPath({id: previous.id});
      form.append(back);
    }
    const interval = element('div', '', 'form-row');
    interval.append(start.label, end.label);
    const wording = element('p', '标点和换行会影响合成的停顿与断句。', 'learning-meta');
    form.append(source.label, candidate.label, preview, interval, transcribe, transcript.label, wording, feedback, synthesize);
    form.addEventListener('submit', event => {
      event.preventDefault();
      let body;
      try {
        const text = transcript.control.value.trim();
        if (!text) throw new Error('请填写校订后的原文。');
        const clip = clipPayload();
        body = {...clip, text};
        if (transcriptOrigin && JSON.stringify(clip) === JSON.stringify(transcriptOrigin.clip)) {
          body.transcript_source = transcriptOrigin.source;
        }
      } catch (error) {
        notification(null, error);
        return;
      }
      run(async () => {
        const result = await request(endpoint, body);
        creating = false;
        selected = result.id;
        window.history.replaceState(null, '', referenceComparisonPath({id: selected}));
        renderComparison(result);
        rendered = result;
        run(refresh);
      }, synthesize);
    });
    return form;
  }

  function appendDifferences(comparison, original, speech) {
    const differences = comparison.differences;
    if (!differences) return;
    const section = element('section');
    section.append(element('h3', '节奏与停顿'));
    if (differences.state === 'unavailable') {
      section.append(element('p', '暂无可定位的节奏与停顿差异。', 'learning-meta'));
    } else {
      const {source_duration_seconds: sourceDuration, speech_duration_seconds: speechDuration} = differences;
      if (Number.isFinite(sourceDuration) && Number.isFinite(speechDuration)) {
        section.append(element('p', `原声 ${sourceDuration.toFixed(2)} 秒 · 合成 ${speechDuration.toFixed(2)} 秒`, 'learning-meta'));
      }
      const rows = element('ul', '', 'learning-ordered');
      if (differences.state === 'timing_only') {
        section.append(element('p', '分别定位两路录音中的停顿。', 'learning-meta'));
        for (const [label, spans, control, other] of [
          ['原声', differences.source_pauses, original, speech], ['合成', differences.speech_pauses, speech, original],
        ]) {
          for (const span of spans || []) {
            const offset = label === '原声' ? originalPlaybackOffset(comparison, span.start_seconds) : span.start_seconds;
            const seek = listeningButton(`听${label} · ${evidenceTime(span)}`, control, other, offset);
            if (seek) { const row = element('li'); row.append(seek); rows.append(row); }
          }
        }
      } else {
        for (const point of differences.points || []) {
          const row = element('li', '', 'learning-card');
          const kind = point.kind === 'pause' ? '停顿' : '语速';
          const controls = element('div', '', 'learning-controls');
          if (Number.isFinite(point.source_duration_ms) && Number.isFinite(point.speech_duration_ms)) {
            row.append(element('p', `${kind} · ${point.anchor} · 原声 ${Math.round(point.source_duration_ms)} 毫秒 · 合成 ${Math.round(point.speech_duration_ms)} 毫秒`));
          } else row.append(element('p', `${kind} · ${point.anchor}`));
          const listenOriginal = Number.isFinite(point.source_seconds)
            ? listeningButton('听原声', original, speech, originalPlaybackOffset(comparison, point.source_seconds)) : null;
          const listenSpeech = listeningButton('听合成', speech, original, point.speech_seconds);
          if (listenOriginal) controls.append(listenOriginal);
          if (listenSpeech) controls.append(listenSpeech);
          row.append(controls);
          rows.append(row);
        }
      }
      section.append(rows);
    }
    detail.append(section);
  }

  function renderComparison(row) {
    detail.replaceChildren();
    if (!row) {
      detail.append(element('p', '从已学习的旁白片段新建原声对照。', 'learning-muted'));
      return;
    }
    detail.append(element('h2', row.source_observation?.title || '原声对合成'), element('p', states[row.state], 'learning-meta'));
    const observation = row.source_observation || {};
    const grid = element('div', '', 'comparison-grid');
    const sourceCard = element('section', '', 'learning-card');
    const speechCard = element('section', '', 'learning-card');
    sourceCard.append(element('h3', '原声'));
    speechCard.append(element('h3', '同文合成'));
    if (observation.url) sourceCard.append(originalLink(observation.url, row.source_start_seconds,
      '打开原片 · ' + evidenceTime({start_seconds: row.source_start_seconds, end_seconds: row.source_end_seconds})));
    const start = originalPlaybackOffset(row);
    const end = originalPlaybackOffset(row, row.source_end_seconds - row.source_start_seconds);
    const original = player(observation.evidence?.media_url, '原声片段', start !== null && end > start ? {start, end} : null);
    const speech = player(row.speech_url, '同文合成');
    if (original) sourceCard.append(original);
    if (speech) speechCard.append(speech);
    else speechCard.append(element('p', row.state === 'failed' ? '合成未完成。' : '等待生成配音。', 'learning-meta'));
    if (row.synthesis?.voice) speechCard.append(element('p', row.synthesis.voice, 'learning-meta'));
    grid.append(sourceCard, speechCard);
    detail.append(grid, element('h3', '合成使用的文字'), element('p', row.text, 'learning-whitespace'));
    if (Object.hasOwn(transcriptSources, row.transcript_source)) {
      detail.append(element('p', `起稿来源 · ${transcriptSources[row.transcript_source]}`, 'learning-meta'));
    }
    const revise = element('a', '校订原文并重做', 'button secondary');
    revise.href = referenceComparisonPath({revise: row.id});
    const actions = element('div', '', 'learning-controls');
    actions.append(revise);
    detail.append(actions);
    appendDifferences(row, original, speech);
  }

  function renderList(comparisons) {
    count.textContent = String(comparisons.length);
    const makeNew = element('a', '新建原声对照', 'button secondary');
    makeNew.href = referenceComparisonPath({create: true});
    if (creating) makeNew.setAttribute('aria-current', 'page');
    const rows = comparisons.map(row => {
      const item = element('a', '', 'learning-record');
      item.href = referenceComparisonPath({id: row.id});
      if (row.id === selected && !creating) item.setAttribute('aria-current', 'page');
      item.append(element('strong', row.source_observation?.title || '原声对合成'), element('span', states[row.state], 'learning-meta'));
      return item;
    });
    list.replaceChildren(makeNew, ...rows);
  }

  async function refresh() {
    clearTimeout(timer);
    const call = ++revision;
    const listing = await request(endpoint);
    if (call !== revision || !detail.isConnected) return;
    if (!selected && !creating) selected = listing.comparisons[0]?.id;
    if (creating && !hasForm) {
      const [{sources}, previous] = await Promise.all([
        listing.synthesis_available ? request(sourceEndpoint) : {sources: []},
        revisionId ? request(endpoint + '/' + encodeURIComponent(revisionId)) : null,
      ]);
      if (call !== revision || !detail.isConnected) return;
      const eligible = sources.filter(row => availableCandidates(row).length);
      detail.replaceChildren(element('h2', previous ? '校订原文并重做' : '新建原声对照'));
      if (eligible.length) {
        detail.append(renderForm(eligible, listing, previous));
        hasForm = true;
      } else {
        detail.append(element('p', listing.synthesis_available ? '请先学习有旁白的原片。' : '配音服务暂不可用。', 'learning-muted'));
        if (previous) {
          const back = element('a', '查看上次对照', 'learning-content-link');
          back.href = referenceComparisonPath({id: previous.id});
          detail.append(element('h3', '上次用于合成的文字'), element('p', previous.text, 'learning-whitespace'), back);
        }
      }
    } else if (!creating) {
      const row = selected ? await request(endpoint + '/' + encodeURIComponent(selected)) : null;
      if (call !== revision || !detail.isConnected) return;
      if (JSON.stringify(rendered) !== JSON.stringify(row)) renderComparison(row);
      rendered = row;
    }
    renderList(listing.comparisons);
    detail.setAttribute('aria-busy', 'false');
    if (pending(rendered)) timer = setTimeout(() => run(refresh), 3500);
  }

  window.addEventListener('pagehide', () => clearTimeout(timer));
  run(refresh);
  return {refresh: () => run(refresh)};
}
