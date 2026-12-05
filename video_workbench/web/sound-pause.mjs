const endpoint = '/api/v1/sound-learning/pause-studies';
const sourcesEndpoint = '/api/v1/sound-learning/sources';
const phaseLabels = {
  queued: '排队中', generating: '生成基准录音', needs_confirmation: '待确认基准停顿',
  rendering: '生成对照音频', ready: '可开始盲听', failed: '未完成',
  approved: '通过验证', rejected: '未通过验证',
};
const groupLabels = {
  baseline_recipe: '基准版与技法停顿版',
  generic_recipe: '通用停顿版与技法停顿版',
};
const variantLabels = {baseline: '基准版', generic: '通用停顿版', recipe: '技法停顿版'};
const busyPhases = new Set(['queued', 'generating', 'rendering']);
const issues = {
  sound_pause_candidate_not_found: '未找到对应的旁白候选，请刷新学习记录。',
  sound_pause_source_archived: '这次采样已归档，请选择最近的学习结果。',
  sound_pause_source_interval_invalid: '请把原片区间设在候选与原片证据的共同范围内。',
  sound_pause_source_evidence_required: '这段原片停顿缺少可回听的证据，请选择有录音的区间。',
  sound_pause_source_duration_invalid: '请核对原片停顿。支持 120 到 5000 毫秒。',
  sound_pause_recipe_duration_invalid: '原片停顿须在 120 到 5000 毫秒之间。',
  sound_pause_anchors_invalid: '请填写停顿紧邻的前后原句，按新稿原文填写。',
  sound_pause_recipe_shortening_unsupported: '原片停顿比这个基准区间短，请试听后选择更短的区间。',
  sound_pause_comparison_identical: '通用停顿版和技法停顿版一致，无需发起这组比较。',
};

export function candidateEvidence(candidate, evidence) {
  return (evidence || []).find(clip => clip.start_seconds <= candidate.start_seconds
    && clip.end_seconds >= candidate.end_seconds);
}

export function observationDuration(start, end) {
  return Math.round((end - start) * 1000);
}

export function pauseStudyPath({id, sourceId, candidateIndex, create = false} = {}) {
  const params = new URLSearchParams({view: 'validations'});
  if (id) params.set('id', id);
  else if (sourceId) {
    params.set('source_id', sourceId);
    if (Number.isInteger(candidateIndex)) params.set('candidate_index', String(candidateIndex));
  } else if (create) params.set('new', '1');
  return '/dev/sounds/?' + params;
}

function eligibleCandidates(source) {
  const narration = source?.results?.narration;
  if (narration?.state !== 'completed') return [];
  return (narration.candidates || []).map((candidate, index) => ({candidate, index}))
    .filter(({candidate}) => Number.isFinite(candidate.start_seconds) && candidate.end_seconds > candidate.start_seconds);
}

