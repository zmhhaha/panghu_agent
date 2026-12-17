# M1 制作流程改造实施记录（2026-12-17）

设计来源为 OpenSpec 变更 `improve-video-animation-production` 的 v0.3 `design.md`、`proposal.md`，规格与任务已写入同一变更。代码基线为 `panghu_agent 94614374b60818517d7ce9af9ba80734b528d4e2`。本记录只描述代码和本地夹具，不代表线上发布、真实模型制作或用户效果认可。

## 已实现

### 参考时长与硬时长

- `video_workbench/candidate_recording.py` 的记录结算区分 `reference` 与 `hard` 时长范围，并把范围、实际时长、偏差和判定写入 `duration_check`。单独的 `maximum` 录音策略仍是硬限制。
- `video_workbench/joint_plan_store.py` 在分镜完成、技术方案校验和显式留白采用时按同一模式判断。`reference` 模式只记录偏差，不阻止继续；`hard` 模式继续在进入画面策划前阻断。
- `video_workbench/app.py` 的需求编辑接口增加 `duration_range_mode`，项目绑定摘要包含该字段，视觉改版保留录音的既有路径不变。

### 规范制作时间轴与留白事件

- 新增 `video_workbench/production_timeline.py`：从确认录音、显式留白、词点和帧策略生成一份 `video.production-timeline.v1`，逐段记录录音秒数、留白事件、帧区间、取整余量和总帧数。
- 留白按段 ID、事件 ID 和位置（段前/段后）去重；同一事件重复登记且数值一致时只计一次，数值冲突时明确拒绝。
- 记录采用和视觉改版使用记录保存留白事件 ID；视觉改版保留原音、词点、留白事件和录音时间轴。
- `ProductionRunStore._freeze_film` 先构建规范时间轴，再由它生成整片镜头时钟。单段预演、整片草稿和导出读取的 `run['film']` 现在由同一时间轴派生，取整产生的尾帧余量单列并可追溯。
- 模块作者请求现在携带 `production_timeline_sha256`；生产运行在构建请求前核对它等于 `production_timeline` 的 `sha256`，不一致时拒绝。镜头预演绑定和草稿证据绑定也包含同一摘要。
- 胶片渲染/导出请求携带同一摘要；胶片创建存储接受并保存该字段。生产运行在草稿/导出完成时核对渲染请求摘要，并把绑定写入运行的 `film_export_timeline_sha256`；导出重试和模块复用校验该字段。
- 胶片渲染快照现在包含 `production_timeline_sha256`；`film_export` 元数据从快照携带该摘要，渲染器校验两者一致。镜头预演快照也保留该摘要。
- 改正文或读音只重开相关写作、朗读和对齐步骤；输入相同的录音单元继续复用。改画风保留已确认录音、词点、留白事件和时间轴。
- 现在确认录音时可随 `confirm_timeline` 提交显式留白。确认录音时间线会携带 `production_timeline` 帧表，并在每个录音段上写入留白、段前/段后合计、起止帧、帧数和取整余量；编审、分镜和技术方案的输入都包含这份时间线。留白重复登记按段、事件和位置去重，硬时长策略在确认时直接阻断超限留白。
- 后期采用时追加的留白仍保留已确认留白的事件 ID；但后期留白只改写采用交接，尚未重新确认第 3 阶段时间线或重开已完成的编审和分镜。

### 系列美术模块锁

- 新增 `video_workbench/art_library.py`：系列美术清单校验、模块版本/文件摘要、依赖闭包与依赖摘要、整清单摘要、按模块锁定的 `art_lock`。
- 支持只追加新模块、显式升级、依赖冲突暂停并提示、原锁回退，以及已经锁定模块的重复使用。追加新提交时，旧模块保持原提交，不因同批其他模块变化而漂移。
- `production_workspace_git.py` 允许在视频工作区发布 `art/<series-id>/`；同一路径的新美术提交形成新 Git 提交，项目版本目录仍保持不可变。
- `ProductionRunStore` 接受经校验的 `art_lock`，并在运行清单和发布工作区的 `workspace.json` 中保留系列 ID、仓库、整清单摘要和模块锁。
- 锁定模块的源码按 `assets/art/<series>/<module_id>/...` 进入镜头作者的可用资产清单和指令；作者只导入并声明实际使用的文件。镜头模块版本、整片编译和冻结渲染快照保留这些资产，渲染时不访问 GitHub。实际使用范围可从镜头模块声明的资产路径和冻结工程清单核对。
- 镜头作者、修正模块和后续渲染共用同一份 `art_lock`；Git 读取失败时映射为明确的可用性错误，不会改用最新分支。

### 首段试制、分批授权、暂停与恢复

