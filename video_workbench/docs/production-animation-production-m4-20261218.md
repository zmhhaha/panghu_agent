# 多 Agent 任务信封

M4.1.1 现在有一个持久化的、不可变的任务信封，供后续角色拆分、重试、统一预制和混合渲染复用。

## 信封字段

- 稳定任务 ID、运行、场景和可选镜头。
- 角色：`performance`（角色表演）、`scene_props`（场景道具）、`effects`（特效预制）、`text`（文字教学）和 `composition`（镜头合成）。
- 输入摘要、输出契约摘要和规范制作时间轴摘要。
- 美术锁引用：系列 ID 和锁清单摘要；完整锁仍由制作运行和系列美术仓库持有。
- 坐标系与视口、相机模式/投影/描述及可选相机摘要。
- 锚点、色板、遮挡规则。
- 可写文件列表（规范化的相对 POSIX 路径）。
- 依赖任务 ID。
- 预算：最大尝试次数、模型调用上限、墙钟秒数上限和成本微秒上限。

信封一经创建即不可变；同一稳定任务 ID 重复提交相同内容会返回原记录，内容变化会拒绝。任务 ID 在同一项目的同一运行内唯一。依赖必须已存在于同一运行，自依赖、重复依赖和依赖成环被拒绝。

## 依赖图

按运行读取任务图时返回：

- 任务摘要和记录 ID。
- 依赖边。
- 拓扑顺序。
- 可写文件冲突：同一路径被多个任务声明时列出任务 ID。

任务图只报告文件冲突；执行账本在领取前阻止与运行中任务共享可写文件的任务。并行上限和节点重试见下一节；隔离执行留给 M4.1.5。

## 角色拆分计划

新增角色拆分计划，把单个镜头的工作按复杂度和角色需求拆成任务信封请求：

- 复杂模式：按角色主体拆分 `performance`，并加入 `scene_props`、`effects`、`text` 任务；再创建一个 `composition` 任务依赖全部角色任务。
- 简单模式：保留单一 `composition` Agent，任务写入全部角色文件和最终模块文件。
- 自动模式：按角色单元数判断，至少 3 个单元（角色主体、场景道具、特效、文字各计 1）时拆分，否则保持单 Agent。
- 任务 ID 由稳定前缀派生；角色文件按工作区前缀分开，合成任务写最终模块文件。
- 每个任务的输入摘要绑定镜头输入、角色需求和规范时间轴摘要；合成任务的输入摘要绑定全部角色任务的输出契约摘要。
- 支持 `POST /api/projects/{project_id}/production-task-plans` 返回拆分计划；生成的 `task_requests` 可直接提交到任务信封接口。

当前拆分计划是预览，不写数据库；合成负责人的按版本合并和实际预演提交、任务派发与并行调度尚未接通。

## 任务执行账本

新增任务执行账本，记录每个任务的状态、尝试次数、当前输出摘要、累计成本、等待时间、人工返修次数和每次尝试的明细：

- 任务基础状态为 `pending`、`running`、`completed`、`failed`。
- 视图按依赖派生出 `ready`、`waiting`、`blocked` 等状态；失败任务的依赖节点显示为已阻塞，独立任务仍可运行。
- `claim` 只能领取依赖已完成的任务，受运行并行上限和任务预算中的最大尝试次数约束；与运行中任务共享可写文件时拒绝领取。
- `complete` 和 `fail` 记录本次尝试的输出摘要或错误、成本、等待时间和人工返修次数。
- `retry` 只重试失败的任务，不重置其他节点；达到最大尝试次数后拒绝重试。
- 运行视图返回就绪/等待/运行/失败/阻塞/完成任务列表、每个任务的尝试和累计统计，以及总成本、等待和人工返修统计。
- 领取、完成、失败和重试使用幂等键，重复请求返回原结果。

当前账本记录任务状态并阻止共享可写文件的并行领取，但尚未驱动实际 Agent worker、并行队列或隔离执行。

## 拆分无收益时恢复单 Agent

运行账本支持把仍处于多 Agent 模式的运行切换到单 Agent：

