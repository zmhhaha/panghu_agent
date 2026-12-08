export type RecordData = Record<string, unknown>;
export type Pool = 'B' | 'C';
export type View = 'today' | 'pools' | 'stock' | 'evaluation' | 'settings';
export interface Me { owner: string | RecordData; display_name?: string; csrf_token: string; auth_mode: string }
export interface Candidate extends RecordData { code: string; name?: string; pool?: string; score?: number; industry?: string; status?: string; metrics?: RecordData; source_id?: string }
export interface Event extends RecordData { id?: string | number; code?: string; name?: string; pool?: string; type?: string; event_type?: string; created_at?: string; trade_date?: string }
export interface Highlight extends Event { review_status?: string }
export interface Dashboard {
  latest_run: RecordData | null; last_successful_run?: RecordData | null; coverage?: RecordData; pools: { B: Candidate[]; C: Candidate[] };
  highlights: Highlight[]; events: Event[]; data_status?: RecordData;
  budget?: { limit_cny?: number; used_cny?: number; reserved_cny?: number; remaining_cny?: number };
  agent_status?: string | RecordData;
}
export interface Bar { date: string; open: number; close: number; high: number; low: number; volume?: number }
export interface StockDetail {
  code: string;
  name?: string;
  features?: RecordData;
  run_id?: string;
  snapshot_id?: string;
  trade_date?: string;
  rule_version?: string;
  config_sha256?: string;
  sources?: unknown[];
  episodes?: RecordData[];
  events?: Event[];
  bars?: Bar[];
  reviews?: RecordData[];
}
export interface Evaluation extends RecordData { code?: string; pool?: string; status?: string; horizon?: number; horizon_days?: number }
export interface RuleCandidate extends RecordData { id: string; rule_version?: string; config?: RecordData; status?: string; validation?: RecordData; created_at?: string }
export interface Rules { current?: RecordData; config_sha256?: string; revision?: number; versions?: RuleCandidate[]; validation_status?: string; adoption_available?: boolean; [key: string]: unknown }
export const asRecord = (value: unknown): RecordData => value && typeof value === 'object' && !Array.isArray(value) ? value as RecordData : {};
export const text = (value: unknown, fallback = '—'): string => typeof value === 'string' || typeof value === 'number' ? String(value) : fallback;
export const number = (value: unknown): number | null => typeof value === 'number' && Number.isFinite(value) ? value : null;
export const count = (value: unknown): string => number(value)?.toLocaleString('zh-CN') ?? '—';
export const decimal = (value: unknown, places = 2): string => number(value)?.toFixed(places) ?? '—';
export const percent = (value: unknown): string => number(value) === null ? '—' : `${((value as number) * 100).toFixed(2)}%`;
export function dateTime(value: unknown) {
  if (typeof value !== 'string') return '未提供';
  const parsed = new Date(value);
  if (!Number.isFinite(parsed.getTime())) return value;
  return new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }).format(parsed);
}
const labels: Record<string, string> = {
  qualified: '规则符合', active: '持续观察', weak: '条件转弱', entered: '新入池', entry: '新入池', new_entry: '新入池', reentered: '再次入池',
  exited: '已退出', exit: '已退出', weakened: '条件转弱', weakening: '条件转弱', soft_failure: '条件转弱',
  missing: '资料待补', data_missing: '资料待补', suspended: '暂停观察', paused: '暂停观察', recovered: '资料恢复',
  recovery: '资料恢复', restored: '资料恢复', hard_failure: '硬条件失效', excluded: '条件不符',
  completed: '已完成', succeeded: '已完成', success: '已完成', queued: '排队中', running: '处理中', failed: '未完成',
  pending: '待处理', unavailable: '暂无资料', immature: '未到观察期', not_mature: '未到观察期', unmatured: '未到观察期',
  draft: '候选草案', validated: '已完成验证', adopted: '已采用', validating: '验证中', enabled: '已启用',
  admitted: '已受理', submitted: '已提交核查', needs_input: '资料待补', timed_out: '核查超时', quarantined: '结果待隔离检查', cancelled: '已取消',
  accepted: '核查已完成', rejected: '核查结果未通过检查', preparing: '准备核查资料',
  eligible: '等待核查', cost_unverified: '费用待核实', budget_paused: '预算不足，核查暂停',
  admission_paused: '核查暂缓', review_unavailable: '核查暂不可用', prior_revision: '前一版快照已有核查记录',
  daily_limit: '已达当日核查上限', submission_unknown: '提交状态待核实', submitting: '正在提交核查',
  unevaluable: '不可评估', not_evaluable: '不可评估', unobservable: '不可评估', mature: '已到观察期', evaluated: '已评估',
  unvalidated: '尚未验证', 'unvalidated-hypothesis': '待验证的研究假设', disabled: '尚未启用', not_configured: '尚未配置',
  unknown: '待核实', not_reviewed: '尚未核查', insufficient_evidence: '证据不足', delayed: '数据延迟', ready: '已就绪',
  awaiting_data: '等待数据', not_enabled: '尚未启用', insufficient_data: '资料不足',
  source_qualification_missing: '缺少原始来源核验记录', insufficient_evaluation_data: '独立评估资料不足',
  validation_calendar_incomplete: '验证期交易日历不完整',
  validation_snapshots_missing: '验证期缺少连续交易日的快照',
  B_20_complete_observations_missing: 'B 池 20 日有效观察不足', B_60_complete_observations_missing: 'B 池 60 日有效观察不足',
  C_120_complete_observations_missing: 'C 池 120 日有效观察不足', C_250_complete_observations_missing: 'C 池 250 日有效观察不足',
  selection_validation_overlap: '选型期与验证期重叠', holdout_insufficient: '独立验证样本不足',
  horizon_not_reached: '尚未到观察期限', horizon_calendar_incomplete: '交易日历尚不足以覆盖观察期限',
  start_price_missing: '缺少起点行情', start_open_missing_or_invalid: '起点开盘价缺失或无效',
  intermediate_price_missing: '观察期间行情缺失', end_price_missing: '终点行情缺失',
  total_return_basis_unavailable: '缺少统一的含分红价格口径', suspension_state_invalid: '停牌状态无法确认',
  suspended_price_observation: '观察期包含停牌行情', intermediate_close_missing_or_invalid: '观察期间收盘价缺失或无效',
  end_close_missing_or_invalid: '终点收盘价缺失或无效', return_not_finite: '收益无法有效计算',
  qualification_unknown: '资格资料不足', industry_peers_below_20: '同行样本不足 20 只',
  outside_main_board: '不属于沪深主板', financial_industry_excluded: '金融行业不在研究范围',
  financial_industry_unknown: '是否属于金融行业尚待核实', not_available_as_of: '资料晚于本次研究截止时间',
  industry_missing: '行业分类缺失', listing_less_than_one_year: '上市未满一年',
  is_st: '特别处理股票', is_delisting: '处于退市整理期', is_delisted: '已退市',
  is_st_unknown: '特别处理状态尚待核实', is_delisting_unknown: '退市整理状态尚待核实', is_delisted_unknown: '退市状态尚待核实',
  trading_suspended: '股票停牌', suspension_status_unknown: '停牌状态尚待核实',
  amount_window_incomplete: '缺少完整 60 日成交额', amount_window_missing_or_invalid: '60 日成交额含缺失或无效值',
  amount_median_below_threshold: '成交额中位数未达门槛', close_missing: '缺少收盘价', ma60_missing: '缺少 60 日均价',
  ma120_missing: '缺少 120 日均价', ma120_invalid: '120 日均价无效', return20_missing: '缺少 20 日收益',
  mdd120_missing: '缺少 120 日最大回撤', price_or_ma_invalid: '价格或均价无效',
  return_or_drawdown_invalid: '收益或回撤超出有效范围', ma60_bias_not_finite: '均价偏离无法有效计算',
  three_consecutive_disclosed_years_required: '缺少连续三年已公开年报', annual_financials_incomplete: '年度财务指标不完整',
  cash_conversion_denominator_invalid: '现金转换率的利润基数无效', cash_conversion_not_finite: '现金转换率无法有效计算',
  pe_ttm_missing: '缺少 TTM 市盈率', debt_ratio_missing: '缺少资产负债率', debt_ratio_invalid: '资产负债率无效',
  ttm_net_profit_missing: '缺少 TTM 净利润', ttm_operating_cashflow_missing: '缺少 TTM 经营现金流',
  ttm_profit_not_positive: 'TTM 净利润不为正', ttm_cashflow_not_positive: 'TTM 经营现金流不为正',
  trend_condition_failed: '均线趋势条件不符', industry_relative_return_not_positive: '20 日表现未超过行业参照',
  annual_profit_or_cashflow_not_positive: '三年内存在利润或经营现金流不为正', roe_percentile_below_0_60: 'ROE 行业分位未达门槛',
  cash_conversion_below_0_8: '三年现金转换率低于 0.8', pe_above_positive_industry_median_or_invalid: '市盈率无效或高于行业正值中位数',
  debt_above_industry_median: '资产负债率高于行业中位数', entry_date_missing_from_calendar: '交易日历未包含信号日',
};
export const statusLabel = (value: unknown, fallback = '待核实') => typeof value === 'string' ? labels[value] ?? value : fallback;
export const eventKind = (event: Event) => event.type ?? event.event_type ?? text(event.kind ?? asRecord(Array.isArray(event.events) ? event.events[0] : null).type, 'unknown');
export const sourceNames = (value: unknown): string => Array.isArray(value) ? value.filter(item => typeof item === 'string').join('、') || '来源待补' : text(value, '来源待补');
export function distinctHighlights(events: Highlight[]): Highlight[] {
  const seen = new Set<string>();
  return events.filter(event => {
    const key = event.code ?? String(event.id ?? JSON.stringify(event));
    if (seen.has(key)) return false;
    seen.add(key); return true;
  }).slice(0, 5);
}
export function safeUrl(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined;
  try { const url = new URL(value); return ['https:', 'http:'].includes(url.protocol) ? url.href : undefined; } catch { return undefined; }
}
