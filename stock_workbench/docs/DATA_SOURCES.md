# 数据采集与原始特征合同

本模块把有限公开数据采集、原始数据验证及特征计算分开。SDK 调用成功只说明取得了数据，不代表历史资格、财报 PIT 或总回报序列已经验收。默认采集结果始终为 `report_only: true`、`ready_for_formal_screening: false`。

已接入及候选接口的字段、单位、缓存、权限和费用见 [数据来源、权限与费用](PROVIDER_MATRIX.md)。

## 免费来源适配器

`stock_workbench.providers.AKShareProvider` 按需在独立子进程中导入 AKShare。导入模块本身不要求安装 AKShare；真实 fetch 需要运行解释器已经安装它。不会创建数据账户、调用收费接口或购买权限。

| 方法 | AKShare 接口 | 标准化与真实边界 |
| --- | --- | --- |
| `fetch_universe()` | `stock_info_a_code_name` | 标准化沪深股票代码、名称与代码路由；保留 `status_known=false`。当前股票名单不证明历史主板资格、行业、上市日、ST、停牌或退市历史。北交所及不支持的代码另行记录。 |
| `fetch_daily(code, start, end)` | `stock_zh_a_hist_em(period='daily', adjust='')`；旧版回退 `stock_zh_a_hist` | 未复权 OHLC；东方财富成交额为元，成交量为手，另转换成股。`price_basis=raw-unadjusted`，不能作为 `total-return-v1`。 |
| `fetch_calendar()` | `calendar_trade_date_hist_sina`；旧版回退 `tool_trade_date_hist_sina` | 转换为唯一、排序的交易日列表；数据覆盖终点以响应实际内容为准，不自行补造未来或缺失交易日。 |

每次 SDK 调用默认硬超时 15 秒，一般失败后最多重试 1 次；可配置超时 `(0,60]` 秒、重试 `0..2` 次。真实调用使用 `subprocess.run(timeout=...)`，超时会终止该 SDK 子进程；不会仅取消等待而让挂起的网络线程继续运行。重试耗尽以明确错误返回。AKShare 的 `Push2RateLimitError` 单独记录为 `ProviderRateLimitError`，不会自动重试或切换其他接口绕过上游限流。

各 fetch 返回 `{records, source, ...}`。`source` 包含实际接口、请求接口、SDK 版本、请求参数、抓取时间、源标识、原始 SDK JSON、SHA-256、尝试次数及文档地址。AKShare 1.20.45/1.20.46 调整了上述日历与日线接口名，适配器按已知新旧名称查找并记录实际调用名称，不把两者混淆。原始内容是 **AKShare 返回 dataframe 的 JSON**，不是 HTTP 网络响应字节。接口没有提供明确发布时间时，`published_at=null`，不能把抓取时间冒充发布时间。标准化记录用抓取时间作为保守的 `available_at`。

## 有界采集和证据捕获

```python
from stock_workbench.providers import AKShareProvider, collect

report = collect(
    codes=["600519.SH"],
    start="2026-11-01",
    end="2026-11-25",
    provider=AKShareProvider(timeout=15, retries=0),
    evidence_dir="local-evidence/stock-source-probe",
    report_only=True,
)
```

`collect()` 最多允许 5 个不重复股票代码，按顺序尝试当前名单、交易日历和所选日线。上游限流立即结束本批后续请求，`errors` 分别保留触发限流和跳过请求的原因。结果提供 `bundle`、各接口条数和可得性结论。

`capture_evidence(report, directory)` 保存原始源 JSON 和内容寻址的完整报告。报告保存来源元数据和失败结果。采集器先在同目录写入暂存文件，再以文件 SHA-256 命名发布，既有同内容文件幂等复用。报告最后发布，读取方可通过 `collection-<sha256>.json` 定位完整缓存。前端通过业务层提供的证据引用访问。

使用 `collect --replay-evidence` 离线重放。将以下参数替换为实际归档文件路径，也可以直接使用工作区现存的 2026-11-26 样本。