- 记录切换原因、操作者、切换前后状态、任务 ID、取消/运行/完成任务列表以及切换前后的统计。
- 把未完成且不在运行中的任务标记为 `cancelled`；已完成任务保持完成，运行中任务允许在切换后完成并记录结果。
- 运行模式变为 `single_agent`，之后禁止新的领取和重试。
- 原始任务信封、尝试记录和费用历史保持不变。
- 切换使用幂等键，重复请求返回同一决定。
- 运行状态视图返回最近一次切换决定。

当前只记录切换和取消状态，不会自动创建新的单 Agent 任务，也不会停止正在运行的 worker。

## 统一预制协议

资源计划节点现在可以按统一预制协议登记为不可变预制记录：

- 预制使用资源计划节点定义和输出校验；节点定义中的 placement 不进入内容身份。
- 缓存键包含节点内容定义、全部依赖预制键、身份来源和来源摘要，不包含 placement。
- 记录身份来源、来源摘要、重建条件、构建时间、合成质量和成本。
- 预制记录按缓存键去重；同一缓存键但内容或输出变化被拒绝。
- placement 单独保存为不可变合成记录；更换 placement 只新增合成记录，不重建预制。
- 合成记录按预制和 placement 去重；支持幂等键和按预制列出全部合成。

接口同时注册 `/api/...` 与 `/api/v1/...`：

```text
POST /api/projects/{project_id}/production-prefabs
GET  /api/projects/{project_id}/production-prefabs
GET  /api/production-prefabs/{prefab_id}
POST /api/projects/{project_id}/production-prefabs/{prefab_id}/compositions
GET  /api/projects/{project_id}/production-prefabs/{prefab_id}/compositions
POST /api/projects/{project_id}/production-engine-comparisons
GET  /api/projects/{project_id}/production-engine-comparisons
GET  /api/production-engine-comparisons/{comparison_id}
```

当前预制协议会按生产资源完成节点登记，但尚未按缓存键查找复用、接入实际渲染缓存或放置后的合成管线。

## 生产资源预制登记

`ProductionResourceStage` 现在可接收可选的预制存储，并在已完成资源计划的 `module_references` 阶段登记每个完成节点：

- 录音节点按 `imported` 身份和原录音摘要登记。
- 生成节点按 `generated` 身份登记。
- 依赖节点的预制缓存键递归计算，并写入当前节点的依赖映射。
- 构建时间取完成尝试的更新时间，没有尝试时取运行创建时间；成本记录尝试墙钟秒数，货币成本暂记 0。
- 合成质量暂记为 `pending`，说明只完成资源保管和基础校验，不代表表达验收。
- 登记使用运行和节点派生的稳定幂等键。
- 正式应用已把预制存储传入默认生产资源阶段。

当前在资源节点完成时查找并登记预制；命中缓存时不重复登记，但尚未在调度前采用缓存输出，也没有接入实际渲染缓存或放置后的合成管线。

## 预制缓存查找

- `ProductionPrefabStore.find` 按项目、所有者和缓存键返回规范预制或 `None`。
- `ProductionResourceStage` 在登记完成节点前先查找缓存键；命中且输出一致时跳过重复登记，命中但输出不一致时拒绝，未命中才登记。
- 资源阶段在运行中记录 `prefab_cache_plan`，包含每个节点的缓存键、命中/未命中、预制 ID 和命中/未命中计数；公开运行也暴露该计划。
- 当前只完成查找和命中报告，尚未在调度前采用命中预制、接入实际渲染缓存或放置后的合成管线。

## 引擎组合对照

新增单引擎与引擎组合的对照记录：

- 两侧共享内容、音轨、时长、美术和预算摘要。
- 单引擎侧只有一个引擎；组合侧包含 2–3 个引擎。
- 两侧分别记录输出摘要、理解测试通过数/总数、可读性测试通过数/总数、工程成本和失败列表。
- 服务端计算理解/可读性提升轴、失败回归、成本回归和推荐结果。
- `prefer_combined` 必须存在理解或可读性提升且失败数没有增加；无收益的组合选择被拒绝。
- 成本增加会被记录并推荐复核，但决策和理由仍由调用方明确记录；`keep_single` 始终可作为保留单引擎的决定。
- 对照记录按幂等键持久化。