- 新增 `video_workbench/production_shot_scope.py` 和 `ProductionRunStore` 中的作用域持久化状态。项目含 `series_id` 时默认首段试制，旧项目默认整章，避免改变既有制作记录的语义。
- 授权可以按数量、做到第 N 段或完成本章扩展。未授权段不会启动模块作者、单段预演或整片渲染；若计划包含未授权段的付费预制资源，启动前明确拒绝，而不是先付费再等待授权。分批试制要求本批及必要录音已确认，避免为未授权段自动发起配音。
- 实现 `continue`、`adopt`、`adopt_and_continue`、`pause`、`resume` 与 `change_style`。`change_style` 委托现有第 4 阶段视觉重排入口，保留已确认录音；旧制作记录仍可回看。
- 决定记录保存动作、幂等键、请求摘要、动作前范围摘要、授权段、采用版本、操作者和时间。继续不会自动采用试片；采用和继续分别留痕。
- 工作台“整片草稿”区域新增镜头制作范围面板，可查看已授权段、等待确认和暂停状态，并执行继续、采用、暂停、恢复或改画风。首段试制等待时主状态显示“镜头制作 · 第 1 段待确认”。
- 工作台的下一批选项由服务端返回，列出实际段号、镜头数、涉及资源 ID、预制任务数和预制帧数；批次授权提交前即可看到这些成本。
- 新建项目表单增加可选的系列 ID；同一系列下的新项目默认首段试制。

## 本地验证

新增测试：

- `tests/video_workbench/test_art_library.py`：追加、依赖冲突、显式升级、回退、防篡改、资产路径和正式制作清单留存。
- `tests/video_workbench/test_production_shot_scope.py`：首段停住、重启恢复、继续不采用、采用并继续、暂停/恢复和确认音频前置条件。
- `tests/video_workbench/test_production_timeline_duration.py`：参考/硬时长判定、硬上限策略优先和显式留白。
- 扩展现有工作台 UI 测试，覆盖首段试制的下一批请求。
- 扩展 `test_production_timeline.py` 和 `test_production_shot_previews.py`，覆盖模块作者请求、胶片渲染/导出请求、导出校验和预演绑定使用规范时间轴摘要。完整回归已扩展到 32 个 Python 测试文件、272 项通过；预演绑定摘要回归在 `test_production_shot_previews.py` 的 25 项重点回归中通过。

运行结果：

```text
python -m pytest tests/video_workbench/test_art_library.py \
  tests/video_workbench/test_production_shot_scope.py \
  tests/video_workbench/test_production_timeline_duration.py \
  tests/video_workbench/test_production_timeline.py \
  tests/video_workbench/test_production_workspace.py \
  tests/video_workbench/test_production_runs.py \
  tests/video_workbench/test_production_run_silent.py \
  tests/video_workbench/test_recording_first_api.py \
  tests/video_workbench/test_visual_planning_api.py \
  tests/video_workbench/test_staged_joint_plan_api.py \
  tests/video_workbench/test_production_film_runs.py \
  tests/video_workbench/test_recording_adoption.py -q
# 146 passed

node --test tests/video_workbench/production-runs-ui.test.mjs \
  tests/video_workbench/app-bootstrap.test.mjs \
  tests/video_workbench/production-workflow-ui.test.mjs
# 89 passed
```

核对基线时，`test_production_status_http.py::test_failed_preparation_links_only_locally_verified_recovery` 在未修改的 `9461437` 检出上也以相同的 `production_rendering_choices_required` 失败；本次未把它算作新增回归。该失败与本次改动无关，未擅自绕过。

补充运行的生产资源回归中，`test_film_authoring_resources.py::test_resource_assets_follow_exact_predecessor_and_survive_single_film_assembly` 与 `test_oversized_frozen_resource_request_is_rejected_before_local_claim` 也在未修改的 `9461437` 检出上失败（分别涉及旧的 predecessor 外观文本断言和 instruction 长度校验），不是本次改动引入。

## 尚未完成

- 编审、分镜和技术方案已收到同一份带留白和帧表的确认时间线；模块作者请求、镜头预演绑定、草稿证据绑定、胶片渲染/导出请求、胶片渲染快照、`film_export` 元数据和运行导出记录已携带同一摘要。后期采用追加留白尚未触发第 3 阶段时间线和上游编审、分镜的重新确认。
- 美术锁已接入镜头作者资产和冻结渲染清单；尚未实现 Git 中断时的显式只读快照缓存，也未提供单模块样张验证界面。
- 批次授权列出资源任务和帧数成本，但没有货币预算估算；自动模式可保存为整章授权，尚未实现独立的按授权策略自动推进和风险暂停。
- 真实 GPU/模型制作、浏览器验收和用户质量判断均未执行；本记录不把这些能力标为已发布。
