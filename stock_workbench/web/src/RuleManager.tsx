import { useEffect, useRef, useState } from 'react';
import { Check, CircleHelp, FileJson, LoaderCircle, RefreshCw, ShieldCheck } from 'lucide-react';
import { ApiError, messageOf, request } from './api';
import { asRecord, count, dateTime, percent, statusLabel, text, type RecordData, type RuleCandidate, type Rules } from './domain';

interface Props { rules: Rules | null; runs: RecordData[]; loading: boolean; error: string; onReload: () => void; unauthorized: () => void }
const revisionOf = (rules: Rules | null) => typeof rules?.revision === 'number' ? rules.revision : null;
export function canAdopt(candidate: RuleCandidate, rules: Rules | null) {
  const validation = asRecord(candidate.validation);
  return rules?.adoption_available === true && candidate.status === 'validated' && validation.validationPassed === true
    && typeof validation.id === 'string' && validation.expected_revision === revisionOf(rules) && revisionOf(rules) !== null;
}

function ValidationOutcome({ validation, currentRevision }: { validation: RecordData; currentRevision: number | null }) {
  const reasons = Array.isArray(validation.reasons) ? validation.reasons : [];
  const summary = asRecord(validation.summary);
  const groups = Array.isArray(summary.groups) ? summary.groups.map(asRecord) : [];
  const selection = asRecord(validation.selection_interval);
  const holdout = asRecord(validation.validation_interval);
  const snapshots = Array.isArray(validation.snapshots) ? validation.snapshots.map(asRecord) : [];
  const missingDates = Array.isArray(validation.missing_snapshot_dates) ? validation.missing_snapshot_dates : [];
  return <div className="validation-outcome">
    <ShieldCheck size={16} />
    <div>
      <strong>{validation.validationPassed === true ? '已满足服务器验证要求' : '尚未满足验证要求'}</strong>
      {validation.validationPassed === true && currentRevision !== null && validation.expected_revision !== currentRevision && <p className="cell-sub">规则工作区已更新。采用前请重新验证此候选。</p>}
      {reasons.length > 0 && <ul>{reasons.map((reason, index) => <li key={index}>
        {typeof reason === 'string' ? statusLabel(reason) : text(asRecord(reason).message ?? asRecord(reason).reason, '证据尚不完整')}
      </li>)}</ul>}
      {selection.start !== undefined && <span className="cell-sub">选型期 {text(selection.start)} 至 {text(selection.end)}</span>}
      {holdout.start !== undefined && <span className="cell-sub">验证期 {text(holdout.start)} 至 {text(holdout.end)}</span>}
      {snapshots.length > 0 ? <details>
        <summary>验证快照 {snapshots.length} 个交易日</summary>
        <ul>{snapshots.map(item => <li key={text(item.run_id)}>{text(item.trade_date)} · {text(item.run_id)} · {item.qualification_id ? '已登记来源复核' : '待登记来源复核'}</li>)}</ul>
      </details> : <>
        {validation.snapshot_run_id !== undefined && <span className="cell-sub mono">验证快照 {text(validation.snapshot_run_id)}</span>}
        {typeof validation.qualification_id === 'string' && <span className="cell-sub mono">来源核验记录 {validation.qualification_id}</span>}
      </>}
      {missingDates.length > 0 && <span className="cell-sub">缺少快照 {missingDates.join('、')}</span>}
      <span className="cell-sub">验证记录 {text(validation.id)} · 对应修订 {text(validation.expected_revision)}</span>
      {groups.length > 0 && <details className="validation-statistics">
        <summary>查看验证区间的信号统计</summary>
        <div className="table-scroll"><table>
          <thead><tr><th>研究池与期限</th><th>有效 / 全部</th><th>均值收益</th><th>均值超额</th><th>最大回撤均值</th></tr></thead>
          <tbody>{groups.map((group, index) => {
            const values = asRecord(group.all_events);
            return <tr key={index}>
              <td>{text(group.pool)} 池 · {text(group.horizon)} 日</td><td>{count(values.evaluated_count)} / {count(values.event_count)}</td>
              <td>{percent(values.mean_return)}</td><td>{percent(values.mean_excess_return)}</td><td>{percent(values.mean_max_drawdown)}</td>
            </tr>;
          })}</tbody>
        </table></div>
      </details>}
    </div>
  </div>;
}

