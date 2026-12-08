import { lazy, Suspense, useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { Activity, ArrowDownToLine, ArrowRight, ArrowUpRight, BarChart3, Check, ChevronRight, CircleHelp, Clock3, Database, FileJson, FileSearch, FolderOpen, LayoutDashboard, LoaderCircle, LogOut, PanelLeftClose, Search, ShieldCheck, SlidersHorizontal, Upload, Wallet, X } from 'lucide-react';
import { ApiError, clearSession, messageOf, request, requestBlob, sessionExpiredMessage, setCsrf, setSessionToken, usesOidc } from './api';
import { asRecord, count, dateTime, decimal, distinctHighlights, eventKind, number, percent, sourceNames, statusLabel, text, type Candidate, type Dashboard, type Evaluation, type Event, type Me, type Pool, type RecordData, type Rules, type StockDetail, type View } from './domain';
const PriceChart = lazy(() => import('./Chart'));
import EvaluationView from './EvaluationView';
import CoverageReasons from './CoverageReasons';
import RuleManager from './RuleManager';
import SourceMaterials from './SourceMaterials';
import ReviewPanel, { ReviewServiceStatus } from './ReviewPanel';
import ResearchNote from './ResearchNote';

const navigation: { id: View; title: string; icon: typeof Activity; index: string }[] = [
  { id: 'today', title: '今日变化', icon: LayoutDashboard, index: '01' },
  { id: 'pools', title: '候选池', icon: FolderOpen, index: '02' },
  { id: 'stock', title: '个股证据', icon: FileSearch, index: '03' },
  { id: 'evaluation', title: '信号评估', icon: BarChart3, index: '04' },
  { id: 'settings', title: '规则与数据', icon: SlidersHorizontal, index: '05' },
];
const terminalStatuses = new Set(['completed', 'succeeded', 'success', 'failed', 'cancelled', 'rejected']);
const stockCodePattern = /^\d{6}\.(SH|SZ)$/;
type OpenStock = (code: string, runId?: string) => void;

function stockLocation() {
  const params = new URLSearchParams(window.location.search);
  const code = (params.get('stock') ?? '').trim().toUpperCase();
  return stockCodePattern.test(code) ? { code, runId: params.get('run_id') ?? '' } : { code: '', runId: '' };
}

function updateStockLocation(code: string, runId = '') {
  const url = new URL(window.location.href);
  const params = url.searchParams;
  if (code) params.set('stock', code);
  else params.delete('stock');
  if (code && runId) params.set('run_id', runId);
  else params.delete('run_id');
  if (url.href !== window.location.href) window.history.replaceState(window.history.state, '', url);
}

function Badge({ children, tone = '' }: { children: ReactNode; tone?: string }) { return <span className={`badge ${tone}`}>{children}</span>; }
function Empty({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return <div className="empty-state"><div className="empty-icon"><FileSearch size={27} strokeWidth={1.4} /></div><h3>{title}</h3>{children && <p>{children}</p>}{action}</div>;
}
function Busy() { return <div className="loading" role="status"><LoaderCircle className="spin" size={20} /> 正在读取资料</div>; }
function ErrorBox({ error, retry }: { error: string; retry?: () => void }) { return <div className="error-box" role="alert"><CircleHelp size={18} /><span>{error}</span>{retry && <button className="text-button" onClick={retry}>重试</button>}</div>; }
function SectionTitle({ eyebrow, title, children }: { eyebrow?: string; title: string; children?: ReactNode }) { return <div className="section-title"><div>{eyebrow && <span className="eyebrow">{eyebrow}</span>}<h2>{title}</h2></div>{children}</div>; }

function useData<T>(path: string | null, version: number, unauthorized: () => void) {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [errorStatus, setErrorStatus] = useState<number | null>(null);
  const [retryIndex, setRetryIndex] = useState(0);
  useEffect(() => {
    if (!path) { setData(null); return; }
    const controller = new AbortController();
    setLoading(true); setError(''); setErrorStatus(null); setData(null);
    request<T>(path, { signal: controller.signal }).then(result => { if (!controller.signal.aborted) setData(result); }).catch(reason => {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiError && reason.status === 401) unauthorized();
      setErrorStatus(reason instanceof ApiError ? reason.status : null);
      setError(messageOf(reason));
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [path, version, retryIndex, unauthorized]);
  return { data, loading, error, errorStatus, retry: () => setRetryIndex(value => value + 1) };
}

function Provenance({ run }: { run: RecordData | null }) {
  if (!run) return null;
  const result = asRecord(run.result);
  return <div className="provenance"><span><Clock3 size={13} /> 截至 {dateTime(run.as_of ?? result.as_of)}</span><span>来源 <b>{sourceNames(run.source_ids ?? run.source_id ?? result.source_ids)}</b></span><span>规则 <b>{text(run.rule_version ?? result.rule_version)}</b></span><span>数据 <b>{text(run.snapshot_id ?? result.snapshot_id)}</b></span></div>;
}

function CandidateTable({ rows, onStock }: { rows: Candidate[]; onStock: (code: string) => void }) {
  if (!rows.length) return <Empty title="当前没有可展示的候选">数据不足与条件不符会分别保留，候选数量也可以为零。</Empty>;
  return <div className="table-scroll"><table><thead><tr><th>股票 / 行业</th><th>研究池</th><th>规则分数</th><th>观察状态</th><th>来源</th><th><span className="sr-only">查看</span></th></tr></thead><tbody>{rows.map((row, index) => <tr key={`${row.code}-${row.pool}-${text(row.id, String(index))}`}>
    <td><button className="stock-link" onClick={() => onStock(row.code)}>{row.name || row.code}</button><span className="cell-sub mono">{row.code} <span className="industry">{row.industry || '行业待补'}</span></span></td>
    <td><Badge tone={row.pool === 'C' ? 'amber' : 'teal'}>{row.pool || '—'} 池</Badge></td>
    <td className="mono">{decimal(row.score, 1)}<span className="score-max"> / 100</span></td>
    <td>{statusLabel(row.state ?? row.status ?? 'qualified')}</td><td className="muted source-cell">{text(row.source_id, '来源待补')}</td>
    <td><button className="icon-button" aria-label={`查看 ${row.code} 证据`} onClick={() => onStock(row.code)}><ArrowUpRight size={16} /></button></td>
  </tr>)}</tbody></table></div>;
}

function EventList({ events, onStock }: { events: Event[]; onStock: OpenStock }) {
  if (!events.length) return <div className="quiet-empty">暂无变化记录。首次完成数据计算后，变化会保存在这里。</div>;
  return <div className="event-list">{events.map((event, index) => <div className="event-row" key={`${event.id ?? event.code}-${index}`}>
    <span className={`event-dot ${['exit', 'exited', 'hard_failure'].includes(eventKind(event)) ? 'amber' : ''}`} />
    <div className="event-main"><button className="stock-link" disabled={!event.code} onClick={() => event.code && onStock(event.code, text(event.run_id, ''))}>{event.name || event.code || '运行记录'}</button><span>{statusLabel(eventKind(event))}{event.pool ? ` · ${event.pool} 池` : ''}</span></div>
    <time>{event.trade_date || dateTime(event.created_at)}</time>
  </div>)}</div>;
}

function Today({ dashboard, onImport, onView, onStock }: { dashboard: Dashboard; onImport: () => void; onView: (view: View) => void; onStock: OpenStock }) {
  const highlights = distinctHighlights(dashboard.highlights ?? []);
  const coverage = dashboard.coverage ?? {};
  const researchRun = dashboard.last_successful_run !== undefined ? dashboard.last_successful_run : dashboard.latest_run;
  const expectedDate = text(dashboard.data_status?.expected_trade_date, '');
  const schedulePending = Boolean(expectedDate && (!researchRun?.trade_date || expectedDate > researchRun.trade_date));
  const pools = dashboard.pools ?? { B: [], C: [] };
  const [allEvents, setAllEvents] = useState(false);
  const shownEvents = allEvents ? dashboard.events ?? [] : (dashboard.events ?? []).slice(0, 6);
  return <>
    <div className="hero"><div><div className="eyebrow"><span className="status-dot" /> AFTER THE CLOSE</div><h1>收盘之后，<br /><em>让证据先行。</em></h1><p>聚焦值得继续研究的变化。让规则筛选候选，让证据解释原因。</p></div><div className="hero-note"><span className="hero-note-index">研究原则</span><p>分数是研究的起点，<br />不是买卖的答案。</p><span>沪深主板 · 非金融 · 日线研究</span></div></div>
    <div className="stats-grid">
      <Metric label="覆盖股票" value={count(coverage.total)} detail={dashboard.latest_run ? `基础资格符合 ${count(coverage.base_eligible)} 只` : '等待第一份数据'} icon={<Database size={17} />} />
      <Metric label="B 池 · 中期趋势" value={String(pools.B?.length ?? 0)} detail="数周至三个月" icon={<Activity size={17} />} />
      <Metric label="C 池 · 质量估值" value={String(pools.C?.length ?? 0)} detail="半年以上" icon={<BarChart3 size={17} />} />
      <Metric label="重点变化" value={String(highlights.length)} detail="同股合并 · 每日最多 5 只" icon={<FileSearch size={17} />} />
    </div>
    {schedulePending && <p className="notice run-notice" role="status">{expectedDate} 收盘更新 · {statusLabel(dashboard.data_status?.status)}。{researchRun ? `上次发布于交易日 ${text(researchRun.trade_date)}。` : '完成资料检查后显示研究结果。'}</p>}
    {!schedulePending && dashboard.latest_run && dashboard.latest_run.status !== 'succeeded' && dashboard.latest_run.status !== 'completed' && <p className="notice run-notice">最新任务：{statusLabel(dashboard.latest_run.status)}。{researchRun ? `下方研究结果保留自 ${text(researchRun.trade_date)}，尚未更新为本次任务。` : '完成资料检查后才会显示研究结果。'}</p>}
    {!researchRun ? <section className="panel onboarding"><div className="onboarding-art"><Database size={42} strokeWidth={1} /><span>01 / 准备你的研究数据</span></div><div><Badge tone="amber">还没有研究数据</Badge><h2>从一份真实快照开始</h2><p>导入股票指标与来源信息后，工作台会检查数据、计算两个候选池，并保留未入选原因。导入行情与交易日历后，可继续观察信号表现。</p><button className="primary" onClick={onImport}><Upload size={16} /> 导入研究数据 <ArrowRight size={16} /></button><span className="onboarding-footnote">数据为空时不生成行情、候选或 AI 结论。</span></div></section> : (
      <section className="panel">
        <SectionTitle eyebrow="FOCUS LIST" title={schedulePending ? '上次发布的重点变化' : '今天值得留意'}><Badge tone="amber">研究候选 · 规则待验证</Badge></SectionTitle>
        {!highlights.length ? <Empty title={schedulePending ? '该批次没有需要突出的变化' : '今天没有需要突出的变化'}>完整候选池和历史变化仍可随时查看。</Empty> : (
          <div className="highlight-grid" aria-label={schedulePending ? '上次发布的重点股票' : '今日重点股票'}>
            {highlights.map((event, index) => (
              <button className="highlight-card" key={event.code ?? index} onClick={() => event.code && onStock(event.code)}>
                <span className="highlight-index">0{index + 1} <ArrowUpRight size={15} /></span>
                <strong>{event.name || event.code}</strong>
                <span className="mono muted">{event.code}</span>
                <div>
                  <Badge>{statusLabel(eventKind(event))}</Badge>
                  {(event.pool || Array.isArray(event.pools)) && <span className="muted">{event.pool ?? (event.pools as string[]).join('/')} 池</span>}
                </div>
                {event.review_status && <div><Badge tone="muted">AI · {statusLabel(event.review_status)}</Badge></div>}
              </button>
            ))}
          </div>
        )}
        <Provenance run={researchRun} />
      </section>
    )}
    <CoverageReasons coverage={coverage} />
    <div className="split-grid"><section className="panel"><SectionTitle eyebrow="CHANGE JOURNAL" title="全部变化"><button className="text-button" onClick={() => setAllEvents(value => !value)}>{allEvents ? '收起记录' : `查看全部 ${dashboard.events?.length ?? 0} 条`}<ChevronRight size={14} /></button></SectionTitle><EventList events={shownEvents} onStock={onStock} /></section><section className="panel observation"><SectionTitle eyebrow="RESEARCH STATUS" title="研究状态" /><div className="status-line"><span>数据状态</span><Badge>{statusLabel(dashboard.data_status?.status, dashboard.latest_run ? '已导入' : '等待数据')}</Badge></div><div className="status-line"><span>AI 核查</span><Badge>{statusLabel(typeof dashboard.agent_status === 'string' ? dashboard.agent_status : dashboard.agent_status?.status, '尚未核查')}</Badge></div><div className="status-line"><span>规则验证</span><Badge tone="amber">研究假设 · 待验证</Badge></div><div className="budget-mini"><Wallet size={17} /><div><span>本月新增费用额度</span><strong>¥{decimal(dashboard.budget?.remaining_cny, 2)} <small>剩余</small></strong></div></div><button className="text-button" onClick={() => onView('settings')}>查看规则、数据与费用 <ArrowRight size={15} /></button></section></div>
  </>;
}

function Metric({ label, value, detail, icon, unit = '只' }: { label: string; value: string; detail: string; icon: ReactNode; unit?: string }) { return <div className="metric"><div><span>{label}</span>{icon}</div><strong className="mono">{value}<small>{unit}</small></strong><p>{detail}</p></div>; }

function Pools({ version, unauthorized, onStock, coverage }: { version: number; unauthorized: () => void; onStock: (code: string) => void; coverage?: RecordData }) {
  const [pool, setPool] = useState<Pool>('B');
  const [query, setQuery] = useState('');
  const [history, setHistory] = useState(false);
  const resource = useData<{ items: Candidate[] }>(`/api/v1/candidates?pool=${pool}&include_history=${history}`, version, unauthorized);
  const rows = (resource.data?.items ?? []).filter(row => `${row.code} ${row.name ?? ''} ${row.industry ?? ''}`.toLowerCase().includes(query.toLowerCase()));
  return <><PageHeading eyebrow="RESEARCH UNIVERSE" title="完整候选池" description="两种研究视角，分别评分。候选退出只记录条件变化，不代表卖出指令。" /><div className="pool-tabs"><button className={pool === 'B' ? 'active' : ''} onClick={() => setPool('B')}><span className="pool-letter">B</span><div><strong>中期趋势</strong><span>基本面约束 · 数周至三个月</span></div><ArrowUpRight size={18} /></button><button className={pool === 'C' ? 'active amber' : ''} onClick={() => setPool('C')}><span className="pool-letter">C</span><div><strong>质量估值</strong><span>经营质量与合理估值 · 半年以上</span></div><ArrowUpRight size={18} /></button></div><section className="panel"><div className="table-toolbar"><label className="search-box"><Search size={16} /><input value={query} onChange={event => setQuery(event.target.value)} placeholder="搜索股票代码、名称或行业" aria-label="搜索候选股票" /></label><label className="checkbox"><input type="checkbox" checked={history} onChange={event => setHistory(event.target.checked)} />包含历史退出</label><span className="muted">{rows.length} 条记录</span></div>{resource.error && <ErrorBox error={resource.error} retry={resource.retry} />}{resource.loading ? <Busy /> : <CandidateTable rows={rows} onStock={onStock} />}</section><CoverageReasons coverage={coverage} pool={pool} /><p className="footnote">资料待补、暂停观察与条件不符分别记录；尚未验证的规则分数不代表未来收益。</p></>;
}

function PageHeading({ eyebrow, title, description }: { eyebrow: string; title: string; description: string }) { return <div className="page-heading"><span className="eyebrow">{eyebrow}</span><h1>{title}</h1><p>{description}</p></div>; }

const featureLabels: [string, string, 'number' | 'percent' | 'money'][] = [
  ['close', '收盘价', 'number'], ['ma60', '60 日均价', 'number'], ['ma120', '120 日均价', 'number'],
  ['return20', '20 日参考收益', 'percent'], ['mdd120', '120 日最大回撤', 'percent'], ['pe_ttm', 'TTM 市盈率', 'number'],
  ['debt_ratio', '资产负债率', 'percent'], ['ttm_net_profit', 'TTM 合并净利润', 'money'], ['ttm_operating_cashflow', 'TTM 经营现金流', 'money'],
];
function Stock({ code, onCode, version, unauthorized, runId, latestRunId, onNoteDirtyChange }: {
  code: string; onCode: OpenStock; version: number; unauthorized: () => void; runId: string; latestRunId: string;
  onNoteDirtyChange: (dirty: boolean) => void;
}) {
  const [search, setSearch] = useState(code);
  const [formError, setFormError] = useState('');
  useEffect(() => setSearch(code), [code]);
  const query = runId ? `?${new URLSearchParams({ run_id: runId })}` : '';
  const resource = useData<StockDetail>(code ? `/api/v1/stocks/${encodeURIComponent(code)}${query}` : null, version, unauthorized);
  const stock = resource.data;
  const features = stock?.features ?? {};
  const resolvedRunId = stock?.run_id ?? runId;
  const historical = Boolean(runId && runId !== latestRunId);
  function submit(event: FormEvent) { event.preventDefault(); const next = search.trim().toUpperCase(); if (!stockCodePattern.test(next)) { setFormError('请输入完整股票代码，例如 600000.SH 或 000001.SZ。'); return; } setFormError(''); onCode(next); }
  return <><PageHeading eyebrow="EVIDENCE ROOM" title="个股证据" description="把每一个结论，放回它的原始来源、公开时间与计算口径。" />
    <form className="stock-search" onSubmit={submit}><label className="search-box"><Search size={17} /><input aria-label="股票代码" placeholder="输入股票代码，如 600000.SH" value={search} onChange={event => setSearch(event.target.value)} /></label><button className="secondary" type="submit">查阅证据 <ArrowRight size={15} /></button></form>
    {formError && <ErrorBox error={formError} />}
    {code && <ResearchNote code={code} unauthorized={unauthorized} onDirtyChange={onNoteDirtyChange} />}
    {resource.error && resource.errorStatus !== 404 && <ErrorBox error={resource.error} retry={resource.retry} />}
    {resource.loading ? <Busy /> : !stock ? <section className="panel">
      {code ? <Empty title={`${code} 暂无筛选证据`} action={runId && <button className="text-button" onClick={() => onCode(code)}>查看最新证据 <ArrowRight size={14} /></button>}>
        {runId ? '此运行没有该股票的筛选快照。' : '导入包含该股票的特征快照后，可查阅指标和筛选证据。'}
      </Empty> : <Empty title="选择一只股票，开始核查">从候选池打开股票，或输入完整股票代码。</Empty>}
    </section> : <>
    <section className="panel chart-panel"><div className="stock-heading"><div><span className="eyebrow">{text(features.industry, '行业资料待补')}</span><h2>{stock.name || stock.code} <span className="mono">{stock.code}</span></h2></div><div className="chart-legend"><i className="up-dot" />涨 <i className="down-dot" />跌 <span>日线</span></div></div><Suspense fallback={<Busy />}><PriceChart bars={stock.bars ?? []} /></Suspense><div className="provenance"><span>来源 <b>{sourceNames(features.input_source_ids ?? features.source_id)}</b></span><span>可得时间 <b>{dateTime(features.available_at)}</b></span><span>价格口径以导入来源为准</span></div></section>
    <section className="panel"><SectionTitle eyebrow="COMPUTED FACTS" title="指标与口径"><Badge tone="amber">聚合数据 · 来源需核实</Badge></SectionTitle><div className="feature-grid">{featureLabels.map(([key, label, kind]) => <div key={key}><span>{label}</span><strong className="mono">{kind === 'percent' ? percent(features[key]) : kind === 'money' ? number(features[key]) === null ? '—' : `${((features[key] as number) / 100_000_000).toFixed(2)} 亿` : decimal(features[key])}</strong></div>)}</div><p className="footnote">“—”表示未提供，不视为零。已导入聚合指标不等于原始财报与历史资格已被核验。</p></section>
    {resolvedRunId && <section className="panel">
      <SectionTitle title={historical ? '历史研究快照' : '本次研究快照'}>
        {runId && <button className="text-button" onClick={() => onCode(code)}>查看最新证据 <ArrowRight size={14} /></button>}
      </SectionTitle>
      <div className="provenance">
        <span>交易日 <b>{text(stock.trade_date)}</b></span>
        <span>规则 <b>{text(stock.rule_version)}</b></span>
        <span>数据 <b>{text(stock.snapshot_id)}</b></span>
        <span>运行 <b>{resolvedRunId}</b></span>
        {stock.config_sha256 && <span>配置 SHA-256 <b>{stock.config_sha256}</b></span>}
      </div>
    </section>}
    <div className="split-grid">
      <SourceMaterials key={resolvedRunId + code} code={code} runId={resolvedRunId} sources={stock.sources ?? []} unauthorized={unauthorized} />
      <ReviewPanel reviews={stock.reviews ?? []} />
    </div>
    <section className="panel"><SectionTitle eyebrow="OBSERVATION JOURNAL" title="观察与变化" /><EventList events={stock.events ?? []} onStock={onCode} />{Boolean(stock.episodes?.length) && <div className="episode-list">{stock.episodes!.map((episode, index) => <div key={index}><Badge>{text(episode.pool)} 池</Badge><span>{statusLabel(episode.state ?? episode.status)}</span><span className="muted">入池 {text(episode.entered_on ?? episode.entered_at ?? episode.entry_date ?? episode.started_at)}</span><span className="muted">规则 {text(episode.rule_version)}</span></div>)}</div>}</section>
  </>}</>;
}

function Evaluations({ version, unauthorized, onStock }: { version: number; unauthorized: () => void; onStock: OpenStock }) {
  const resource = useData<{ items: Evaluation[]; summary?: RecordData }>('/api/v1/evaluations', version, unauthorized);
  return <><PageHeading eyebrow="SIGNAL OBSERVATORY" title="信号评估" description="固定期限观察价格表现，保留未成熟样本与证据缺口。参考价格不代表真实成交。" />{resource.error && <ErrorBox error={resource.error} retry={resource.retry} />}{resource.loading ? <Busy /> : <EvaluationView data={resource.data} onStock={onStock} />}</>;
}

function Settings({ version, unauthorized, dashboard, onImport }: { version: number; unauthorized: () => void; dashboard: Dashboard; onImport: () => void }) {
  const rules = useData<Rules>('/api/v1/rules', version, unauthorized);
  const status = useData<RecordData>('/api/v1/status', version, unauthorized);
  const runs = useData<{ items: RecordData[] }>('/api/v1/runs', version, unauthorized);
  const [selectedRun, setSelectedRun] = useState('');
  const [sourceDownload, setSourceDownload] = useState('');
  const [sourceError, setSourceError] = useState('');
  const runDetail = useData<RecordData>(selectedRun ? `/api/v1/runs/${encodeURIComponent(selectedRun)}` : null, version, unauthorized);
  const budget = dashboard.budget ?? {};
  const used = (number(budget.used_cny) ?? 0) + (number(budget.reserved_cny) ?? 0);
  const limit = number(budget.limit_cny);
  const observations = Array.isArray(status.data?.source_observations) ? status.data.source_observations.map(asRecord) : [];

  async function downloadObservation(row: RecordData) {
    const id = text(row.id, '');
    if (!id) return;
    setSourceDownload(id);
    setSourceError('');
    try {
      const blob = await requestBlob(`/api/v1/source-observations/${encodeURIComponent(id)}`);
      const url = URL.createObjectURL(blob);
      try {
        const link = document.createElement('a');
        link.href = url;
        link.download = `source-observation-${text(row.trade_date, id)}.json`;
        document.body.append(link);
        link.click();
        link.remove();
      } finally {
        URL.revokeObjectURL(url);
      }
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) unauthorized();
      setSourceError(messageOf(reason));
    } finally {
      setSourceDownload('');
    }
  }
  return <><PageHeading eyebrow="METHOD & PROVENANCE" title="规则与数据" description="看清采用什么规则、使用哪些资料，以及每一次研究的时间边界。" /><div className="split-grid"><RuleManager rules={rules.data} runs={runs.data?.items ?? []} loading={rules.loading} error={rules.error} onReload={rules.retry} unauthorized={unauthorized} /><section className="panel"><SectionTitle eyebrow="MONTHLY COST" title="费用与额度"><Wallet size={19} /></SectionTitle><div className="budget-number mono">¥{decimal(budget.remaining_cny)}<span>剩余额度</span></div><div className="budget-track"><span style={{ width: `${limit && limit > 0 ? Math.min(100, used / limit * 100) : 0}%` }} /></div><div className="status-line"><span>本月合计上限</span><strong className="mono">¥{decimal(budget.limit_cny)}</strong></div><div className="status-line"><span>已发生费用</span><strong className="mono">¥{decimal(budget.used_cny)}</strong></div><div className="status-line"><span>在途预留</span><strong className="mono">¥{decimal(budget.reserved_cny)}</strong></div><p className="footnote">数据与模型费用合并计入北京时间自然月。新增采购另行确认，未知费用不会被视为免费。</p></section></div>
    <section className="panel"><SectionTitle eyebrow="DATA WORKSPACE" title="资料与覆盖"><button className="secondary" onClick={onImport}><Upload size={15} />导入数据</button></SectionTitle>{status.error && <ErrorBox error={status.error} retry={status.retry} />}<div className="data-status-grid"><div><Database size={20} /><strong>{statusLabel(dashboard.data_status?.status, dashboard.latest_run ? '已有导入数据' : '等待导入')}</strong><p>来源、截止时间与缺失字段随每次运行保留。</p></div><div><ShieldCheck size={20} /><strong>历史证据独立核查</strong><p>格式检查通过不代表原始财报、公司行动与历史资格已核验。</p></div><div><Clock3 size={20} /><strong>{statusLabel(status.data?.scheduler_status ?? status.data?.schedule, '自动更新状态待核实')}</strong><p>以服务返回的运行记录为准，不把过去数据标为今天完成。</p></div></div><p className="notice">覆盖范围：沪深主板非金融普通股。金融行业、其他板块、实盘交易与持仓管理不在当前研究范围。</p>{status.data && <details><summary>查看数据与服务记录</summary><pre>{JSON.stringify(status.data, null, 2)}</pre></details>}</section>
    {observations.length > 0 && <section className="panel" aria-label="前瞻资料归档">
      <h2>前瞻资料归档</h2>
      <p className="muted">保存各交易日已取得的资料。覆盖齐备后才能发布候选。</p>
      {sourceError && <p className="error-box" role="alert">{sourceError}</p>}
      <div className="table-scroll"><table>
        <thead><tr><th>交易日</th><th>归档时间</th><th>来源数</th><th>当日日线</th><th>资料状态</th><th>下载</th></tr></thead>
        <tbody>{observations.map(row => <tr key={text(row.id)}>
          <td>{text(row.trade_date)}</td><td>{dateTime(row.observed_at)}</td>
          <td>{count(row.source_count)}</td><td>{count(row.same_day_bar_count)}</td><td>部分资料</td>
          <td><button className="text-button" disabled={Boolean(sourceDownload)} onClick={() => void downloadObservation(row)}>
            <ArrowDownToLine size={14} /> 下载报告
          </button></td>
        </tr>)}</tbody>
      </table></div>
    </section>}
    <section className="panel"><SectionTitle eyebrow="REVIEW SERVICE" title="核查服务" /><ReviewServiceStatus review={asRecord(status.data?.review)} /></section>
    <CoverageReasons coverage={dashboard.coverage} />
    <section className="panel"><SectionTitle eyebrow="RUN HISTORY" title="运行历史" />{runs.error && <ErrorBox error={runs.error} retry={runs.retry} />}{runs.loading ? <Busy /> : runs.data?.items?.length ? <div className="run-list">{runs.data.items.map((run, index) => <button key={text(run.id, String(index))} onClick={() => setSelectedRun(text(run.id, ''))}><span><strong>{text(run.trade_date, '日期未提供')}</strong><span className="cell-sub mono">{text(run.snapshot_id ?? asRecord(run.result).snapshot_id)}</span></span><Badge>{statusLabel(run.status)}</Badge><span className="mono muted">{text(run.rule_version ?? asRecord(run.result).rule_version)}</span><ChevronRight size={16} /></button>)}</div> : <Empty title="还没有运行记录">每次数据导入与规则计算都会留下可检查的记录。</Empty>}{runDetail.loading && <Busy />}{runDetail.error && <ErrorBox error={runDetail.error} retry={runDetail.retry} />}{runDetail.data && <div className="selected-run"><h3>运行详情</h3><Provenance run={runDetail.data} /><Badge>{statusLabel(runDetail.data.status)}</Badge><details><summary>查看此运行的计算与来源记录</summary><pre>{JSON.stringify(runDetail.data, null, 2)}</pre></details></div>}</section>
  </>;
}

function readFile(file: File): Promise<string> { return new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(String(reader.result)); reader.onerror = () => reject(new Error('文件读取失败，请重新选择。')); reader.readAsText(file, 'UTF-8'); }); }

function ImportDialog({ onClose, onComplete, unauthorized }: { onClose: () => void; onComplete: () => void; unauthorized: () => void }) {
  const [kind, setKind] = useState<'features' | 'market'>('features');
  const [filename, setFilename] = useState(''); const [payload, setPayload] = useState<unknown>(null);
  const [error, setError] = useState(''); const [busy, setBusy] = useState(false); const [result, setResult] = useState('');
  const [runId, setRunId] = useState(''); const importKey = useRef(crypto.randomUUID()); const active = useRef<AbortController | null>(null);
  useEffect(() => () => active.current?.abort(), []);
  useEffect(() => { const escape = (event: KeyboardEvent) => { if (event.key === 'Escape' && !busy) onClose(); }; window.addEventListener('keydown', escape); return () => window.removeEventListener('keydown', escape); }, [onClose, busy]);
  async function choose(file?: File) {
    setError(''); setResult(''); setPayload(null); setRunId(''); importKey.current = crypto.randomUUID(); setFilename(file?.name ?? '');
    if (!file) return;
    if (file.size > 16 * 1024 * 1024) { setError('文件超过 16 MB，请分批整理后再导入。'); return; }
    try { const parsed: unknown = JSON.parse(await readFile(file)); if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('文件最外层需要是一个 JSON 对象。'); const record = asRecord(parsed); if (kind === 'features' && !Array.isArray(record.stocks)) throw new Error('特征快照需要包含 stocks 股票列表。'); if (kind === 'market' && (!Array.isArray(record.calendar) || !record.bars)) throw new Error('行情数据需要包含 calendar 交易日历与 bars 行情。'); setPayload(parsed); } catch (reason) { setError(reason instanceof SyntaxError ? 'JSON 格式无法解析，请检查文件后再试。' : messageOf(reason)); }
  }
  async function submit() {
    if (!payload || busy) return;
    setBusy(true); setError(''); setResult('');
    const controller = new AbortController(); active.current = controller;
    try {
      if (kind === 'market') {
        const response = await request<RecordData>('/api/v1/market-data', { body: payload, signal: controller.signal, idempotencyKey: importKey.current });
        setResult(`行情与交易日历已导入${typeof response.bars_inserted === 'number' ? `，共 ${response.bars_inserted} 条行情` : ''}。`); onComplete();
      } else {
        const response = await request<{ run_id: string; status: string }>('/api/v1/snapshots', { body: payload, signal: controller.signal, idempotencyKey: importKey.current });
        setRunId(response.run_id); setResult('已接收数据，正在检查与计算…');
        let completed = false; const pollDeadline = Date.now() + 180_000;
        for (let attempt = 0; attempt < 90 && Date.now() < pollDeadline && !controller.signal.aborted; attempt++) {
          const run = await request<RecordData>(`/api/v1/runs/${encodeURIComponent(response.run_id)}`, { signal: controller.signal, timeoutMs: Math.max(1, pollDeadline - Date.now()) });
          if (terminalStatuses.has(text(run.status, ''))) {
            if (['failed', 'cancelled', 'rejected'].includes(text(run.status))) throw new Error(text(run.error ?? run.error_message ?? run.error_code, '数据计算未完成。原有研究结果已保留，请查看运行记录。'));
            setResult('数据导入与规则计算完成，候选池和变化记录已更新。'); completed = true; onComplete(); break;
          }
          await new Promise<void>(resolve => { const stop = () => { clearTimeout(timer); resolve(); }; const timer = setTimeout(() => { controller.signal.removeEventListener('abort', stop); resolve(); }, 2_000); controller.signal.addEventListener('abort', stop, { once: true }); });
        }
        if (!completed && !controller.signal.aborted) { setResult('任务仍在处理中，可关闭此窗口并在“规则与数据”查看运行记录。'); onComplete(); }
      }
    } catch (reason) { if (!controller.signal.aborted) { if (reason instanceof ApiError && reason.status === 401) unauthorized(); setError(messageOf(reason)); setResult(''); } }
    finally { if (!controller.signal.aborted) setBusy(false); }
  }
  return <div className="modal-backdrop"><section className="import-dialog" role="dialog" aria-modal="true" aria-labelledby="import-title"><div className="dialog-heading"><div><span className="eyebrow">BRING YOUR EVIDENCE</span><h2 id="import-title">导入研究数据</h2></div><button className="icon-button" aria-label="关闭导入" onClick={onClose} disabled={busy}><X size={20} /></button></div><div className="segmented full"><button className={kind === 'features' ? 'active' : ''} disabled={busy} onClick={() => { setKind('features'); setRunId(''); importKey.current = crypto.randomUUID(); setPayload(null); setFilename(''); setError(''); setResult(''); }}>股票特征快照</button><button className={kind === 'market' ? 'active' : ''} disabled={busy} onClick={() => { setKind('market'); setRunId(''); importKey.current = crypto.randomUUID(); setPayload(null); setFilename(''); setError(''); setResult(''); }}>行情与交易日历</button></div><p className="muted">{kind === 'features' ? '上传有明确来源与截止时间的股票指标，用于确定性规则筛选。缺失字段会保留为缺失，不会补成零。' : '上传真实交易日历与逐股日线行情，用于 K 线查阅和固定期限观察。参考表现不代表实际成交。'}</p><label className={`file-drop ${busy ? 'disabled' : ''}`}><FileJson size={32} strokeWidth={1.2} /><strong>{filename || '选择 JSON 数据文件'}</strong><span>UTF-8 · 最大 16 MB</span><input key={kind} type="file" accept=".json,application/json" aria-label={kind === 'features' ? '选择股票特征快照' : '选择行情与交易日历'} disabled={busy} onChange={event => void choose(event.target.files?.[0])} /></label><details className="import-format"><summary>需要怎样的数据格式</summary>{kind === 'features' ? <p>特征快照应包含 schema_version、snapshot_id、as_of、trade_date、industry_version、price_basis 与 stocks。每只股票保留来源、可得时间、资格和财务指标；使用已有特征快照合同，不上传缺少来源的生成数据。</p> : <p>上传对象包含 calendar（交易日期数组）与 bars（逐股日期、open、high、low、close 及可选 volume）。价格口径、来源与可得时间应完整保留；具体校验结果由服务返回。</p>}</details>{error && <ErrorBox error={error} />}{result && <div className={`import-result ${busy ? '' : 'success'}`} role="status">{busy ? <LoaderCircle size={17} className="spin" /> : <Check size={17} />}<span>{result}</span></div>}{runId && <p className="footnote">运行记录：<span className="mono">{runId}</span></p>}<div className="dialog-actions"><button className="secondary" disabled={busy} onClick={onClose}>{result && !error ? '返回工作台' : '取消'}</button><button className="primary" disabled={!payload || busy || Boolean(result && !busy)} onClick={() => void submit()}>{busy ? <LoaderCircle size={16} className="spin" /> : <ArrowDownToLine size={16} />}{busy ? '正在处理' : '校验并导入'}</button></div></section></div>;
}

export default function App() {
  const oidc = usesOidc();
  const [stockSelection, setStockSelection] = useState(stockLocation);
  const { code: stockCode, runId: stockRunId } = stockSelection;
  const [view, setView] = useState<View>(() => stockCode ? 'stock' : 'today');
  const [me, setMe] = useState<Me | null>(null); const [connecting, setConnecting] = useState(true); const [connectionError, setConnectionError] = useState('');
  const [token, setToken] = useState(''); const [version, setVersion] = useState(0); const [importOpen, setImportOpen] = useState(false); const [navOpen, setNavOpen] = useState(false);
  const [noteDirty, setNoteDirty] = useState(false);
  useEffect(() => {
    if (!noteDirty) return;
    function warn(event: BeforeUnloadEvent) { event.preventDefault(); event.returnValue = ''; }
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [noteDirty]);
  const unauthorized = useCallback(() => { setMe(null); setImportOpen(false); setConnectionError(sessionExpiredMessage()); }, []);
  const connect = useCallback(async (signal?: AbortSignal) => {
    setConnecting(true); setConnectionError('');
    try { const identity = await request<Me>('/api/v1/me', { signal }); if (!signal?.aborted) { setCsrf(identity.csrf_token); setMe(identity); setVersion(value => value + 1); } }
    catch (reason) {
      if (!signal?.aborted) {
        setMe(null);
        if (oidc || !(reason instanceof ApiError && reason.status === 401)) setConnectionError(messageOf(reason));
      }
    }
    finally { if (!signal?.aborted) setConnecting(false); }
  }, [oidc]);
  useEffect(() => { const controller = new AbortController(); void connect(controller.signal); return () => controller.abort(); }, [connect]);
  const dashboard = useData<Dashboard>(me ? '/api/v1/dashboard' : null, version, unauthorized);
  const canLeaveNote = () => !noteDirty || window.confirm('研究笔记有未保存的更改。离开此页？');
  const navigate = (next: View) => {
    if (next !== view && !canLeaveNote()) return;
    updateStockLocation(next === 'stock' ? stockCode : '', stockRunId);
    setView(next);
    setNavOpen(false);
  };
  const onStock = (code: string, runId = '') => {
    if (code !== stockCode && !canLeaveNote()) return;
    setStockSelection({ code, runId });
    updateStockLocation(code, runId);
    setView('stock');
    setNavOpen(false);
  };
  const loginHref = view === 'stock' && stockCode
    ? `/oauth2/start?${new URLSearchParams({ rd: window.location.pathname + window.location.search })}`
    : '/oauth2/start';
  const owner = me?.display_name?.trim() || '个人研究者';
  function login(event: FormEvent) { event.preventDefault(); setSessionToken(token); setToken(''); void connect(); }
  return <div className="app-shell"><aside className={`sidebar ${navOpen ? 'is-open' : ''}`}><a className="brand" href="#" onClick={event => { event.preventDefault(); navigate('today'); }}><span className="brand-mark"><Activity size={23} strokeWidth={1.8} /></span><span><strong>观市</strong><small>MARKET OBSERVATORY</small></span></a><div className="workspace-label">个人研究工作台 <span>CN / A</span></div><nav aria-label="工作台导航">{navigation.map(item => <button key={item.id} className={view === item.id ? 'active' : ''} onClick={() => navigate(item.id)}><item.icon size={18} strokeWidth={1.7} /><span>{item.title}</span><small>{item.index}</small></button>)}</nav><div className="sidebar-note"><span className="eyebrow">DISCIPLINE OVER NOISE</span><p>记录事实。<br />保留未知。<br />持续观察。</p><span>规则筛选 / 证据核查 / 独立评估</span></div>
    <div className="sidebar-bottom">
      <div className="avatar">{me ? '研' : '访'}</div>
      <div><strong>{me ? owner : '等待连接'}</strong><span>{me ? '个人研究空间' : '连接后读取你的数据'}</span></div>
      {me && (oidc
        ? <a className="icon-button" href="/oauth2/sign_out" aria-label="退出登录"><LogOut size={15} /></a>
        : <button className="icon-button" aria-label="断开连接" onClick={() => { if (!canLeaveNote()) return; clearSession(); setMe(null); setConnectionError(''); }}><LogOut size={15} /></button>)}
    </div></aside>
    <div className="main-shell"><header className="topbar"><div><button className="icon-button mobile-menu" aria-label="展开导航" onClick={() => setNavOpen(value => !value)}><PanelLeftClose size={19} /></button><span className="breadcrumb">研究工作台 <ChevronRight size={13} /> <b>{navigation.find(item => item.id === view)?.title}</b></span></div><div className="topbar-right"><span className="market-status"><span className="status-dot" /> 日线研究 <i /> 北京时间</span><button className="secondary compact" disabled={!me} onClick={() => setImportOpen(true)}><Upload size={15} />导入数据</button></div></header>
    <main>{connecting ? <Busy /> : !me ? <div className="connection-page">
      <div className="connection-brand"><Activity size={36} strokeWidth={1.4} /></div>
      <span className="eyebrow">YOUR PRIVATE OBSERVATORY</span>
      <h1>连接你的研究空间</h1>
      {oidc ? <>
        <p>使用 Casdoor 账号访问你的股票研究工作台。</p>
        <a className="primary" href={loginHref}>重新登录 <ArrowRight size={17} /></a>
      </> : <>
        <p>使用已配置的访问令牌，读取候选、数据与研究记录。</p>
        <form className="connection-form" onSubmit={login}>
          <label htmlFor="access-token">访问令牌</label>
          <input id="access-token" type="password" autoComplete="off" spellCheck={false} value={token} onChange={event => setToken(event.target.value)} placeholder="输入服务已配置的访问令牌" required />
          <button className="primary" disabled={!token.trim()}>连接工作台 <ArrowRight size={17} /></button>
        </form>
      </>}
      {connectionError && <ErrorBox error={connectionError} retry={() => void connect()} />}
      {!oidc && <p className="connection-note"><ShieldCheck size={14} />令牌只保留在当前页面内存，刷新后需要重新输入。</p>}
    </div> : <>
      {dashboard.error && <ErrorBox error={dashboard.error} retry={dashboard.retry} />}
      {view === 'today' && (dashboard.loading ? <Busy /> : dashboard.data ? <Today dashboard={dashboard.data} onImport={() => setImportOpen(true)} onView={navigate} onStock={onStock} /> : null)}
      {view === 'pools' && <Pools version={version} unauthorized={unauthorized} onStock={onStock} coverage={dashboard.data?.coverage} />}
      {view === 'stock' && <Stock key={stockCode} code={stockCode} onCode={onStock} version={version} unauthorized={unauthorized} runId={stockRunId} latestRunId={text(dashboard.data?.last_successful_run?.id, '')} onNoteDirtyChange={setNoteDirty} />}
      {view === 'evaluation' && <Evaluations version={version} unauthorized={unauthorized} onStock={onStock} />}
      {view === 'settings' && dashboard.data && <Settings version={version} unauthorized={unauthorized} dashboard={dashboard.data} onImport={() => setImportOpen(true)} />}
      <footer><span>观市 <i>·</i> 把判断建立在可追查的证据之上</span><span>研究工具 · 初始规则尚未验证</span></footer>
    </>}</main></div>{importOpen && me && <ImportDialog onClose={() => setImportOpen(false)} onComplete={() => setVersion(value => value + 1)} unauthorized={unauthorized} />}</div>;
}