```powershell
python -m stock_workbench collect --replay-evidence ../.runtime/stock-source-probe-20261126/collection-b3488327cc05d868268dcf715efdf02c31d4c608dc0609b12178e1e80ca1b6be.json
```

离线重放按归档的代码和日期范围运行原有标准化逻辑，校验归档和各条原始 SDK 响应的 SHA-256，并核对实际接口、请求参数及来源标识。可额外传入 `--codes`、`--start` 和 `--end` 校验请求范围。结果继承原来的抓取时间、可用时间、失败和限流记录，并附 `replay.network_requests=0`。归档上限为 128 MiB，每条 SDK 原始响应上限为 16 MiB。缓存保留历史可见性，当前批次的新鲜度仍取决于实际抓取和行情日期。

## 原始特征输入

```python
from stock_workbench.features import build_feature_snapshot

snapshot = build_feature_snapshot(
    bundle,
    snapshot_id="immutable-snapshot-id",
    as_of="2026-11-26T20:30:00+08:00",
    trade_date="2026-11-26",
)
```

`bundle` 字段：

- `calendar`：唯一、递增的 ISO 交易日字符串；必须包含 `trade_date`。测试中构造的日历不等于真实交易所日历验收。
- `universe`：旧 metadata 合同的股票身份、资格和行业字段，另须有 `available_at`、`source_id`。`status_known` 缺省为 false。若提供 `qualification_date`，它必须匹配目标交易日，否则资格仍为未知。其他预计算财务或价格特征不会从 metadata 偷渡到输出。
- `bars`：`code,date,open,close,amount,available_at,source_id,price_basis`；可有 `high,low,is_suspended,amount_unit,price_currency`。金额默认单位按输入合同为 CNY；显式支持 `CNY/yuan/base`、`CNY_10000/ten_thousand/万元`、`亿元`。未知单位拒绝，价格币种只接受 CNY。
- `financials`：可选原始报表记录列表，见下文；没有财报就保留财务特征缺失。
- `valuations`：可选 `{code,date,market_cap,amount_unit,available_at,source_id}`；仅使用目标交易日可得市值，与归母 TTM 利润计算 PE。不会把总回报调整价直接乘总股本推造市值。
- `industry_version`：来源行业分类版本；缺省 `unverified` 不代表已验证行业史。
- `sources`：可选完整来源 envelope 列表。提供后所有被引用源标识都必须存在。原始内容若带 SHA-256 就验证一致性。调整后的日线可用 `input_source_ids` 关联公司行动公告和覆盖材料，所有依赖的抓取和披露时间都受日线记录可用时点约束，并进入个股来源清单。

`trade_date` 必须等于 `as_of` 转换到 `Asia/Shanghai` 后的日期；聚合快照导入和原始特征构建使用同一规则。合法 UTC 时间按北京时间跨日后判断，不能使用较晚的资料截止时点为较早交易日生成历史信号。其他时间字段仍按实际时刻与 `as_of` 比较。

结构错误、非法数值、重复可见股票/日期、日期不属于交易日历、矛盾 OHLC、停牌与成交/资格矛盾会拒绝该 bundle。未来日线或未来可得日线被过滤，并计入 `future_records_filtered`；未来资格 metadata 整体拒绝，不代替为今天可见状态。

## 冻结的窗口和停牌口径

窗口以交易所日历为准，必须结束于 `trade_date`。60 日成交额窗口独立于价格调整口径，未知值保留 null；确认停牌且没有矛盾成交额的日子计 0。不能用更早数据补齐缺失日。

120 日价格窗口必须每个日历交易日都有显式、正值收盘价，全部声明 `price_basis=total-return-v1`。冻结的暂停策略为 `explicit-calendar-row-and-total-return-close-required.v1`：停牌也须提供显式的总回报收盘参考，不在本模块隐式前向填充。由上游完成调整及停牌参考构造，并保留相应来源。

