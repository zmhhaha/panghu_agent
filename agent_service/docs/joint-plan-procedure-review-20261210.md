# 联合策划 v9 评审与拆分建议

2026-12-10。评审对象是 Agent 服务 `video-joint-plan-v9` 中的 `joint-plan-procedure` 及其工作台流程。本文保留用户提供的 DeepSeek 评价，并记录对仓库源码的核对和拟议改法。评审中的质量判断有待用相同输入对照验证。

## 源码核对

- v9 在一次 Agent 作业中把 Skill、输出契约和任务约束拼成策划提示。模型可以在作业内多次调用模型及工具，最后写入一个结构化结果。剧本结构、旁白、分镜和技术选型在同一份结果中成形。 [Agent 策划入口](../profiles/video_joint_plan_mixed.py#L142) · [v9 输出契约](../resources/video-joint-plan-v9/CONTRACT.md)
- 现行契约已经校验 `segment_id` 唯一、来源摘录、每段时长估算、旁白及读音长度、逐镜引擎准入和 WikiSkill 采用记录。逐字摘录可追溯到输入，事实与因果仍需内容审核。阶段拆分要增加跨产物 ID 映射、上游版本及时间锚点的校验。 [结果校验](../profiles/video_joint_plan_mixed_contract.py#L223)
- 方案微调读取所选候选和意见来生成新候选。工作台还可配置独立编审，随后安排资源规划和整体采用。编审当前输入以简报和有序镜头为主。若要审核事实和资料用法，需要补充相关原文、来源定位和承接的剧本事实。 [候选输入](../../video_workbench/joint_plan_store.py#L410) · [编审输入](../../video_workbench/joint_plan_editorial_review.py#L18) · [采用](../../video_workbench/joint_plan_store.py#L982)
- 逐镜制作方案可以选浏览器渲染路径，并按能力组合绘制与动作工具。技术策划给出 Manim 预制建议时，后续资源规划负责实际选取已准入资源并形成资源图。 [逐镜方案与 Manim](../resources/video-joint-plan-v9/CONTRACT.md#shot-technique-handoff) · [资源规划契约](../resources/video-resource-plan-v2/CONTRACT.md)

## 建议的第一版

把生成过程放在现有「联合策划」操作内。工作台冻结共享简报，串行提交剧本、旁白、创意分镜、技术策划四个作业，逐步保存通过校验的产物。界面可以展示当前策划步骤，沿用整份候选的人工确认。第一版由工作台组装并复验现有 v2 结果，编审、资源规划和制作继续消费同一格式。候选仍保留方案微调入口。

| 步骤 | 承接数据和交付 | 放行检查 |
| --- | --- | --- |
| 共享简报 | 由工作台冻结原文、受众、理解目标、显式风格和时长约束、可用资料与能力版本。各步读取所需资料，不为简报额外发起模型作业。 | 后续结果绑定同一份输入。有冲突的要求或资料缺口可记录为待确认项。 |
| 剧本 | 给出全片叙事弧、带稳定 `segment_id` 的段落、每段表达目标、事实与来源对应和时长预算。按需参考剧本及整稿案例。 | 校验段落唯一、事实来源可追溯、必要内容覆盖。叙事和事实判断仍需合稿编审或人工审核。 |
| 旁白 | 复用段落 ID，产出自然口语、读音和停顿提示、时长估算，以及需要画面承接的信息。 | 校验段落映射、原稿保留要求和单段与全片的时长约束。标记估算时长，供下步使用。 |
| 创意分镜 | 复用段落 ID，写出画面主体、可见变化、观众据此理解的关系、入镜和出镜状态。镜头提示点绑定到旁白原文事件或纯视觉节拍。按需参考分镜案例，并标明需要技术检索的镜头及原因。 | 校验旁白锚点或节拍确实存在，检查预计时长、画面关系和跨镜头状态。 |
| 技术策划 | 针对关键镜头集中读取已冻结的动画 WikiSkill，按镜头填写渲染路径、合成层职责、动作工具、适用备选和 Manim 建议。 | 校验工具准入、WikiSkill 读取凭据、技法落点和交接信息。由工作台把技术字段写回对应镜头，保留上游旁白、表达目标及时间锚点。 |

第一版沿用「一个生产段落对应一条 v2 镜头」的映射。段内的多个视觉节拍可以用 `visual_steps` 表达。需要一段旁白对应多个独立出片镜头时，再扩展镜头 ID 和时间轴映射。策划时用预计旁白时长安排节奏，制作时有旁白用实录时钟，无旁白用核准的视觉时长。v2 现有旁白字段约束也适用于输出适配。 [策划数据契约](../resources/video-joint-plan-v9/CONTRACT.md) · [制作时钟](../../video_workbench/production_run_store.py#L599)

方案微调可从选定候选上引用上游产物的版本。仅调整制作选型时，从技术策划开始校验并重算受影响的资源。改旁白时重算相关段落的时长和提示点，复核相邻转场，按影响范围更新分镜和技术。改事实或段落结构时从剧本重新推导受影响的下游。旧候选继续按现有合同读取，缺少分步产物的候选可沿用原微调路径；分步产物齐备后再启用局部重跑。

优先实现布置阶段、保存产物和 v2 组装。每步绑定简报及上游产物摘要，复用现有作业提交、停止、超时和恢复规则。全操作共享截止时间与请求预算，重跑先核对已保存的步骤结果和外部作业状态。用新版本试运行，与 v9 在同一批简报、同一模型和同一资料版本下比较叙事清楚度、口语表现、音画配合、局部返工范围、模型用量及端到端耗时。

## 讨论确认的流程与 WikiSkill 用法

工作台按八个主阶段组织。需求确认冻结全片简报。联合策划依次运行剧本、旁白稿、创意分镜、技术策划四个执行 Skill，用同一套段落 ID 交接，各步产物可查看，最终整体采用。技术策划交付逐镜制作选型。全片配音完成后按实录对齐，再进入镜头制作。

| 使用位置 | 采用的 WikiSkill 或配方 | 在此步的作用 |
| --- | --- | --- |
| 2.1 剧本 | 剧本技法、整稿案例 | 确定叙事结构、信息顺序和各段的表达目标，交给旁白稿。 |
| 2.2 旁白稿 | 声音 WikiSkill 的旁白技法 | 决定断句、留白和强调的位置，标注旁白估时。 |
| 2.3 创意分镜 | 分镜技法、声音 WikiSkill 的音乐和音效技法 | 规划镜头变化和转场，将音乐转折或音效提示绑定到画面事件。 |
| 2.4 技术策划 | 动画 WikiSkill | 针对关键镜头找实现办法，再逐镜选绘制路径、图层和动作工具。 |
| 3 全片配音 | 经对照的旁白停顿配方 | 在实际试配中核对音色、句子边界和停顿长度，试听后确认。 |

「WikiSkill 采用记录」可保存实际采用的来源、对应段落或镜头和具体用法。目前声音 WikiSkill 在开发者声音学习库提供回听、停顿盲听和原声／合成对照。表中的正式流程接入属于后续实现。 [声音学习库](../../video_workbench/web/sound-learning.html#L18) · [配音执行](../../video_workbench/audio_workflow.py#L80)

## DeepSeek 评价原文

结论先说：**这个 skill 的方向是对的，但它现在不是“三合一”，而是“剧本+旁白+逐镜头视觉规划+技术目录检索+引擎选型+输出 JSON”的全能单次任务。对你目前“剧本、旁白、分镜都不够好”的痛点，直接用它单次出终稿，质量大概率会被任务负载拖垮。建议拆，但不是简单拆成三次，而是拆成 4 个阶段，并保留一个轻量全局 brief。**

### 一、这个 skill 的主要问题

#### 1. 任务边界过宽，模型注意力被稀释

文件开头要求从主题、受众、理解目标、参考材料出发，同时完成 script、narration、visual expression；后面又要求每个 shot 写 subject、visible change、cue、visual_relation、visual_steps，还要协调 recurring objects、lighting、palette、typography，最后还要读 catalogue、读 SKILL.md/附件、比较案例、选 browser engine、写 output.json。

这不是三件事，而是**创作 + 分镜 + 技术调研 + 技术选型 + 结构化交付**。单次请求里，模型很容易：

- 剧本只搭个骨架；
- 旁白偏说明文；
- 分镜写成画面描述，但缺少可拍/可执行的 cue；
- 技术检索挤占写作 turn，最后每项都“有”，但都不精。

文件里自己也写了 “Reserve model turns for writing and returning the result”，说明它已经意识到 turn 预算紧张，但任务仍然过重。

#### 2. “Return one candidate for overall confirmation” 与迭代生产矛盾

剧本、旁白、分镜都是需要局部反复改的产物。一次返回一个整体 candidate，确认后改一句旁白可能牵动多个镜头，返工范围大。分镜尤其需要按旁白时间轴校正，单次整体确认不适合生产。

#### 3. 剧本和旁白的验收标准不够前置

文件重点大量放在 shot 的 visible result、visual_relation、visual_steps、engine/layer，这些是**分镜/技术规划**要求。但剧本需要的是：故事弧、beat、事实/术语/引语保留、目标时长、受众理解路径；旁白需要的是：口语性、朗读时长、停顿、重音、字幕断句、与画面信息不重复。当前 skill 没有把这些中间 gate 明确出来，模型容易直接跳到“镜头长什么样”。

#### 4. 分镜依赖旁白定稿，但当前流程没有强制时间轴

分镜要求 “Identify the moment it becomes clear in visual_steps, using a narrated event for recorded scenes or a visual beat for silent motion.” 这很好，但它默认旁白事件已经稳定。如果旁白没定稿，shot 的 cue、时长、visual_steps 都会漂。必须先有旁白 segment ID 和时长估算，再做分镜。

#### 5. 技术检索放得太早、太重

“Discover learned techniques before choosing an engine” 要求在同一 planning task 内读 catalogue、读 root、读 1—2 个附件、比较案例、再写完整 plan。这个规则本身合理，但放在创作同一轮里，会让模型在“写故事”和“查技术”之间来回切换。更合理的是：先出创意分镜粗稿，标出高价值/高风险镜头，再集中做一次技术检索和引擎匹配。

#### 6. 缺少“创意分镜”和“技术分镜”的区分

文件里的 shot 规划已经接近技术分镜：engine、layer、world anchor、occlusion、Manim、runtime requirements。这对后续制作有价值，但不应该和故事分镜同时定稿。否则模型可能为了技术可行性牺牲叙事，或者用技术描述掩盖画面关系不清。

### 二、拆成一步一步会更好吗？

**会，按你当前的质量问题，拆分更稳。** 但不要拆成“剧本→旁白→分镜”三个孤立请求，因为三者有依赖，而且你还需要共享全局设定。推荐拆成：

#### 阶段 0：Whole-film brief（轻量一次完成）

只定全局，不写终稿：

- 主题、受众、理解目标；
- 目标平台、总时长、画幅、风格；
- 角色/视觉 bible、禁用表达；
- 必须保留的事实、术语、引语；
- 故事弧和 segment 预算；
- 旁白语气和视觉约束。

这个阶段可以保留你现有 skill 的“联合规划”精神，但输出要短，作为后续共享 context pack。

#### 阶段 1：剧本定稿

输出：

- logline、故事弧、beat sheet；
- scene/segment list，带 ID；
- 每段信息目标、事实/引语保留清单；
- 时长预算；
- 待确认问题。

验收 gate：故事是否成立、信息顺序是否服务理解目标、事实是否无遗漏。

#### 阶段 2：旁白定稿

输入剧本定稿 + 语气/语速/平台约束。输出：

- narration segments，必须复用剧本 segment ID；
- 每段字数、预计朗读秒数、停顿/重音/字幕断句；
- 与画面信息的分工，避免旁白重复画面；
- 标注“估算时长”而非“实测时长”。

验收 gate：朗读是否顺、总时长是否可控、每段是否对应 beat。

#### 阶段 3：视觉分镜/故事板定稿

输入剧本 + 旁白定稿 + 视觉约束。输出：

- shot table：shot ID、segment ID、时长、subject、visible change/fixed、visual_relation、visual_steps、cue、出入镜可见状态、recurring objects/lighting/palette/typography；
- 先不选引擎，或只给 provisional primary engine 和备选条件；
- 标出高风险/高价值镜头，供技术检索。

验收 gate：每个镜头是否有可见关系、cue 是否在正确时刻出现、是否与旁白时间轴对齐、跨镜头边界是否连续。

#### 阶段 4：技术规划与引擎匹配

输入分镜定稿 + catalogue。只对高价值/高风险镜头批量检索，输出：

- 每个 shot 的 primary engine、supporting layers、各自职责；
- 读过的 case/attachment 和具体 adaptation；
- 资产、runtime、world anchor、occlusion 责任；
- 需要 Manim 预渲染的段落和放置位置；
- 备选方案及切换条件。

这样你现有 skill 里的 “Plan the visible result for each shot”“Discover learned techniques”“Match tools and layers” 都有归属，不会挤在创作轮里。

### 三、最小改动建议

如果你不想大改，至少做三件事：

1. **把现有 skill 降级为“总导演联合规划/粗稿”**，明确它输出的是 candidate package，不是最终生产稿。
2. **强制中间产物 ID 传递**：剧本 segment ID → 旁白 segment ID → shot segment_id。没有 ID 映射，分镜时间轴一定漂。
3. **把技术目录检索从创作轮拆出**：先出分镜粗稿，标 `needs_technique_lookup: high/medium/low`，再集中一次检索。不要每个镜头都查，也不要和写旁白同一轮查。

### 四、最终评价

这个 skill **作为“whole-film joint planning”是有价值的**，它强调全局一致性、逐镜头可见关系、技术适配和证据链，这些都比简单三合一强。但它**不适合作为单次终稿生成器**。你现在剧本、旁白、分镜都不够好，最有效的优化不是继续在一个 prompt 里加要求，而是：

> **轻量 whole-film brief 一次定全局 → 剧本定稿 → 旁白定稿 → 分镜定稿 → 技术规划。**

其中第 0 步保留“联合”，第 1—3 步拆开并设 gate，第 4 步再回到你文件里的 catalogue/engine 逻辑。这样既保留全局一致性，又让每个阶段可验收、可局部重写。你现有文件可以改造成这个 pipeline 的“总控/联合规划 skill”，而不是唯一的执行 skill。
