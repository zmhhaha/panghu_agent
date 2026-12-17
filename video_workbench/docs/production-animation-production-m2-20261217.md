# M2 制作流程改造实施记录（2026-12-17）

设计来源为 OpenSpec 变更 `improve-video-animation-production` 的 v0.3 设计稿。本文件只记录 M2 已经落地的部分，不代表 M2 完成，也不代表真实视频或模型审阅结果。

## 动态分镜比较契约

新增 `video_workbench/production_animatic.py`，建立低成本的动态分镜（animatic）比较记录：

- 每个比较绑定镜头、段落、要解决的画面问题、风险原因、同一条原声录音（版本 ID、WAV 摘要、实测秒数）、统一帧窗、内容摘要和预算摘要。
- 每个方案必须有 3–5 张关键姿态、明确标记的简化背景和按帧界定的节拍；两个方案的节拍安排不得完全相同。
- 比较记录固定为 `unreviewed`，并显式标记 `formal_source_eligible=false`；数据库记录和 API 返回都不会把它当成已审素材或正式跨段来源。
- 选择记录必须引用一个审阅凭证并区分 `model` / `human`，绑定所选方案、入选节拍和验收条件。选择只把节拍交给后续技术方案，不提升粗样素材本身的审阅状态。
- 新建和选择都使用请求幂等键；重启后从 SQLite 恢复。

接口：

```text
POST /api/projects/{project_id}/animatic-comparisons
GET  /api/projects/{project_id}/animatic-comparisons
GET  /api/animatic-comparisons/{comparison_id}
POST /api/animatic-comparisons/{comparison_id}/select
```

这些接口与 `/api/v1/...` 形式同时注册。写入仍受现有项目归属、CSRF/Origin 和幂等键约束。

## 两轮审阅凭证

新增 `video_workbench/production_review_passes.py`：

- 第一轮只接受固定中性提示、片段媒体身份和评审者类别/主体；请求中的剧本、意图、教学目标、参考答案或历史审阅不会被接受。第一轮先保存“发生了什么、先注意到什么、记住哪句话、哪些地方不确定”，保存后不能覆盖。
- 第二轮必须等待第一轮的免费复述已保存，才能释放教学目标、节拍表、相邻镜头、词点、抽帧证据等材料。第二轮是独立记录，引用同一媒体和已锁定的第一轮复述。
- 模型、人工和儿童评审分别记录 `reviewer_kind` 和 `subject_id`；任何一轮都不会自动标记为正式审阅通过。
- 第二轮可以提交最终判定和问题清单；每个问题必须带原因、严重度、帧窗、对象/图层、证据和期望。责任阶段由服务端按原因计算，调用方不能直接指定；同一提交内按原因、帧窗、对象/图层和问题描述去重。问题清单保存后不可覆盖，也不自动把审阅标为通过。
- 新建、第一轮复述和第二轮材料都有幂等约束；重启后从 SQLite 恢复。

接口：

```text
POST /api/projects/{project_id}/review-passes
GET  /api/projects/{project_id}/review-passes
GET  /api/review-passes/{review_id}
POST /api/review-passes/{review_id}/recall
POST /api/review-passes/{review_id}/professional
POST /api/review-passes/{review_id}/findings
```

这些接口同样同时注册 `/api/...` 与 `/api/v1/...`。当前没有把审阅调用接入模型网关，也没有实现工作台观看、复述和材料展示页面。

## 修订预算与同因计数

新增 `video_workbench/production_revision_budgets.py`，按镜头记录修订预算：

- `configure` 设置每镜总轮数上限和总费用上限（微单位），不能降到已使用量以下。
- `finding_cause_key` 从问题原因、对象、图层和规范化期望派生稳定同因键；忽略发现 ID、严重度、帧区间和原因描述，因此同一问题换一帧重复出现不会被当成新问题。`needs_evidence` 路由不进入修订预算。
- `plan` 按同因键合并问题，阻断/严重问题优先，模拟剩余轮数和费用，返回每个原因是否允许、是否重复出现（`repeated`/`cause_attempts`）以及最佳版本；超过上限的原因给出 `rounds_exhausted` 或 `cost_exhausted`。
- `begin` 预留一轮和对应费用；超限时返回 `blocked` 和最佳版本，不创建尝试、不消耗预算。相同幂等键重复提交返回原尝试。
- `finish` 记录完成或失败；完成时用问题数作为分数（越低越好）保留最佳版本。
- `get` 返回已用/剩余预算、尝试列表和按原因汇总的消耗。
- 提供配置、读取、计划、开始和完成 HTTP 路由。

