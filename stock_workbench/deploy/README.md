# 运行与部署

本目录提供容器配置和操作步骤。已通过 Compose 配置解析、本机 PostgreSQL 17.9 业务和备份恢复演练，以及 Linux ARM64 和 AMD64 的 Python wheel 校验。工作台已部署在 ARM64 Kubernetes 集群，服务地址为 `https://stock-workbench.panghuer.top`。

公网站点与 PPT、Video 共用 `https://auth.panghuer.top` 的 Casdoor 登录。每个应用使用自己的 OAuth 客户端和会话。股票工作台的登录回调为 `/oauth2/callback`，退出通过 `/oauth2/sign_out` 清除股票站点的会话。公网 VPS 的反向代理经 frp 将流量转发到集群内的股票 OAuth2 Proxy。代理将当前用户的访问令牌传给工作台，工作台验证令牌并按签发方与用户标识划分工作区。

股票站点使用 [OAuth2 Proxy 清单](k8s/oauth-proxy.yaml) 和 [应用清单](k8s/backend.yaml)。Casdoor 应用凭据通过 Vault 的 `secret/stock-workbench/oidc` 和 `oauth/stock-workbench-oidc` ExternalSecret 提供。

## 本机开发

在 `panghu_agent` 应用仓库根目录执行。Python 3.13、Node.js 22 是容器目标版本；本机运行也可按包声明使用 Python 3.11 以上。PowerShell 示例：

```powershell
python -m venv .venv-stock
.\.venv-stock\Scripts\python.exe -m pip install -r stock_workbench/requirements-server.txt
npm.cmd --prefix stock_workbench/web ci
npm.cmd --prefix stock_workbench/web run build

$env:STOCK_AUTH_MODE = 'local'
$env:STOCK_DATA_ROOT = Join-Path (Get-Location) '.stock-workbench'
$env:STOCK_ALLOWED_ORIGINS = 'http://127.0.0.1:8788'
$env:STOCK_LOCAL_TOKEN = & .\.venv-stock\Scripts\python.exe -c 'import secrets; print(secrets.token_urlsafe(48))'
$env:STOCK_CSRF_SECRET = & .\.venv-stock\Scripts\python.exe -c 'import secrets; print(secrets.token_urlsafe(48))'
.\.venv-stock\Scripts\python.exe -m stock_workbench init-db
.\.venv-stock\Scripts\python.exe -m stock_workbench serve --host 127.0.0.1 --port 8788
```

未设置 `STOCK_DATABASE_URL` 时使用数据目录内的 SQLite。若当前 shell 继承了生产的该变量，应先将它移除或改为本机独立库，避免连接错误的数据库。打开 `http://127.0.0.1:8788` 后，在令牌输入框中填入本次设置的 `STOCK_LOCAL_TOKEN`；令牌只留在页面内存。两个密钥均须至少 32 个字符，没有默认值。需要跨重启保持相同凭证时，应从自己的秘密存储重新注入同一值。

本机模式只支持回环地址和单进程。CLI 明确拒绝 `local` 搭配 `0.0.0.0`，请求也检查来源地址；不能借容器端口映射或反向代理绕过这一限制。若启动 Vite 开发服务，还需将其实际回环 origin 加入 `STOCK_ALLOWED_ORIGINS`，用英文逗号分隔。

## PostgreSQL 与 OIDC

`compose.yaml` 固定使用 OIDC 模式，包含 PostgreSQL 17、一次性迁移服务和一个应用进程。它只将应用端口映射至宿主机 `127.0.0.1:8788`，数据库不映射宿主机端口。服务顺序是：数据库健康 → `init-db` 成功退出 → 应用启动。应用命令不带 `--init`。

在 Compose 执行环境或权限受限的外部 `--env-file` 中提供下列值；不要将真实凭证写入仓库。表内 URL 是格式说明，必须换成真实配置。