接口同时注册 `/api/...` 与 `/api/v1/...`：

```text
POST /api/projects/{project_id}/production-engine-comparisons
GET  /api/projects/{project_id}/production-engine-comparisons
GET  /api/production-engine-comparisons/{comparison_id}
```

当前只记录对照和决定，尚未实际以同一预算运行两侧、比较真实成片或把决定接入正式引擎选择/发布。

## 能力目录准入

资源生产者目录现在可以接收额外的准入提供者：

- 每个提供者按所有者检查就绪状态，并返回资源规划目录行。
- 只有通过就绪检查、声明 `admitted=true` 且符合资源规划目录契约的行才会被提供。
- 未就绪、未准入、返回空或格式错误的提供者不进入目录；目录 ID 不一致或重复会拒绝。
- 默认应用仍只提供 Manim；Manim 的 60 帧、640×360 限额保持不变。
- 资源规划模型只能看到目录中的生产者，因此未通过就绪检查的引擎不会出现在可选能力中。

当前只扩展了目录准入机制；尚未在正式应用中加入第二个通过准入的生产者及其隔离执行运行时。

## M4 回归

新增 `tests/video_workbench/test_production_m4_regressions.py`，在契约和存储层覆盖：

- 并行任务不覆盖他人文件：两个独立任务声明同一可写文件时，运行中的任务会阻止另一个任务领取；前者完成后后者可以领取。
- 失败只重试本节点：失败任务重试不会重跑其他任务；依赖它的节点仍在等待；未申领的重试不增加尝试次数。
- 只改文案复用三维预制、改机位重建投影：另一个文案预制变化不改变三维预制的缓存键；三维预制仍只有一个；更换机位只新增合成记录，缓存键保持不变。
- 组合无收益不推广：无理解/可读性提升的组合不能选 `prefer_combined`；保留单引擎的决定被记录；有收益的组合可以选 `prefer_combined`。

`test_production_prefabs.py` 覆盖按缓存键查找；`test_production_resource_prefabs.py` 覆盖命中跳过登记、未命中登记和缓存计划。

“改机位重建投影”在这里表示为新的 placement 合成记录，不是实际三维渲染器重新投影；引擎组合对照也只记录契约和决定，不代表真实同预算成片对照。

## 接口

接口同时注册 `/api/...` 与 `/api/v1/...`：

```text
POST /api/projects/{project_id}/production-tasks
GET  /api/projects/{project_id}/production-tasks?run_id=...
GET  /api/projects/{project_id}/production-tasks/graph?run_id=...
GET  /api/production-tasks/{record_id}
POST /api/projects/{project_id}/production-task-plans
PUT  /api/projects/{project_id}/production-task-runs/{run_id}
GET  /api/projects/{project_id}/production-task-runs/{run_id}
POST /api/projects/{project_id}/production-task-runs/{run_id}/tasks/{task_id}/claim
POST /api/projects/{project_id}/production-task-runs/{run_id}/tasks/{task_id}/complete
POST /api/projects/{project_id}/production-task-runs/{run_id}/tasks/{task_id}/fail
POST /api/projects/{project_id}/production-task-runs/{run_id}/tasks/{task_id}/retry
POST /api/projects/{project_id}/production-task-runs/{run_id}/collapse
POST /api/projects/{project_id}/production-prefabs
GET  /api/projects/{project_id}/production-prefabs
GET  /api/production-prefabs/{prefab_id}
POST /api/projects/{project_id}/production-prefabs/{prefab_id}/compositions
GET  /api/projects/{project_id}/production-prefabs/{prefab_id}/compositions
```

## 限制

任务信封、拆分计划、执行账本、预制协议和引擎组合对照尚未接入实际多 Agent 派发、版本化合成与预演提交、单 Agent 的实际任务创建、预制缓存调度前采用、实际渲染缓存、第二个正式准入生产者或真实同预算引擎组合执行与发布；4.1.2b、4.1.4c2、4.1.5b、4.1.6b 及后续任务继续保持未勾选。
