# A 股数据来源、权限与费用

2026-11-26 核对公开接口文档、SDK 发布信息和本地采集记录。以下频次中的「本地」指工作台配置，「供应商」指接口文档列出的权限。样本的来源时点和完整性见采集与特征合同。 [数据来源与合同](DATA_SOURCES.md)

## 已接入的免费采集

| 接口 | 字段与单位 | 频次和缓存 |
| --- | --- | --- |
| AKShare `stock_info_a_code_name` | 沪深代码和名称。资格、板块、行业和上市状态保留为未知。 | 每次探测一次。原始 SDK 行、版本和抓取时间按摘要保存。用于当前代码参考。 |
| AKShare `stock_zh_a_hist_em` 或 `stock_zh_a_hist` | 东方财富未复权 OHLC 为元/股，成交额为元，成交量由手转换为股。 | 本地每次探测最多 5 只，每只取指定日期区间。遇限流立即记录失败。上线前仍需确认供应商配额、可存储范围和授权。 |
| AKShare `calendar_trade_date_hist_sina` 或 `tool_trade_date_hist_sina` | 新浪交易日日期，转换为有序 ISO 日期列表。 | 每次探测一次，保存实际覆盖起止。确认沪深交易所公告后再把日历用作正式调度输入。 |

三类接口本地试用均无数据采购费用。适配器的普通失败默认 15 秒超时、额外重试 1 次，内容寻址的证据供离线核对。AKShare 1.20.70 软件包采用 MIT，市场接口的数据访问、留存及转发条件需要按东方财富及新浪等实际来源确认。 [AKShare 版本与许可证](https://pypi.org/project/akshare/1.20.70/) · [AKShare 代码许可证](https://github.com/akfamily/akshare/blob/main/LICENSE)

## 原始证据与可选补充源

| 来源 | 字段与单位 | 覆盖、频次和缓存 | 来源文档 |
| --- | --- | --- | --- |
| 巨潮资讯发行人报告与交易所公告 | 公告标识、披露日期、报告期间、表内金额和单位、除权日、每股派息与送转比例，以及停复牌和退市日期。 | 现有样本保留原始 PDF 或 JSON 字节、抓取时间和 SHA-256。公告日期按来源精度保存。全市场抓取频次、许可及存储条件待确认。 | [巨潮资讯](https://www.cninfo.com.cn/) · [上交所上市公司公告](https://www.sse.com.cn/disclosure/listedinfo/announcement/) |
| Tushare Pro 日线与交易日历 | `daily` 提供未复权 OHLC、成交量（手）、成交额（千元）。`trade_cal` 按交易所提供日期和开闭市。 | 日线文档列 120 积分试用、50 次/分钟，单次最多 6,000 条。日历文档列 2,000 积分。试用仅覆盖未复权日线。以接口、交易所、代码和日期区间保存版本化缓存。 | [日线](https://tushare.pro/document/2?doc_id=27) · [日历](https://tushare.pro/document/2?doc_id=26) |
| Tushare Pro 历史资格 | `stock_basic` 提供代码、市场类型、上市和退市日期。`namechange` 提供历史名称区间。以 `suspend_d` 的日期、停复牌标志和时段核对缺口。 | 股票基本资料文档列 2,000 积分、50 次/分钟、6,000 行/次。停复牌文档列 2,000 积分、5,000 行/次。缓存日期区间及公告版本，ST 和退市有效时间回查原始公告。 | [基本资料](https://tushare.pro/document/2?doc_id=25) · [曾用名](https://tushare.pro/document/2?doc_id=100) · [停复牌](https://tushare.pro/document/2?doc_id=214) |
| Tushare Pro 行业成员 | `index_member_all` 提供申万分级行业、成分和成员起止日期。 | 文档列 2,000 积分、2,000 行/次。缓存分类版本和成员变动，核对沪深目标历史区间与首次可见日期。 | [申万行业成员](https://tushare.pro/document/2?doc_id=335) |
| Tushare Pro 财务、市值 | `income`、`cashflow`、`balancesheet` 提供相关报表字段及公告日期。用 `daily_basic.total_mv` 的万元单位换算市值，归母 TTM 盈利由工作台计算。 | 文档列至少 2,000 积分。缓存公告版本及查询时点，并用发行人原件检查修订史和会计口径。 `daily_basic` 文档列 6,000 行/次。 | [利润表](https://tushare.pro/document/2?doc_id=33) · [现金流量表](https://tushare.pro/document/2?doc_id=44) · [资产负债表](https://tushare.pro/document/2?doc_id=36) · [每日指标](https://tushare.pro/document/2?doc_id=32) |
| Tushare Pro 公司行动 | `dividend` 提供含税每股派息、送股转增和除权日期。`adj_factor` 可作数据核对。 | 文档列至少 2,000 积分。分红文档列每日 20:00–21:00 更新、2,000 行/次。保留日期、动作和实施公告标识，20:30 调度按实际更新和完整性判断是否延迟。 | [分红送股](https://tushare.pro/document/2?doc_id=103) · [复权因子](https://tushare.pro/document/2?doc_id=28) |

Tushare 1.4.29 SDK 在 PyPI 标注 BSD。Pro 市场数据按账号和接口授权。公开权限表列 120 积分档 0 元、2,000 档 200 元、5,000 档 500 元，具体积分、频次、额度、有效期和数据使用范围以实际服务条款及账号报价为准。两类文档频次有差异时按实际账号、具体接口与通用表中的最低额度执行。账本在实际支出月份计费，数据和模型合计使用每月 300 元额度。本次仅核对文档与既有公开样本。 [Tushare SDK](https://pypi.org/project/tushare/1.4.29/) · [Pro 权限](https://tushare.pro/document/1?doc_id=108) · [积分与频次表](https://tushare.pro/document/1?doc_id=290)