| 变量 | 要求 |
| --- | --- |
| `STOCK_POSTGRES_PASSWORD` | 数据库密码，须与连接 URL 对应 |
| `STOCK_POSTGRES_DB`、`STOCK_POSTGRES_USER` | 可选，默认均为 `stock_workbench` |
| `STOCK_DATABASE_URL` | `postgresql+psycopg://USER:ENCODED_PASSWORD@db:5432/DATABASE`；密码的 URL 特殊字符须百分号编码 |
| `STOCK_CSRF_SECRET` | 至少 32 字符的随机秘密 |
| `STOCK_ALLOWED_ORIGINS` | 用户访问的完整 HTTPS origin，例如 `https://stocks.example.com`；无路径或尾随 `/` |
| `STOCK_OIDC_ISSUER` | 身份服务实际签发的 `iss` |
| `STOCK_OIDC_AUDIENCE` | 为该应用签发的访问令牌 audience |
| `STOCK_OIDC_JWKS_URL` | 实际 HTTPS JWKS 地址，容器须能访问 |
| `STOCK_RELEASE_REVISION` | 本次源代码 Git revision；有未提交改动时另记录补丁身份 |
| `STOCK_RELEASE_CREATED` | UTC RFC 3339 构建时间 |
| `STOCK_RELEASE_SOURCE` | 本次应用源码仓库 URL |

Compose 部署需要在宿主机前置 HTTPS 反向代理，并连接 OIDC 登录网关。业务 API 验证每个请求的 `Authorization: Bearer ...`，只接收符合 issuer、audience、有效期和必需声明的 RS256 令牌。登录网关按用户转发其访问令牌。自建入口需要为所用公网域名配置 Casdoor 回调。

代理保留公开域名的 `Host` 和浏览器真实 `Origin`，并转发 `Authorization`、`X-CSRF-Token`、`Idempotency-Key`。写请求要求精确匹配的 origin 和 `/api/v1/me` 返回的 CSRF 值。代理的请求体上限至少覆盖应用 16 MiB 上限；不缓存 `/api/` 响应。应用不信任 `X-Forwarded-*` 来确定身份；该配置也没有将数据库或应用接口直接暴露到公网。

在真实身份配置就绪后，下面是在应用仓库根目录执行的验收步骤：

```bash
docker compose -f stock_workbench/deploy/compose.yaml config --quiet
docker compose -f stock_workbench/deploy/compose.yaml build app
docker compose -f stock_workbench/deploy/compose.yaml up -d
docker compose -f stock_workbench/deploy/compose.yaml ps -a
docker compose -f stock_workbench/deploy/compose.yaml logs migrate
```

先核对迁移服务退出码为 0，再通过 HTTPS 登录检查 `/api/v1/me`、真实数据导入、运行状态和候选池。Compose 应用健康检查请求 `/readyz`，使用公开 origin 的 Host。`/readyz` 检查业务与规则表是否可访问，`/healthz` 检查进程响应。

迁移命令当前用 SQLAlchemy `create_all` 创建缺失表，可重复运行；它不是已部署 schema 的版本升级器，不会修改现有列。涉及表结构变化时先增加并验证显式迁移，再升级服务。当前队列使用单应用进程；不要通过增加副本数来扩容。

## 镜像、数据与依赖

应用镜像使用 `panghu-stock-workbench:latest`。镜像的 OCI labels 记录 Git revision、UTC 构建时间和源码仓库。`com.panghu.stock-workbench.*` 记录镜像内置默认规则、特征快照合同和核查输出合同。发布后记录 `RepoDigests` 中的注册表摘要。本机构建记录 image ID。Kubernetes 部署的 annotations 使用相同的源码、规则与合同身份，并记录实际拉取的镜像摘要。数据库内用户采用的策略版本随业务运行记录保存。

```bash
docker image inspect panghu-stock-workbench:latest --format '{{json .Config.Labels}}'
docker image inspect panghu-stock-workbench:latest --format '{{.Id}} {{json .RepoDigests}}'
```

在 ARM64 Docker 环境构建 `latest` 后，从应用仓库根目录运行 `bash stock_workbench/deploy/verify-image.sh linux/arm64`，并保存输出。脚本检查镜像平台、OCI labels 与运行时合同，使用无外部网络、临时数据目录和 UID 10001 启动应用，验证 DuckDB、PyArrow、psycopg、就绪检查、首页、合成快照导入和幂等重试。AMD64 验收传入 `linux/amd64`。仿真环境可用 `STOCK_VERIFY_TIMEOUT_SECONDS` 调整每阶段等待时间。

Dockerfile 使用 Node.js 22 构建网页，再使用 Python 3.13 slim 运行服务，运行 UID/GID 为 `10001:10001`。PostgreSQL 业务状态保存到 `postgres-data`，不可变来源快照和 Parquet 保存到 `stock-data`。两类数据需要成套备份和恢复；更新时不要删除这些卷。若改用宿主机 bind mount，应事先为该 UID/GID 创建可写目录。