当前只提供预算闸门、计划和存储，尚未接入实际创意、技术或局部修订流程，也未接入工作台。

## 视觉参考检索与采用记录

新增 `video_workbench/visual_reference.py`：

- 按问题检索图片库、视频库、效果库和 WikiSkill。图片/视频/效果经已配置的 Method Lab 客户端读取；WikiSkill 优先读取动画 WikiSkill 当前发布的技能包，没有该接口时回退到叙事分镜技能检索。未配置的来源返回 `available=false`，不会伪造结果。
- 检索结果只给出候选来源、版本、标题、摘要和链接，不宣称授权；采用时必须单独登记来源 ID、版本或片段区间、授权范围、采用的经验和适用理由。
- 支持 `used`、`rejected` 和 `original` 三种决定；`original` 表示没有合适参考，必须没有来源对象。当前只允许 `learning` 用途；直接使用参考代码或媒体仍被拒绝，必须走后续美术锁和来源隔离。
- 采用记录使用请求幂等键并持久化，服务端始终标记直接代码/媒体使用未获授权。

接口：

```text
GET  /api/projects/{project_id}/visual-reference-search?q=...&limit=...
POST /api/projects/{project_id}/visual-reference-uses
GET  /api/projects/{project_id}/visual-reference-uses
GET  /api/visual-reference-uses/{use_id}
```

这些接口同样同时注册 `/api/...` 与 `/api/v1/...`。当前没有用真实生产学习库验证检索命中质量，也没有把检索入口接入工作台页面。

## 入选节拍进入制作运行

- 动态分镜选择记录现在保存选中节拍的完整帧窗、描述和验收条件，并提供按项目读取选择结果的接口。
- 生产运行启动时，从项目已选择动态分镜读取节拍和验收条件，冻结到运行的 `animatic_handoffs`。
- 模块作者请求会按当前场景的 `project_scene_id` 和 `shot_ids` 匹配运行中冻结的入选节拍，把节拍帧窗、描述和验收条件加入镜头指令。
- 运行和公开接口都会返回冻结的入选节拍，便于追踪。粗样仍标记为未审素材，不能作为正式跨段来源。
- 写入流程、技术分镜阶段和“技术无法保留关键效果时退回 4.1”的返回路径尚未接通。

## 动态分镜渲染

动态分镜比较现在可以渲染为可播放的两版短视频：

- 关键姿态以图片资产保存（PNG/JPEG，单张不超过 2 MiB），按 SHA-256 绑定到比较记录中的姿态摘要。
- 渲染使用比较记录中的原速 WAV 录音（可按 `offset_seconds` 截取窗口），并把录音截取到统一帧窗时长。
- 关键姿态在帧窗内切换：节拍数不少于姿态数时按节拍分组边界切换，否则按姿态数等分；两版共享同一段录音、帧窗、内容和预算。
- ffmpeg 输出 1280x720、24 fps、H.264/AAC MP4，默认使用白色简化背景。
- 渲染结果同样标记 `formal_source_eligible=false`，比较记录仍保持 `unreviewed`；不能作为已审素材或正式镜头。
- 渲染批次和每个方案的视频均持久化、可幂等重放，并通过媒体接口读取。

接口同时注册 `/api/...` 与 `/api/v1/...`：

```text
POST /api/projects/{project_id}/animatic-assets
POST /api/projects/{project_id}/animatic-comparisons/{comparison_id}/render
GET  /api/animatic-renders/{render_id}
GET  /api/animatic-renders/{render_id}/media
GET  /api/animatic-render-batches/{batch_id}
```

当前渲染仍不自动生成关键姿态图片；显式留白已接入。

## 动态分镜约束扩展

动态分镜比较和渲染现在支持四项约束：

- 可选 `canvas`：宽高必须为偶数且在 320–1920 / 180–1080 范围内，可选 `font_size_px`；渲染按该画布尺寸输出，渲染元数据和入选节拍交接都保留画布约束。
- 逐节拍姿态关联：节拍可带 `pose_id`，必须引用该方案的关键姿态；所有节拍要么都有关联、要么都不带。渲染按节拍切换对应姿态，连续相同姿态合并；未带关联时仍使用原有节拍分组/等分规则。
- 独立简化背景图：方案背景可带图片摘要；渲染时加载该图片并把关键姿态叠加在背景上，缺省仍使用白色背景。
- 显式留白：比较记录可带 `holds`，每个留白有 `event_id` 和帧区间；留白按帧序不重叠且不能覆盖整个帧窗。渲染把留白作为静音插入音频时间线，姿态时间线保持完整帧窗。

