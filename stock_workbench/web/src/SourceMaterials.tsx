import { useState } from 'react';
import { ArrowDownToLine, ArrowUpRight, BookOpen, Copy, LoaderCircle } from 'lucide-react';
import { ApiError, messageOf, requestBlob } from './api';
import { asRecord, dateTime, safeUrl, text } from './domain';

export default function SourceMaterials({ code, runId, sources, unauthorized }: {
  code: string; runId: string; sources: unknown[]; unauthorized: () => void;
}) {
  const [busy, setBusy] = useState(''); const [notice, setNotice] = useState(''); const [failure, setFailure] = useState('');
  async function download(id: string) {
    setBusy(id); setFailure(''); setNotice('');
    try {
      const query = new URLSearchParams({ run_id: runId });
      const blob = await requestBlob(`/api/v1/stocks/${encodeURIComponent(code)}/sources/${encodeURIComponent(id)}?${query}`);
      const url = URL.createObjectURL(blob);
      try {
        const anchor = document.createElement('a'); anchor.href = url; anchor.download = `${code}-source.json`;
        document.body.append(anchor); anchor.click(); anchor.remove();
      } finally { URL.revokeObjectURL(url); }
      setNotice('已下载本次研究快照的来源记录。');
    } catch (reason) { if (reason instanceof ApiError && reason.status === 401) unauthorized(); setFailure(messageOf(reason)); }
    finally { setBusy(''); }
  }
  async function copy(id: string) {
    try { await navigator.clipboard.writeText(id); setNotice('来源标识已复制。'); setFailure(''); }
    catch { setFailure('无法访问剪贴板，请直接选择下方来源标识复制。'); }
  }
  return <section className="panel source-materials" aria-label="来源材料"><div className="section-title"><div><span className="eyebrow">SOURCE MATERIALS</span><h2>来源材料</h2></div></div>
    {failure && <p className="error-box" role="alert">{failure}</p>}{notice && <p className="workflow-notice" role="status">{notice}</p>}
    {sources.length ? <ul className="source-list">{sources.map((item, index) => {
      const source = asRecord(item); const url = safeUrl(source.url ?? source.source_url);
      const id = text(source.source_id ?? source.id, ''); const title = typeof item === 'string' ? item : text(source.title ?? source.name ?? source.source_id ?? source.id, `来源 ${index + 1}`);
      return <li key={id || index}><BookOpen size={17} /><div>{url ? <a href={url} target="_blank" rel="noopener noreferrer">{title} <ArrowUpRight size={13} /></a> : <strong>{title}</strong>}
        <span>{source.reference_kind === 'documentation' ? '接口说明' : '资料来源'}</span>{id && <span className="mono">来源标识：{id}</span>}
        <span>公开时间：{dateTime(source.published_at)}</span><span>可得时间：{dateTime(source.available_at ?? source.fetched_at)}</span>
        <span>{source.artifact_available === true ? '已保存材料并核对文件摘要' : '当前仅有来源记录'}</span>
        {source.artifact_available === true && typeof source.raw_sha256 === 'string' && <span className="mono">SHA-256 {source.raw_sha256}</span>}
        {id && <div className="source-actions">
          <button className="text-button" onClick={() => void copy(id)}><Copy size={13} />复制标识</button>
          {runId && <button className="text-button" disabled={Boolean(busy)} onClick={() => void download(id)}>
            {busy === id ? <LoaderCircle size={13} className="spin" /> : <ArrowDownToLine size={13} />}下载来源记录
          </button>}
        </div>}
      </div></li>;
    })}</ul> : <div className="empty-state"><h3>来源材料尚待补齐</h3><p>指标的来源标识可以追溯输入；原始公告与财报材料需要独立核查。</p></div>}
  </section>;
}
