# M3 制作流程改造实施记录（2026-12-18）

设计来源为 OpenSpec 变更 `improve-video-animation-production` 的 v0.3 设计稿。本文件只记录 M3 已经落地的部分，不代表 M3 完成，也不代表真实镜头修订或审阅结果。

## 修订证据帧选择

新增 `video_workbench/production_revision_evidence.py`，在单次最多四帧的修订证据预算内选择代表帧：

- 先处理阻断问题（`blocker`、`major`；缺少严重度按 `major` 处理），再处理轻微问题和补充帧。
- 每个有帧的阻断问题至少拿到一个代表帧；多个阻断问题可以共用同一帧。
- 四帧预算用完后，其余问题记录为未评估；完全没有帧的问题记录为待补证，不会被当作已评估。
- 补充帧按严重度和原顺序填充，避免轻微问题挤掉阻断问题。

`video_workbench/production_shot_previews.py::_start_correction` 使用该选择结果：

- 镜头作者收到的修订帧由选择结果决定，而不是所有问题帧简单去重后截取前四帧。
- 镜头预演状态保存 `revision_evidence`，记录本次选帧、已覆盖问题、未评估问题和待补证问题。
- 仍不改变现有的四帧证据契约，也不自动生成多轮修订。

## 本地验证

新增 `tests/video_workbench/test_production_revision_evidence.py`：

- 阻断问题优先占用四帧预算。
- 超过四个阻断问题时保留未评估项。
- 同一帧可以覆盖多个阻断问题。
- 无帧阻断问题保持待补证。
- 镜头修正入口使用选帧结果并保存未评估记录。

当前记录 5 项测试通过。尚未实现四张放不下时的多组修订、连续动作短片证据，以及未评估问题在后续轮次的自动续订。

## 分批范围推进

现有 `production_shot_scope` 与 `ProductionRunStore` 的分批授权已支持同一次制作运行内按 `through_index` 连续扩大范围。新增回归覆盖 12 段项目：

- 首段试制只派发第 1 段模块。
- 首段完成后继续到第 5 段，只派发第 2 至第 5 段。
- 前五段完成后继续到第 12 段，只派发第 6 段，不会重复派发已完成的第 1 至第 5 段。
- 范围记录保留每次决定、批次和已授权段，后续制作继续使用已有模块版本。

该回归没有改变生产行为，只验证现有的跨批授权、范围和去重派单逻辑。授权范围目前绑定在同一次制作运行；新建制作运行如何继承上一运行的范围仍需在后续任务中明确。

## 跨段引用契约

新增 `video_workbench/production_references.py`，建立不可变的跨段引用记录和依赖图：

- 三种模式：画面回放 `frame_replay`、动作回放 `action_replay`、对象再登场 `object_reentry`。
- 每条记录保存来源项目、制作运行、版本、段 ID、镜头 ID、输入摘要、审阅入选状态、来源帧区间、受控模式数据；目标项目、段 ID、镜头 ID、目标帧区间和源/目标事件映射。
- 画面回放记录无声画面摘要和裁切框；动作回放记录参数摘要、种子和锚点；对象再登场记录对象 ID、美术包摘要、状态快照和允许变化的属性。
- 只有 `approved` 来源可以作为正式跨段引用；`draft`、`continued`、`unselected` 都被拒绝。
- 源/目标帧区间使用镜头相对时钟；帧数和事件映射必须落在声明的边界内，映射必须按源和目标帧单调递增。
- 跨项目引用必须显式带授权 ID；同项目引用不接受多余授权。记录同时验证两个项目属于同一所有者。
- 依赖图以 `(项目, 段, 镜头)` 为节点，引用为有向边；拒绝自引用和成环引用，并返回拓扑顺序。
- 同一来源版本在不同引用中的输入摘要必须一致。

接口：

```text
POST /api/projects/{project_id}/production-references
GET  /api/projects/{project_id}/production-references
GET  /api/projects/{project_id}/production-references/graph
GET  /api/production-references/{reference_id}
```

这些接口同时注册 `/api/...` 与 `/api/v1/...`。当前契约尚未接入技术分镜、模块作者、渲染或生产运行；来源入选和待引用镜头帧数仍由调用方声明，跨项目授权也未接入授权服务。上述限制留给对应后续任务。
