# 图片学习库

图片学习与需求创作分别列表。开发者提供实际参考图和学习目标，Agent 直接读取参考像素，生成绘制源码，经过真实 PNG 渲染后对照评审；先改善复现，再在本次预算允许时完成一次由独立评审出题的换内容验证。首页按项目展示，内部尝试和迁移作品保留在项目详情中。

入口为 `/dev/animations/picture-library.html`，与效果库、知识库使用一致的顶部导航和右侧主要操作。图片学习不等于上传一张成品素材，实际产物包括绘制源码、渲染图片、回执和输入记录。正式设计见 [reference-learning-libraries-design.md](reference-learning-libraries-design.md)。

## 网页使用

2026-11-19 新增[从视频按需取帧的远程参考合同](remote-reference-learning.md)：填写视频链接、时间点和可选局部，以实际取得的像素进行原有源码创作、真实渲染和静态对照；原参考视频无需先下载再上传。是否已经上线，以远程参考验收回执为准。

1. 点击“新建图片学习”，上传 PNG 或 JPEG 参考图片，说明重点学习的造型、笔触、材质、光影或构图技法。
2. 按需指定输出画幅、可观察标准、本次预算，以及是否加载已发布 WikiSkill。输出不强制采用参考图片的长宽比。
3. 启动后，在项目详情对照参考与真实渲染结果。执行中只有查看和停止；新意见用于下一次实验，不修改当前冻结需求。
4. 结束后可继续优化、从零重做，或对技术失败进行重试。继续优化可以选定明确且已实际生成图片的复现作品；从零重做不沿用旧源码、布局和专用方法；技术重试保留原始需求、预算和知识版本。只有源码、尚未出图的版本仍可下载源码，但不能采用或作为继续优化的基线。
5. 切换查看复现作品与换内容验证作品，下载图片、源码和回执。内部最佳和开发者采用的默认作品分别显示，新结果不会覆盖已采用作品。
6. 展开“实验历史与冻结需求”查看本次提交内容。进一步展开“查看实际 Agent 输入”，只读查询已保存的角色输入；这不等于导出全部系统提示词。

项目不因一次结束而失去继续研究的能力。开发者可以继续发起新的有界实验；这不受正片自动打磨轮数的限制。

## 输入和证据边界

上传的是实际图片字节，不是由另一角色概括图片内容后只向创作者提供文字。原始图的摘要、尺寸和所属身份保存为参考记录。素材到达模型的传输证据与模型是否理解、画面是否优质分别记录。

一幅图片不能证明动画流畅、整段播放、音质或音画配合已经验证。换内容验证尚未执行或未通过时，详情保留相应范围，不能用复现完成代替迁移通过。采用默认作品也不自动给予艺术验收或发布知识。

发布仍由开发者在知识库主动发起，不能因图片出现新产物而自动发版。静态技法进入 WikiSkill 时应注明画面验证范围和动态未验证范围；发布资料须内化为技法，不依赖外部原图地址才能使用。

## 外部 Agent API

结构化合同为 [picture-api.openapi.json](../animation_lab_web/picture-api.openapi.json)，公网根路径：

```text
https://video-service.panghuer.top/dev/animations/api/picture-lab
```

沿用站点的 OAuth 登录和开发者权限。调用方使用用户安全提供的会话文件；不从浏览器导出凭据。GET `/catalog` 返回 `csrf_token`；POST 除 `application/json` 外，还须提供公网同源 `Origin` 和 `X-Animation-Lab-Token`。当前合同不声称存在独立长期机器令牌。

先 POST `/references` 保存实际图片，PNG/JPEG 解码后最大 8 MiB：

```json
{
  "request_id": "0cfd4015-0f62-4d58-878d-3724bb5b6630",
  "file_name": "reference.png",
  "mime_type": "image/png",
  "content_base64": "此处填写实际文件字节的标准Base64"
}
```

再引用返回的 `id`，POST `/projects`：

```json
{
  "request_id": "9bdd946e-103e-423c-922e-e8d2723b6ee0",
  "title": "山石皴擦与留白",
  "goal": "学习浓淡干湿笔触如何构成山体体积，保留前后景层次，不复制水印与字幕。",
  "reference_ids": ["替换为实际返回的参考编号"],
  "criteria": ["笔触参与造型，不呈现重复的带状墨条", "近浓远淡，留白支撑空间层次"],
  "width": 1280,
  "height": 720,
  "use_wikiskill": true,
  "max_rounds": 3,
  "max_seconds": 900
}
```

以 GET `/projects/{project_id}` 轮询结果；不要为了刷新进度重发创作。源码、PNG、回执使用详情中返回的产物地址读取。后续实验 POST `/projects/{project_id}/experiments`：

```json
{
  "request_id": "aa721cfe-8173-46ca-8e64-9e833069495c",
  "mode": "continue",
  "feedback": "保留目前的构图，重点改善山体转折处的皴擦，避免统一方向的长条笔触。",
  "use_wikiskill": false,
  "max_rounds": 3,
  "max_seconds": 900
}
```

`continue` 可传 `base_candidate_id` 选定同项目已出图的复现作品。`fresh` 只保留目标、参考和本次精简问题。`retry` 只传 `{"request_id":"新的请求编号","mode":"retry"}`，沿用原始预算，不能夹带新的意见、基线、知识选择或预算字段。需要改变要求或预算时使用 `continue` 或 `fresh`。输入在开始时固定，不能修改进行中的角色输入。