export function mountPauseStudies(list, detail, tools) {
  const {element, request, originalLink, mediaSource, evidenceTime, badge, notification, count} = tools;
  const params = new URLSearchParams(window.location.search);
  const sourceId = params.get('source_id');
  const candidateIndex = params.get('candidate_index');
  let selected = params.get('id');
  let startingNew = !selected && (params.get('new') === '1' || Boolean(sourceId));
  let renderedStudy;
  let renderedForm = false;
  let renderedListKey;
  let timer;
  let revision = 0;

  function button(text, action) {
    const control = element('button', text, 'button secondary');
    control.type = action ? 'button' : 'submit';
    if (action) control.addEventListener('click', action);
    return control;
  }

  function field(label, name, type = 'text', options = {}) {
    const control = element(type === 'textarea' || type === 'select' ? type : 'input');
    if (control.tagName === 'INPUT') control.type = type;
    Object.assign(control, {name, required: true, ...options});
    const wrapper = element('label', label);
    wrapper.append(control);
    return {control, wrapper};
  }

  function option(select, value, text) {
    const row = element('option', text);
    row.value = value;
    select.append(row);
  }

  function player(url, label) {
    const media = mediaSource(url, window.location.origin);
    if (!media) return null;
    const audio = element('audio', '', 'sound-evidence-media');
    audio.src = media.href;
    audio.controls = true;
    audio.preload = 'none';
    audio.setAttribute('aria-label', label);
    return audio;
  }

  async function run(action, submitter) {
    notification();
    if (submitter) submitter.disabled = true;
    try {
      await action();
    } catch (error) {
      if (detail.isConnected) {
        detail.setAttribute('aria-busy', 'false');
        if (issues[error.code]) error.message = issues[error.code];
        notification(null, error, error.refreshPage ? () => window.location.reload() : () => run(action, submitter));
      }
    } finally {
      if (submitter) submitter.disabled = false;
    }
  }

  function formAction(form, action) {
    form.addEventListener('submit', event => {
      event.preventDefault();
      const body = Object.fromEntries(new FormData(form));
      run(() => action(body), event.submitter);
    });
  }

  function createForm(sources) {
    const form = element('form', '', 'learning-card sound-study-form');
    const source = field('原片', 'source_id', 'select');
    option(source.control, '', '请选择原片');
    for (const row of sources) option(source.control, row.id, row.title || row.url);
    const candidate = field('要验证的旁白候选', 'candidate_index', 'select');
    const reference = element('div', '', 'sound-pause-reference');
    const start = field('原片停顿起点（秒）', 'source_start_seconds', 'number', {step: 'any', min: '0'});
    const end = field('原片停顿终点（秒）', 'source_end_seconds', 'number', {step: 'any', min: '0'});
    const interval = element('div', '', 'form-row');
    interval.append(start.wrapper, end.wrapper);
    const observed = element('p', '', 'learning-meta');
    const checked = field('我已回听原片并确认这段能体现要验证的停顿', 'source_checked', 'checkbox');
    checked.wrapper.className = 'checkbox-label';
    checked.wrapper.prepend(checked.control);
    const text = field('新稿正文', 'text', 'textarea', {maxLength: 1200, rows: 4});
    const question = field('听众理解问题', 'question', 'text', {maxLength: 400});
    const expected = field('供组织者核对的参考答案', 'expected_answer', 'textarea', {maxLength: 400, rows: 2});
    const submit = button('确认原片并生成基准录音');
    function updateObservation() {
      checked.control.checked = false;
      const duration = observationDuration(start.control.valueAsNumber, end.control.valueAsNumber);
      observed.textContent = duration > 0
        ? '原片停顿 ' + duration + ' 毫秒，将用于技法版。'
        : '请在候选范围内标出实际停顿的起止时间。';
    }
    function selectedSource() {
      return sources.find(row => row.id === source.control.value);
    }
    function updateReference() {
      const row = selectedSource();
      const selectedCandidate = eligibleCandidates(row).find(({index}) => String(index) === candidate.control.value)?.candidate;
      reference.replaceChildren();
      start.control.value = '';
      end.control.value = '';
      updateObservation();
      if (!selectedCandidate) {
        return;
      }
      const {start_seconds: lower, end_seconds: upper} = selectedCandidate;
      for (const control of [start.control, end.control]) {
        control.min = lower;
        control.max = upper;
      }
      reference.append(originalLink(row.url, lower, '回听原片 · ' + evidenceTime(selectedCandidate)));
      const clip = candidateEvidence(selectedCandidate, row.results.narration.evidence);
      const audio = player(clip?.media_url, '原片证据片段');
      if (audio) {
        reference.append(audio, element('p', '播放器从原片 ' + clip.start_seconds + ' 秒起算。', 'learning-meta'));
        const markers = element('div', '', 'learning-controls');
        for (const [control, label] of [[start.control, '用播放位置标起点'], [end.control, '用播放位置标终点']]) {
          const mark = button(label, () => {
            const absolute = Math.round((clip.start_seconds + audio.currentTime) * 1000) / 1000;
            control.value = Math.max(lower, Math.min(absolute, upper));
            updateObservation();
          });
          mark.disabled = true;
          audio.addEventListener('loadedmetadata', () => { mark.disabled = false; });
          markers.append(mark);
        }
        reference.append(markers);
      }
    }
    function updateCandidates(preselectedIndex = null) {
      const rows = eligibleCandidates(selectedSource());
      candidate.control.replaceChildren();
      option(candidate.control, '', '请选择候选');
      for (const {candidate: mark, index} of rows) option(candidate.control, String(index), mark.title);
      candidate.control.value = rows.some(({index}) => String(index) === preselectedIndex) ? preselectedIndex : '';
      candidate.control.disabled = !rows.length;
      updateReference();
    }
    source.control.addEventListener('change', () => updateCandidates());
    candidate.control.addEventListener('change', updateReference);
    for (const control of [start.control, end.control]) control.addEventListener('input', updateObservation);
    source.control.value = sources.some(row => row.id === sourceId) ? sourceId : '';
    updateCandidates(candidateIndex);
    form.append(source.wrapper, candidate.wrapper, reference, interval, observed, checked.wrapper, text.wrapper, question.wrapper,
      expected.wrapper, submit);
    formAction(form, async body => {
      delete body.source_checked;
      for (const name of ['candidate_index', 'source_start_seconds', 'source_end_seconds']) body[name] = Number(body[name]);
      if (body.source_start_seconds >= body.source_end_seconds) throw new Error('原片起点必须早于终点。');
      const study = await request(endpoint, body);
      if (detail.isConnected) {
        window.history.replaceState(null, '', pauseStudyPath({id: study.id}));
        startingNew = false;
        selected = study.id;
        detail.setAttribute('aria-busy', 'true');
        await refresh();
      }
    });
    return form;
  }

  function confirmForm(study) {
    const form = element('form', '', 'learning-card sound-study-form');
    form.append(element('h5', '确认基准录音中的停顿'));
    const target = study.recipe_total_ms ?? observationDuration(study.source_start_seconds, study.source_end_seconds);
    form.append(element('p', '技法版停顿 ' + target + ' 毫秒，取自已核对的原片。', 'learning-meta'));
    const span = field('静音区间', 'span_id', 'select');
    option(span.control, '', '试听后选择区间');
    const hint = element('p', '请试听并选择短于原片停顿的基准区间。', 'learning-meta');
    let eligible = false;
    for (const item of study.quiet_spans) {
      option(span.control, item.id, evidenceTime(item) + ' · ' + Math.round(item.duration_ms) + ' 毫秒');
      const shorter = item.duration_ms < target;
      span.control.lastChild.disabled = !shorter;
      eligible ||= shorter;
    }
    if (!eligible) {
      hint.textContent = '基准录音中没有短于原片停顿的区间。可重新学习并选择对应的原片停顿。';
      form.append(hint);
      return form;
    }
    const before = field('停顿前的原文锚点', 'before_anchor', 'text', {maxLength: 200});
    const after = field('停顿后的原文锚点', 'after_anchor', 'text', {maxLength: 200});
    const boundary = field('语义边界', 'boundary_type', 'text', {maxLength: 80, placeholder: '例如：提问后、揭晓前'});
    form.append(span.wrapper, hint, before.wrapper, after.wrapper, boundary.wrapper, button('确认区间并生成对照'));
    formAction(form, async body => {
      await request(endpoint + '/' + encodeURIComponent(study.id) + '/confirm', {
        ...body, recipe_total_ms: target,
      });
      await refresh();
    });
    return form;
  }

  function openReview(url) {
    const href = mediaSource(url, window.location.origin);
    if (href?.pathname !== '/dev/sounds/review/') return null;
    const link = element('a', '打开盲听页', 'learning-content-link');
    link.href = href.href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    return link;
  }

  function renderTrial(trial, decision) {
    const card = element('li', '', 'learning-card');
    card.append(element('strong', groupLabels[trial.group]));
    if (!trial.vote) {
      if (decision && trial.group === 'baseline_recipe') {
        card.append(element('p', '基准组盲听已结束。', 'learning-meta'));
        return card;
      }
      const link = openReview(trial.review_url);
      if (link) {
        const row = element('div', '', 'learning-controls');
        const copy = button('复制盲听链接', () => run(async () => {
          await navigator.clipboard.writeText(link.href);
          copy.textContent = '已复制';
        }, copy));
        if ('clipboard' in navigator) row.append(copy);
        row.append(link);
        card.append(row);
      }
      return card;
    }
    const vote = trial.vote;
    const versions = vote.variants || trial.variants || {};
    for (const label of ['a', 'b']) {
      const variant = variantLabels[versions[label]] || label.toUpperCase();
      const artifact = vote['artifact_' + label] ? '听到接缝或异响' : '未听到接缝或异响';
      card.append(element('p', variant + ' · 自然度 ' + vote['naturalness_' + label] + '/5 · ' + artifact));
    }
    const preference = vote.preference === 'tie' ? '无偏好' : variantLabels[versions[vote.preference]] || vote.preference?.toUpperCase();
    card.append(element('p', '偏好 · ' + preference), element('p', '理解题回答 · ' + vote.understanding_answer));
    if (vote.comment) card.append(element('p', vote.comment, 'learning-whitespace'));
    return card;
  }

  function readyPanel(study) {
    const panel = element('div', '', 'sound-pause-trials');
    panel.append(element('h5', '盲听分组'));
    if (study.trials?.length) {
      const list = element('ul', '', 'learning-ordered');
      for (const trial of study.trials) list.append(renderTrial(trial, study.decision));
      panel.append(list);
    }
    if (study.state === 'ready') {
      const groups = element('div', '', 'learning-controls');
      for (const [group, label] of Object.entries(groupLabels)) {
        if (study.decision && group === 'baseline_recipe') continue;
        if (group === 'generic_recipe' && study.measurements?.generic_recipe_identical) continue;
        const launch = button('创建盲听 · ' + label, () => run(async () => {
          await request(endpoint + '/' + encodeURIComponent(study.id) + '/trials', {group});
          await refresh();
        }, launch));
        groups.append(launch);
      }
      panel.append(groups);
      if (study.measurements?.generic_recipe_identical) {
        panel.append(element('p', '通用停顿版和技法停顿版一致，可用基准组完成验证。', 'learning-meta'));
      }
    }
    if (!study.decision && study.trials?.some(trial => trial.group === 'baseline_recipe' && trial.vote)) {
      const form = element('form', '', 'learning-card sound-study-form');
      const decision = field('验证结论', 'decision', 'select');
      option(decision.control, '', '请选择');
      option(decision.control, 'approve', '通过验证');
      option(decision.control, 'reject', '未通过验证');
      const reason = field('结合自然度、理解和接缝反馈说明理由', 'reason', 'textarea', {maxLength: 2000, rows: 3});
      form.append(decision.wrapper, reason.wrapper, button('保存验证结论'));
      formAction(form, async body => {
        await request(endpoint + '/' + encodeURIComponent(study.id) + '/decision', body, {includeRequestId: false});
        await refresh();
      });
      panel.append(form);
    }
    return panel;
  }

  function renderMeasurements(measurements) {
    const panel = element('details');
    panel.append(element('summary', '对照音频测量'));
    const list = element('ul');
    for (const [key, label] of Object.entries(variantLabels)) {
      const data = measurements[key];
      if (!data) continue;
      const values = [label];
      const pause = data.actual_pause_ms ?? (key === 'baseline' ? measurements.selected_span?.duration_ms : undefined);
      if (Number.isFinite(pause)) values.push('停顿 ' + Math.round(pause) + ' 毫秒');
      if (Number.isFinite(data.integrated_lufs)) values.push(data.integrated_lufs.toFixed(1) + ' LUFS');
      if (Number.isFinite(data.true_peak_dbtp)) values.push('峰值 ' + data.true_peak_dbtp.toFixed(1) + ' dBTP');
      list.append(element('li', values.join(' · ')));
    }
    panel.append(list);
    return panel;
  }

  function studyTitle(study) {
    return study.source_observation?.candidate?.title || '旁白停顿对照';
  }

  function studyBadge(study) {
    const decision = study.decision?.decision;
    const state = decision === 'approve' ? 'completed' : decision === 'reject' ? 'failed' : study.state;
    const control = badge(state);
    control.textContent = decision === 'approve' ? phaseLabels.approved
      : decision === 'reject' ? phaseLabels.rejected : phaseLabels[state] || '验证记录';
    return control;
  }

  function renderList(studies) {
    if (count) count.textContent = studies.length;
    const create = element('a', '新建对照', 'button primary');
    create.href = pauseStudyPath({create: true});
    if (startingNew) create.setAttribute('aria-current', 'page');
    const items = [create];
    for (const study of studies) {
      const link = element('a', '', 'learning-record');
      link.href = pauseStudyPath({id: study.id});
      if (!startingNew && selected === study.id) link.setAttribute('aria-current', 'page');
      link.append(element('strong', studyTitle(study)));
      if (study.source_observation?.title) {
        link.append(element('span', study.source_observation.title, 'learning-meta'));
      }
      link.append(studyBadge(study));
      items.push(link);
    }
    if (!studies.length) items.push(element('p', '暂无 A/B 对照记录。', 'learning-muted'));
    list.replaceChildren(...items);
  }

  function renderStudy(study) {
    detail.replaceChildren();
    if (!study) {
      const text = selected ? '这条对照暂不可用，请从列表选择其他记录。' : '选择一条记录或新建对照。';
      detail.append(element('p', text, 'learning-muted'));
      return;
    }
    const header = element('div', '', 'panel-heading learning-view-heading');
    header.append(element('h2', studyTitle(study)), studyBadge(study));
    detail.append(header);
    const observation = study.source_observation;
    const sourceTime = evidenceTime({start_seconds: study.source_start_seconds, end_seconds: study.source_end_seconds});
    if (observation?.url && sourceTime) {
      const original = element('section');
      original.append(element('h3', '原片停顿'));
      const links = element('div', '', 'learning-controls');
      links.append(originalLink(observation.url, study.source_start_seconds, (observation.title || '回听原片') + ' · ' + sourceTime));
      if (study.source_id) {
        const source = element('a', '查看原片学习记录', 'learning-content-link');
        source.href = '/dev/sounds/?view=sources&id=' + encodeURIComponent(study.source_id);
        links.append(source);
      }
      original.append(links);
      const evidence = player(observation.evidence?.media_url, '原片证据片段');
      if (evidence) original.append(evidence);
      detail.append(original);
    }
    const draft = element('section');
    draft.append(element('h3', '验证新稿'), element('p', study.text, 'learning-whitespace'));
    if (study.question) draft.append(element('p', '理解问题 · ' + study.question));
    if (study.expected_answer) draft.append(element('p', '参考答案 · ' + study.expected_answer));
    detail.append(draft);
    if (study.error) detail.append(element('p', '未能生成本次验证音频。', 'message error'));
    const baseline = player(study.baseline_url, '基准录音');
    if (baseline) {
      const audio = element('section');
      audio.append(element('h3', '基准录音'), baseline);
      detail.append(audio);
    }
    if (study.state === 'needs_confirmation' && study.quiet_spans?.length) detail.append(confirmForm(study));
    if (study.state === 'needs_confirmation' && !study.quiet_spans?.length) {
      detail.append(element('p', '基准录音中没有可确认的停顿区间。'));
    }
    if (study.confirmation) {
      const {before_anchor: before, after_anchor: after, boundary_type: boundary} = study.confirmation;
      detail.append(element('p', boundary + ' · ' + before + ' … ' + after));
    }
    if (study.measurements) detail.append(renderMeasurements(study.measurements));
    if (study.state === 'ready' || study.trials?.length) detail.append(readyPanel(study));
    if (study.decision) {
      const label = study.decision.decision === 'approve' ? '通过验证' : '未通过验证';
      const decision = element('section');
      decision.append(element('h3', label), element('p', study.decision.reason, 'learning-whitespace'));
      detail.append(decision);
    }
  }

  async function renderNew(synthesisAvailable, call) {
    if (renderedForm && synthesisAvailable) return;
    const sources = synthesisAvailable ? await request(sourcesEndpoint) : null;
    if (!detail.isConnected || call !== revision) return;
    const eligible = (sources?.sources || []).filter(source => eligibleCandidates(source).length);
    detail.replaceChildren(element('h2', '新建对照'));
    renderedForm = false;
    if (!synthesisAvailable) detail.append(element('p', '配音服务可用后可创建新对照。', 'learning-muted'));
    else if (!eligible.length) {
      detail.append(element('p', '先完成原片的旁白与语音学习，再选择候选开始对照。', 'learning-muted'));
      const sourceLink = element('a', '查看声音学习记录', 'learning-content-link');
      sourceLink.href = '/dev/sounds/';
      detail.append(sourceLink);
    } else {
      detail.append(createForm(eligible));
      renderedForm = true;
    }
  }

  async function refresh() {
    clearTimeout(timer);
    const call = ++revision;
    const listing = await request(endpoint);
    if (!detail.isConnected || call !== revision) return;
    if (!Array.isArray(listing.studies)) throw new Error('对照记录格式异常，请重试。');
    if (!startingNew && !selected && listing.studies.length) {
      selected = listing.studies[0].id;
      window.history.replaceState(null, '', pauseStudyPath({id: selected}));
    }
    const listKey = JSON.stringify([startingNew, selected, listing.studies]);
    if (listKey !== renderedListKey) {
      renderList(listing.studies);
      renderedListKey = listKey;
    }
    if (startingNew) {
      await renderNew(listing.synthesis_available, call);
    } else {
      const summary = listing.studies.find(study => study.id === selected);
      const study = summary ? await request(endpoint + '/' + encodeURIComponent(summary.id)) : null;
      if (!detail.isConnected || call !== revision) return;
      if (JSON.stringify(renderedStudy) !== JSON.stringify(study)) renderStudy(study);
      renderedStudy = study;
    }
    if (!detail.isConnected || call !== revision) return;
    detail.setAttribute('aria-busy', 'false');
    if (listing.studies.some(study => busyPhases.has(study.state))) {
      timer = setTimeout(() => { if (detail.isConnected) run(refresh); }, 3500);
    }
  }

  window.addEventListener('pagehide', () => clearTimeout(timer));
  run(refresh);
  return {refresh: () => run(refresh)};
}
