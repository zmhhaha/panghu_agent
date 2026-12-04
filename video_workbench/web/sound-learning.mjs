import {learningLoginPath, readLearningResponse, timeLabel, timestampLink} from './learning-libraries.mjs';
import {createIntentKeys} from './model.mjs';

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
const issues = {
  sound_learning_unavailable: '当前无法接收新的声音学习任务，请稍后重试。',
  sound_learning_media_unavailable: '未能读取原片声音，请核对原片是否仍可播放。',
  sound_learning_no_audio: '未取得可播放的原片音轨。',
  sound_learning_timed_out: '学习时间已用完。',
};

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
  const list = get('sound-learning-list');
  const detail = get('sound-learning-detail');
  const choices = Array.from(form.querySelectorAll('[name="target"]'));
  const submit = form.querySelector('button[type="submit"]');
  const token = doc.querySelector('meta[name="learning-csrf-token"]')?.content || '';
  let available = doc.querySelector('meta[name="learning-available"]')?.content === 'true';
  const intents = createIntentKeys();
  let selected = validId(new URL(window.location.href).searchParams.get('id'));
  let sources = [];
  let record;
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

  function renderEvidence(section, marks, url, supportingMedia) {
    if (!marks?.length) return;
    section.append(element('h4', supportingMedia ? '原片证据' : '候选技法'));
    const items = element('ul', '', 'learning-ordered');
    for (const mark of marks) {
      const item = element('li', '', 'learning-card');
      const time = evidenceTime(mark);
      const title = mark.label || mark.title || '原片片段';
      item.append(originalLink(url, mark.start_seconds, time ? time + ' · ' + title : title));
      if (mark.description) item.append(element('p', mark.description));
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
    detail.setAttribute('aria-busy', 'false');
    detail.replaceChildren();
    if (!row) {
      detail.append(element('p', sources.length ? '选择一条记录查看详情。' : '提交原片后，学习结果会显示在这里。', 'learning-muted'));
      return;
    }
    const heading = element('div', '', 'panel-heading learning-view-heading');
    heading.append(element('h2', row.title || row.url || '声音学习'), badge(row.state));
    detail.append(heading, originalLink(row.url, null, '打开原片'));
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
      renderEvidence(section, result?.candidates, row.url, false);
      detail.append(section);
    }
  }

  function renderList() {
    const items = sources.map(row => {
      const item = element('button', '', 'learning-record');
      item.type = 'button';
      item.setAttribute('aria-pressed', String(selected === row.id));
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

  async function request(path, body) {
    const headers = {Accept: 'application/json'};
    const options = {credentials: 'same-origin', redirect: 'manual', cache: 'no-store', headers};
    if (body) {
      const requestId = intents.get('POST', path, body);
      Object.assign(headers, {'Content-Type': 'application/json', 'X-CSRF-Token': token, 'Idempotency-Key': requestId});
      options.method = 'POST';
      options.body = JSON.stringify({...body, request_id: requestId});
    }
    const response = await fetch(path, options).catch(() => {
      throw new Error('未能连接声音学习库，请检查网络后重试。');
    });
    const result = await readLearningResponse(response);
    if (body) intents.complete('POST', path, body);
    return result;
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
      if (!list.childNodes.length || JSON.stringify(listing.value.sources) !== JSON.stringify(sources)) {
        sources = listing.value.sources;
        renderList();
      }
      if (detailResult.status === 'rejected') {
        if (detailResult.reason.status === 404) renderRecord(null);
        throw detailResult.reason;
      }
      const next = detailResult.value;
      if (record === undefined || JSON.stringify(record) !== JSON.stringify(next)) renderRecord(next);
      record = next;
      scheduleRefresh();
    } catch (error) {
      if (call !== revision) return;
      detail.setAttribute('aria-busy', 'false');
      notification(null, error, error.refreshPage ? () => window.location.reload() : refresh);
      if (![401, 403, 404].includes(error.status)) scheduleRefresh();
    }
  }

  function select(id) {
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
    return refresh();
  }

  function selectedTargets() {
    return choices.filter(choice => choice.checked).map(choice => choice.value);
  }

  function updateForm() {
    const canSubmit = available && /^[\w-]{43}$/.test(token);
    input.disabled = !canSubmit || busy;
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
      await select(row.id);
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
    start({source_url: sourceUrl, targets: selectedTargets()});
  });
  get('sound-learning-refresh').addEventListener('click', () => {
    notification();
    refresh();
  });
  get('sound-learning-retry').addEventListener('click', () => {
    const action = retry;
    notification();
    action?.();
  });
  window.addEventListener('pagehide', () => clearTimeout(refreshTimer));
  window.addEventListener('pageshow', event => { if (event.persisted) refresh(); });
  updateForm();
  refresh();
}

if (typeof document !== 'undefined') mount(document);
