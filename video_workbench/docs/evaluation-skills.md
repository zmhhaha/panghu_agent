# 视频评价 Skill

## 九项组合发布

新版沿用原有五个业务评价入口，每个入口同时加载 `visual-aesthetics-review`。视频学习在原片分析和作品评价时都可使用美学标准。一次输入中提供两套标准，沿用同一批图像与原有的分批和补帧预算。每项标准保留来自 `panghu_skills` 的文件清单、内容摘要、正反案例和校准规则。

| 阶段 | 新版评价 |
| --- | --- |
| 第 2 阶段文稿策划 | `script-editorial-review` 在正式录音前核对正文、事实、表达和原意。静音项目核对剧本。 |
| 第 3 阶段配音与对齐 | `narration-blind-review` 对候选 WAV 做客观测量，同文重录可对照上一版。当前无已校准的听评路线，听感评分为空。 |
| 第 4 阶段画面策划 | `storyboard-editorial-review` 审查创意分镜、技术选择和时间轴。修改已录正文需要退回重审，重录受影响段。 |
| 第 6、7 阶段 | `production-review` 和美学共用预演与草稿采样。初版、修订版和各批草稿保留各自的结果。 |
| 动效实验室及参考学习 | `effect-review`、`capability-review`、`picture-learning-review`、`video-learning-review` 各自搭配美学评价。 |

美学结果保存在 `aesthetics` 字段，逐项记录构图、色彩光影、空间、材质细节和风格。正面观察、偏好建议及可见损害均须提供实际帧引用。证据不足时允许不提供引用。偏好建议不触发返工。影响业务目标的可见损害还需在原业务问题中列明后果和修改建议，沿用原业务判定与修订流程。美学结果本身不构成用户认可或交付许可。

## 构建和切换

从通过内容仓校验的固定提交构建到新目录。命令只生成本地文件。

```powershell
python -m agent_service.deploy.evaluation_skill_release --source-repo $repo --commit $commit --combined-reviews --output $release
```

先更新 Agent 审阅端、正式工作台和实验室执行端，再为运行时配置同一只读发布目录的 `EVALUATION_SKILLS_ROOT` 和构建返回的 `EVALUATION_SKILLS_CATALOG_SHA256`，按[两次编审说明](staged-editorial-reviews.md)配置专用网关并开启编审。新目录须同时提供九项。旧的五项或六项发布仍按原协议运行，不能作为两次编审的完整配置。旧联合编审仅支持历史契约。

校验时复查两次编审及改段重录、静音跳过、视频分析补帧、预演版本切换、分批审阅、缺失证据拒收及没有额外美学请求。切回旧目录前关闭分步编审开关。已提交任务始终按原绑定收取结果。新内容发布不会改变历史评价。

## 历史五项基线

OpenSpec `improve-video-review-evidence-reliability` 的 P1 共用采样与 P2 原评价 Skill 冻结、加载、准入和正式切换已经完成。以下先保留初次内容提取的基线，随后记录 2026-11-29 实际上线的运行接线与验证。

## 业务与用途

可以沿用三个业务大类：图片/视频参考学习、动画实验室（效果库与能力样例）、正式制作。每类的制作知识与评价方法是不同用途；本次评价内容细分为五个 Skill。

| 业务类 | 评价内容 | 当前实际入口与判断 |
| --- | --- | --- |
| 图片/视频学习 | `picture-learning-review` | 原 `video.picture-learning-review.v1`；静态参考/输出/基线，原分数、问题与停止含义 |
| 图片/视频学习 | `video-learning-review` | 原 `video.reference-learning-review.v1`；对应时刻的采样序列；源分析候选发现仍有原流程 |
| 动画实验室 / 效果库 | `effect-review` | 默认原 `video.animation-method-review.v2`；逐标准、outcome 和基线比较，不新增统一分数 |
| 动画实验室 / 能力样例 | `capability-review` | 现有 `animation_lab_evaluate.model_review` 的 A/B 盲比较；技术验证和创作 pilot 不属于已完成审美评价 |
| 正式制作 | `production-review` | 原 `video.animation-review.v4` 的完整样帧比较；SceneSpace 静态预览继续沿用原图片评价入口 |

上述 `.v2/.v4` 是已经存在的执行协议名。效果库原有 method-review.v2 与已暂停的 picture-learning-review.v2 分类新标准不是同一个协议；提取内容不改派评价器。

## 当前内容仓库

