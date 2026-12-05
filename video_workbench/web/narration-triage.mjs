const ISSUE_LABELS = {
  long_pause: '停顿过长',
  suspected_missing_suffix: '疑似句尾缺读',
  quiet_impulse: '低声段有疑似脉冲声',
  narrowband_9600: '9.6 kHz 附近有疑似窄带噪声',
};

const seconds = value => String(Number(value.toFixed(3)));

function issueDetails(issue) {
  const details = issue.details;
  if (typeof details === 'string') return details;
  if (!details) return '';
  switch (issue.kind) {
    case 'long_pause':
      return Number.isFinite(details.duration_seconds) ? `停顿持续 ${seconds(details.duration_seconds)} 秒` : '';
    case 'suspected_missing_suffix':
      return details.expected_suffix ? `识别结果疑似缺少「${details.expected_suffix}」` : '';
    case 'quiet_impulse':
      return Number.isFinite(details.peak_dbfs) ? `峰值 ${details.peak_dbfs} dBFS` : '';
    case 'narrowband_9600':
      return Number.isFinite(details.median_excess_db) ? `比相邻频带高约 ${details.median_excess_db} dB` : '';
    default:
      return '';
  }
}

export function createNarrationTriagePanel({ document, request, onRevoice }) {
  const $ = id => document.getElementById(id);
  const panel = $('narration-triage');
  const analyze = $('narration-triage-analyze');
  const status = $('narration-triage-status');
  const issues = $('narration-triage-issues');
  const toggleCleared = $('narration-triage-toggle-cleared');
  const player = $('audio-preview');
  const reports = new Map();
  let selection = null;
  let revoiceAvailable = false;
  let analyzing = false;

  function element(tag, text, className) {
    const item = document.createElement(tag);
    if (text) item.textContent = text;
    if (className) item.className = className;
    return item;
  }

  function action(label, run, disabled = false) {
    const button = element('button', label, 'text-button');
    button.type = 'button';
    button.disabled = disabled;
    button.addEventListener('click', run);
    return button;
  }

  function issueRow(issue, entry) {
    const row = element('li', null, 'narration-triage-issue');
    const start = issue.start_seconds;
    const end = issue.end_seconds;
    const canSeek = Number.isFinite(start) && start >= 0 && Number.isFinite(end) && end >= start;
    const state = issue.status === 'confirmed' ? ' · 已确认' : issue.status === 'cleared' ? ' · 已清除' : '';
    const title = ISSUE_LABELS[issue.kind] ?? '旁白检查项';
    row.append(element('strong', title + (canSeek ? ` · ${seconds(start)}–${seconds(end)} 秒` : '') + state));
    if (issue.sentence_text) row.append(element('p', issue.sentence_text, 'narration-triage-sentence'));
    const details = issueDetails(issue);
    if (details) row.append(element('p', details, 'field-note'));

    const actions = element('div', null, 'narration-triage-actions');
    if (canSeek) actions.append(action('定位音频', () => {
      if (selection !== entry) return;
      player.currentTime = start;
      player.focus();
    }));
    if (issue.status !== 'confirmed') {
      actions.append(action(issue.status === 'cleared' ? '重新确认' : '确认问题',
        () => review(entry, issue.id, 'confirmed'), Boolean(entry.pending)));
    }
    if (issue.status !== 'cleared') {
      actions.append(action('清除标记', () => review(entry, issue.id, 'cleared'), Boolean(entry.pending)));
      if (issue.status === 'confirmed' && issue.sentence_id) actions.append(action('重配这句', () => {
        if (selection === entry && revoiceAvailable && !entry.pending) onRevoice(entry.versionId, issue.sentence_id);
      }, Boolean(entry.pending) || !revoiceAvailable));
    }
    row.append(actions);
    return row;
  }

  function render() {
    panel.hidden = !selection;
    analyze.disabled = !selection || analyzing || Boolean(selection.pending);
    const report = selection?.report;
    analyze.textContent = report ? '刷新排查结果' : '检查旁白';
    let message = '';
    if (selection?.pending) message = selection.pending === 'triage' ? '正在检查旁白…' : '正在保存标记…';
    else if (selection && analyzing && !selection.analyzed) message = '等待上一条配音检查结束…';
    else if (selection?.error) message = selection.error;
    else if (report) {
      const remaining = report.issues.filter(issue => issue.status !== 'cleared').length;
      const duration = Number.isFinite(report.duration_seconds) ? `${seconds(report.duration_seconds)} 秒 · ` : '';
      const coverage = report.asr_available ? '含识别文本比对' : '仅声学检查';
      message = `${duration}${remaining ? `${remaining} 处待处理或已确认` : '暂无待处理问题'} · ${coverage}`;
    }
    status.textContent = message;
    issues.setAttribute('aria-busy', String(Boolean(selection?.pending)));

    const cleared = report?.issues.filter(issue => issue.status === 'cleared').length ?? 0;
    toggleCleared.hidden = !cleared;
    toggleCleared.textContent = selection?.showCleared ? '隐藏已清除标记' : `显示已清除标记（${cleared}）`;
    toggleCleared.setAttribute('aria-expanded', String(Boolean(selection?.showCleared)));
    const visible = report?.issues.filter(issue => issue.status !== 'cleared' || selection.showCleared) ?? [];
    issues.replaceChildren(...visible.map(issue => issueRow(issue, selection)));
    issues.hidden = visible.length === 0;
  }

  async function readReport(entry, route, body) {
    if (selection !== entry || entry.pending) return;
    if (route === 'triage') {
      if (analyzing) return;
      analyzing = true;
      entry.analyzed = true;
    }
    entry.pending = route;
    entry.error = '';
    render();
    try {
      const path = `/api/v1/audio-versions/${encodeURIComponent(entry.versionId)}/${route}`;
      const result = await request(path, { method: 'POST', body });
      if (!Array.isArray(result?.issues)) throw new Error();
      entry.report = result;
    } catch (error) {
      const fallback = route === 'triage' ? '旁白检查未完成，请重试。' : '标记未保存，请重试。';
      entry.error = error?.status && error?.message ? error.message : fallback;
    } finally {
      entry.pending = '';
      if (route === 'triage') analyzing = false;
      if (selection === entry || route === 'triage') render();
      analyzeSelected();
    }
  }

  function analyzeSelected() {
    if (panel.open && selection && !selection.analyzed) return readReport(selection, 'triage', {});
  }

  function review(entry, issueId, status) {
    return readReport(entry, 'triage/review', { issue_id: issueId, status });
  }

  function setRevoiceAvailable(available) {
    if (revoiceAvailable === available) return;
    revoiceAvailable = available;
    render();
  }

  function select(project, scene, version, canRevoice = false) {
    let entry = null;
    if (version) {
      const key = JSON.stringify([project.id, scene.id, version.id, version.sha256]);
      entry = reports.get(key);
      if (!entry) {
        entry = { versionId: version.id, report: null, pending: '', error: '', showCleared: false };
        reports.set(key, entry);
      }
    }
    if (selection === entry) {
      setRevoiceAvailable(canRevoice);
      return;
    }
    selection = entry;
    revoiceAvailable = canRevoice;
    render();
    analyzeSelected();
  }

  panel.addEventListener('toggle', analyzeSelected);
  analyze.addEventListener('click', () => {
    if (selection) return readReport(selection, 'triage', {});
  });
  toggleCleared.addEventListener('click', () => {
    if (!selection) return;
    selection.showCleared = !selection.showCleared;
    render();
  });
  return { select, setRevoiceAvailable };
}
