import { ShieldCheck } from 'lucide-react';
import { asRecord, dateTime, sourceNames, statusLabel, text, type RecordData } from './domain';

const reviewReasons: Record<string, string> = {
  not_configured: '核查服务尚未配置。',
  pricing_unknown: '核查费用尚未确定。',
  profile_not_registered: '核查能力尚未注册。',
  binding_not_configured: '核查服务尚未绑定。',
  service_unavailable: '核查服务暂时无法连接。',
};

export function ReviewServiceStatus({ review }: { review: RecordData }) {
  const ready = review.configured === true && review.ready === true && review.pricing_known === true;
  const label = ready ? '已就绪' : review.configured === true ? '尚未就绪' : '尚未配置';
  return <div className="review-service-status">
    <span className={ready ? 'badge teal' : 'badge amber'}>{label}</span>
    <p>{ready ? '核查结果可在对应个股的研究快照内查看。' : reviewReasons[text(review.reason)] ?? '核查服务尚未配置。'}</p>
    {review.configured === true && <span className="cell-sub mono">能力版本 {text(review.profile_revision)} · 服务绑定 {text(review.binding_revision)}</span>}
  </div>;
}

const findingLabels: Record<string, string> = { evidence: '支持证据', counterpoint: '反面证据', gap: '待补资料' };

export default function ReviewPanel({ reviews }: { reviews: RecordData[] }) {
  return <section className="panel" aria-label="AI 证据核查">
    <div className="section-title"><h2>AI 证据核查</h2><ShieldCheck size={18} /></div>
    {reviews.length === 0 && <div className="empty-state"><h3>本次快照暂无 AI 核查记录</h3></div>}
    {reviews.map(review => {
      const output = review.status === 'accepted' ? asRecord(review.output) : {};
      const findings = Array.isArray(output.findings) ? output.findings.map(asRecord) : [];
      return <article className="review-card" key={text(review.id)}>
        <div><span className="badge">{statusLabel(review.status)}</span><time className="cell-sub">{dateTime(review.created_at)}</time></div>
        {typeof output.conclusion === 'string' && <p>{output.conclusion}</p>}
        {findings.length > 0 && <ul className="review-findings">{findings.map((finding, index) => <li key={index}>
          <span className="badge">{findingLabels[text(finding.kind)] ?? '核查发现'}</span>
          <p>{text(finding.summary)}</p>
          <span className="cell-sub">来源 {sourceNames(finding.source_ids)}</span>
        </li>)}</ul>}
        <span className="cell-sub">数据 {text(review.snapshot_id ?? output.snapshot_id)}</span>
      </article>;
    })}
  </section>;
}