构建 context 是 `panghu_agent` 根目录。`stock_workbench/Dockerfile.dockerignore` 是本 Dockerfile 实际采用的专用白名单；`stock_workbench/.dockerignore` 是内容相同的参考副本，嵌套 `.dockerignore` 本身不会覆盖根 context 规则。依赖目录、运行数据、凭证和本机静态产物不进入构建 context，网页产物在构建阶段生成。

`requirements-server.txt` 是本机安装和生成容器锁文件的直接依赖清单。容器从 `requirements-server-linux-py313.lock.txt` 安装固定版本的直接与传递依赖，pip 只接受与锁文件 SHA-256 匹配的预构建 wheel。锁文件覆盖 Debian Bookworm（glibc 2.36）上的 CPython 3.13 ARM64 和 AMD64。前端按 `package-lock.json` 安装，其中包含 Linux ARM64 的 esbuild 和 Rollup 包。可选采集依赖 `akshare` 可按需要另装已核验版本 `1.20.70`。

更新镜像依赖时，在应用仓库根目录运行以下命令，生成并比较两个目标的锁文件。当前两个平台的 27 项依赖和哈希一致。更新后可用 `uv pip install --require-hashes --only-binary ':all:' --python-version 3.13 --python-platform <目标> --target <临时目录> -r <锁文件>` 验证每个目标的 wheel。

```bash
uv pip compile stock_workbench/requirements-server.txt --python-version 3.13 \
  --python-platform aarch64-manylinux_2_36 --only-binary ':all:' \
  --default-index https://pypi.org/simple --generate-hashes --no-header --no-annotate \
  -o stock_workbench/requirements-server-linux-py313.lock.txt
uv pip compile stock_workbench/requirements-server.txt --python-version 3.13 \
  --python-platform x86_64-manylinux_2_36 --only-binary ':all:' \
  --default-index https://pypi.org/simple --generate-hashes --no-header --no-annotate \
  -c stock_workbench/requirements-server-linux-py313.lock.txt -o /tmp/requirements-server-amd64.lock.txt
diff -u stock_workbench/requirements-server-linux-py313.lock.txt /tmp/requirements-server-amd64.lock.txt
```

股票核查复用共享 Agent Jobs API。应用镜像包含客户端和协议模块。启用股票核查需要单独部署共享 Pi Worker 并注册股票执行合同。验收使用已发布的目录、资源摘要和执行绑定。股票 Worker 合同规定每次执行最多四次模型请求。

上线前需在共享环境验收这套绑定和单股任务、确认供应商强制执行的输入与输出 token 上界和实际报价，并核对应用原子预留记录。真实核查尚未验收，工作台显示未配置。[报价与费用证据](../docs/PRICING.md)

应用的 `create_app` 支持注入 `scheduled_review(owner, run_id, stop_requested)`。定时筛选成功后，独立线程调用该函数，工作台可以继续发布筛选结果。部署方通过此函数将完整的 `pricing_quote` 和执行绑定传给 `APIReviewConnector.submit_daily`，并为连接器配置同一个共享模型策略。正式启动入口默认关闭核查。模拟验收覆盖五只股票上限、同股 B/C 证据共用、退出与资料缺失处理、费用暂停和服务不可用。当天修订保留旧核查记录，同一股票当天只取得一份自动核查任务。每日摘要和全量变化仍可查看。

### 股票核查的部署验收

从可访问 Agent 控制面的应用仓库检出目录运行以下只读命令。通过进程环境注入 `STOCK_REVIEW_AGENT_URL` 和专用调用方的 `STOCK_REVIEW_AGENT_TOKEN`，并配置同一工作台数据库与数据目录。使用独立测试账户，选一只已有冻结研究快照的股票。传入发布目录原件及部署记录中的 SHA-256。

```powershell
python -m stock_workbench.review_acceptance --catalog published-catalog.json --catalog-sha256 CATALOG_SHA256 --owner OWNER --output preflight.json preflight --run-id RUN_ID --code 600000.SH --profile-revision 1 --gateway-limits limits.json --pricing-quote quote.json --rate-source quote-source.pdf
python -m stock_workbench.review_acceptance --catalog published-catalog.json --catalog-sha256 CATALOG_SHA256 --owner OWNER --output acceptance-evidence.json verify --preflight preflight.json --idempotency-key REVIEW_KEY
```

美元报价额外提供 `--fx-source`。部署负责人在 `limits.json` 登记已经核对的运行约束，包括 `schema_version` 为 `stock-review-gateway-limits.v1`、`binding_sha256`、`model_policy_sha256`、`enforced` 为 `true`、每次调用的 `max_input_tokens`、`max_output_tokens`，以及 `max_requests`。验收报告记录这份约束文件的摘要。实际输入 token 上限由部署负责人从网关配置和执行证据确认。