计算为：最近 60/120 个收盘参考价的算术平均；20 日收益为最后收盘价除以倒数第 21 个收盘价减 1；120 日最大回撤为窗口中从此前运行最高收盘参考到当前收盘参考的最大跌幅，返回非负幅度。上述均为日线统计，不是实际交易收益。

原始未复权、前复权、未知或混合价格口径不会生成 `close/ma60/ma120/return20/mdd120`，而是留下 null 和具体 `feature_issues`。输出旧合同的顶层 `price_basis` 表示所需口径，另带 `expected_price_basis`、各股票 `actual_price_bases` 和完整性状态；**不能因顶层标签就声称原始源已经是总回报**。

## 原始财报输入及计算

财报记录是一个含 `source_id`、`available_at` 的对象。其 `period` 可以是 `FinancialPeriod` 对象或字段字典；也可把期间字段直接放在该对象中。JSON 字段包括：

```json
{
  "ticker": "600519.SH",
  "metric": "net_profit",
  "currency": "CNY",
  "scope": "consolidated",
  "period_start": "2025-01-01",
  "period_end": "2025-12-31",
  "disclosed_at": "2026-04-20T10:00:00+08:00",
  "value": 100,
  "unit": "base",
  "version_id": "source-original-version-id",
  "available_at": "2026-04-20T10:05:00+08:00",
  "source_id": "original-statement-evidence-id"
}
```

已知获取时间晚于截止时点的报表和未来更正都不会进入计算；同期间选取当时最新可得版本，同时保留全部原始输入及所用版本清单。当前供应商给出的最新修订值不能据此自动取得早于抓取时间的历史可得性。

`FinancialPeriod.disclosed_at` 转换到 `Asia/Shanghai` 后的日期必须严格晚于 `period_end`；只有日期的期间末不能证明当日已经结束。聚合年报的 `published_at` 使用同一边界，上海日期必须严格晚于该年度的 12 月 31 日。跨时区时间先换算后比较，既拒绝提前披露，也接受 UTC 仍为前一天但北京时间已进入下一日的有效记录。

金额指标归一到 CNY 基本单位。`weighted_average_roe` 必须明确 `scope=attributable`，单位只能为 `ratio` 或 `percent`，后者除以 100；不从数值大小猜测单位。合并现金流和利润不与归母值混用。

TTM 在最新期间为完整年度时使用该完整十二个月的值；若最新期间是本年累计，则使用“最近年度＋本年累计－上年同期累计”，缺任一组成项保留缺失，不能退回较旧年报冒充当前 TTM。利润和现金流存在不同有效 TTM 期末时不生成相互可比的这组值。

年度字段保留最近三个披露完整年度的合并利润、合并现金流及披露 ROE，零/负值不会被删掉以改善筛选结果。`total_assets` 和 `total_liabilities` 仅在期间一致、资产严格为正且负债非负时计算负债率。负债率接受所有有限非负值；超过 1 表示负债大于资产，保留原值并参与同行比较，由 C 池相对行业负债率规则决定是否排除，不截断或置为缺失。最大回撤仍限定为 `[0,1]` 的非负幅度。PE 使用独立市值和归母 TTM，不混用合并净利润。

财务归一和期间计算使用固定 Decimal 精度，输出旧合同所需有限浮点数。来源时间、单位和原始版本仍由来源证据证明；类型与摘要验证不能代替真实性核验。

## 当前可得性结论

2026-11-26 完成两次有限免费 HTTP 连通性 probe：东方财富未复权日线接口返回 HTTP 200，600519 在 2026-11-01 至 2026-11-25 返回 18 条，首条 2026-11-02 的开盘 1410、收盘 1439.10、成交额 11849258015 元；新浪交易日历压缩内容返回 HTTP 200。测试包含该日线字段形状和单位映射。此次原始连通性 probe 仅输出工具摘要，未将 HTTP 响应保存为可发布历史证据。

