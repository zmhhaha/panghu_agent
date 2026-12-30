import {createIntentKeys} from './model.mjs';
import {mountTargetBrowser, targetQuery} from './wikiskill-targets.mjs';

const states = {
  queued: '排队中', running: '进行中', completed: '已完成', failed: '未完成',
  waiting: '等待合适的验证稿', ready: '待人工验收', published: '已发布',
  rejected: '未通过验收', approved: '已通过验收', active: '可供正式制作引用',
  paused: '暂停引用', superseded: '已有新版分镜分析',
};
const badgeStyles = {
  completed: 'completed', failed: 'failed', waiting: 'review', ready: 'review',
  published: 'published', active: 'published', approved: 'published', rejected: 'failed',
  paused: 'stopped', superseded: 'stopped',
};
const stages = {
  resuming: '恢复已保存的步骤',
  source: '解析原片', resolving: '解析原片', transcript: '转写', transcribing: '转写',
  analyze: '整理学习结果', analyzing: '整理学习结果', analysis: '整理学习结果', learning: '学习原片',
  select: '选验证稿', selecting: '选验证稿', selection: '选验证稿', matching: '选验证稿',
  drafting: '生成对照', validating: '生成对照', validation: '生成对照',
  rewriting: '生成改稿', reviewing: '文字评审', rendering: '准备草稿',
};
const rows = value => Array.isArray(value) ? value : [];
const label = object => object?.title || object?.name || object?.topic || object?.url || '未命名记录';
const segmentText = section => section?.description || section?.summary || section?.text || '';
const isActive = row => ['queued', 'running', 'waiting'].includes(row?.state);
const wholeScriptActive = analysis => ['queued', 'running'].includes(analysis?.status);

export function learningNeedsRefresh(row) {
  return isActive(row) || wholeScriptActive(row?.whole_script);
}

export function visibleLearningRows(view, list) {
  return view === 'sources' ? list.filter(row => row.source_acquisition_failed !== true) : list;
}

const sourceIssues = {
  narrative_source_no_speech: {
    label: '未取得台词', message: '上次未取得可用的字幕或语音转写。重新学习时可以从画面分析叙事。',
    retry: true,
  },
  narrative_source_no_audio: {
    label: '未读到音轨', message: '上次未能读取原片音轨，也没有可用的平台字幕。重新学习时可以从画面分析叙事。',
    retry: true,
  },
  narrative_source_duration_unsupported: {
    label: '片长超出限制', message: '当前支持学习不超过 60 分钟的单个分 P。',
  },
  narrative_shot_limit: {
    label: '镜头过多', message: '这部原片的检测镜头超过 180 个。可以提交较短的分 P。',
  },
  narrative_learning_provider_unsupported: {
    label: '链接不受支持', message: '请提交 B 站原片的播放页链接。',
  },
};

export function sourceIssue(error, acquisitionFailed = false) {
  const code = error?.code || error;
  if (Object.hasOwn(sourceIssues, code)) return sourceIssues[code];
  if (acquisitionFailed) {
    return {
      label: '未取得原片',
      message: '未能从这个链接取得可用的原片。请检查链接和播放权限后重新提交。',
      retry: true,
    };
  }
  if (typeof code === 'string' && (code.startsWith('narrative_model_') || [
    'narrative_learning_timed_out', 'narrative_learning_deadline', 'remote_reference_deadline_exhausted',
  ].includes(code))) {
    return {label: '分析未完成', message: '分析服务未能生成可用结果，可以重新学习。', retry: true};
  }
  return {label: '学习未完成', message: error?.message || '未能完成原片学习，请核对原片是否仍可播放。'};
}

export function scriptEvidenceMode(source) {
  if (source.coverage?.frame_scope === 'script_visual_samples') return 'visual';
  return rows(source.transcript?.segments).length ? 'transcript' : null;
}

export function visualEvidenceTime(item) {
  return Number.isFinite(item.evidence_time) ? item.evidence_time : item.start_seconds;
}

export function storyboardEvidence(source) {
  const shots = rows(source.shots);
  const sampled = source.coverage?.frame_scope === 'cut_start_frames_and_visual_samples';
  return {
    shots,
    samples: sampled ? rows(source.visual_evidence) : [],
    cutCandidates: Math.max(0, shots.length - 1),
    sampled,
  };
}

export function timestampLink(value, seconds) {
  try {
    const url = new URL(value);
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) return null;
    if (Number.isFinite(seconds) && seconds >= 0) {
      if (url.hostname === 'www.bilibili.com' || url.hostname === 'bilibili.com') {
        url.searchParams.set('t', String(Math.floor(seconds)));
      } else {
        url.hash = 't=' + seconds;
      }
    }
    return url.href;
  } catch {
    return null;
  }
}

export function timeLabel(seconds) {
  const value = Math.max(0, Math.floor(seconds));
  return [Math.floor(value / 60), value % 60].map(n => String(n).padStart(2, '0')).join(':');
}

function mediaUrl(value) {
  if (!value) return null;
  try {
    const url = new URL(value, window.location.origin);
    return url.origin === window.location.origin ? url.href : null;
  } catch {
    return null;
  }
}

export function shotSequence(shots) {
  return rows(shots).flatMap(shot => {
    const start = shot.start_seconds;
    const end = shot.end_seconds;
    return Number.isFinite(start) && Number.isFinite(end) && end > start
      ? [{...shot, duration: end - start}] : [];
  });
}

export function motionSequence(shots, window) {
  if (!window?.previews) return shots;
  return rows(shots).flatMap(shot => {
    const frames = rows(window.previews[shot.source_shot_id || shot.id]);
    const cue = shot.motion;
    if (!frames.length || !(cue?.source_end > cue.source_start)) return [shot];
    const scale = (shot.end_seconds - shot.start_seconds) / (cue.source_end - cue.source_start);
    const at = frame => shot.start_seconds + (frame.evidence_time - cue.source_start) * scale;
    return frames.map((frame, i) => ({...shot, ...frame,
      start_seconds: i === 0 ? shot.start_seconds : at(frame),
      end_seconds: i + 1 === frames.length ? shot.end_seconds : at(frames[i + 1])}));
  });
}

const wholeScriptIssues = {
  narrative_whole_script_requires_transcript: '整剧本解析需要可用的原片转写。',
  narrative_whole_script_transcript_changed: '转写版本已更新，请刷新后重新解析。',
  narrative_whole_script_unavailable: '整剧本解析服务暂不可用，请稍后重试。',
  narrative_whole_script_result_invalid: '解析结果未通过校验，可以重新解析。',
  narrative_learning_timed_out: '整剧本解析超时，可以重新解析。',
};

const errorMessages = {
  ...wholeScriptIssues,
  learning_library_developer_required: '当前账号没有访问这个学习库的权限。',
  csrf_rejected: '页面会话需要更新，请刷新页面后重试。',
  origin_rejected: '会话来源校验失败，请刷新页面后重试。',
  page_session_missing: '页面会话需要更新，请刷新页面后重试。',
  401: '登录已过期，请重新登录后继续。',
  403: '当前账号没有执行此操作的权限。',
  404: '这条记录暂不可用。',
  409: '记录状态已变化，请刷新后核对。',
  422: '请检查链接和填写的内容。',
};

class ApiError extends Error {
  constructor(status, result = {}) {
    const detail = result?.detail;
    const code = detail?.code || (typeof result?.error === 'string' ? result.error : result?.error?.code);
    const summary = detail?.message || result?.message || result?.error?.message;
    super(errorMessages[code] || summary || errorMessages[status] || '服务暂时未能完成请求。');
    this.status = status;
    this.code = code;
    this.refreshPage = ['csrf_rejected', 'origin_rejected', 'page_session_missing'].includes(code);
  }
}