完成预检后，通过已配置的工作台连接器提交一项获得授权的核查，再调用 `verify`。验证会检查发生顺序、发布绑定、冻结输入的远端副本、预算编号、停止证明和产物字节摘要，并比较预检时保存的规则结果、候选状态和事件摘要。两个命令只读取工作台数据库及 Agent GET 接口，验收报告不会包含输入、提示、产物正文或令牌。

股票核查在已部署应用中默认关闭。上线验收需使用可访问 Agent 控制面的环境，并核定网关实际执行的输入与输出 token 上限。

## 定时更新

自动更新默认关闭。服务操作方可注入以下三个配置，随后重启单进程应用：

- `STOCK_SCHEDULE_CALENDAR`：容器或本机可读的交易所日历 JSON 文件，内容为严格递增且无重复的 ISO 日期数组。不能用工作日猜测节假日。
- `STOCK_SCHEDULE_INPUT`：受信任操作方维护的原始 bundle JSON 文件，结构见 `docs/DATA_SOURCES.md`。此路径从部署环境配置，生产挂载为只读。定时批次上限为 256 MiB，浏览器导入和资料归档各自的上限为 16 MiB。
- `STOCK_SCHEDULE_OWNER`：目标用户 `/api/v1/me` 返回的内部 owner 标识，仅由受信任部署配置注入。不能用共享身份替代不同用户。

在 Compose 中可通过同目录的覆盖配置给 `app` 增加只读资料目录和上述变量。将宿主机目录和 owner 从部署环境注入。

```yaml
services:
  app:
    environment:
      STOCK_SCHEDULE_CALENDAR: /run/stock-input/calendar.json
      STOCK_SCHEDULE_INPUT: /run/stock-input/bundle.json
      STOCK_SCHEDULE_OWNER: ${STOCK_SCHEDULE_OWNER:?Set the workspace owner}
    volumes:
      - ${STOCK_SCHEDULE_FILES:?Set the host input directory}:/run/stock-input:ro
```

队列会在交易日北京时间 20:30 后检查当前资料，失败后每隔 20 分钟重试，总计最多三次，23:00 后停止新尝试。缺少当日完整证据时只记录延迟，不把昨日数据标为今日结果；手动队列继续工作。相同资料的模糊入队通过持久幂等键恢复，程序重启不会重复计算同一逻辑运行。配置此功能不等于免费源已经满足全部数据合同。

本地容量实测用合成资料覆盖 3,194 只股票和 383,280 根日线。约 166 MiB 的输入完成了调度、Parquet 持久化和筛选，耗时 180 秒，进程峰值工作集约 1.9 GiB。实际部署需根据批次大小和目标节点重新测量内存与运行时间。

通过 `/api/v1/status` 检查 `schedule`、`schedule_state`、上次成功日期和资料覆盖。`/readyz` 检查数据库表是否可访问，`/healthz` 仅检查进程。已发布快照、规则结果与 AI 核查分别有独立状态。

## 备份、恢复和回滚

生产备份与恢复在维护窗口执行。本机使用独立 PostgreSQL 17.9 数据库与合成数据演练，验证两次 `init-db` 可重复执行、初始化前后就绪状态、幂等导入、跨连接并发预算预留，以及将 `pg_dump -Fc` 与快照文件归档恢复到独立数据库和目录。恢复后核对了快照摘要、Parquet 读取、候选记录、采用版本和在途金额。

1. 停止 `app`，确认单进程队列退出后再备份，避免数据库清单与文件批次跨时点。
2. 对 `db` 执行 `pg_dump -Fc`，输出保存到维护方的受限备份目录；同时对命名卷 `stock-data` 做完整快照。记录应用 image digest、源码身份、规则版本、OpenSpec revision 和两份备份摘要。
3. 恢复时先准备独立数据库和独立数据卷，用 `pg_restore` 恢复业务库，再恢复对应的文件批次，核对 UID/GID 10001 的权限。不要把不同备份批次的数据库和文件混用。
4. 用记录的原镜像 digest 启动一个应用进程，检查 `/readyz`、快照摘要、候选历史和预算在途预留，再恢复调度。旧镜像是否支持恢复后的 schema 须先验证。
5. 应用发布仍使用 `latest`；回滚选择已记录 digest，不用覆写候选、价格或财报历史来恢复状态。`create_all` 不执行降级迁移，也不能代替数据库恢复。