同日使用任务虚拟环境内 AKShare 1.20.70、每接口 20 秒且不自动重试进行一次股票范围为 `600519.SH` 的 SDK 采集。取得 5,224 只当前沪深代码和 8,797 个交易日，日历终点为 2026-12-31；日线 SDK 调用失败，随后一次有界诊断确认 `akshare.utils.http.Push2RateLimitError`，此后停止追加请求。当前名单和日历的原始 SDK JSON、SHA-256、抓取时间及完整失败报告已保存到平台工作区 `.runtime/stock-source-probe-20261126/` 的内容寻址文件，未覆盖之前的失败报告。早先直接 HTTP 连通成功不能替代当前 SDK 失败状态。

任务虚拟环境已验证 DuckDB 1.5.0、AKShare 1.20.70、psycopg/psycopg-binary 3.3.2 可导入；依赖来自 PyPI wheel 并核验下载 SHA-256，仅安装在 `.runtime/stock-workbench-venv/`，没有修改全局 Python。Windows 本机默认临时目录不适用于该虚拟环境时，验证命令将 `TMP/TEMP` 指向工作区内专用临时目录。

这次 SDK 探测的状态是 `all_requested_calls_succeeded=false`、`ready_for_formal_screening=false`。下文的原始材料抽查另行覆盖财报版本、公司行动及部分历史资格。

输出会保留 `raw_source_verified=false`，并明确验证范围是已声明原始记录的期间、时间和算术。`source_evidence`、`raw_input_evidence`、每股票窗口日期及 financial version 清单可用于下一步人工/数据合同验收。

## 贵州茅台原始报表抽查

2026-11-26 从巨潮资讯取得 `600519.SH` 的五份发行人原始定期报告和对应披露目录。工作区 `.runtime/stock-workbench-20261126/primary-disclosure-600519/` 保存字节原件、抓取时间、SHA-256、目录查询和本地复核结果。目录只提供公告日期，本次按上海时区当日末保守模拟披露时点，实际抓取时点单独保留。财报计算使用已抓取的样本，按历史公告日期切换版本的检查单独验证披露顺序。

