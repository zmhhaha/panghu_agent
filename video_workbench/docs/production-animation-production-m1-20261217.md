# M1 制作流程改造实施记录（2026-12-17）

设计来源为 OpenSpec 变更 `improve-video-animation-production` 的 v0.3 `design.md`、`proposal.md`，规格与任务已写入同一变更。代码基线为 `panghu_agent 94614374b60818517d7ce9af9ba80734b528d4e2`。本记录只描述代码和本地夹具，不代表线上发布、真实模型制作或用户效果认可。

## 已实现

### 参考时长与硬时长

- `video_workbench/candidate_recording.py` 的记录结算区分 `reference` 与 `hard` 时长范围，并把范围、实际时长、偏差和判定写入 `duration_check`。单独的 `maximum` 录音策略仍是硬限制。
- `video_workbench/joint_plan_store.py` 在分镜完成、技术方案校验和显式留白采用时按同一模式判断。`reference` 模式只记录偏差，不阻止继续；`hard` 模式继续在进入画面策划前阻断。
- `video_workbench/app.py` 的需求编辑接口增加 `duration_range_mode`，项目绑定摘要包含该字段，视觉改版保留录音的既有路径不变。

### 系列美术模块锁

- 新增 `video_workbench/art_library.py`：系列美术清单校验、模块版本/文件摘要、依赖闭包与依赖摘要、整清单摘要、按模块锁定的 `art_lock`。
- 支持只追加新模块、显式升级、依赖冲突暂停并提示、原锁回退，以及已经锁定模块的重复使用。追加新提交时，旧模块保持原提交，不因同批其他模块变化而漂移。
- `production_workspace_git.py` 允许在视频工作区发布 `art/<series-id>/`；同一路径的新美术提交形成新 Git 提交，项目版本目录仍保持不可变。
- `ProductionRunStore` 接受经校验的 `art_lock`，并在运行清单和发布工作区的 `workspace.json` 中保留系列 ID、仓库、整清单摘要和模块锁。当前实现尚未把锁定的美术文件注入镜头作者运行时的资产清单；该接线仍需在 M1 后续或 M3 图层/复用任务中完成。

### 首段试制、分批授权、暂停与恢复

- 新增 `video_workbench/production_shot_scope.py` 和 `ProductionRunStore` 中的作用域持久化状态。项目含 `series_id` 时默认首段试制，旧项目默认整章，避免改变既有制作记录的语义。
- 授权可以按数量、做到第 N 段或完成本章扩展。未授权段不会启动模块作者、单段预演或整片渲染；若计划包含未授权段的付费预制资源，启动前明确拒绝，而不是先付费再等待授权。分批试制要求本批及必要录音已确认，避免为未授权段自动发起配音。
- 实现 `continue`、`adopt`、`adopt_and_continue`、`pause`、`resume` 与 `change_style`。`change_style` 委托现有第 4 阶段视觉重排入口，保留已确认录音；旧制作记录仍可回看。
- 决定记录保存动作、幂等键、请求摘要、动作前范围摘要、授权段、采用版本、操作者和时间。继续不会自动采用试片；采用和继续分别留痕。
- 工作台“整片草稿”区域新增镜头制作范围面板，可查看已授权段、等待确认和暂停状态，并执行继续、采用、暂停、恢复或改画风。首段试制等待时主状态显示“镜头制作 · 第 1 段待确认”。
- 新建项目表单增加可选的系列 ID；同一系列下的新项目默认首段试制。

## 本地验证

新增测试：

- `tests/video_workbench/test_art_library.py`：追加、依赖冲突、显式升级、回退、防篡改、资产路径和正式制作清单留存。
- `tests/video_workbench/test_production_shot_scope.py`：首段停住、重启恢复、继续不采用、采用并继续、暂停/恢复和确认音频前置条件。
- `tests/video_workbench/test_production_timeline_duration.py`：参考/硬时长判定、硬上限策略优先和显式留白。
- 扩展现有工作台 UI 测试，覆盖首段试制的下一批请求。

运行结果：

```text
python -m pytest tests/video_workbench/test_art_library.py \
  tests/video_workbench/test_production_shot_scope.py \
  tests/video_workbench/test_production_timeline_duration.py \
  tests/video_workbench/test_production_workspace.py \
  tests/video_workbench/test_production_runs.py \
  tests/video_workbench/test_production_run_silent.py \
  tests/video_workbench/test_recording_first_api.py \
  tests/video_workbench/test_visual_planning_api.py \
  tests/video_workbench/test_staged_joint_plan_api.py -q
# 101 passed

node --test tests/video_workbench/production-runs-ui.test.mjs \
  tests/video_workbench/app-bootstrap.test.mjs \
  tests/video_workbench/production-workflow-ui.test.mjs
# 89 passed
```

核对基线时，`test_production_status_http.py::test_failed_preparation_links_only_locally_verified_recovery` 在未修改的 `9461437` 检出上也以相同的 `production_rendering_choices_required` 失败；本次未把它算作新增回归。该失败与本次改动无关，未擅自绕过。

## 尚未完成

- 统一时间轴仍主要是现有候选时间轴、录音采用和制作时钟的集合；“一份可版本化摘要供所有阶段直接读取”尚未完全拆出。事件级留白去重也还未推广到所有来源。
- 系列美术锁尚未注入镜头作者的运行时资产与指令；当前只完成锁定、归档、清单和依赖校验。
- 批次授权没有预算/费用估算，也没有在 UI 中列出预计资源成本。
- 自动模式仅能存储为整章范围，尚未实现按授权策略自动推进和风险暂停。
- 真实 GPU/模型制作、浏览器验收和用户质量判断均未执行；本记录不把这些能力标为已发布。
