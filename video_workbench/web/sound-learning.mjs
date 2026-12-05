import {learningLoginPath, timeLabel, timestampLink} from './learning-libraries.mjs';
import {createSoundRequest} from './sound-learning-request.mjs';
import {mountPauseStudies} from './sound-pause.mjs';
import {mountReferenceComparisons, referenceComparisonPath} from './sound-reference-comparison.mjs';
import {mountSoundSkillView, soundSkillId} from './sound-skill-view.mjs';

const endpoint = '/api/v1/sound-learning/sources';
const targetLabels = {
  narration: '旁白与语音',
  music: '配乐',
  sound_effects: '音效与画面动作',
};
const statuses = {
  queued: ['排队中', ''],
  running: ['学习中', ''],
  completed: ['已完成', 'completed'],
  partial: ['部分完成', 'review'],
  failed: ['未完成', 'failed'],
  insufficient_evidence: ['证据不足', 'review'],
};
const sourcePriority = {failed: 0, queued: 1, running: 1, insufficient_evidence: 2, partial: 3, completed: 4};
const issues = {
  sound_learning_unavailable: '当前无法接收新的声音学习任务，请稍后重试。',
  sound_learning_audio_empty: '未能从原片提取可播放的声音。',
  sound_learning_audio_incomplete: '原片音轨采样不完整，请重新提交链接。',
  sound_learning_media_unavailable: '未能读取原片声音，请核对原片是否仍可播放。',
  sound_learning_no_audio: '未取得可播放的原片音轨。',
  narrative_source_duration_unsupported: '当前支持学习不超过 60 分钟的原片。',
  sound_learning_timed_out: '学习时间已用完。',
};
const views = {
  sources: {title: '声音学习库', list: '学习记录'},
  validations: {
    title: '声音 A/B 对照', list: '对照记录',
    description: '选择一个旁白候选，生成停顿对照、发起盲听并保存验收结论。',
  },
  skills: {
    title: '声音 WikiSkill', list: '声音技法',
    description: '查看原片中提炼的声音技法与已通过对照的配方。',
  },
};

export function soundLearningView(search) {
  const view = new URLSearchParams(search).get('view');
  return Object.hasOwn(views, view) ? view : 'sources';
}

export function soundLearningPath(view, fields = {}) {
  const query = new URLSearchParams({view});
  for (const [key, value] of Object.entries(fields)) query.set(key, String(value));
  return '/dev/sounds/?' + query;
}

export function visibleSoundSources(sources) {
  return sources.filter(row => row.source_acquisition_failed !== true);
}

export function groupSoundSources(sources) {
  const groups = new Map();
  for (const row of visibleSoundSources(sources)) {
    const key = JSON.stringify([row.url, [...new Set(row.targets)].sort()]);
    let group = groups.get(key);
    if (!group) {
      group = {representative: row, attempts: []};
      groups.set(key, group);
    }
    group.attempts.push(row);
    if ((sourcePriority[row.state] ?? -1) > (sourcePriority[group.representative.state] ?? -1)) {
      group.representative = row;
    }
  }
  return [...groups.values()];
}

export function evidenceTime({start_seconds: start, end_seconds: end}) {
  if (!Number.isFinite(start) || start < 0) return '';
  const precise = seconds => {
    const tenths = Math.floor(seconds * 10);
    const fraction = tenths % 10;
    return timeLabel(tenths / 10) + (fraction ? '.' + fraction : '');
  };
  return Number.isFinite(end) && end > start ? precise(start) + '–' + precise(end) : precise(start);
}

export function mediaSource(value, origin) {
  if (typeof value !== 'string' || !value) return null;
  try {
    const url = new URL(value, origin);
    if (['http:', 'https:'].includes(url.protocol) && url.origin === origin && !url.username && !url.password) {
      return url;
    }
  } catch {
    return null;
  }
  return null;
}

function issueText(value, fallback) {
  if (!value) return fallback;
  const code = typeof value === 'object' ? value.code : value;
  if (Object.hasOwn(issues, code)) return issues[code];
  if (typeof value === 'object') return value.message || fallback;
  return /^[a-z\d_]+$/.test(value) ? fallback : value;
}

function validId(id) {
  return /^[a-zA-Z0-9_-]{1,100}$/.test(id || '') ? id : null;
}

function isActive(row) {
  return row?.state === 'queued' || row?.state === 'running';
}

