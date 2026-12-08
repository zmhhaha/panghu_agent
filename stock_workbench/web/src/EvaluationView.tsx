import { useMemo, useState } from 'react';
import { Activity, CircleHelp, Clock3, ShieldCheck } from 'lucide-react';
import { asRecord, count, dateTime, percent, sourceNames, statusLabel, text, type Evaluation, type Pool, type RecordData } from './domain';

interface Props { data: { items: Evaluation[]; summary?: RecordData } | null; onStock: (code: string, runId?: string) => void }

export default function EvaluationView({ data, onStock }: Props) {
  const [pool, setPool] = useState<Pool>('B'); const [horizon, setHorizon] = useState(20);
  const [version, setVersion] = useState(''); const [monthly, setMonthly] = useState(false);
  const matching = (data?.items ?? []).filter(item => item.pool === pool && Number(item.horizon ?? item.horizon_days) === horizon);
  const versions = [...new Set(matching.map(item => text(item.rule_version, '未提供')))];
  const selectedVersion = versions.includes(version) ? version : versions[0] ?? '';
  const groups = Array.isArray(data?.summary?.groups) ? data.summary.groups.map(asRecord) : [];
  const group = groups.find(item => item.pool === pool && item.horizon === horizon && text(item.rule_version, '未提供') === selectedVersion);
  const groupSummary = asRecord(monthly ? group?.monthly_first_entries : group?.all_events);
  const monthlyIds = new Set(Array.isArray(group?.monthly_first_signal_ids) ? group.monthly_first_signal_ids : []);
  const rows = useMemo(() => {
    const records = matching.filter(item => text(item.rule_version, '未提供') === selectedVersion && (!monthly || monthlyIds.has(item.signal_id)));
    const latest = new Map<string, Evaluation>();
    const observedAt = (row: Evaluation) => {
      const timestamp = Date.parse(text(row.as_of, ''));
      return Number.isFinite(timestamp) ? timestamp : -Infinity;
    };
    for (const row of records) {
      const identity = `${text(row.signal_id, `${row.code}:${text(row.entered_on)}`)}:${row.horizon}`;
      const previous = latest.get(identity);
      if (!previous || observedAt(row) > observedAt(previous)) latest.set(identity, row);
    }
    return [...latest.values()];
  }, [matching, selectedVersion, monthly, monthlyIds]);
  const matured = rows.filter(item => ['evaluated', 'not_evaluable'].includes(item.status ?? '')).length;
  const notEvaluable = rows.filter(item => item.status === 'not_evaluable').length;
  const unmatured = rows.filter(item => item.status === 'unmatured').length;
  const evaluated = rows.filter(item => item.status === 'evaluated').length;
  const metrics = [
    { label: '观察事件', value: count(groupSummary.event_count ?? rows.length), detail: `独立股票 ${count(groupSummary.unique_stock_count ?? new Set(rows.map(item => item.code)).size)} 只`, icon: Activity, unit: '条' },
    { label: '已到观察期', value: count(groupSummary.matured_count ?? matured), detail: `其中不可评估 ${count(groupSummary.not_evaluable_count ?? notEvaluable)} 条`, icon: Clock3, unit: '条' },
    { label: '未到观察期', value: count(groupSummary.unmatured_count ?? unmatured), detail: '保留记录，等待期限届满', icon: Clock3, unit: '条' },
    { label: '可评估覆盖率', value: percent(groupSummary.evaluation_coverage_ratio ?? (matured ? evaluated / matured : null)), detail: '可评估事件 / 已到期事件', icon: CircleHelp, unit: '' },
  ];
  return <>
    <div className="evaluation-controls">
      <div className="segmented">{(['B', 'C'] as Pool[]).map(item => <button key={item} className={pool === item ? 'active' : ''} onClick={() => { setPool(item); setHorizon(item === 'B' ? 20 : 120); setVersion(''); }}>{item} 池</button>)}</div>
      <div className="segmented">{(pool === 'B' ? [20, 60] : [120, 250]).map(days => <button className={horizon === days ? 'active' : ''} key={days} onClick={() => setHorizon(days)}>{days} 个交易日</button>)}</div>
      <span className="badge amber">参考表现 · 非交易收益</span>
    </div>
    <div className="evaluation-note"><ShieldCheck size={20} /><p>信号次日开盘为起点，固定期限收盘为终点。退出候选池不会提前结束观察；缺起点与退市样本不会从统计中消失。</p></div>
    <div className="evaluation-filter"><label>规则版本 <select aria-label="评估规则版本" value={selectedVersion} onChange={event => setVersion(event.target.value)}>{!versions.length && <option value="">暂无记录</option>}{versions.map(value => <option key={value}>{value}</option>)}</select></label><label className="checkbox"><input type="checkbox" checked={monthly} onChange={event => setMonthly(event.target.checked)} disabled={!group} />每股票每月首次入池</label><span>同月重复入池 {count(group?.repeated_month_entries ?? 0)} 条，重叠观察不视为独立样本。</span></div>
    <div className="stats-grid">{metrics.map(metric => <div className="metric" key={metric.label}><div><span>{metric.label}</span><metric.icon size={17} /></div><strong className="mono">{metric.value}<small>{metric.unit}</small></strong><p>{metric.detail}</p></div>)}</div>
    {group && <section className="panel summary-panel"><div><span>平均参考收益</span><strong className="mono">{percent(groupSummary.mean_return)}</strong></div><div><span>平均相对基准收益</span><strong className="mono">{percent(groupSummary.mean_excess_return)}</strong></div><div><span>平均最大回撤</span><strong className="mono">{percent(groupSummary.mean_max_drawdown)}</strong></div><p>按当前规则版本与观察期限汇总，不能将缺失超额收益当作零。</p></section>}
    <section className="panel"><div className="section-title"><div><span className="eyebrow">FIXED HORIZON</span><h2>逐笔信号记录</h2></div></div>
      {!rows.length ? <div className="empty-state"><div className="empty-icon"><Activity size={27} strokeWidth={1.4} /></div><h3>这个期限还没有评估记录</h3><p>导入研究快照、交易日历和行情后，符合观察条件的信号会保存在这里。没有足够证据时不会生成收益结论。</p></div> : <div className="table-scroll"><table><thead><tr><th>股票</th><th>信号日 / 状态</th><th>参考收益</th><th>相对基准</th><th>最大回撤</th><th>证据与版本</th></tr></thead><tbody>{rows.map((item, index) => <tr key={`${text(item.signal_id, String(index))}:${item.horizon}`}>
        <td><button className="stock-link mono" onClick={() => item.code && onStock(item.code, text(item.run_id ?? item.entry_run_id, ''))}>{item.code}</button><span className="cell-sub">{item.pool} 池 · {item.horizon} 日</span></td>
        <td>{text(item.entered_on ?? item.signal_date ?? item.entry_date)}<span className="cell-sub">{statusLabel(item.status)}</span></td>
        <td className="mono">{percent(item.reference_return ?? item.total_return ?? item.return)}</td>
        <td className="mono">{percent(item.excess_return)}<span className="cell-sub">基准覆盖 {percent(asRecord(item.benchmark).coverage_ratio)}</span></td>
        <td className="mono">{percent(item.max_drawdown)}</td>
        <td className="evidence-cell"><span>{Array.isArray(item.reasons) && item.reasons.length ? item.reasons.map(reason => statusLabel(reason)).join('；') : text(item.reason ?? item.evidence_status, '依已提供数据评估，原始证据待核实')}</span><span className="cell-sub">来源 {sourceNames(item.source_ids ?? item.source_id)}</span><span className="cell-sub">截至 {dateTime(item.as_of)}</span><span className="cell-sub mono">{text(item.rule_version)} · {text(item.snapshot_id)}</span></td>
      </tr>)}</tbody></table></div>}
      <p className="footnote">收益、超额收益与回撤独立展示。完整覆盖和历史时点证据不足时，不能据此判断策略有效；本页不模拟资金、费用、滑点或账户净值。</p>
    </section>
  </>;
}
