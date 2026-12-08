# 观市：A 股收盘后研究工作台

面向个人的沪深主板选股研究工具。B 池观察基本面约束的中期趋势，C 池观察质量与合理估值；两池独立评分，记录持续候选、重要变化及 20/60、120/250 个交易日的信号参考表现。

当前已有可运行 Web 工作台、持久导入与队列、JSON/Parquet 快照、DuckDB 查询、候选生命周期、信号观察和费用预留。五个页面为今日变化、完整候选池、个股证据、信号评估、规则与数据。摘要最多突出五只股票，完整事件和退出记录仍可查看。

在「规则与数据」保存候选配置，选择起始快照和可选的结束快照，并填写互不重叠的选型区间和验证区间。选择结束快照时，服务器按交易日重放两份快照之间的完整区段，以各日的冻结输入计算新入池信号。结果记录所用快照摘要、缺少的日期、来源核验记录，以及 B/C 固定期限的信号和基准覆盖。未成熟的信号继续计入统计。通过检查后由用户显式采用。运行在进入队列时冻结配置版本和摘要。 [版本化合同与前瞻验证](docs/CONTRACTS.md)

历史事件和信号评估可以打开入池时的个股证据。来源记录包含已声明的元数据和通过摘要校验的可用内容，公开时间与抓取时间分开显示。

**数据状态：** 免费来源有限实测已取得股票名单和交易日历，日线遇到上游限流；历史资格、原始财报更正史和总回报序列尚未完整核验。采集器默认只生成可得性报告。工作台可导入自行核验的数据，格式检查和合成测试不等于来源真实性验证。规则仍是未验证研究假设。

## 启动

从应用仓库 `panghu_agent` 根目录执行。完整环境和令牌配置见 [部署说明](deploy/README.md)：

```powershell
python -m venv .venv-stock
.\.venv-stock\Scripts\python.exe -m pip install -r stock_workbench/requirements-server.txt
npm.cmd --prefix stock_workbench/web ci
npm.cmd --prefix stock_workbench/web run build
```

配置 `STOCK_AUTH_MODE=local`、工作区 `STOCK_DATA_ROOT`、精确回环地址 `STOCK_ALLOWED_ORIGINS=http://127.0.0.1:8788`，并从自己的秘密存储注入至少 32 字符的 `STOCK_LOCAL_TOKEN` 与 `STOCK_CSRF_SECRET`，然后运行：

```powershell
.\.venv-stock\Scripts\python.exe -m stock_workbench serve --init
```

打开 `http://127.0.0.1:8788`，使用自己配置的访问令牌连接。浏览器只在当前页面内存保存令牌。SQLite 仅用于单进程本地工作区；生产配置要求 PostgreSQL 与 OIDC，不提供无凭证绕过模式。

## 数据与命令

```powershell
python -m stock_workbench validate-snapshot features.json
python -m stock_workbench screen features.json --output new-result.json
python -m stock_workbench build-features raw-bundle.json --snapshot-id owned-1 --as-of 2026-11-26T20:30:00+08:00 --trade-date 2026-11-26 --output new-features.json
python -m stock_workbench rules
```

离线规则只需 Python 3.11+ 标准库；服务依赖见 `requirements-server.txt`。免费采集另需已验证的 `akshare==1.20.70`：

```powershell
python -m stock_workbench collect --codes 600519.SH --start 2026-11-01 --end 2026-11-25 --evidence-dir local-evidence --output new-source-report.json
```

采集最多采样五只，硬超时、有界重试；限流不自动重试或换接口。证据不可变，导出不覆盖旧文件。不会采购权限、调用模型或把原始日线冒充总回报。原始 bundle、单位、窗口、时点和财务期间规则见 [数据来源与合同](docs/DATA_SOURCES.md)；特征结构见 `schemas/feature-snapshot.schema.json`。

## 存储和执行边界

业务状态通过 SQLAlchemy 保存；Parquet 经 DuckDB 读取后与原始快照比对。队列、episode 与事件持久化；同日更正从日初基线重算，避免重复计数。已知价格不静默覆盖，补齐缺失价格保留版本。

固定期限观察不因退出候选池提前结束；未成熟、缺失和不可评估样本均保留。基准成员在信号时点冻结，缺成员时不冒充完整基准。评估批次保存截止时间、版本和市场输入摘要；结果不模拟实际成交、费用或账户净值。

配置 `STOCK_SCHEDULE_INPUT`、`STOCK_SCHEDULE_CALENDAR`、`STOCK_SCHEDULE_OWNER` 后，单进程服务可按交易日历在北京时间 20:30 触发更新。采集报告标记仅供核查或资料不足时，调度记录延迟。计算失败后可在当天剩余重试窗口处理已更正的输入，按输入摘要复用已创建的运行。状态分别显示本次预期交易日和最近一次正式发布的交易日。手动导入独立处理。

部分资料可从当日开始逐日积累。调度会在报告标记资料不足时保存资料原件。操作员也可使用当前工作台配置，先运行 `init-db` 迁移，再执行 `python -m stock_workbench observe-source OWNER REPORT.json --trade-date YYYY-MM-DD`。OWNER 来自登录后的 `GET /api/v1/me`。报告须包含目标交易日的日历与部分资料标志。资料页展示归档时间、来源数与当日日线数量，并提供同一账号下的报告下载。重复归档同一份资料时保留首次收录时间。

`review.py` 实现共享 Jobs 核查连接器、冻结输入、来源白名单、模糊提交查询恢复和停止证明及产物清单校验。股票核查默认关闭。启用前需要部署并注册对应的共享 Agent Worker、核定供应商的用量和费用上界，并完成股票合同验收。页面可查看已保存的核查记录。预算账本以自然月 300 元为上限，原子预留费用并保留待结算金额。

## 登记来源复核

更新已有数据库时，在使用原数据库配置的环境运行 `python -m stock_workbench init-db`。操作员复核资料后，用 `python -m stock_workbench qualification-inputs OWNER RUN_ID` 得到快照及行情输入摘要。用 `python -m stock_workbench qualify-data OWNER RUN_ID MANIFEST EVIDENCE_ROOT` 登记复核。OWNER 可在认证后的 `GET /api/v1/me` 读取。

清单使用 `stock-data-qualification.v1`，`method` 为 `manual-source-review`，并填写 `snapshot_sha256`、`market_sha256`、`dataset_start`、`dataset_end`、带时区的 `checked_at`、`checked_by` 和 `evidence`。每个材料条目包含相对资料目录的 `path`、文件 `sha256` 和 `role`。证据角色覆盖历史上市资格、财报原始版本和公司行动总回报，分别为 `historical-eligibility`、`financial-original-versions`、`corporate-actions-total-return`。登记保存操作员的复核声明及摘要，可回查材料与验证输入的关系。连续区段验证需要为区段内每份快照登记复核。

## 验证与进度

```powershell
python -m pytest tests/stock_workbench -q -p no:cacheprovider --basetemp local-test-temp
npm.cmd --prefix stock_workbench/web test
npm.cmd --prefix stock_workbench/web run build
```

Windows 临时目录不可写时，将 `TMP`/`TEMP` 指向可写工作区目录。测试使用合成逻辑样例和模拟 Agent，有限真实采集另记证据。见 [验收记录](ACCEPTANCE.md)。

OpenSpec 项目 `ec663f5a-53d3-4a0e-9037-933eb788d183`，变更 `add-a-share-stock-workbench`；平台计划在上一级仓库 `docs/stock-workbench/PLAN.md`。容器只用 `latest`，发布身份通过 labels、annotations 和 digest 记录。
