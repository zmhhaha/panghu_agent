import { asRecord, count, number, statusLabel, type Pool, type RecordData } from './domain';

export default function CoverageReasons({ coverage, pool }: { coverage?: RecordData; pool?: Pool }) {
  const reasons = asRecord(coverage?.reason_counts);
  const rows = (pool ? [pool] : ['B', 'C']).flatMap(current =>
    Object.entries(asRecord(reasons[current]))
      .filter(([, value]) => (number(value) ?? 0) > 0)
      .sort((left, right) => (number(right[1]) ?? 0) - (number(left[1]) ?? 0))
      .map(([reason, value]) => ({ pool: current, reason, value })),
  );
  if (!rows.length) return null;
  return <section className="panel" aria-label="未入选原因概览">
    <div className="section-title"><div><span className="eyebrow">DATA & CONDITIONS</span><h2>未入选原因概览</h2></div><span className="badge amber">依据本次资料与规则</span></div>
    <div className="table-scroll"><table><thead><tr><th>研究池</th><th>资料缺口或条件</th><th>涉及股票</th></tr></thead><tbody>{rows.map(row => <tr key={`${row.pool}:${row.reason}`}><td>{row.pool} 池</td><td>{statusLabel(row.reason)}</td><td className="mono">{count(row.value)} 只</td></tr>)}</tbody></table></div>
    <p className="footnote">同一只股票可能对应多个原因，计数不可相加。资料不足会保留为未知，不视为不符合全部条件。</p>
  </section>;
}