| 原始报告 | 披露日期 | 复核页码（PDF 页码） | 来源 |
| --- | --- | --- | --- |
| 2022 年年报 | 2023-03-31 | 5、59、62 | [巨潮资讯](https://static.cninfo.com.cn/finalpage/2023-03-31/1216281757.PDF) |
| 2023 年年报 | 2024-04-03 | 5、64、67 | [巨潮资讯](https://static.cninfo.com.cn/finalpage/2024-04-03/1219506510.PDF) |
| 2024 年年报 | 2025-04-03 | 5、64、67 | [巨潮资讯](https://static.cninfo.com.cn/finalpage/2025-04-03/1222993920.PDF) |
| 2024 年一季报 | 2024-04-27 | 1、9、11 | [巨潮资讯](https://static.cninfo.com.cn/finalpage/2024-04-27/1219875828.PDF) |
| 2025 年一季报 | 2025-04-30 | 1、6、7、9、10 | [巨潮资讯](https://static.cninfo.com.cn/finalpage/2025-04-30/1223413786.PDF) |

2023 年年报因会计准则变更追溯调整 2022 年比较数据。2022 年合并净利润原值为 65,375,136,766.75 元，调整后为 65,376,039,957.88 元。计算分别选取调整披露前后的对应版本，保留独立的公告标识。2022—2024 年各年合并净利润和经营现金流均为正，同口径合计现金转换率为 0.842930。加权平均归母 ROE 的三年数值为 30.26%、34.19%、36.02%。

以 2025 年一季度为最新样本，使用 2024 全年加 2025 一季度减 2024 一季度，核对合并净利润 TTM 为 92,227,016,710.77 元，合并经营现金流 TTM 为 92,085,465,399.72 元，归母净利润 TTM 为 89,010,358,286.23 元。该季负债总额除以资产总额得到 14.143018%。移除上年同期经营现金流后，结果保留 `ttm_operating_cashflow_missing`。

上交所日线原始响应提供了 50 个交易日的样本。2025-03-31 收盘价为 1,561.00 元，乘以 2025 年一季报第 7 页列示的 1,256,197,800 股，得到期末市值 1,960,924,765,800 元。以该市值和上述归母净利润事后复算的市盈率为 22.030299 倍。一季报于 2025-04-30 披露，这个复核值只用于检验口径，正式历史信号仍要求当时已披露的盈利数。这些日线也尚待核验公司行动和总回报口径。[上交所日线](https://yunhq.sse.com.cn:32042/v1/sh1/dayk/600519?select=date,open,high,low,close,volume,amount&begin=-410&end=-360)

## 送转和现金分红的总回报价格

`build-total-return` 读取单只股票的 JSON。`calendar` 为完整交易日序列，`bars` 为同序未复权 K 线，每条含代码、日期、`price_basis=raw-unadjusted`、已知停牌状态、OHLC、`source_id` 和 `available_at`。`actions` 列出窗口内有效的除权除息日，每日一条，使用 `kind=split-or-distribution`、`code`、`ex_date`、`share_multiplier`、`cash_per_old_share`、`source_id`、`announced_at` 和 `available_at`。`coverage` 声明公司行动核查所及 `code`、`start`、`end`、`complete`、`source_id` 和 `available_at`。无公司行动的区间也需要有覆盖依据。

下面以工作区保存的 2015 年送股样本为例，从应用仓库运行。导出的 JSON 可在工作台导入行情。将导出的 `bars` 和匹配的 `calendar` 与身份、原始财务数据及来源材料组合，可供 `build-features` 使用。增量导入保留原序列的归一化起点，仅追加新交易日。

```powershell
python -m stock_workbench build-total-return ../.runtime/stock-workbench-corporate-actions/2015-scrip-cash-input.json --as-of 2026-11-26T15:10:00+08:00 --output adjusted-prices.json
```

总回报使用除权除息日收盘价按税前金额再投资，成交额保持原单位。权益变更后的每一旧股视作 `share_multiplier + cash_per_old_share / 除权日未复权收盘价` 股。累计因子统一应用于当日开高低收。同一天开盘买入的信号以已除权开盘价为起点，开盘和后续参考值共享因子，因此不会取得前一交易日股东享有的现金或红股。统计使用日线参考价和可分割份额，覆盖延后上市的红股与当日现金再投资的估算口径。

收盘参考缺失、未核对完整区间、材料超过截止时点、权益类型无法按份额与现金表达、现金除息日停牌，均会阻止生成该窗口的总回报数据。已确认停牌且有有效收盘参考时，成交额为零，固定期限评估仍会记录停牌导致的不可评估。代码校验所声明的结构和时点，证据真实性及行动覆盖由原始材料复核。现有等权基准对成员使用同一价格口径，缺任意成员时保留分母和覆盖率。沪深 300 的同口径序列需独立核验。

| 原始披露与日线样本 | 除权除息日 | 实际每旧股权益 | 未复权收盘变动 | 持有期间总回报 |
| --- | --- | --- | ---: | ---: |
| 贵州茅台 2014 年度利润分配 | 2015-07-17 | 0.1 股红股与现金 4.374 元 | −9.2611% | +1.5513% |
| 贵州茅台 2024 年度权益分派 | 2025-06-26 | 现金 27.673 元 | −1.1046% | +0.8227% |

两次复算各使用 60 根上交所日线，分别比较除权前一日和除权日开盘进入的 20 交易日结果，均与按权益份额独立计算的结果一致。2025 年差异化分派的 27.673 元是实际派息，公告另列 27.600 元为除息参考公式经过摊薄的金额。用公告日期当日末估计发布时间，抓取时间单独记录，样本用于事后复算和口径验收。[2014 年度公告](https://static.cninfo.com.cn/finalpage/2015-07-10/1201268407.PDF) · [2024 年度公告](https://static.cninfo.com.cn/finalpage/2025-06-20/1223934491.PDF)

## 沈阳商业城历史资格抽查

`600306.SH` 于 2023-03-30 停牌一天，3 月 31 日从 `ST商城` 改为 `*ST商城`。2024 年 1 月公告撤销重整所致的一项警示，其他警示继续生效且简称保留 `*ST`。2024 年 4 月 30 日起停牌，5 月 29 日进入退市整理期，最后交易日为 6 月 19 日，6 月 26 日摘牌。[警示变更](https://static.cninfo.com.cn/finalpage/2023-03-30/1216259442.PDF) · [后续警示](https://static.cninfo.com.cn/finalpage/2024-01-13/1218869206.PDF) · [停牌](https://static.cninfo.com.cn/finalpage/2024-04-30/1219928032.PDF) · [退市决定](https://static.cninfo.com.cn/finalpage/2024-05-22/1220123087.PDF) · [摘牌](https://static.cninfo.com.cn/finalpage/2024-06-20/1220401741.PDF)

79 根上交所历史日线与已保存的交易日历相互印证。公告停牌区间内 18 个交易日均无日线，15 个退市整理交易日则都有对应记录。该抽查验证有公告依据的停牌区间和退市状态。PDF、日线和目录存于 `.runtime/stock-workbench-corporate-actions/`，`verification.json` 保存来源 SHA-256 和复算结果。[上交所历史日线](https://yunhq.sse.com.cn:32042/v1/sh1/dayk/600306?select=date,open,high,low,close,volume,amount&begin=-80&end=-1)

## P0.3 样本覆盖矩阵

| 情形 | 证据类型 | 样本与核对结果 | 待覆盖 |
| --- | --- | --- | --- |
| 普通股 | 原始公告与日线 | `600519.SH` 年报列示上交所 A 股，原始日线核对开高低收、成交量和成交额 | 该股历史行业分类和全时段资格 |
| 后来退市的股票 | 原始公告与日线 | `600306.SH` 2024-06-26 摘牌，保留停牌前日线及全部 15 个退市整理交易日 | 更广的历史上市和退市股票集合 |
| ST 状态变化 | 原始公告 | `600306.SH` 2023-03-31 从 `ST` 改为 `*ST`，2024 年 1 月撤销一项警示后其余警示仍生效 | 完整警示区间、所有变更原因及其他个股 |
| 停复牌 | 原始公告、日线和交易日历 | `600306.SH` 2024-04-30 起的 18 个交易日无日线，2024-05-29 进入退市整理交易 | 其他股票与不同停牌类型 |
| 送转或拆并股 | 原始公告与日线 | `600519.SH` 2015-07-17 每旧股送 0.1 股和 4.374 元现金，按原始日线复算总回报 | 独立的转增、拆股与并股个案 |
| 现金分红 | 原始公告与日线 | `600519.SH` 2025-06-26 实际每股税前 27.673 元，按除息日收盘价复算再投资 | 其他分派方式与指数同口径数据 |
| 财报更正 | 原始发行人报表 | `600519.SH` 2023 年报对 2022 年合并净利润追溯调整，保留了调整前后版本和披露日期 | 原始公告及后续更正的完备时间序列 |
| 上市不足一年 | 原始公告与合成规则用例 | `603072.SH` 于 2025-01-03 在上交所主板上市，至样本评估日 2025-06-26 已上市 174 天。排除规则有合成边界测试。 [首次公开发行主板上市公告书](https://static.cninfo.com.cn/finalpage/2025-01-02/1222201421.PDF) | 其他上市日期及同日完整资格输入 |
| 同行有效样本不足 | 证监会历史分类原表与合成规则用例 | 2021 年三季度分类表第 105 页的教育门类（P）共 12 家，按沪深主板代码过滤后最多 10 家。这版分类于 2021-11-10 公布，可作为次日的已公布分类样本。合成测试核验 19 与 20 只的门槛。 [证监会公告](https://www.csrc.gov.cn/csrc/c100103/c1558619/content.shtml) | 从该季度到具体交易日之间的成员变化、全量日资格及逐项指标可算性 |
| 必需字段缺失 | 真实 SDK 接口回执与合成规则用例 | 名单原始回执 5,581 行只有 `code` 和 `name` 两个字段。重放 `600519.SH` 时上市日、行业、ST 和停牌字段保持空值，两个候选池均记录 `missing` 和 `qualification_unknown`。合成用例覆盖缺财报、成交额及价格 | 其他接口及原始财报的字段覆盖 |

证据目录为 `.runtime/stock-workbench-corporate-actions/`。`listing-603072.json` 保存上市公告 PDF 与披露目录，`csrc-2021-q3-classification.json` 保存证监会原始页面、PDF 摘要和 12 个教育行业成员，`akshare-universe-missing-fields.json` 保存真实 SDK 回执摘要和字段覆盖。采用分类公告页面显示的日期，保守选取下一交易日用于样本。该分类版本的公开名单支持同行数量上限，连续历史的行业与个股资格仍需单独核验。 [筛选测试](../../tests/stock_workbench/test_screening.py) · [特征构建测试](../../tests/stock_workbench/test_features.py)

## 历史时点覆盖

| 证据区间 | 可复算或回放的内容 | 尚缺的输入 |
| --- | --- | --- |
| 贵州茅台 2023-03-31 至 2025-04-30 的五个披露日 | 根据公告日期按日末保守选择原报表及更正版本，重算样本 TTM 和年度财务指标 | 公告日内精确时刻、期间内其他报告版本及该股同日完整历史资格 |
| 沈阳商业城 2023-03-30 至 2024-06-26 已保存公告 | 核对公告所列的 ST 变更、指定停牌区间、退市整理和摘牌日期 | 全期日频行业、历史资格和其他缺少公告的日期 |
| 证监会 2021 年三季度教育门类，2021-11-10 发布 | 按已公开分类计算沪深主板同行上限 | 分组后各交易日成员及合格交易状态 |
| 香梨股份 `600506.SH`，2021-11-11 | 同日核对证监会农业分类版本、有效的风险警示、原始三季报和上交所日线。未复权行情覆盖截至该日的 60 与 120 个交易日 | 原始材料的精确盘中可见时刻、完整公司行动总回报和全量基础集合 |
| 贵州茅台与天和磁材，2026-05-21 至 2026-11-26 | 从上交所取得各 129 根日线，日期与已归档日历一致，可复算成交额窗口 | 两股完整日频资格、历史行业、财务数据和同口径总回报 |
| BaoStock 0.9.4 匿名样本 | SDK 列有日线、交易日历、证券基本资料、指定日期行业和期间利润等接口 | 匿名登录读取超时，首试代码 `10002007`，第二次在无响应时终止。接口实际历史覆盖、退市股保留情况和原始财报版本尚待实测 |
| 沪深主板两池共同历史区间 | 已核对的原件可作为后续资格与公司行动复核样本 | 目前尚无交易日同时具备全量主板身份、历史行业、风险警示、停复牌及原报表和同口径行情的完整覆盖 |

先前采集的日历与当前代码在各自原始抓取时点保留。可发布的历史校验区间需以同日材料交叉核对后另行登记。

香梨股份的发行人公告显示，2021-04-27 停牌，次日复牌并实施退市风险警示。2021-11-09 的发行人公告仍使用 `*ST香梨`，2022-05-09 的公告确认从 5 月 10 日起撤销风险警示。上交所日线证实这两次停牌无当天报盘、次日均恢复有成交的日线。2021-11-11 收盘为 11.88 元，成交额为 16,605,971 元。已公布的行业版本显示农业（A01），2021-10-26 披露的原始三季报显示年初至三季度末归母净利润为 −7,203,187.91 元，合并经营现金流为 −81,698,790.47 元。文件在后续抓取，核验报告分别保留公告日期、行情日期和实际获取时间。原件摘要及重叠时点见 `.runtime/stock-workbench-historical-pit/historical-600506-pit-verification.json`。 [实施风险警示](https://static.cninfo.com.cn/finalpage/2021-04-27/1209808179.PDF) · [同期发行人公告](https://static.cninfo.com.cn/finalpage/2021-11-09/1211530185.PDF) · [撤销风险警示](https://static.cninfo.com.cn/finalpage/2022-05-09/1213291869.PDF) · [原始三季报](https://static.cninfo.com.cn/finalpage/2021-10-26/1211371445.PDF) · [上交所行情](https://yunhq.sse.com.cn:32042/v1/sh1/dayk/600506?select=date,open,high,low,close,volume,amount&begin=-1440&end=-1100)

上交所主板 A 股名录返回 `600506` 的上市日为 2001-12-26。名单当前简称“统一股份”保留在原始回执，历史简称与风险状态依据各自公告。对仅有公开日期的材料，以下核验按下一交易日可见，原始公告日期与实际抓取时刻分别保存。 [上交所主板 A 股名录](https://www.sse.com.cn/assortment/stock/list/share/)

| 代码与区间 | 历史资格结论 | 核对材料 |
| --- | --- | --- |
| `600506` 2001-12-26 至 2002-12-25 | 按首版规则，上市不足一个自然年，可确定排除 | 上交所上市日期 |
| `600506` 2002-12-26 至 2021-04-26 | 资料不足 | 缺逐日行业、风险警示与交易状态 |
| `600506` 2021-04-27 | 公告所载的停牌日 | 发行人公告、交易日历及日线缺口 |
| `600506` 2021-04-28 至 2022-05-09 | 退市风险警示有效，可确定排除。归档日历有 247 个交易日，其中 246 个有上交所日线，2022-05-09 为公告所载的停牌日 | 实施、持续及撤销警示公告，原始日线与交易日历 |
| `600506` 2022-05-10 起 | 证实该日撤销警示，之后逐日资格资料不足 | 撤销公告与复牌日线 |
| `600306` 2024-04-30 至 2024-06-26 | 依次为停牌、退市整理、结束交易及摘牌，可确定排除 | 五份公告、15 个退市整理交易日的原始日线与交易日历 |

`.runtime/stock-workbench-historical-pit/historical-eligibility-intervals.json` 保存区间、来源摘要与可复跑脚本的核验结果。样本可核对特定日期的已公布材料及排除状态。全市场可发布区间仍为空，缺逐日主板基础集合、历史行业及警示与停复牌变更、逐截止点财报原版与更正版本。

## 2026-11-26 交易日部分数据回放

北京时间 16:40 保存上交所当日日线及两个样本各 129 个交易日的原始响应。该批实际覆盖两个样本的 60 日成交额，原始 K 线仍保持未复权，历史资格与财报保持未核实。缺资料时，特征快照的 `complete_count` 为 0。[贵州茅台日线](https://yunhq.sse.com.cn:32042/v1/sh1/dayk/600519?select=date,open,high,low,close,volume,amount&begin=-130&end=-1) · [天和磁材日线](https://yunhq.sse.com.cn:32042/v1/sh1/dayk/603072?select=date,open,high,low,close,volume,amount&begin=-130&end=-1)

在隔离的 SQLite 工作台用注入的 20:30 时钟执行调度。资料报告返回 `delayed/source_report_incomplete`，保留同日之前成功运行的手动计算记录。再次手动导入该部分数据，模拟运行中断后恢复，同一幂等键复用原运行，B、C 池共四条资格未知记录可查询，候选与事件为空。行情入口拒绝将未复权价格导入总回报，信号评估显示资料不足。来源下载能复核两份交易所响应的 SHA-256，预算实际支出和预留均为零。正式交易日验收仍需同日完整资格、财务与总回报数据，并运行一次可发布的定时批次。

`.runtime/stock-workbench-historical-pit/` 下保存 `real-day-replay.json`、`sse-recent-manifest.json`、可复跑的 `replay_current_day.py` 和 BaoStock 登录记录。BaoStock 轮子为 PyPI 的 `0.9.4` 版本，仅用于两次匿名有限探测。 [BaoStock SDK](https://pypi.org/project/baostock/0.9.4/)