幂等 `request_id` 与内容共同绑定。提交结果未知时，先只读核对列表或项目；需要重送时使用相同编号和原 JSON。网页保存尚未确认的原提交，只提供明确的“重送原请求”，不会自动换编号再开实验。

停止 POST `/projects/{project_id}/stop`，正文 `{}`；采用默认复现作品 POST `/projects/{project_id}/adopt`，正文 `{"candidate_id":"实际作品编号"}`。这两项均不生成新版本或发布 WikiSkill。实际 Agent 输入通过 GET `/projects/{project_id}/experiments/{experiment_id}/input` 查询。

## 画面能力、内部小样与分工

网页“创作能力与学习方式”和结构化 API 使用同一合同。GET `/catalog` 的 `capabilities.creation`、`capabilities.motion`、`capabilities.manim` 表示当前执行环境实际准入，`runtime_capabilities` 保留具体渲染身份与本地资源。不可根据历史作品的技术标签假定某项能力当前可用。

`/projects` 以及 `continue`、`fresh` 实验可传：

```json
{
  "capability_selection": {"creation": ["canvas", "three"]},
  "allow_probes": true,
  "allow_collaboration": true
}
```

多选表示允许 Agent 按目标选择或组合这些能力，不要求每个工具都装饰性出现；空组表示在已准入能力中自主选择。两个开关默认开启，但不强制增加创作阶段。第一次复现的作者直接提交完整可编辑源码；只有确有必要，才提出最多两个内部技法小样、两至三个有明确接口的部件。小样经真实渲染、独立评审后供完整作品创作使用，部件按依赖顺序制作，最后整合并实际渲染。当前 `max_parallel=1`，不声称并发执行。所有工作共用本次预算与截止时间，后续轮次及换内容验证不递归扩张子任务。

Manim 是并列画面能力，采用时先通过同一真实生产者生成资源，再进入完整画面合成；静态图片采用局部第 0 帧即完成目标画面的单帧透明资源，同时保留真实 Python 源码。观察参考的作者先提出几何与材质目标，recipe 角色据此创作，不能声称 recipe 自身看过参考。`capabilities.manim` 的准入和规格限制决定可否使用，不以 HTML 伪装。当前 Manim 预制资源与内部小样、分工子任务不在同一方案内组合。Manim-only 不接受浏览器动作编排。

详情中的 `experiments[].learning_progress` 记录真实内部阶段与操作身份；`internal_attempts` 保存小样源码、渲染产物与评审，只出现在该实验的证据详情，不加入普通作品选择器、采用结果或作品数量。技术 `retry` 仍只传请求编号和模式，保留原方案、成功小样/部件和确切输入，不得借重试改变能力与开关。

## 用选定图片版本创作动画

已结束实验中实际渲染成功的图片版本可点击“用此版本创作动画”。这会在需求创作库新建关联项目：原图片学习及其采用、复现和迁移结论保持，新增运动与节奏由新委托独立创作与验证。只有源码而没有实际图片的版本不能作为来源。

外部 Agent 使用 POST `/projects/{project_id}/animations`：

```json
{
  "request_id": "d7a75165-89c3-4234-a787-b4b215fe13b5",
  "candidate_id": "替换为该项目中已实际出图的作品编号",
  "goal": "保留这版山体与笔触语言，原创雾气散开和景深显现的动作。",
  "duration_seconds": 8,
  "use_wikiskill": false,
  "budget": {"max_rounds": 1, "max_seconds": 900}
}
```

`budget` 使用需求创作 API 的同一预算合同。可显式提供 `title` 和 `capability_selection`；多选仍只是允许范围。服务校验同一 owner 的项目、实际图片、源码和摘要，由内部创建不可伪造的来源身份。相同请求编号及原始正文恢复同一动画委托，不能因跨库回执未知而重复创作。

选定 Manim 图片时，服务从已验证生产记录读取完整 Python，作为新作者的创作参考；默认重新规划 Manim 动画资源，也可明确选用已准入的其他画面能力。旧的单帧 PNG 和资源描述符不作为新动画的运行依赖。仅带入图片或源码不能证明新动作有效，更不会自动采用作品或发布知识。

本轮工程范围、回归与实际发布的分别验收见 [learning-capabilities-and-wikiskill-validation-20261118.md](learning-capabilities-and-wikiskill-validation-20261118.md)。

## 2026-11-21 设计补充：空间与分层的渐进学习（待实施）

后续目标见[通用场景空间、分层与镜头设计，以及渐进式参考学习](scene-space-layer-camera-design.md)；此处不改变现有 API、静态合同或历史验证结论。
图片学习将与视频学习、效果库共用对象、锚点、尺度、图层及遮挡关系的描述，逐步记录观察、空间假设、真实静帧复现和换内容验证。
单图中的深度、被遮挡部分与图层分解属于有证据范围和不确定性的推断，不能据此宣称真实三维重建、镜头运动或连续动画已验证；现有 `static_only` 保持。
必要的局部小样按目标与剩余预算选择，不因“渐进学习”自动增加固定轮次、整幅重画或新项目。
选定图片继续动画时，空间假设与新镜头、局部动态须在关联动画中另行验证；原静态结论不自动升级。
换内容验证继续排除原参考和复现基线；采用图片、保存空间方法或产生新动画，均不自动采用效果或发布整库 WikiSkill。
