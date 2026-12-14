const states = new Map(Object.entries({
  completed: '已完成', current: '进行中', pending: '未开始', failed: '失败', cancelled: '已取消',
  skipped: '不适用', partial: '部分记录', unknown: '未记录',
}));
const focusStates = new Set(['current', 'failed', 'cancelled']);

function dateLabel(seconds) {
  return Number.isFinite(seconds) && seconds > 0 ? new Date(seconds * 1000).toLocaleString('zh-CN', {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  }) : '';
}

function initialStep(steps) {
  const current = steps.findIndex(step => focusStates.has(step.state));
  if (current !== -1) return current;
  const lastResult = steps.findLastIndex(step => ['completed', 'partial'].includes(step.state));
  return Math.max(0, lastResult);
}

// History is intentionally separate from editable project state and all production controllers.
export function createCatalogHistory({ document, request }) {
  const $ = id => document.getElementById(id);
  const node = (tag, value, className) => {
    const element = document.createElement(tag);
    if (value != null) element.textContent = value;
    if (className) element.className = className;
    return element;
  };
  const artifacts = $('catalog-artifacts'), player = $('catalog-player');
  const media = new Map();
  let summary = null, controller = null, history = null, run = null, stepIndex = 0;

  function pause(except) {
    for (const element of media.keys()) if (element !== except) element.pause();
  }

  function clear(container) {
    for (const [element, owner] of media) {
      if (owner !== container) continue;
      media.delete(element);
      element.pause();
      element.removeAttribute('src');
      element.load();
    }
    container.replaceChildren();
  }

  function appendMedia(container, tag, src, name) {
    const prefix = `/api/v1/projects/${encodeURIComponent(summary.id)}/catalog-history/media/`;
    const valid = typeof src === 'string' && src.startsWith(prefix)
      && /^[A-Za-z0-9_-][A-Za-z0-9_.=-]*$/.test(src.slice(prefix.length));
    const note = node('p', tag === 'audio' ? '音频暂不可用。' : '视频暂不可用。', 'field-note');
    if (valid) {
      const element = node(tag);
      media.set(element, container);
      element.controls = true; element.playsInline = true;
      element.preload = container === player ? 'metadata' : 'none';
      element.setAttribute('aria-label', name);
      element.addEventListener('play', () => {
        if (media.has(element)) pause(element);
      });
      element.addEventListener('error', () => { note.hidden = false; });
      element.addEventListener('loadedmetadata', () => { note.hidden = true; });
      element.src = src;
      container.append(element);
      note.hidden = true;
    }
    container.append(note);
  }

  function selectStep(index) {
    stepIndex = index;
    for (const [i, item] of Array.from($('catalog-steps').children).entries()) {
      item.children[0].setAttribute('aria-pressed', String(index === i));
    }
    clear(artifacts);
    const step = run?.steps?.[index];
    const heading = node('h2', step?.label || '阶段记录');
    heading.id = 'catalog-stage';
    artifacts.append(heading);
    if (!step?.artifacts?.length) {
      artifacts.append(node('p', step ? '该阶段没有留存产物。' : '暂无阶段记录。', 'field-note'));
      return;
    }
    for (const item of step.artifacts) {
      artifacts.append(node('h3', item.label));
      if (item.text) artifacts.append(node('p', item.text, 'catalog-text'));
      if (item.audio_url) appendMedia(artifacts, 'audio', item.audio_url, item.label);
      if (item.video_url) appendMedia(artifacts, 'video', item.video_url, item.label);
    }
  }

  function selectVersion() {
    clear(player);
    const version = run?.versions?.find(item => item.id === $('catalog-version').value);
    if (version) appendMedia(player, 'video', version.video_url, version.label || '历史视频');
  }

  function options(id, rows, label, selected) {
    const select = $(id);
    select.replaceChildren(...rows.map((row, index) => {
      const option = node('option', label(row, index));
      option.value = row.id;
      return option;
    }));
    select.value = rows.some(row => row.id === selected) ? selected : rows[0]?.id ?? '';
  }

  function selectRun() {
    const previous = run;
    run = history.runs.find(item => item.id === $('catalog-run').value);
    const sameRun = run && previous?.id === run.id;
    const steps = run?.steps ?? [], versions = run?.versions ?? [];
    $('catalog-meta').textContent = [run?.stage || history.stage, dateLabel(run?.created_at),
      versions.length && `${versions.length} 个版本`].filter(Boolean).join(' · ');
    $('catalog-progress').hidden = !steps.length;
    $('catalog-steps').replaceChildren(...steps.map((step, index) => {
      const item = node('li', null, step.state === 'completed' ? 'workflow-step-complete' : '');
      const button = node('button', null, 'workflow-step-button');
      button.type = 'button';
      button.setAttribute('aria-controls', 'catalog-artifacts');
      if (focusStates.has(step.state)) button.setAttribute('aria-current', 'step');
      button.append(node('span', index + 1, 'workflow-step-number'), node('strong', step.label),
        node('span', states.get(step.state) || states.get('unknown'), 'workflow-step-state'));
      button.addEventListener('click', () => {
        if (index !== stepIndex) selectStep(index);
      });
      item.append(button);
      return item;
    }));
    const sameStage = sameRun && previous.steps?.[stepIndex]?.label === steps[stepIndex]?.label;
    selectStep(sameStage && steps[stepIndex] ? stepIndex : initialStep(steps));
    $('catalog-versions').hidden = !versions.length;
    options('catalog-version', versions, (version, i) => [version.label || `版本 ${versions.length - i}`,
      dateLabel(version.created_at)].filter(Boolean).join(' · '), sameRun && $('catalog-version').value);
    selectVersion();
  }

  function showMessage(text, retry = false) {
    $('catalog-message').textContent = text;
    $('catalog-message').hidden = !text;
    $('catalog-retry').hidden = !retry;
  }

  async function refresh() {
    if (!summary) return;
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;
    const { id } = summary;
    showMessage('正在读取历史记录…');
    try {
      const result = await request(`/api/v1/projects/${encodeURIComponent(id)}/catalog-history`, { signal });
      if (signal.aborted) return;
      if (result?.id !== id || !Array.isArray(result.runs)) throw new Error('Invalid project history');
      history = result;
      $('catalog-title').textContent = history.title || summary.title;
      $('catalog-brief').hidden = !history.script && !history.style;
      $('catalog-brief-text').replaceChildren();
      for (const [label, text] of [['主题与参考资料', history.script], ['视觉与讲解方向', history.style]]) {
        if (text) $('catalog-brief-text').append(node('h3', label), node('p', text, 'catalog-text'));
      }
      $('catalog-run-choice').hidden = history.runs.length < 2;
      options('catalog-run', history.runs, (row, i) => [`第 ${history.runs.length - i} 次`, row.stage,
        dateLabel(row.created_at)].filter(Boolean).join(' · '), run?.id);
      selectRun();
      $('catalog-results').hidden = !run;
      $('catalog-content').hidden = !run && $('catalog-brief').hidden;
      showMessage(run ? '' : '暂无历史制作记录。');
    } catch {
      if (!signal.aborted) showMessage('历史记录读取失败。', true);
    }
  }

  function close() {
    controller?.abort();
    clear(artifacts); clear(player);
    summary = history = run = null;
    $('catalog-history').hidden = true;
    $('catalog-content').hidden = true;
    $('catalog-run-choice').hidden = true;
    $('catalog-brief').open = false;
  }

  $('catalog-run').addEventListener('change', selectRun);
  $('catalog-version').addEventListener('change', selectVersion);
  $('catalog-retry').addEventListener('click', refresh);
  return { get projectId() { return summary?.id; }, close, refresh, pause,
    open(project) {
      close();
      summary = project;
      $('catalog-history').hidden = false;
      $('catalog-title').textContent = project.title;
      $('catalog-meta').textContent = project.stage || '';
      return refresh();
    },
  };
}