入选节拍的交接记录和模块作者指令现在会带上画布约束和每条节拍的 `pose_id`。

入选节拍交接和模块作者指令也会携带显式留白帧区间。

## M2 回归

专业问题现在同时保留内部路由和设计阶段：

- `creative_replan` 对应 4.1。
- `technical_replan` 对应 4.2。
- `stage5_local` 和 `stage5_performance` 对应 5。
- `needs_evidence` 对应待补证。

第二轮专业评审新增 `reject` 判定，并要求和 `needs_revision` 一样提供问题清单。新增 `tests/video_workbench/test_production_m2_regressions.py`，在契约和存储层覆盖：

- 动作完成但意图未看懂：`clarity` 问题路由到 4.1，原录音字节和比较记录音频摘要不变。
- 粗样不作已审素材：即使专业评审通过并选择了一个方案，动态分镜比较仍是 `unreviewed`，渲染批次和选择记录都不具备正式来源资格。
- 未保存首次复述时不能打开专业材料。
- 两个方案分别被模型和人工评审判定为 `reject` 时，不产生动态分镜选择。

这些回归验证的是审阅凭证、路由和素材资格，不是实际的 4.1 重做、真实模型审阅或用户质量结论。

## 本地验证

新增 `tests/video_workbench/test_production_animatic.py`：

- 共享原声、帧窗、内容和预算的两版方案可以保存、读取和幂等重放。
- 关键姿态少于 3 张或超过 5 张、节拍超出帧窗、两个方案节拍安排相同都被拒绝。
- 选择必须绑定审阅凭证和所选节拍；选择不会把粗样提升为正式来源。
- HTTP 接口验证项目归属、列表和选择路径。

新增 `tests/video_workbench/test_production_review_passes.py`：

- 第一轮中性提示、请求隔离和复述一次性保存。
- 未保存复述不能释放专业材料；第二轮保留第一轮复述且不能覆盖。
- 模型与儿童评审分开记录；缺少专业材料字段被拒绝。
- HTTP 接口验证复述门禁和独立记录。
- 专业问题保留服务端责任阶段、重复问题拒绝、错误判定与不可覆盖。

新增 `tests/video_workbench/test_visual_reference.py`：

- 四个来源的候选项规范化和版本保留。
- 单一来源失败不阻断其他来源。
- 动画 WikiSkill 当前发布包优先于叙事检索回退。
- 采用记录强制来源、版本/区间、授权、采用经验；原创记录和直接使用拒绝。
- HTTP 接口验证无 Method Lab 时的来源可用性和原创记录。
- 制作运行启动时冻结入选节拍，模块作者指令包含节拍帧窗、描述和验收条件。

新增 `tests/video_workbench/test_production_animatic_render.py`：

- 节拍边界分组的姿态时长计算。
- 关键姿态资产、两版渲染批次、媒体读取、幂等和未审状态。
- 真实 ffmpeg 生成可播放 MP4。
- 资产上传、比较渲染、媒体和渲染批次 HTTP 路径。

新增 `tests/video_workbench/test_production_animatic_constraints.py`：

- 节拍到姿态序列。
- 画布、姿态关联校验和入选交接。
- 渲染使用姿态序列、画布尺寸和背景图。
- 显式留白插入静音音频并保持姿态时间线。
- 留白重叠、重复和覆盖整个帧窗被拒绝。
- 真实 ffmpeg 背景图渲染。

新增 `tests/video_workbench/test_production_revision_budgets.py`：

- 同因键忽略帧、严重度和对象顺序，并拒绝需要补证的路由。
- 计划优先阻断问题，同因重复出现不重置预算。
- 轮数或费用超限时停止并保留最佳版本。
- 开始和完成操作幂等，关闭后的不同结果被拒绝。
- 配置不能低于已使用量，读取结果包含尝试和同因消耗。
- HTTP 配置、计划、开始和完成路径。

新增 `tests/video_workbench/test_production_m2_regressions.py`：

- 4.1 问题路由和原音保留。
- 粗样在评审通过和选择后仍保持未审。
- 首次复述门禁。
- 两版分别被否决时不产生选择。

当前 M2 记录 36 项相关测试通过。尚未实现关键姿态自动绘制、模型审阅网关接线、问题路由和修订预算接入实际修订流程、技术分镜集成和工作台入口；因此 M2 任务 2.1.3b、2.1.4b、2.1.5b、2.1.6b2 仍保持未勾选。