统一内容源是 [panghu_skills](https://github.com/zmhhaha/panghu_skills)。第一批目录为 `skills/evaluation/<skill-name>/`，每组包含入口 `SKILL.md`、原样摘录的 `references/guidance.md` 和记录出处、范围及摘要的 `provenance.json`。

原完整混合流程、合同、Python 文案和必要许可保留在 `baselines/` 供追溯。它们不会作为一整份新评价标准加载。工具权限、原输入输出合同、采样、任务、预算、用量、引用校验和业务门禁仍由应用框架控制。效果源代码、PNG/MP4、参考素材和运行历史仍留在效果/证据库，没有移到评价正文中。

内容源基线为应用提交 `84c2f00018b0fea00fba42cc627efee20f082208`。初次提取时运行代码为 `528bfd4da2fa791e4ca86588b2117ff6454e2899`；该提取阶段没有部署新运行代码或替换服务内制作 WikiSkill 发布版本。首次正式加载的运行身份见后文。

内容仓初始提交 `e07aae4` 已推送，包含五组入口、35 个逐字原文片段及 32 份审计基线。格式、原文/AST 字符串选择、来源 Git 字节与摘要校验通过；独立副本篡改被拒，重新从 Git 检出后再次校验通过。该结果只证明内容可追溯，不证明新内容已被运行任务读取。

制作知识尚未迁移。它现有的规划、作者基础、绘制/段落制作、水墨等领域内容和 WikiSkill 编译流程仍使用原发布、pin 和任务冻结机制。以后可在同一 Git 仓中按用途管理，但不能把评价内容直接混入创作 release。

## 音频的真实边界

正式制作现有视觉模型只接收 PNG/JPEG 样帧。音频已有 WAV/PCM 读取、原录音/旁白绑定、voice/model 一致性、实际时长、混音格式和共同时间线/编码核验；旧 motion 路径另有用户对 alignment 的明确核实。这些检查保持原样。

目前没有可原样抽离的自动听感、发音或自然度评价入口，也不能由编码成功推导出完整声画语义匹配。第一批没有创建一个虚构的“音频听感评价 Skill”，不把技术代码检查改成模型意见。

## 提取时确定的接线边界

图片/视频学习原有 `skill_search/skill_read` 读取制作知识的冻结目录。独立评价 Skill 通过原任务旁路绑定和受信提示槽交付；效果评价和正式样帧评价继续只有 `read_inputs/write`，能力 A/B 继续走直接模型消息。各入口使用自己的原评价标准与工具边界。

任务必须固定实际评价内容、版本/摘要、原 profile、任务目标和可选领域知识；重启按原件恢复。制作 WikiSkill 关闭不能关闭核心评价，任务明确要求也不能被领域经验覆盖。首次加载改造需要按实际执行组合校验和准入；本地文件或 Git 提交不代表生产已经加载、模型已经读取或评价质量已经改进。

初次内容提取没有模型请求、历史付费复评、作品生成、准入任务或生产操作。原评分/比较、问题、停止和门禁含义未改。该阶段源文件清单及只读核对材料位于 `D:/codex-work/operations/video-review-skill-extraction-20261129/`。

## P2 运行接线状态（2026-11-29，已上线验收）

运行代码 `f3eee0aca386cf5460ce372dda185088c024cac6` 已完成四个实际独立准入，并滚动到 Workbench、private executor 及 Agent 的 API、dispatcher、model proxy。五个服务就绪，两个运行消费者实际读取五组 Skill，四个评价服务入口返回 ready。内容固定为 `panghu_skills@e07aae489a406c26dd8d6d84ba8253e59f22bfc8`，采用原有评价方法。

框架的 `agent_service.evaluation_skills` 负责可信内容目录、文件摘要、固定正文插槽及不可变任务快照；`video_workbench.evaluation_skill_delivery` 只处理业务侧冻结/提交绑定。图片/视频学习、效果库、能力 A/B、正式样帧评审、创建/润色和 SceneSpace 静态预览使用各自原评价入口。作者、协作、修画和制作 WikiSkill 不获得评价正文。工具、输入输出合同、证据、预算、用量和业务门禁仍在框架中。

Task 的新增字段统一为 `evaluation_skill_binding`，由已认证宿主选定，不能由模型输出选择路径或仓库。绑定包含 `skill_id`、`content_version`、来源仓库和精确 Git 提交、catalog/package/provenance/framework-recipe 摘要、文件清单、`SKILL.md` 与 `references/guidance.md` 原文以及绑定摘要；总大小最多 24 KiB。初始内容只替换原方法插槽，默认完整 prompt 字节保持一致。`SKILL.md` 作为入口与追溯文件归档，当前实际注入提示词的正文是 `references/guidance.md`，不能把归档文件数当成模型阅读证据。

首次技术准入每入口 1 个任务、4 次请求，合计 16 次，实际输入 225271 token、输出 6610 token，用量完整。原图片任务采集脚本的返回解析错误在同一任务上恢复，原结果与错误日志均保留，没有重复模型任务。60 个既有数据库的原行和 schema、115565 个既有外置文件完整校验一致。P2.2–P2.5 已回写 OpenSpec 并通过验证；P3 内容改进继续单独管理。

部署与消费证据位于 `D:/codex-work/operations/video-evaluation-skill-runtime-20261129/` 和服务器 `/root/video-releases/video-evaluation-skills-20261129-r3/`，包含四份原独立准入、`runtime-doctor-completed.json`、`release-final-receipt.json` 与 CAS journal。技术准入证明加载和原协议执行，评价质量改进仍需有来源的预期样例验证。

### 运行配置

不设置环境变量时，配置指向镜像内固定的初始 release `agent_service/resources/evaluation-skills-v1/`，catalog 摘要由源码固定；它不是每次请求拉取 Git 的 latest。切换到独立内容 release 必须同时配置：

```text
EVALUATION_SKILLS_ROOT=/etc/evaluation-skills/<release-id>
EVALUATION_SKILLS_CATALOG_SHA256=<catalog.json 的精确 SHA-256>
```

这两个变量配置在冻结新任务的宿主进程，例如 workbench 的正式 refinement 入口、animation-creation-executor 内的图片/视频/效果/创建/SceneSpace 服务，以及执行 A/B prepare 的进程。所有实例应使用同一批准的发布配置。Worker 消费 task 中的完整绑定，不在执行时查询当前 release，不需要为每个任务读取 Git；Worker 镜像必须包含匹配的框架 recipe 和 profile 实现。

显式配置缺少一项、目录不可读或 catalog/文件摘要不符时，新任务明确失败，不能退回镜像默认正文或嵌入的旧方法。宿主发布不可用属于 503；已保存 binding 被改写属于 409，超出大小上限属于 413。生产加载还需验证宿主和 Worker 的实际镜像、工具环境、profile revision 与路由准入一致。

### 每个任务固定内容与恢复

新评价在 durable reservation 或其冻结配置中保存确切 binding 后才提交任务。同一 owner/operation、同一幂等请求、服务重启和未知提交恢复均沿用原内容，不重新选择当前 release。图片/视频技术重试、效果 retry commission、SceneSpace source recovery 或 review continuation 若复用原作品/证据，也继承原 binding；原记录没有 binding 时继续保留没有 binding 的原请求。历史恢复是读取旧记录，不是另设一个可选评价模式。

完整的新创作或用户明确新发起的学习可固定当时批准的内容；发布切换只影响此后第一次冻结的任务。发布失败不能通过换 operation ID 或新 run 悄悄换正文重试。正式 v1/v2/v3 已保存任务按原协议恢复；本轮新 production-review 绑定只用于原有 v4。原 classified picture-v2 专用恢复合同不被改派为图片 v1 Skill。

### 普通评价内容发布

普通方法文案在 `panghu_skills/skills/evaluation/<skill-id>/references/guidance.md` 中维护，并更新入口及来源说明。内容变化应提交到 Git，再编译精确的 40 位提交；不从未提交工作区、可移动分支名或运行时网络地址加载。以下命令在应用仓根目录执行，仅创建本地 release，不构建镜像、不写集群、不切换路由，也不调用模型：

```powershell
$evaluationCommit = git -C D:/github/panghu_skills rev-parse 'HEAD^{commit}'
python -m agent_service.deploy.evaluation_skill_release `
  --source-repo D:/github/panghu_skills `
  --commit $evaluationCommit `
  --content-version review-content-20261129-r1 `
  --output D:/codex-work/evaluation-releases/review-content-20261129-r1
```

`--output` 必须尚不存在。编译器用 `git show <commit>:<path>` 读取五组内容，校验 origin 为 `zmhhaha/panghu_skills`，输出每组的三个文件和 `catalog.json`，再用运行加载器逐组校验并返回 `catalog_sha256`。`content_version` 是便于维护的名称；可信发布身份仍以 Git 提交和各层摘要为准。不能靠手改 catalog 摘要绕过不合格正文。

随后为这份 release 创建新的 **immutable ConfigMap**：`immutable: true`，每个实际文件存成一个合法 data key，用 volume 的 `items[].path` 恢复 `catalog.json` 与 `<skill-id>/SKILL.md`、`<skill-id>/references/guidance.md`、`<skill-id>/provenance.json` 原目录结构。`kubectl create configmap --from-file=<目录>` 不递归子目录，不能直接拿它替代完整的映射。ConfigMap 以 `readOnly: true` 挂载，宿主的 root 与 catalog SHA 同时指向该 release。五组编译结果应作为一个发布单位，不能只挂载单个 Skill 却继续声称完整 catalog 有效。

不可在原 ConfigMap 上原地热改内容。先保留旧发布，再准备新名字的 ConfigMap、更新宿主 Deployment 的挂载和上述两个环境变量，并滚动宿主。切换期间旧任务仍按保存的 binding 恢复；回滚只改变后续新任务的选择，不重写已有绑定。发布记录保存来源 Git 提交、content version、catalog 摘要、ConfigMap 身份，以及实际应用镜像 digest/部署注解。若本次同时更改应用代码，镜像继续按仓库约定使用 `latest`，发布身份记录在 label、annotation 和 digest 中，不自动另建版本 image tag。

首次运行框架加载改造仍要完成实际执行组合准入；不能复用旧任务的准入结论。普通正文迭代在合同、工具、框架 recipe 和评分/门禁接口不变时，沿用同一 profile 名和 revision，以新的内容版本/摘要记录变化，不为每次调文案再建一版评价 profile。新增输入输出字段、工具权限、采样或门禁才属于框架变更，需要相应规格、测试与执行准入。

### 提示词和模型请求证据

`receipt(binding)` 只证明冻结身份，明确返回 `prompt_delivery_verified: false`。`render_text` 的收据记录被替换的原插槽、正文消费字节数、前后文本 SHA 和对应 surface；其中 `prompt_delivery_verified: true` 的范围仅是 **本地正文组成**，不是网络交付或模型理解。

原 Pi 路径由 profile 使用冻结 binding 组成文本，运行时将实际执行 prompt 写到隔离 workspace 的 `task.md`。常规业务结果暂不自动导出该宿主文件或 `render_text` 收据；只保存 binding 或用同一镜像重建 prompt，不能声称已取得实际模型请求的正文交付证明。准入采证应核对实际执行 prompt、冻结 task、宿主/Worker 身份和已完成模型请求的图像证据；缺失时按缺失报告，不能用内容仓提交代替。

能力 A/B 的直接模型路径另外保存 `model-attempt.json`、`model-receipt.json`、`evaluation-skill-delivery.json`，校验实际传输 system prompt SHA 与请求 SHA，且图像交付收据必须绑定同一个请求。它仍明确 `model_understanding_verified: false`，不能推导审美质量已经提升。上述实现验证没有产生新的付费复评，也没有证明音频听感能力。


## 联合策划草案评审

`joint-plan-editorial-review` 用于联合策划提交草案后、资源策划和采纳前。独立 Agent 读取创作要求、顺序镜头、旁白、画面动作、计划时长及采用的参考技法。评审结果逐项记录草案依据、对观众的影响和建议改法。通过后才能策划资源或采纳。需要修改时保留草案和评语，下次统筹时可把意见写进制作要求。关键镜头预览仍负责验证实际读屏时间、声音和画面。

每次提交固定草案摘要、评审报告摘要、Skill 发布标识和 Git 提交。已保存的评审使用原始 Skill 快照恢复，后续新提交可以使用更新的发布版本。制作 WikiSkill 的开关独立于这个评审。

首次启用需要准入 `video.joint-plan-editorial-review.v1`，部署接受独立身份 `video-joint-plan-editorial` 的路由，并编译包含新 Skill 的版本。使用上文的发布编译命令并增加 `--include-joint-plan-editorial-review`。在 Workbench 将评审 Skill 目录和目录摘要指向同一份发布包，配置 `VIDEO_JOINT_PLAN_EDITORIAL_REVIEW_AGENT_URL` 和 `VIDEO_JOINT_PLAN_EDITORIAL_REVIEW_AGENT_TOKEN_FILE` 后，设置 `VIDEO_JOINT_PLAN_EDITORIAL_REVIEW_ENABLED=1`。已接收的旧任务依照提交时的设置继续运行。

## Same-content failure recovery

Stopped failed reviews can explicitly request `mode: "recheck"` through the
existing picture/video project experiment endpoint. This creates one separately
budgeted review (one round, 3600 seconds) using the current frozen evaluation
Skill and the original review input and image bytes. It does not run an author,
render, supplemental observation, or transfer. Provenance records the original
operation, input digest and binding, and the selected current binding. Ordinary
technical retries retain their original frozen content, including historical
unbound requests; retrying a recheck retains its selected binding.

Picture projects also expose `recover-source` for explicitly attributed
technical repairs or reuse of a completed author result. The original reference,
goal, criteria, creation knowledge and failed records are retained. The new
attempt renders the supplied source and reviews it with a frozen current Skill.
Model copies are bounded by both byte size and 1920 by 1080 pixels, with the
original and derived bytes recorded by unified sampling. Previously oversized
reference copies are rederived only in the new attempt and recorded in its
provenance. Repairs are attributed to the operator, never relabelled as a model
output. This changes recovery mechanics, not the existing grading standards.

Picture Agent tasks now follow the attempt's remaining time and admitted route
limit, up to 3600 seconds, instead of an extra 600-second caller cap. Remote clip
sampling retains original and effective requests and measured timestamps;
terminal frame selection never widens the original half-open clip window.