export function learningLoginPath(location) {
  const returnPath = location.pathname + location.search + location.hash;
  return '/oauth2/start?' + new URLSearchParams({rd: returnPath});
}

export function publishedCandidatePath(library, candidate) {
  const id = candidate.published_skill_id;
  if (typeof id !== 'string' || !/^[a-f0-9]{32}$/.test(id)) return null;
  const path = library === 'script' ? '/dev/scripts/' : '/dev/storyboards/';
  return path + '?view=skills&id=' + id;
}

export function skillPublicationLabel(skill) {
  return skill.publication_mode === 'automatic' ? '学习完成后自动收录' : '人工验收后收录';
}

export async function readLearningResponse(response) {
  // The JSON API has no redirects. A manual redirect lets us recover even
  // when the identity provider lives on another origin.
  if (response.type === 'opaqueredirect' || response.status === 401) throw new ApiError(401);
  const contentType = response.headers.get('content-type') || '';
  let result;
  if (/\bjson\b/i.test(contentType)) {
    result = await response.json().catch(() => null);
  } else if (/\bhtml\b/i.test(contentType) && (response.ok || response.status === 403)) {
    const html = await response.text();
    if (/(?:action|href)\s*=\s*["'][^"']*\/oauth2\/(?:start|sign_in)\b/i.test(html)) throw new ApiError(401);
  }
  if (!response.ok) throw new ApiError(response.status, result || {});
  if (!result || typeof result !== 'object' || Array.isArray(result)) {
    throw new Error('学习库返回的数据格式异常，请重试。');
  }
  return result;
}

function mount(doc) {
  const library = doc.getElementById('learning-app')?.dataset.library;
  if (!['script', 'storyboard'].includes(library)) return;
  const root = '/api/v1/learning-libraries/' + library;
  const get = id => doc.getElementById(id);
  const detail = get('learning-detail');
  const form = get('learning-add-source');
  const urlInput = get('learning-url');
  const sections = Array.from(doc.querySelectorAll('.workspace-nav [data-view]'));
  const tabs = Object.fromEntries(sections.map(link => [link.dataset.view, link.textContent]));
  const current = {view: 'sources', id: null, detail: null, list: [], csrf: null, busy: false};
  const intents = createIntentKeys();
  const disposers = new Set();
  let revision = 0;
  let refreshTimer;
  let retry;

  function element(tag, text, className) {
    const node = doc.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function button(text, action, style = 'secondary') {
    const node = element('button', text, 'button ' + style);
    node.type = 'button';
    node.addEventListener('click', action);
    return node;
  }

  function statusBadge(status, stage) {
    const text = [states[status] || '状态待核对', stage].filter(Boolean).join(' · ');
    return element('span', text, ['badge', badgeStyles[status]].filter(Boolean).join(' '));
  }

  function updateAvailability(available) {
    form.querySelector('button').disabled = !available || !current.csrf;
    urlInput.disabled = !available;
    get('learning-availability').hidden = available;
  }

  function updatePublicationMode(mode) {
    const notice = get('learning-publication-mode');
    if (notice) notice.hidden = mode !== 'automatic';
  }

  async function request(path, body) {
    const headers = {Accept: 'application/json'};
    const options = {credentials: 'same-origin', redirect: 'manual', cache: 'no-store', headers};
    if (body) {
      if (!current.csrf) throw new ApiError(403, {error: 'page_session_missing'});
      const requestId = intents.get('POST', path, body);
      Object.assign(headers, {'Content-Type': 'application/json', 'X-CSRF-Token': current.csrf, 'Idempotency-Key': requestId});
      options.method = 'POST';
      options.body = JSON.stringify({...body, request_id: requestId});
    }
    const response = await fetch(path, options).catch(() => {
      throw new Error('未能连接学习库，请检查网络后重试。');
    });
    const result = await readLearningResponse(response).catch(error => {
      if (body && error.code === 'narrative_whole_script_transcript_changed') intents.complete('POST', path, body);
      throw error;
    });
    if (body) intents.complete('POST', path, body);
    return result;
  }

  const targets = mountTargetBrowser(get('learning-target-browser'), {
    read: filters => request(root + '/skills/targets?' + targetQuery(filters)),
    frozenTechniqueUrl: (releaseId, skillId) => root + '/wikiskill/releases/'
      + encodeURIComponent(releaseId) + '/techniques/' + encodeURIComponent(skillId) + '/SKILL.md',
    canOpenEvidence: match => /^[a-f0-9]{32}$/.test(match.id),
    openEvidence: async match => {
      await choose('skills', match.id);
      if (current.id === match.id && current.detail) {
        detail.tabIndex = -1;
        detail.focus();
      }
    },
  });

  function notification(message, error, action) {
    get('learning-status').hidden = Boolean(error || !message);
    if (!error) get('learning-status').textContent = message || '';
    get('learning-error').hidden = !error;
    get('learning-error-text').textContent = error?.message || '';
    const login = get('learning-login');
    login.hidden = error?.status !== 401;
    if (!login.hidden) login.href = learningLoginPath(window.location);
    const denied = error?.code === 'learning_library_developer_required';
    if (!login.hidden || denied || error?.refreshPage) {
      current.csrf = null;
      form.querySelector('button').disabled = true;
      get('learning-session').textContent = denied ? '已登录 · 无学习库权限'
        : error.refreshPage ? '会话需要刷新' : '登录已过期';
    }
    retry = error?.refreshPage ? () => window.location.reload() : (login.hidden && !denied ? action : null);
    get('learning-retry').hidden = !retry;
    get('learning-retry').textContent = error?.refreshPage ? '刷新页面' : '重试';
  }

  function renderList() {
    const list = get('learning-list');
    function record(item) {
      const node = button('', () => choose(current.view, item.id));
      node.className = 'learning-record';
      node.setAttribute('aria-pressed', String(item.id === current.id));
      node.append(element('strong', label(item) === '未命名记录' && current.view === 'validations'
        ? item.candidate_title || '写法验证' : label(item)));
      const status = item.state || item.status;
      if (status) {
        const badge = statusBadge(status);
        if (current.view === 'sources' && status === 'failed') badge.textContent = sourceIssue(item.error).label;
        node.append(badge);
      }
      return node;
    }

    const incomplete = current.view === 'sources' ? current.list.filter(item => item.state === 'failed') : [];
    const items = (incomplete.length ? current.list.filter(item => item.state !== 'failed') : current.list).map(record);
    if (incomplete.length) {
      const group = element('details', null, 'learning-incomplete');
      group.open = Boolean(list.querySelector('.learning-incomplete')?.open
        || incomplete.some(item => item.id === current.id));
      group.append(element('summary', `未完成 · ${incomplete.length} 条`), ...incomplete.map(record));
      items.push(group);
    }
    const activeCount = current.list.length - incomplete.length;
    get('learning-count').textContent = incomplete.length ? `${activeCount} 条学习记录` : `${activeCount} 条`;
    list.replaceChildren(...(items.length ? items : [
      element('p', current.view === 'sources' ? '提交一个视频链接后，学习进度会显示在这里。'
        : current.view === 'validations' ? '在学习记录中选择一条技法，即可生成对照。' : '已收录的技法会显示在这里。', 'learning-muted'),
    ]));
  }

  function clearDetail() {
    for (const dispose of disposers) dispose();
    disposers.clear();
    detail.replaceChildren();
  }

  function panelHeading(title, row, statusLabel) {
    const heading = element('header', null, 'panel-heading learning-view-heading');
    heading.append(element('h2', title));
    if (row.state) {
      const badge = statusBadge(row.state, isActive(row) ? stages[row.stage] : null);
      if (statusLabel) badge.textContent = statusLabel;
      heading.append(badge);
    }
    detail.append(heading);
  }

  function originalLink(url, seconds, caption) {
    const target = timestampLink(url, seconds);
    if (!target) return null;
    const anchor = element('a', caption, 'learning-content-link');
    anchor.href = target;
    anchor.target = '_blank';
    anchor.rel = 'noopener noreferrer';
    return anchor;
  }

  function evidenceList(evidence, fallbackUrl, visual = false) {
    const list = element('ul', null, 'learning-ordered');
    for (const item of rows(evidence)) {
      const row = element('li');
      const time = visual ? visualEvidenceTime(item) : item.start_seconds;
      if (Number.isFinite(time)) {
        const text = timeLabel(time)
          + (!visual && Number.isFinite(item.end_seconds) ? ' – ' + timeLabel(item.end_seconds) : '');
        const link = originalLink(item.source_url || item.url || fallbackUrl, time, text);
        row.append(link || element('span', text), doc.createTextNode(' '));
      }
      row.append(element('span', segmentText(item)));
      if (item.cut_confidence === 'weak') {
        row.append(doc.createTextNode(' '), element('small', '待核对切点', 'learning-meta'));
      }
      if (visual && item.onscreen_text) {
        row.append(element('p', '画内文字 · ' + item.onscreen_text, 'learning-meta'));
      }
      list.append(row);
    }
    return list;
  }

  function tutorialLinks(item, url) {
    const links = element('div', null, 'learning-candidate-links');
    for (const [caption, samples] of [['讲解', item.explanation_ranges], ['示范画面', item.demonstration_ranges]]) {
      for (const sample of rows(samples)) {
        const time = sample.evidence_time ?? sample.start_seconds;
        const anchor = originalLink(url, time, caption + ' ' + timeLabel(time));
        if (anchor) links.append(anchor);
      }
    }
    if (item.demonstration_status === 'none_indicated') links.append(element('small', '转写未指向演示'));
    if (item.demonstration_status === 'unverified') links.append(element('small', '示范待核对'));
    return links;
  }

  function candidateAction(source, candidate, title = false, visualExperiment = '') {
    const action = visualExperiment ? (library === 'script' ? '用两种视觉隐喻改稿' : '用连续帧验证镜头语言')
      : (library === 'script' ? '生成改稿对照' : '生成剪辑对照');
    return button(title ? action + ' · ' + candidate.title : action, () => mutate(
      () => request(root + '/validations', {source_id: source.id, candidate_id: candidate.id,
        ...(visualExperiment ? {visual_experiment: visualExperiment} : {})}),
      result => choose('validations', result.id),
    ));
  }

  function candidateSkillLink(candidate, text = '查看已收录的 WikiSkill') {
    const path = publishedCandidatePath(library, candidate);
    if (!path) return null;
    const link = element('a', text, 'button secondary');
    link.href = path;
    return link;
  }

  function connectCandidate(source, candidate) {
    const panel = element('details', null, 'technical-details learning-explanation');
    panel.append(element('summary', '关联已收录写法'));
    panel.addEventListener('toggle', async () => {
      if (!panel.open || panel.children.length > 1) return;
      const loading = element('p', '正在读取已收录写法…', 'learning-muted');
      panel.append(loading);
      try {
        const response = await request(root + '/skills');
        const choices = rows(response.skills).filter(skill => skill.source_id !== source.id && skill.status !== 'paused');
        if (!choices.length) {
          loading.textContent = '已有收录的其他写法后，可以将本案例关联到相同用途。';
          return;
        }
        const label = element('label', '选择同一写法的已收录用途');
        const select = element('select');
        for (const skill of choices) {
          const option = element('option', skill.title + ' · ' + skill.goal);
          option.value = skill.id;
          select.append(option);
        }
        label.append(select);
        const goalLabel = element('label', '建议的新表达目标');
        const goal = element('input');
        goal.maxLength = 1200;
        goalLabel.append(goal);
        const propose = button('验证新增用途', () => {
          const newUseGoal = goal.value.trim();
          if (!newUseGoal) { goal.focus(); return; }
          mutate(() => request(root + '/validations', {
            source_id: source.id, candidate_id: candidate.id, group_skill_id: select.value, new_use_goal: newUseGoal,
          }), result => choose('validations', result.id));
        });
        const attach = button('添加为相同用途的案例', () => mutate(
          () => request(root + '/skills/' + encodeURIComponent(select.value) + '/cases', {
            source_id: source.id, candidate_id: candidate.id,
          }),
          () => choose('skills', select.value),
        ));
        panel.append(label, attach, goalLabel, propose);
        loading.remove();
      } catch {
        loading.textContent = '暂时无法读取已收录写法。';
      }
    });
    return panel;
  }

  function interruptedCall(panel, kind, job, sourceId) {
    panel.append(element('p', '工作台重启时模型请求尚未返回。已保存之前的结果，24 小时内可从中断处继续。重发本次请求可能再次计费。', 'learning-muted'));
    panel.append(button('确认重试中断步骤', () => mutate(
      () => request(root + '/resume', {kind, job}),
      () => choose(kind === 'validations' ? 'validations' : 'sources', sourceId || job),
    )));
  }

  function renderWholeScript(source, sourceUrl) {
    const analysis = source.whole_script;
    const previous = source.previous_whole_script;
    const panel = element('section', null, 'learning-card learning-whole-script');
    const heading = element('header', null, 'panel-heading');
    heading.append(element('h3', '整剧本解析'));
    if (analysis) heading.append(statusBadge(analysis.status));
    panel.append(heading);

    function submitButton(label, body = {}) {
      const submit = button(label, async () => {
        if (current.busy) return;
        submit.disabled = true;
        await mutate(
          () => request(root + '/sources/' + encodeURIComponent(source.id) + '/whole-script', body),
          async result => {
            if (current.view === 'sources' && current.id === source.id) {
              const lastResult = analysis?.status === 'completed' && result.id !== analysis.id ? analysis : previous;
              current.detail = {...source, whole_script: result, previous_whole_script: lastResult};
              renderDetail();
            }
            await refresh();
          },
        );
        if (submit.isConnected) submit.disabled = form.querySelector('button').disabled;
      });
      submit.disabled = form.querySelector('button').disabled;
      return submit;
    }

    if (wholeScriptActive(analysis)) {
      const status = element('p', analysis.status === 'queued' ? '已排队，开始后会分析整份转写。'
        : '正在分析章节结构、段落衔接和可复用的写法。', 'learning-muted');
      status.setAttribute('role', 'status');
      panel.append(status);
    } else if (analysis?.error === 'narrative_model_outcome_unknown') {
      interruptedCall(panel, 'whole_scripts', analysis.id, source.id);
    } else if (analysis?.status === 'completed' && analysis.result) {
      panel.append(submitButton('重新解析', {rerun: true}));
      renderWholeScriptResult(panel, analysis.result, source, sourceUrl);
    } else {
      if (analysis?.status === 'failed') {
        const code = analysis.error?.code || analysis.error;
        const message = wholeScriptIssues[code] || '解析未完成，可以重新解析。';
        const error = element('p', message, 'learning-muted');
        error.setAttribute('role', 'status');
        panel.append(error);
      } else {
        panel.append(element('p', '按原片转写查看叙述主线、章节推进和有原片依据的写法。', 'learning-muted'));
      }
      panel.append(submitButton(analysis?.status === 'failed' ? '重新解析' : '开始整剧本解析'));
    }

    if (previous?.result && previous.id !== analysis?.id) {
      const history = element('details', null, 'technical-details learning-explanation');
      history.append(element('summary', '上次完成的解析'));
      renderWholeScriptResult(history, previous.result, source, sourceUrl);
      panel.append(history);
    }
    return panel;
  }

  function renderWholeScriptResult(panel, result, source, sourceUrl) {
    const chapters = rows(result.chapters);
    const chapterById = new Map(chapters.map(chapter => [chapter.id, chapter]));
    const transcriptById = new Map(rows(source.transcript?.segments).map(segment => [segment.id, segment.text]));

    function originalRange(range, caption = '') {
      const text = caption + timeLabel(range.start_seconds) + ' – ' + timeLabel(range.end_seconds);
      return originalLink(sourceUrl, range.start_seconds, text) || element('span', text);
    }

    panel.append(element('h4', '全片主线'), element('p', result.throughline), element('h4', '章节与节奏'));
    const timeline = element('ol', null, 'learning-ordered');
    for (const chapter of chapters) {
      const item = element('li', null, 'learning-card');
      item.append(element('h5', chapter.title), originalRange(chapter));
      const notes = element('dl');
      for (const [caption, value] of [
        ['这一章回答什么', chapter.purpose], ['怎样展开', chapter.development],
        ['怎样衔接', chapter.transition], ['节奏', chapter.pacing],
      ]) {
        if (value) notes.append(element('dt', caption), element('dd', value));
      }
      item.append(notes);
      const evidence = rows(chapter.evidence);
      if (evidence.length) {
        const excerpts = evidence.map(range => ({...range, text: transcriptById.get(range.id)}));
        const disclosure = element('details', null, 'technical-details learning-explanation');
        disclosure.append(element('summary', '转写依据'), evidenceList(excerpts, sourceUrl));
        item.append(disclosure);
      }
      timeline.append(item);
    }
    panel.append(timeline);

    if (rows(result.setup_payoffs).length) {
      const pairs = element('ul', null, 'learning-ordered');
      for (const pair of result.setup_payoffs) {
        const item = element('li', null, 'learning-card');
        item.append(originalRange(pair.setup_evidence, '铺垫 · '), element('p', pair.setup),
          originalRange(pair.payoff_evidence, '回收 · '), element('p', pair.payoff));
        pairs.append(item);
      }
      panel.append(element('h4', '前后呼应'), pairs);
    }

    const techniques = element('ul', null, 'learning-candidate-list');
    for (const technique of rows(result.reuse)) {
      const item = element('li', null, 'learning-card');
      item.append(element('h5', technique.principle), element('p', technique.how_to_apply),
        element('p', technique.limitations, 'learning-muted'));
      const links = element('div', null, 'learning-candidate-links');
      for (const id of rows(technique.chapter_ids)) {
        const chapter = chapterById.get(id);
        if (chapter) links.append(originalRange(chapter, chapter.title + ' · '));
      }
      if (links.hasChildNodes()) item.append(links);
      techniques.append(item);
    }
    if (techniques.hasChildNodes()) panel.append(element('h4', '可复用的写法'), techniques);
  }

  function renderSource(source) {
    const acquisitionFailed = source.source_acquisition_failed === true;
    const issue = source.state === 'failed' ? sourceIssue(source.error, acquisitionFailed) : null;
    panelHeading(label(source), source, acquisitionFailed ? issue?.label : undefined);
    const sourceUrl = source.source_url || source.url;
    const evidenceMode = library === 'script' ? scriptEvidenceMode(source) : null;
    const visual = evidenceMode === 'visual';
    const storyboard = library === 'storyboard' ? storyboardEvidence(source) : null;
    const link = originalLink(sourceUrl, null, '查看原片');
    if (source.state === 'completed' && storyboard && source.can_reanalyze === true
        && !form.querySelector('button').disabled && timestampLink(source.url, null)) {
      const controls = element('div', null, 'learning-controls');
      if (link) controls.append(link);
      controls.append(button('重新分析', () => submitLearningSource({url: source.url, reanalyze: true})));
      detail.append(controls);
    } else if (link) {
      detail.append(link);
    }
    if (visual) {
      detail.append(element('p', '画面叙事分析根据抽样画面中的动作、画内文字和情节推进整理。可按时间点回看核对。', 'learning-muted'));
    }
    if (storyboard?.sampled) {
      detail.append(element('p', '按抽样时间点回看构图、图层、渐变和画面节奏。', 'learning-muted'));
    }
    if (source.error === 'narrative_model_outcome_unknown') {
      interruptedCall(detail, 'sources', source.id);
      return;
    }
    if (issue) {
      const message = element('p', issue.message);
      if (acquisitionFailed) message.setAttribute('role', 'alert');
      detail.append(message);
      const controls = element('div', null, 'learning-controls');
      if (issue.retry && !form.querySelector('button').disabled && timestampLink(sourceUrl, null)) {
        const payload = storyboard ? {url: source.url, reanalyze: true} : {url: sourceUrl};
        controls.append(button(storyboard ? '重新分析' : '重新学习', () => submitLearningSource(payload)));
      }
      if (library === 'script' && /^[a-f0-9]{32}$/.test(source.storyboard_source_id || '')) {
        const related = element('a', '查看这部原片的分镜学习', 'button secondary');
        related.href = '/dev/storyboards/?view=sources&id=' + source.storyboard_source_id;
        controls.append(related);
      }
      if (controls.hasChildNodes()) detail.append(controls);
    }
    const candidates = rows(source.candidates);
    const structure = rows(source.chapters ?? source.sections);
    if (source.state !== 'completed' && !structure.length && !candidates.length) {
      if (isActive(source)) detail.append(element('p', '学习完成后可查看原片时间点和候选。', 'learning-muted'));
      return;
    }
    if (source.state === 'completed' && evidenceMode === 'transcript') {
      detail.append(renderWholeScript(source, sourceUrl));
    }
    if (structure.length) {
      const section = element('section');
      const heading = library === 'script' ? '原片章节速览' : storyboard.sampled ? '画面编排与节奏' : '片段编排';
      section.append(element('h3', heading));
      const list = element('ol', null, 'learning-ordered');
      const chapterKind = library === 'script' ? '章节' : storyboard.sampled ? '段落' : '镜头';
      for (const [index, chapter] of structure.entries()) {
        const item = element('li', null, 'learning-card');
        item.append(element('h3', chapter.title || `${chapterKind} ${index + 1}`));
        const sample = storyboard?.samples.find(frame => frame.start_seconds >= chapter.start_seconds
          && frame.start_seconds < chapter.end_seconds);
        const start = sample ? visualEvidenceTime(sample) : chapter.start_seconds;
        const timestamp = Number.isFinite(start) && originalLink(sourceUrl, start, '回看 ' + timeLabel(start));
        if (timestamp) item.append(timestamp);
        if (segmentText(chapter)) item.append(element('p', segmentText(chapter)));
        const tutorial = tutorialLinks(chapter, sourceUrl);
        if (tutorial.hasChildNodes()) item.append(tutorial);
        const related = candidates.filter(candidate => rows(chapter.candidate_ids).includes(candidate.id));
        if (related.length) {
          const links = element('div', null, 'learning-candidate-links');
          for (const candidate of related) {
            links.append(candidateSkillLink(candidate, '查看 WikiSkill · ' + label(candidate)) || candidateAction(source, candidate, true));
          }
          item.append(links);
        }
        list.append(item);
      }
      section.append(list);
      detail.append(section);
    }
    if (storyboard?.shots.length) {
      const cuts = element('details', null, 'technical-details learning-explanation');
      const summary = `检测到的切点 · ${storyboard.cutCandidates} 处`;
      cuts.append(element('summary', summary), evidenceList(storyboard.shots, sourceUrl));
      detail.append(cuts);
    }
    const observed = visual ? rows(source.visual_evidence) : storyboard?.samples;
    if (observed?.length) {
      const samples = element('details', null, 'technical-details learning-explanation');
      const summary = storyboard ? `回看画面变化 · ${observed.length} 个时间点` : '回看抽样画面';
      samples.append(element('summary', summary), evidenceList(observed, sourceUrl, true));
      detail.append(samples);
    }
    const section = element('section');
    section.append(element('h3', library === 'script' ? '学到的写法' : '学到的技法'));
    const list = element('ul', null, 'learning-candidate-list');
    for (const candidate of candidates) {
      const item = element('li', null, 'learning-card');
      item.id = 'learning-candidate-' + candidate.id;
      item.append(element('h3', label(candidate)));
      if (candidate.technique) item.append(element('p', candidate.technique));
      if (candidate.applicability) item.append(element('p', candidate.applicability, 'learning-muted'));
      if (candidate.limitations) item.append(element('p', candidate.limitations, 'learning-muted'));
      const isSampledCandidate = candidate.evidence_kind === 'storyboard_visual_sample';
      if (isSampledCandidate) item.append(element('p', '依据 · 画面采样', 'learning-meta'));
      if (rows(candidate.evidence).length) {
        item.append(evidenceList(candidate.evidence, sourceUrl, visual || isSampledCandidate));
      }
      const tutorial = tutorialLinks(candidate, sourceUrl);
      if (tutorial.hasChildNodes()) item.append(tutorial);
      const controls = element('div', null, 'learning-controls');
      const skillLink = candidateSkillLink(candidate);
      if (skillLink) controls.append(skillLink);
      controls.append(candidateAction(source, candidate));
      if (!skillLink) controls.append(candidateAction(source, candidate, false, library === 'script' ? 'metaphor' : 'camera'));
      item.append(controls);
      if (library === 'script') item.append(connectCandidate(source, candidate));
      list.append(item);
    }
    section.append(candidates.length ? list : element('p', '这次学习暂未提炼出可复用的技法。', 'learning-muted'));
    detail.append(section);
    if (evidenceMode === 'transcript') detail.append(transcriptPanel(source, sourceUrl));
  }

  function transcriptPanel(source, sourceUrl) {
    const panel = element('details', null, 'technical-details learning-explanation');
    panel.append(element('summary', '查看或校正转写'));
    const form = element('form', null, 'learning-transcript-form');
    const segmentLabel = element('label', '选择原片句段');
    const segmentPicker = element('select');
    const segments = rows(source.transcript.segments);
    for (const [index, segment] of segments.entries()) {
      const option = element('option', timeLabel(segment.start_seconds) + ' · ' + (index + 1)
        + (segment.needs_review ? ' · 待核对' : '') + ' · ' + segment.text.slice(0, 48));
      option.value = segment.id;
      segmentPicker.append(option);
    }
    segmentLabel.append(segmentPicker);
    const anchor = originalLink(sourceUrl, segments[0].start_seconds, '回看此句');
    const editLabel = element('label', '修正后的原话');
    const edit = element('textarea');
    edit.value = segments[0].text;
    edit.required = true;
    edit.rows = 3;
    editLabel.append(edit);
    const impactLabel = element('label', '校正影响');
    const impact = element('select');
    for (const [value, text] of [['meaning', '叙事依据可能发生变化'], ['wording', '仅校正字词，叙事依据成立']]) {
      const option = element('option', text);
      option.value = value;
      impact.append(option);
    }
    impactLabel.append(impact);
    segmentPicker.addEventListener('change', () => {
      const segment = segments.find(item => item.id === segmentPicker.value);
      edit.value = segment.text;
      if (anchor) anchor.href = timestampLink(sourceUrl, segment.start_seconds);
    });
    form.append(segmentLabel);
    if (anchor) form.append(anchor);
    form.append(editLabel, impactLabel);
    const save = element('button', '保存校正', 'button primary');
    save.type = 'submit';
    form.append(save);
    form.addEventListener('submit', event => {
      event.preventDefault();
      const text = edit.value.trim();
      if (!text) return;
      mutate(() => request(root + '/sources/' + encodeURIComponent(source.id) + '/transcript', {
        segment_id: segmentPicker.value, text, impact: impact.value, expected_revision: source.transcript.revision,
      }), async result => {
        const affected = rows(result.affected_skill_ids).length;
        notification(affected ? '转写已更新，相关写法已暂停引用并待复核。' : '转写已更新。');
        await choose('sources', source.id);
      });
    });
    panel.append(form);
    return panel;
  }

  function animatic(parent, shots, versionLabel) {
    const playing = element('div', null, 'learning-animatic');
    const screen = element('div', null, 'media-stage learning-animatic-frame');
    const caption = element('span');
    const timing = element('span', '', 'learning-meta');
    const track = element('progress');
    const control = element('div', null, 'learning-controls');
    const roster = shotSequence(shots);
    const duration = roster.reduce((sum, shot) => sum + shot.duration, 0);
    track.max = duration;
    track.setAttribute('aria-label', versionLabel + '播放进度');
    let time = 0;
    let startedAt = null;
    let frame = 0;
    let index = -1;
    function render() {
      let end = 0;
      const newIndex = roster.findIndex(shot => time < (end += shot.duration));
      const found = newIndex < 0 ? roster.length - 1 : newIndex;
      if (found !== index) {
        index = found;
        const currentShot = roster[found];
        caption.textContent = segmentText(currentShot);
        const source = currentShot.preview_image;
        const image = typeof source === 'string' && /^data:image\/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$/.test(source)
          ? element('img') : null;
        if (image) {
          image.alt = currentShot.title || '';
          image.src = source;
        }
        screen.replaceChildren(...(image ? [image, caption] : [caption]));
      }
      timing.textContent = timeLabel(time) + ' / ' + timeLabel(duration);
      track.value = time;
    }
    function pause() {
      if (frame) cancelAnimationFrame(frame);
      frame = 0;
      startedAt = null;
      play.textContent = time >= duration ? '重播' : '播放';
    }
    function advance(now) {
      if (startedAt === null) startedAt = now - time * 1000;
      time = Math.min(duration, (now - startedAt) / 1000);
      render();
      if (time < duration) frame = requestAnimationFrame(advance);
      else pause();
    }
    const play = button('播放', () => {
      if (frame) return pause();
      if (time >= duration) time = 0;
      play.textContent = '暂停';
      frame = requestAnimationFrame(advance);
    });
    play.setAttribute('aria-label', '播放或暂停 ' + versionLabel);
    control.append(play, timing);
    playing.append(screen, track, control);
    parent.append(playing);
    disposers.add(pause);
    render();
  }

  function renderVersion(comparison, record, title, motion) {
    const section = element('section', null, 'comparison-card');
    const heading = element('header');
    heading.append(element('strong', title));
    section.append(heading);
    const url = mediaUrl(record?.media_url);
    if (url) {
      const video = element('video');
      video.controls = true;
      video.playsInline = true;
      video.preload = 'metadata';
      video.src = url;
      video.setAttribute('aria-label', title + '播放');
      const stage = element('div', null, 'media-stage');
      stage.append(video);
      section.append(stage);
    } else if (shotSequence(record?.shots).length) {
      animatic(section, motionSequence(record.shots, motion), title);
      if (motion) {
        const evidence = element('details', null, 'technical-details');
        evidence.append(element('summary', '画面变化与重心交接'));
        const list = element('ol');
        for (const shot of record.shots) {
          const cue = shot.motion;
          if (!cue) continue;
          const center = cue.center
            ? '中心位于画面宽 ' + Math.round(cue.center[0]*100) + '%、高 ' + Math.round(cue.center[1]*100) + '% 处'
            : '未检出持续的变化中心';
          const shift = rows(record.handoffs).find(item => item.left === shot.id)?.shift;
          const jump = Number.isFinite(shift) ? '，到下一段的归一化距离 ' + shift.toFixed(2) : '';
          list.append(element('li', shot.start_seconds.toFixed(2) + ' 秒 · 原片 ' +
            cue.source_start.toFixed(2) + '–' + cue.source_end.toFixed(2) + ' 秒 · ' + cue.frame_count +
            ' 帧 · 变化强度 ' + cue.energy.toFixed(4) + ' · ' + center + jump));
        }
        evidence.append(list);
        section.append(evidence);
      }
    } else {
      const text = record?.text || (typeof record === 'string' ? record : '');
      const paragraphs = rows(record?.paragraphs);
      const content = element('div', null, 'learning-version-text');
      if (paragraphs.length) {
        const originals = element('ol');
        for (const paragraph of paragraphs) {
          const item = element('li', typeof paragraph === 'string' ? paragraph : paragraph.text, 'learning-whitespace');
          if (paragraph.id) item.id = 'learning-paragraph-' + paragraph.id;
          originals.append(item);
        }
        content.append(originals);
      } else {
        content.append(element('p', text || '本版对照尚不可用。', 'learning-whitespace'));
      }
      section.append(content);
    }
    comparison.append(section);
  }

  function renderPassages(row, revised) {
    const matrix = element('section');
    matrix.append(element('h3', '按叙事顺序对照'));
    const original = rows(row.original?.passages);
    const revision = rows(revised?.passages);
    const length = Math.max(original.length, revision.length);
    for (let index = 0; index < length; index += 1) {
      const left = original[index];
      const right = revision[index];
      const segment = element('article', null, 'learning-card');
      segment.append(element('h3', left?.title || right?.title || '段落 ' + (index + 1)));
      const timestamp = left?.start_seconds ?? right?.start_seconds;
      const link = Number.isFinite(timestamp) && originalLink(row.target_source_url, timestamp,
        '回看验证稿 ' + timeLabel(timestamp));
      if (link) segment.append(link);
      const comparison = element('div', null, 'comparison-grid learning-comparison');
      renderVersion(comparison, left, '原稿');
      renderVersion(comparison, right, '改稿');
      segment.append(comparison);
      matrix.append(segment);
    }
    detail.append(matrix);
  }

  function renderObservation(container, value, heading) {
    if (!value) return;
    if (heading) container.append(element('h3', heading));
    if (typeof value === 'string') container.append(element('p', value, 'learning-whitespace'));
    else if (Array.isArray(value)) {
      const list = element('ul');
      for (const entry of value) {
        const row = element('li');
        renderObservation(row, entry);
        if (row.hasChildNodes()) list.append(row);
      }
      if (list.hasChildNodes()) container.append(list);
    } else if (typeof value === 'object') {
      const labels = {summary: '结论', observations: '观察', benefits: '收益', tradeoffs: '代价', issues: '仍有问题',
        original: '原稿', revision: '改稿', revised: '改稿', reason: '理由', paragraph: '段落',
        evidence: '证据', original_excerpt: '原稿句段', revised_excerpt: '改稿句段', comments: '评语',
        improvements: '改善', fidelity: '事实与约束', location: '对应位置'};
      for (const key of Object.keys(value)) if (key in labels) {
        const row = element('div');
        row.append(element('strong', labels[key]));
        renderObservation(row, value[key]);
        if (row.children.length > 1) container.append(row);
      }
    }
  }

  function approvalForm(row) {
    const review = element('section', null, 'panel learning-review');
    review.append(element('h3', '人工验收'));
    const note = element('label', '验收理由（选填）');
    const reason = element('textarea');
    reason.rows = 2;
    reason.maxLength = 2000;
    note.append(reason);
    const controls = element('div', null, 'learning-controls');
    const decisions = row.published_skill_id ? [['approve', '通过并收录对照'], ['reject', '不通过并暂停引用']]
      : [['approve', '通过并发布'], ['reject', '不通过']];
    for (const [decision, label] of decisions) {
      controls.append(button(label, () => mutate(
        () => request(root + '/validations/' + encodeURIComponent(row.id) + '/review',
          {decision, ...(reason.value.trim() ? {reason: reason.value.trim()} : {})}),
        result => choose('validations', result.id || row.id),
      ), decision === 'approve' ? 'primary' : 'secondary'));
    }
    review.append(note, controls);
    return review;
  }

  function alternateSource(row) {
    const panel = element('details', null, 'technical-details learning-explanation');
    panel.append(element('summary', '更换验证稿'));
    panel.addEventListener('toggle', async () => {
      if (!panel.open || panel.children.length > 1) return;
      const note = element('p', '正在读取可选稿件…', 'learning-muted');
      panel.append(note);
      try {
        const response = await request('/api/v1/learning-libraries/script/sources');
        const options = rows(response.sources).filter(item => item.state === 'completed'
          && item.id !== row.source_id && item.id !== row.target_source_id);
        if (!options.length) {
          note.textContent = '学完其他剧本后，可以在这里更换验证稿。';
          return;
        }
        const field = element('label', '选择已学习剧本');
        const select = element('select');
        for (const option of options) {
          const item = element('option', label(option));
          item.value = option.id;
          select.append(item);
        }
        field.append(select);
        panel.append(field, button('使用此稿验证', () => mutate(
          () => request(root + '/validations', {
            source_id: row.source_id, candidate_id: row.candidate_id, target_source_id: select.value,
            ...(row.visual_experiment ? {visual_experiment: row.visual_experiment} : {}),
            ...(row.group_skill_id ? {group_skill_id: row.group_skill_id, new_use_goal: row.new_use_goal} : {}),
          }),
          result => choose('validations', result.id),
        )));
        note.remove();
      } catch {
        note.textContent = '暂时无法读取可选稿件。';
      }
    });
    return panel;
  }

  function renderValidation(row) {
    panelHeading(row.title || row.candidate_title || '验证对照', row);
    const skillLink = candidateSkillLink({published_skill_id: row.skill_id || row.published_skill_id});
    if (skillLink) detail.append(skillLink);
    if (row.goal) detail.append(element('p', row.goal, 'learning-whitespace'));
    if (row.state === 'waiting') detail.append(element('p', row.target_pinned
      ? '指定稿暂未匹配。保留你的选材，不自动替换。'
      : '新学的异题材稿符合条件后，会自动生成一次对照。', 'learning-muted'));
    if (rows(row.skipped_targets).length) {
      const attempts = element('details', null, 'learning-muted');
      attempts.append(element('summary', '已跳过 ' + row.skipped_targets.length + ' 个证据不足的样本'));
      for (const item of row.skipped_targets) attempts.append(element('p', item.reason));
      detail.append(attempts);
    }
    const errorCode = row.error?.code || row.error;
    if (row.target_pinned && (row.state === 'waiting' || [
      'narrative_validation_technique_not_visible', 'narrative_validation_needs_distinct_frames',
      'narrative_validation_source_evidence_required',
    ].includes(errorCode))) {
      detail.append(button('解除指定并自动选材', () => mutate(
        () => request(root + '/validations', {
          source_id: row.source_id, candidate_id: row.candidate_id,
          ...(row.state === 'waiting' ? {replace_pinned_id: row.id} : {}),
          ...(row.visual_experiment ? {visual_experiment: row.visual_experiment} : {}),
          ...(row.group_skill_id ? {group_skill_id: row.group_skill_id, new_use_goal: row.new_use_goal} : {}),
        }), result => choose('validations', result.id),
      )));
    }
    const stale = errorCode === 'narrative_learning_transcript_changed';
    if (errorCode === 'narrative_model_outcome_unknown') {
      interruptedCall(detail, 'validations', row.id);
    } else if (stale) {
      detail.append(element('p', '原片或验证稿的转写依据有实质变化，请重新生成对照。'));
      detail.append(button('重新生成对照', () => mutate(
        () => request(root + '/validations', {
          source_id: row.source_id, candidate_id: row.candidate_id,
          ...(row.target_source_id ? {target_source_id: row.target_source_id} : {}),
          ...(row.visual_experiment ? {visual_experiment: row.visual_experiment} : {}),
          ...(row.group_skill_id ? {group_skill_id: row.group_skill_id, new_use_goal: row.new_use_goal} : {}),
        }),
        result => choose('validations', result.id),
      ), 'primary'));
    } else if (row.error) {
      const text = errorCode === 'narrative_validation_technique_not_visible'
        ? '现有画面不足以验证这项技法' : row.error.message || errorCode;
      detail.append(element('p', text, 'message error'));
    }
    const revised = row.revision ?? row.revised;
    if (row.visual_experiment) {
      detail.append(element('p', row.visual_experiment === 'camera' ? '专项练习 · 镜头语言' : '专项练习 · 视觉叙事'));
    }
    if (rows(revised?.visual_routes).length) {
      const structures = {cause:'因果展开', contrast:'对照', reveal:'逐步揭示', loop:'首尾呼应'};
      for (const route of revised.visual_routes) {
        const card = element('section', null, 'learning-card');
        card.append(element('h3', route.metaphor + ' · ' + structures[route.structure]),
          element('p', '原句 ' + route.source_id + ' · ' + route.claim));
        for (const [name, value] of [['开场', route.opening], ['转折', route.turn], ['收束', route.payoff], ['类比边界', route.limitation]]) {
          card.append(element('p', name + ' · ' + value));
        }
        detail.append(card);
      }
    }
    const camera = row.original?.camera;
    if (camera) {
      const labels = {push:'推近', pull:'拉远', pan:'横摇', tilt:'俯仰', track:'跟移', focus:'景深变化', parallax:'视差', occlusion:'遮挡'};
      const card = element('section', null, 'learning-card');
      card.append(element('h3', '镜头假设 · ' + labels[camera.technique]),
        element('p', camera.evidence_ids.map((id,i) => id + ' · ' + timeLabel(camera.times[i])).join('　')),
        element('p', '近景 · ' + camera.near), element('p', '远景 · ' + camera.far),
        element('p', '其他可能解释 · ' + camera.alternative), element('p', '编排验证 · ' + camera.test));
      detail.append(card);
    }
    if (row.original || revised) {
      if ([row.original, revised].some(version => version?.evidence_scope === 'sampled_target_visual_sequence')) {
        detail.append(element('p', 'A/B 版使用目标原片的抽样画面进行编排对照。', 'learning-muted'));
      }
      if (library === 'script' && (rows(row.original?.passages).length || rows(revised?.passages).length)) {
        renderPassages(row, revised);
      } else {
        const comparison = element('div', null, 'comparison-grid learning-comparison');
        const motion = row.original?.motion_window;
        if (motion) {
          const mode = {movement:'镜头内部动作', contrast:'动静反差', attention:'画面重心转移'}[motion.mode];
          detail.append(element('p', (mode || '片段运动') + ' · 原片 ' + motion.start_seconds.toFixed(2)
            + '–' + motion.end_seconds.toFixed(2) + ' 秒，分析 ' + motion.analyzed_frames + ' 帧。'
            + '下方按原片抽样画面静音预演，B 版调整'
            + (revised?.factor === 'pacing' ? '片段时长。' : '片段顺序。')
            + '变化重心只提示视线可能的落点，未测量眼动。', 'learning-muted'));
        }
        renderVersion(comparison, row.original, library === 'script' ? '原稿' : 'A', motion);
        renderVersion(comparison, revised, library === 'script' ? '改稿' : 'B', motion);
        detail.append(comparison);
      }
      const explanation = element('details', null, 'technical-details learning-explanation');
      explanation.open = library === 'script';
      explanation.append(element('summary', library === 'script' ? '选稿理由与评审' : '编排说明'));
      if (library === 'storyboard' && revised) explanation.append(element('p', 'B 版是应用所选技法的草稿。'));
      renderObservation(explanation, row.selection_reason, row.selection_reason ? '选稿理由' : null);
      renderObservation(explanation, row.changes, row.changes ? '改动' : null);
      renderObservation(explanation, row.evaluation, row.evaluation ? '评审' : null);
      if (library === 'script' && rows(row.evaluation?.items).length) {
        explanation.append(commentFeedback(row));
      }
      detail.append(explanation);
    } else if (row.selection_reason) {
      renderObservation(detail, row.selection_reason, library === 'script' ? '选稿理由' : '核对结果');
    }
    if (row.state === 'ready') detail.append(approvalForm(row));
    if (library === 'script' && ['ready', 'waiting', 'rejected', 'failed'].includes(row.state)) detail.append(alternateSource(row));
    if (row.state === 'published' && !skillLink) detail.append(element('p', '已发布到本库的 WikiSkill。', 'learning-muted'));
  }

  function commentFeedback(row) {
    const section = element('section');
    section.append(element('h3', '逐条评语'));
    const list = element('ul', null, 'learning-ordered');
    for (const comment of row.evaluation.items) {
      const item = element('li', null, 'learning-card');
      if (comment.location) item.append(element('p', comment.location, 'learning-meta'));
      item.append(element('p', comment.comment));
      const recorded = rows(row.feedback).find(feedback => feedback.item_id === comment.id);
      if (recorded) {
        item.append(element('p', '已记录分歧' + (recorded.reason ? ' · ' + recorded.reason : ''), 'learning-muted'));
      } else {
        const form = element('details');
        form.append(element('summary', '对这条评语标记分歧'));
        const label = element('label', '理由（选填）');
        const reason = element('textarea');
        reason.rows = 2;
        reason.maxLength = 2000;
        label.append(reason);
        form.append(label, button('保存分歧', () => mutate(
          () => request(root + '/validations/' + encodeURIComponent(row.id) + '/feedback', {
            item_id: comment.id, ...(reason.value.trim() ? {reason: reason.value.trim()} : {}),
          }),
          () => choose('validations', row.id),
        )));
        item.append(form);
      }
      list.append(item);
    }
    section.append(list);
    return section;
  }

  function renderSkill(skill) {
    panelHeading(label(skill), {...skill, state: skill.status});
    detail.append(element('p', skillPublicationLabel(skill), 'learning-meta'));
    if (['active', 'superseded'].includes(skill.status)) {
      const download = element('a', '下载 SKILL.md', 'learning-content-link');
      download.href = root + '/skills/' + encodeURIComponent(skill.id) + '/SKILL.md';
      download.download = 'SKILL.md';
      detail.append(download);
    }
    if (skill.status === 'superseded') {
      detail.append(element('p', '正式制作会从新版原片分析中选用技法。', 'learning-muted'));
    }
    for (const content of [skill.technique, skill.applicability, skill.goal, skill.summary]) {
      if (typeof content === 'string') detail.append(element('p', content, 'learning-whitespace'));
    }
    if (rows(skill.evidence).length) {
      const sampled = skill.evidence_kind === 'storyboard_visual_sample' || skill.evidence_kind === 'visual_sample';
      detail.append(evidenceList(skill.evidence, skill.source_url ?? skill.url, sampled));
    }
    if (rows(skill.cases).length) {
      const cases = element('section');
      cases.append(element('h3', '同一用途的原片案例'));
      for (const item of skill.cases) {
        const group = element('article', null, 'learning-card');
        group.append(element('h3', item.source_title || item.title));
        if (item.applicability) group.append(element('p', item.applicability));
        group.append(evidenceList(item.evidence, item.source_url));
        cases.append(group);
      }
      detail.append(cases);
    }
    if (rows(skill.related_uses).length) {
      const related = element('section');
      related.append(element('h3', '同一写法的其他收录用途'));
      for (const use of skill.related_uses) related.append(button(use.goal, () => choose('skills', use.id)));
      detail.append(related);
    }
    const pause = skill.pause;
    if (skill.status === 'paused' && pause?.validation_decision === 'reject') {
      const review = element('section', null, 'panel learning-review');
      review.append(element('h3', '对照验收未通过'));
      if (pause.reason) review.append(element('p', pause.reason, 'learning-whitespace'));
      if (pause.validation_id) {
        review.append(button('查看验收记录', () => choose('validations', pause.validation_id)));
      }
      detail.append(review);
    } else if (skill.status === 'paused' && Number.isInteger(pause?.transcript_revision)) {
      const review = element('section', null, 'panel learning-review');
      review.append(element('h3', '复核原片依据'));
      for (const [heading, text] of [['修正后的原话', pause.current_text],
        ['原转写', pause.previous_text], ['收录理由', skill.approval?.reason || skill.selection_reason]]) {
        if (text) review.append(element('strong', heading), element('p', text, 'learning-whitespace'));
      }
      const timestamp = pause.start_seconds ?? rows(skill.evidence)[0]?.start_seconds;
      const link = originalLink(skill.source_url, timestamp, '回看片段');
      if (link) review.append(link);
      const note = element('label', '复核理由（选填）');
      const reason = element('textarea');
      reason.rows = 2;
      reason.maxLength = 2000;
      note.append(reason);
      review.append(note);
      const controls = element('div', null, 'learning-controls');
      for (const [decision, label] of [['restore', '恢复正式引用'], ['keep_paused', '继续暂停引用']]) {
        controls.append(button(label, () => mutate(
          () => request(root + '/skills/' + encodeURIComponent(skill.id) + '/recheck', {
            decision, expected_transcript_revision: pause.transcript_revision,
            ...(reason.value.trim() ? {reason: reason.value.trim()} : {}),
          }),
          () => choose('skills', skill.id),
        ), decision === 'restore' ? 'primary' : 'secondary'));
      }
      review.append(controls);
      detail.append(review);
    }
  }

  function renderDetail() {
    clearDetail();
    detail.setAttribute('aria-busy', 'false');
    if (!current.detail) {
      detail.append(element('p', current.list.length ? '选择一条记录查看详情。' : '暂无记录可查看。', 'learning-muted'));
      return;
    }
    const render = {sources: renderSource, validations: renderValidation, skills: renderSkill};
    render[current.view](current.detail);
  }

  function scheduleRefresh() {
    clearTimeout(refreshTimer);
    if (current.csrf && (current.list.some(learningNeedsRefresh) || learningNeedsRefresh(current.detail))) {
      refreshTimer = setTimeout(() => refresh(true), 3500);
    }
  }

  async function refresh(poll = false) {
    clearTimeout(refreshTimer);
    if (current.busy) return scheduleRefresh();
    const call = ++revision;
    const {view, id} = current;
    try {
      const list = await request(root + '/' + view);
      if (call !== revision) return;
      if (!Array.isArray(list[view])) throw new Error('学习记录列表格式异常，请重试。');
      if (view === 'sources' && typeof list.learning_available === 'boolean') {
        updateAvailability(list.learning_available);
      }
      if (view === 'sources') updatePublicationMode(list.publication_mode);
      const selection = id || (view === 'sources' ? null : rows(list[view])[0]?.id);
      const found = rows(list[view]).find(row => row.id === selection);
      const stable = poll && current.detail && selection === current.id && !learningNeedsRefresh(current.detail);
      let next = stable ? current.detail : found;
      if (selection && view !== 'skills' && !stable) next = await request(root + '/' + view + '/' + encodeURIComponent(selection));
      if (call !== revision) return;
      current.list = visibleLearningRows(view, rows(list[view]));
      current.id = selection;
      const same = poll && JSON.stringify(next) === JSON.stringify(current.detail);
      current.detail = next;
      if (!poll || !same) renderDetail();
      renderList();
      scheduleRefresh();
    } catch (error) {
      if (call !== revision) return;
      detail.setAttribute('aria-busy', 'false');
      notification(null, error, () => refresh());
      if (poll && ![401, 403].includes(error.status)) scheduleRefresh();
    }
  }

  function choose(view, id = null) {
    current.view = view;
    current.id = id;
    targets.setScope(view === 'skills' ? library : null);
    const url = new URL(window.location.href);
    url.searchParams.set('view', view);
    if (id) url.searchParams.set('id', id);
    else url.searchParams.delete('id');
    window.history.replaceState(null, '', url);
    current.detail = null;
    detail.setAttribute('aria-busy', 'true');
    clearDetail();
    const title = get('learning-list-title');
    title.textContent = tabs[view];
    for (const link of sections) {
      if (link.dataset.view === view) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    return refresh();
  }

  async function mutate(send, done) {
    if (current.busy) return;
    current.busy = true;
    revision += 1;
    clearTimeout(refreshTimer);
    notification();
    try {
      const result = await send();
      current.busy = false;
      await done(result);
    } catch (error) {
      notification(null, error, () => mutate(send, done));
    } finally {
      current.busy = false;
      scheduleRefresh();
    }
  }

  async function initialize() {
    try {
      current.csrf = doc.querySelector('meta[name="learning-csrf-token"]')?.content;
      if (!/^[A-Za-z0-9_-]{43}$/.test(current.csrf || '')) {
        throw new ApiError(403, {error: 'page_session_missing'});
      }
      updateAvailability(doc.querySelector('meta[name="learning-available"]')?.content === 'true');
      const params = new URLSearchParams(window.location.search);
      const view = params.get('view');
      const id = params.get('id');
      if (view && Object.hasOwn(tabs, view)) {
        await choose(view, /^[a-f0-9]{32}$/.test(id || '') ? id : null);
      } else {
        await refresh();
      }
    } catch (error) {
      get('learning-session').textContent = '连接失败';
      detail.setAttribute('aria-busy', 'false');
      notification(null, error, initialize);
    }
  }

  get('learning-refresh').addEventListener('click', () => {
    if (!current.csrf) return window.location.reload();
    notification();
    refresh();
    targets.refresh();
  });
  get('learning-retry').addEventListener('click', () => {
    const action = retry;
    notification();
    action?.();
  });
  function submitLearningSource(payload, afterSubmit) {
    return mutate(() => request(root + '/sources', payload), async result => {
      afterSubmit?.();
      const message = result.state === 'completed' ? '已打开已有学习结果。'
        : payload.reanalyze ? '重新分析已提交。' : '学习请求已提交。';
      notification(message);
      await choose('sources', result.id);
    });
  }
  form.addEventListener('submit', event => {
    event.preventDefault();
    const url = urlInput.value.trim();
    if (!timestampLink(url, null)) return notification(null, new Error('请填写有效的视频播放页链接。'));
    submitLearningSource({url}, () => { urlInput.value = ''; });
  });
  window.addEventListener('pagehide', () => {
    targets.setScope(null);
    clearTimeout(refreshTimer);
    for (const dispose of disposers) dispose();
  });
  initialize();
}

if (typeof document !== 'undefined') mount(document);