export default function RuleManager({ rules, runs, loading, error, onReload, unauthorized }: Props) {
  const [editor, setEditor] = useState(''); const [dirty, setDirty] = useState(false);
  const [notice, setNotice] = useState(''); const [failure, setFailure] = useState('');
  const [busy, setBusy] = useState('');
  const [conflictedValidation, setConflictedValidation] = useState<unknown>(null);
  const [runId, setRunId] = useState('');
  const [endRunId, setEndRunId] = useState('');
  const [interval, setInterval] = useState({ selectionStart: '', selectionEnd: '', validationStart: '', validationEnd: '' });
  const keys = useRef(new Map<string, string>());
  const revision = revisionOf(rules);
  useEffect(() => { if (!dirty && rules?.current) setEditor(JSON.stringify(rules.current, null, 2)); }, [rules?.current, dirty]);
  const completed = runs.filter(run => run.status === 'succeeded' && typeof run.id === 'string');
  const selectedRun = completed.some(run => run.id === runId) ? runId : text(completed[0]?.id, '');
  const selectedTradeDate = text(completed.find(run => run.id === selectedRun)?.trade_date, '');
  const laterRuns = completed.filter(run => text(run.trade_date, '') > selectedTradeDate);
  const finalRun = laterRuns.find(run => run.id === endRunId);
  const versions = Array.isArray(rules?.versions) ? rules.versions : [];
  const ready = !loading && revision !== null && Array.isArray(rules?.versions);

  async function mutate(action: string, path: string, body: RecordData) {
    const fingerprint = `${path}:${JSON.stringify(body)}`;
    if (!keys.current.has(fingerprint)) keys.current.set(fingerprint, crypto.randomUUID());
    setBusy(action); setNotice(''); setFailure('');
    try {
      await request<RecordData>(path, { body, idempotencyKey: keys.current.get(fingerprint) });
      setNotice(action === 'create' ? '候选规则已保存。完成独立验证后，可另行选择采用。' : action.startsWith('adopt:') ? '服务已采用该版本，后续研究按当前版本执行。' : '验证已完成，请查看服务器给出的结论与证据缺口。');
      if (action === 'create') setDirty(false);
      onReload();
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) unauthorized();
      if (reason instanceof ApiError && reason.status === 409) {
        if (action.startsWith('adopt:')) setConflictedValidation(body.validation_id);
        setFailure(reason.message.includes('already exists') ? '该版本标识已存在。请修改版本标识后重新保存。' : '规则版本已变化或验证所用资料已更新。请核对最新版本后重试。');
        onReload();
      } else setFailure(messageOf(reason));
    } finally { setBusy(''); }
  }

  function createCandidate() {
    try {
      const parsed: unknown = JSON.parse(editor);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error();
      const finite = (value: unknown): boolean => typeof value === 'number' ? Number.isFinite(value) : value && typeof value === 'object' ? Object.values(value).every(finite) : true;
      if (!finite(parsed)) throw new Error();
      void mutate('create', '/api/v1/rules/candidates', { config: parsed, expected_revision: revision });
    } catch { setFailure('规则 JSON 无法解析。请提供一个对象，并使用有限数值。'); }
  }

  function validate(candidate: RuleCandidate) {
    const { selectionStart, selectionEnd, validationStart, validationEnd } = interval;
    if (!selectedRun) { setFailure('请先选择一份已完成的研究快照。'); return; }
    if (![selectionStart, selectionEnd, validationStart, validationEnd].every(value => /^\d{4}-\d{2}-\d{2}$/.test(value)) || selectionStart > selectionEnd || validationStart > validationEnd || selectionEnd >= validationStart) {
      setFailure('请填写完整日期。选型期须结束于验证期开始之前，两个区间不能重叠。'); return;
    }
    if (selectedTradeDate && (selectedTradeDate < validationStart || selectedTradeDate > validationEnd
      || text(finalRun?.trade_date, selectedTradeDate) > validationEnd)) {
      setFailure('验证快照的交易日须在验证期内。'); return;
    }
    void mutate(`validate:${candidate.id}`, `/api/v1/rules/candidates/${encodeURIComponent(candidate.id)}/validate`, {
      expected_revision: revision, snapshot_run_id: selectedRun,
      ...(finalRun ? { snapshot_run_end_id: finalRun.id } : {}),
      selection_interval: { start: selectionStart, end: selectionEnd }, validation_interval: { start: validationStart, end: validationEnd },
    });
  }

  return <section className="panel rule-manager" aria-label="规则版本管理">
    <div className="section-title"><div><span className="eyebrow">RULE VERSIONS</span><h2>规则版本管理</h2></div><button className="text-button" onClick={onReload} disabled={Boolean(busy)}><RefreshCw size={14} />刷新版本</button></div>
    <div className="rule-current"><span className="badge amber">{statusLabel(rules?.validation_status, '待验证的研究假设')}</span><strong className="mono">{text(rules?.current?.rule_version, '尚未提供规则版本')}</strong><span className="muted">当前修订 {revision ?? '未提供'}</span></div>
    <p className="notice">规则验证检查独立区间、来源核验记录和固定期限观察。通过后可另行采用，策略表现仍需持续观察。</p>
    {(error || failure) && <div className="error-box" role="alert"><CircleHelp size={17} /><span>{failure || error}</span></div>}
    {notice && <p className="workflow-notice" role="status"><Check size={16} />{notice}</p>}
    {loading && <p className="workflow-notice"><LoaderCircle className="spin" size={16} />正在读取版本</p>}
    {!ready && !loading && <p className="notice">服务器尚未提供版本管理能力，当前规则只供查阅。</p>}
    <details className="rule-editor"><summary><FileJson size={15} /> 新建候选规则 · 高级配置</summary>
      <p>从当前版本复制配置。保存前请填写新的 rule_version，例如 stock-rules.v2。可调整成交额门槛、两池评分权重、C 池 ROE 分位与现金转换率门槛。</p>
      <label htmlFor="rule-config">规则配置 JSON</label><textarea id="rule-config" spellCheck={false} value={editor} onChange={event => { setEditor(event.target.value); setDirty(true); setFailure(''); }} disabled={Boolean(busy)} />
      <button className="secondary" disabled={!ready || Boolean(busy)} onClick={createCandidate}>{busy === 'create' ? <LoaderCircle className="spin" size={15} /> : <FileJson size={15} />}保存候选规则</button>
    </details>
    {versions.some(candidate => candidate.status !== 'adopted') && <div className="validation-inputs">
      <h3>用于独立验证的资料</h3>
      <label>起始快照<select aria-label="验证快照" value={selectedRun} onChange={event => { setRunId(event.target.value); setEndRunId(''); }} disabled={Boolean(busy)}>{!completed.length && <option value="">暂无已完成快照</option>}{completed.map(run => <option key={text(run.id)} value={text(run.id)}>{text(run.trade_date)} · {text(run.snapshot_id ?? run.id)}</option>)}</select></label>
      <label>结束快照<select aria-label="结束快照" value={finalRun ? endRunId : ''} onChange={event => setEndRunId(event.target.value)} disabled={Boolean(busy) || laterRuns.length === 0}>
        <option value="">仅验证起始快照</option>
        {laterRuns.map(run => <option key={text(run.id)} value={text(run.id)}>{text(run.trade_date)} · {text(run.snapshot_id ?? run.id)}</option>)}
      </select></label>
      <div className="interval-grid">{([
      ['selectionStart', '选型期开始'], ['selectionEnd', '选型期结束'], ['validationStart', '验证期开始'], ['validationEnd', '验证期结束'],
    ] as const).map(([key, label]) => <label key={key}>{label}<input type="date" aria-label={label} value={interval[key]} disabled={Boolean(busy)} onChange={event => setInterval(previous => ({ ...previous, [key]: event.target.value }))} /></label>)}</div>
      <p>验证期在选型期之后。选择结束快照后，系统按交易日连续回放，并观察信号至验证期结束。</p>
    </div>}
    <div className="rule-version-list">{versions.length ? versions.map(candidate => {
      const validation = asRecord(candidate.validation);
      return <article key={candidate.id} className="rule-version-card"><div><strong>{candidate.rule_version || text(candidate.config?.rule_version, candidate.id)}</strong><span className="badge">{statusLabel(candidate.status)}</span></div><span className="cell-sub">创建于 {dateTime(candidate.created_at)}</span>
        <details><summary>查看此版本配置</summary><pre>{JSON.stringify(candidate.config ?? {}, null, 2)}</pre></details>
        {candidate.validation && <ValidationOutcome validation={validation} currentRevision={candidate.status === 'adopted' ? null : revision} />}
        {candidate.status === 'adopted' ? <span className="cell-sub">采用于 {dateTime(candidate.adopted_at)}{rules?.active_candidate_id === candidate.id ? ' · 当前使用' : ''}</span> :
          <div className="workflow-actions"><button className="secondary" disabled={Boolean(busy) || !ready || !selectedRun} onClick={() => validate(candidate)}>{busy === `validate:${candidate.id}` && <LoaderCircle className="spin" size={14} />}验证此候选</button><button className="primary" disabled={Boolean(busy) || !ready || conflictedValidation === validation.id || !canAdopt(candidate, rules)} onClick={() => void mutate(`adopt:${candidate.id}`, `/api/v1/rules/candidates/${encodeURIComponent(candidate.id)}/adopt`, { expected_revision: revision, validation_id: validation.id })}>{busy === `adopt:${candidate.id}` && <LoaderCircle className="spin" size={14} />}采用此版本</button></div>}
      </article>;
    }) : <p className="quiet-empty">尚无候选版本。当前规则保留，可先整理资料再提出候选。</p>}</div>
  </section>;
}