function mount(doc) {
  const get = id => doc.getElementById(id);
  if (!get('sound-learning-app')) return;
  const form = get('sound-learning-form');
  const input = get('sound-source-url');
  const duration = get('sound-sample-seconds');
  const list = get('sound-learning-list');
  const detail = get('sound-learning-detail');
  const count = get('sound-learning-count');
  const view = soundLearningView(window.location.search);
  const referenceMode = view === 'validations' && new URLSearchParams(window.location.search).get('mode') === 'reference';
  const activeView = referenceMode ? {title: '原声对合成', list: '原声对照记录',
    description: '选取原片旁白，校订转写后用同一段文字合成。'} : views[view];
  for (const link of doc.querySelectorAll('.workspace-nav [data-view]')) {
    if (link.dataset.view === view) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  get('sound-learning-title').textContent = activeView.title;
  doc.title = activeView.title + ' · Video Service';
  get('sound-learning-list-title').textContent = activeView.list;
  if (activeView.description) get('sound-learning-description').textContent = activeView.description;
  get('sound-learning-source-panel').hidden = view !== 'sources';
  get('sound-comparison-modes').hidden = view !== 'validations';
  if (view === 'validations') get(referenceMode ? 'sound-reference-mode' : 'sound-pause-mode').setAttribute('aria-current', 'page');
  detail.setAttribute('aria-label', activeView.title + '详情');
  const choices = Array.from(form.querySelectorAll('[name="target"]'));
  const submit = form.querySelector('button[type="submit"]');
  const token = doc.querySelector('meta[name="learning-csrf-token"]')?.content || '';
  let available = doc.querySelector('meta[name="learning-available"]')?.content === 'true';
  const request = createSoundRequest(token);
  let selected = validId(new URL(window.location.href).searchParams.get('id'));
  let sources = [];
  let groups = [];
  let record;
  let historyPanel;
  let historySnapshot;
  let revision = 0;
  let busy = false;
  let refreshTimer;
  let retry;

  function element(tag, text, className) {
    const node = doc.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function badge(state) {
    const [text, style] = Object.hasOwn(statuses, state) ? statuses[state] : ['待分析', ''];
    return element('span', text, style ? 'badge ' + style : 'badge');
  }

  function originalLink(url, seconds, text) {
    const href = timestampLink(url, seconds);
    if (!href) return element('span', text);
    const link = element('a', text, 'learning-content-link');
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    return link;
  }

  function renderEvidence(section, marks, url, supportingMedia, onCandidate) {
    if (!marks?.length) return;
    section.append(element('h4', supportingMedia ? '原片证据' : '候选技法'));
    const items = element('ul', '', 'learning-ordered');
    for (const [index, mark] of marks.entries()) {
      const item = element('li', '', 'learning-card');
      const time = evidenceTime(mark);
      const title = mark.label || mark.title || '原片片段';
      item.append(originalLink(url, mark.start_seconds, time ? time + ' · ' + title : title));
      if (mark.description) item.append(element('p', mark.description));
      if (onCandidate) onCandidate(item, mark, index);
      const media = supportingMedia && mediaSource(mark.media_url, window.location.origin);
      if (media) {
        const video = mark.media_kind === 'video' || /\.(mp4|mov)$/i.test(media.pathname);
        const player = element(video ? 'video' : 'audio', '', 'sound-evidence-media');
        player.src = media.href;
        player.controls = true;
        player.preload = 'none';
        player.setAttribute('aria-label', title);
        if (video) player.playsInline = true;
        item.append(player);
      }
      items.append(item);
    }
    section.append(items);
  }

  function renderRecord(row) {
    const historyWasOpen = row && record?.id === row.id ? historyPanel?.open : undefined;
    detail.setAttribute('aria-busy', 'false');
    detail.replaceChildren();
    historyPanel = null;
    historySnapshot = null;
    if (!row) {
      detail.append(element('p', sources.length ? '选择一条记录查看详情。' : '提交原片后，学习结果会显示在这里。', 'learning-muted'));
      return;
    }
    const heading = element('div', '', 'panel-heading learning-view-heading');
    heading.append(element('h2', row.title || row.url || '声音学习'));
    if (row.archived === true) {
      const back = element('a', '返回学习列表', 'learning-content-link');
      back.href = soundLearningPath('sources');
      detail.append(heading, element('p', '这次采样已归档。', 'learning-meta'), back);
      return;
    }
    heading.append(badge(row.state));
    detail.append(heading, originalLink(row.url, null, '打开原片'));
    if (row.source_acquisition_failed === true) {
      const message = element('p', issueText(row.error, '未能取得可用的原片，请检查链接和播放权限后重新提交。'), 'learning-meta');
      message.setAttribute('role', 'alert');
      detail.append(message);
      return;
    }
    if (Number.isInteger(row.sample_seconds) && row.sample_seconds > 12 && row.sample_seconds <= 60) {
      detail.append(element('p', `单段目标时长 ${row.sample_seconds} 秒`, 'learning-meta'));
    }
    historyPanel = element('details', '', 'learning-incomplete');
    historyPanel.hidden = true;
    detail.append(historyPanel);
    renderHistory(row);
    if (historyWasOpen !== undefined) historyPanel.open = historyWasOpen;
    if (row.error) detail.append(element('p', issueText(row.error, '未能完成原片学习，请核对原片是否仍可播放。'), 'learning-meta'));
    for (const target of row.targets) {
      const result = row.results?.[target];
      const section = element('section');
      const title = element('div', '', 'panel-heading');
      const pending = isActive(row) || row.state === 'failed' ? row.state : null;
      title.append(element('h3', targetLabels[target]), badge(result?.state || pending));
      section.append(title);
      if (result?.summary) section.append(element('p', result.summary, 'learning-whitespace'));
      if (result?.reason) section.append(element('p', issueText(result.reason, '这个方向暂未取得可核对的学习结果。'), 'learning-meta'));
      renderEvidence(section, result?.evidence, row.url, true);
      const candidateAction = result?.state === 'completed'
        ? (item, candidate, index) => {
          const controls = element('div', '', 'learning-controls sound-candidate-action');
          const skill = element('a', '查看 WikiSkill', 'button secondary');
          skill.href = soundLearningPath('skills', {id: soundSkillId(row.id, target, index)});
          controls.append(skill);
          item.append(controls);
          if (target !== 'narration' || !result.evidence?.some(clip => clip.start_seconds <= candidate.start_seconds
              && candidate.end_seconds <= clip.end_seconds && mediaSource(clip.media_url, window.location.origin))) return;
          const link = element('a', '生成停顿对照', 'button secondary');
          link.href = soundLearningPath('validations', {source_id: row.id, candidate_index: index});
          const original = element('a', '原声对合成', 'button secondary');
          original.href = referenceComparisonPath({sourceId: row.id, candidateIndex: index});
          controls.append(link, original);
        } : null;
      renderEvidence(section, result?.candidates, row.url, false, candidateAction);
      detail.append(section);
    }
  }

  function renderHistory(row) {
    if (!historyPanel || !row) return;
    const group = groups.find(({attempts}) => attempts.some(attempt => attempt.id === row.id));
    historyPanel.hidden = !group || group.attempts.length < 2;
    if (historyPanel.hidden) return;

    const {representative, attempts} = group;
    const snapshot = JSON.stringify([representative.id,
      attempts.map(({id, state, sample_seconds, created_at}) => [id, state, sample_seconds, created_at])]);
    if (snapshot === historySnapshot) return;
    if (historySnapshot === null) historyPanel.open = representative.id !== row.id;
    historySnapshot = snapshot;

    const entries = element('ul');
    for (const attempt of attempts) {
      const state = statuses[attempt.state]?.[0] ?? '待分析';
      const submittedAt = Number.isFinite(attempt.created_at) ? new Date(attempt.created_at * 1000) : null;
      const parts = [`${attempt.sample_seconds ?? 12} 秒`, state];
      if (submittedAt) parts.push(submittedAt.toLocaleString('zh-CN'));
      if (attempt.id === representative.id) parts.push('列表展示');
      if (attempt.id === row.id) parts.push('当前查看');
      const link = element('a', parts.join(' · '), 'learning-content-link');
      link.href = soundLearningPath('sources', {id: attempt.id});
      if (attempt.id === row.id) link.setAttribute('aria-current', 'page');
      const entry = element('li');
      entry.append(link);
      entries.append(entry);
    }
    historyPanel.replaceChildren(element('summary', `历史采样（${attempts.length} 条）`), entries);
  }

  function renderList() {
    count.textContent = String(groups.length);
    const items = groups.map(({representative: row, attempts}) => {
      const item = element('button', '', 'learning-record');
      item.type = 'button';
      item.setAttribute('aria-pressed', String(attempts.some(attempt => selected === attempt.id)));
      item.append(element('strong', row.title || row.url || '声音学习'), badge(row.state),
        element('span', row.targets.map(target => targetLabels[target]).join(' · '), 'learning-meta'));
      item.addEventListener('click', () => select(row.id));
      return item;
    });
    list.replaceChildren(...(items.length ? items : [element('p', '暂无学习记录。', 'learning-muted')]));
  }

  function notification(message, error, action) {
    const status = get('sound-learning-status');
    const warning = get('sound-learning-error');
    const login = get('sound-learning-login');
    status.hidden = Boolean(error || !message);
    status.textContent = error ? '' : message || '';
    warning.hidden = !error;
    get('sound-learning-error-text').textContent = error?.message || '';
    login.hidden = error?.status !== 401;
    login.href = learningLoginPath(window.location);
    retry = error?.status === 401 ? null : action;
    get('sound-learning-retry').hidden = !retry;
  }

  function scheduleRefresh() {
    clearTimeout(refreshTimer);
    if (sources.some(isActive) || isActive(record)) refreshTimer = setTimeout(refresh, 3500);
  }

  async function refresh() {
    clearTimeout(refreshTimer);
    if (busy) return;
    const call = ++revision;
    const id = selected;
    try {
      const [listing, detailResult] = await Promise.allSettled([
        request(endpoint), id ? request(endpoint + '/' + encodeURIComponent(id)) : Promise.resolve(null),
      ]);
      if (call !== revision) return;
      if (listing.status === 'rejected') throw listing.reason;
      if (!Array.isArray(listing.value.sources)) throw new Error('学习记录格式异常，请重试。');
      if (typeof listing.value.learning_available === 'boolean' && listing.value.learning_available !== available) {
        available = listing.value.learning_available;
        updateForm();
      }
      const visible = visibleSoundSources(listing.value.sources);
      if (!list.childNodes.length || JSON.stringify(visible) !== JSON.stringify(sources)) {
        sources = visible;
        groups = groupSoundSources(sources);
        renderList();
      }
      if (detailResult.status === 'rejected') {
        if (detailResult.reason.status === 404) renderRecord(null);
        throw detailResult.reason;
      }
      const next = detailResult.value;
      if (record === undefined || JSON.stringify(record) !== JSON.stringify(next)) renderRecord(next);
      else renderHistory(next);
      record = next;
      scheduleRefresh();
    } catch (error) {
      if (call !== revision) return;
      detail.setAttribute('aria-busy', 'false');
      notification(null, error, error.refreshPage ? () => window.location.reload() : refresh);
      if (![401, 403, 404].includes(error.status)) scheduleRefresh();
    }
  }

  function select(id, submittedRecord) {
    if (selected !== id) {
      selected = id;
      record = undefined;
      const url = new URL(window.location.href);
      url.searchParams.set('id', id);
      window.history.replaceState(null, '', url);
      detail.replaceChildren();
      detail.setAttribute('aria-busy', 'true');
      renderList();
    }
    if (submittedRecord) {
      renderRecord(submittedRecord);
      record = submittedRecord;
    }
    return refresh();
  }

  function selectedTargets() {
    return choices.filter(choice => choice.checked).map(choice => choice.value);
  }

  function updateForm() {
    const canSubmit = available && /^[\w-]{43}$/.test(token);
    input.disabled = !canSubmit || busy;
    duration.disabled = input.disabled;
    for (const choice of choices) choice.disabled = !canSubmit || busy;
    submit.disabled = !canSubmit || busy || !selectedTargets().length;
    get('sound-learning-unavailable').hidden = canSubmit;
  }

  async function start(body) {
    if (busy) return;
    busy = true;
    revision += 1;
    clearTimeout(refreshTimer);
    updateForm();
    notification();
    let row;
    try {
      row = await request(endpoint, body);
      input.value = '';
    } catch (error) {
      notification(null, error, error.refreshPage ? () => window.location.reload() : () => start(body));
    } finally {
      busy = false;
      updateForm();
    }
    if (row) {
      notification('已打开学习记录。');
      await select(row.id, row);
    } else {
      scheduleRefresh();
    }
  }

  form.addEventListener('change', updateForm);
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (submit.disabled) return;
    const sourceUrl = input.value.trim();
    if (!timestampLink(sourceUrl, null)) return notification(null, new Error('请输入有效的原片播放页链接。'));
    start({source_url: sourceUrl, targets: selectedTargets(), sample_seconds: Number(duration.value)});
  });
  get('sound-learning-refresh').addEventListener('click', () => {
    notification();
    refreshView();
  });
  get('sound-learning-retry').addEventListener('click', () => {
    const action = retry;
    notification();
    action?.();
  });
  const tools = {element, request, originalLink, mediaSource, evidenceTime, targetLabels, badge, notification, count};
  let refreshView = refresh;
  if (view === 'validations') {
    refreshView = (referenceMode ? mountReferenceComparisons : mountPauseStudies)(list, detail, tools).refresh;
  }
  if (view === 'skills') refreshView = mountSoundSkillView(list, detail, tools, soundLearningPath).refresh;
  window.addEventListener('pagehide', () => clearTimeout(refreshTimer));
  window.addEventListener('pageshow', event => { if (event.persisted) refreshView(); });
  if (view === 'sources') {
    updateForm();
    refresh();
  }
}

if (typeof document !== 'undefined') mount(document);
