# raea 制作设计与 video-service 正式视频生产优化

2026-11-29

首批工作是让长渲染期间的其他任务继续推进、用同一个 GitHub 仓库记录正式项目，以及让每个镜头有明确的表达目标。三项已列入 OpenSpec 变更 `improve-video-production-project-workflow`，包含提案、设计、规格和待实施任务。应用源码参照 `panghu_agent` 提交 `989d0407c9d1`。11 月 29 日独立发布的统一采样、评价 Skill 冻结和复用原样片的 `recheck` 按发布记录认定，应用提交为 `af530eec1d5a`。

## raea 如何制作这支五分钟介绍片

| 时间 | 片中展示 |
| --- | --- |
| 0:00–1:39 | 画面、字幕、音乐由 TypeScript 编写。Composition 可按帧求值，`useCurrentFrame()` 取得帧号，示例用帧号控制淡入，再通过 `raea render hello.tsx -o hello.mp4` 导出。影片介绍本地 GPU、Rust 与 Bevy 渲染实现。 [视频开场](https://www.bilibili.com/video/BV1Lksg6QETh/?t=0) · [代码示例](https://www.bilibili.com/video/BV1Lksg6QETh/?t=64) |
| 1:40–2:39 | `motion-demo` 用弹簧动画和错峰入场做动效排版。`scene3d-demo` 演示几何、灯光与阴影，并与官方易拉罐示例对照。《英雄之旅》用代码控制长篇讲解的图解、字幕和节奏。 [排版](https://www.bilibili.com/video/BV1Lksg6QETh/?t=100) · [3D](https://www.bilibili.com/video/BV1Lksg6QETh/?t=120) · [讲解片](https://www.bilibili.com/video/BV1Lksg6QETh/?t=140) |
| 2:40–3:39 | 同一项目可实时运行和离线导出。片中以打砖块和官方 Pong 展示输入、物理、状态机和音效。实时和离线共用混音器，本片背景音乐使用 `raea/tone`。《三月十五日》展示角色、镜头和长篇叙事如何由代码组织。 [游戏与音频](https://www.bilibili.com/video/BV1Lksg6QETh/?t=160) · [长片叙事](https://www.bilibili.com/video/BV1Lksg6QETh/?t=200) |
| 3:40–4:19 | Agent 写 TSX、渲染、查看帧、运行 `raea check`、修改后重渲染。视频列出的检查包括对比度、安全区和响度。制作工作区是一个 Git 仓库，成片项目含 `brief.ts`、`plan.org`、`AGENTS.md`、`compositions/long.tsx`、资产和输出。仓库还有 `controllers/` 保存团队规则与交付规格，以及 `shared/components/` 和多个示例项目。 [制作循环](https://www.bilibili.com/video/BV1Lksg6QETh/?t=220) · [目录实拍](https://www.bilibili.com/video/BV1Lksg6QETh/?t=246) |
| 4:20–5:01 | 介绍 macOS、Linux、Windows、本地渲染、Agent 技能与 Pro 云能力。项目当前 README 还记录了浏览、批注、反馈给 Agent 和手动时间线操作。 [视频结尾](https://www.bilibili.com/video/BV1Lksg6QETh/?t=260) · [raea README](https://github.com/shinyobjectz/raea/blob/57373a9901a5c82d39dfc432893314448133d387/README.md) |

raea 文档将本地 GPU 渲染列为设计特点。视频中的速度判断是项目方陈述。若比较引擎性能，应在固定画幅、帧率、内容、资源和目标质量下分别记录运行环境、各阶段耗时和输出差异。 [raea 项目说明](https://raea.io/why/) · [raea 文档](https://raea.io/learn/)

raea 的工作区可以容纳多个项目，也允许为个别项目单独管理版本。TSX 描述构图和随帧变化的内容，已有图片、视频、配音和模型作为媒体引用。代码可以控制素材的裁切、入场、混音和替换，资产处理脚本则记录如何生成或获取素材。《Fingerprints》保留了这种制作方式的公开工程。其分镜、动效和配乐可编辑，原始媒体通过清单和脚本获取。 [工作区](https://raea.io/docs/concepts/workspaces.md) · [Composition](https://raea.io/docs/concepts/compositions.md) · [Fingerprints](https://github.com/shinyobjectz/raea-films/tree/main/fingerprints)

## video-service 的现有基础

| 维度 | 当前源码或已归档证据 | 设计上的缺口 |
| --- | --- | --- |
| 源码与时钟 | HyperFrames 工程包包含确切的模块源码、素材、完整录音和清单摘要，可用全局帧号查询场景、转场及原录音采样区间。生产协调器关联项目、运行、影片、模块与渲染快照。 [工程包](hyperframes-film-project-contract-20261114.md) · [制作协调器](../production_run_store.py) | 正式项目仍缺统一的、可按同一身份检索的 Git 制作记录。当前工作台的源码下载以单镜为单位，ZIP 功能面向静态素材。 [工作台源码](../web/index.html) · [源码与导出路由](../app.py) |
| 作者、渲染与评审 | 正式打磨已有历史草稿、提交时间范围问题和定向修订。场景空间的几何检查、实际 seek 后的动作检查、冻结样帧的视觉评审各有证据范围。 [打磨面板](../web/refinements.mjs) · [场景空间检查](../scene_space_preview.py) · [动作验证](../motion_review.py) · [整片评审](../film_review_proxy.py) | 评审问题在面板上主要按文本展示，仍需把问题、播放位置、受影响模块、修订前后版本和复验结果接起来。 |
| 人与 Agent 操作 | 工作台供人审阅作品，DSH、Hermes 与 Pi 已有 `/api/v1/` 机器调用入口。旧效果库接口文档记录浏览器会话与 CSRF。通用 Agent 服务提供幂等任务、事件、产物清单和恢复。 [效果库接入](animation-lab-agent-api.md) · [通用 Agent 接口](../../agent_service/README.md) | 在现有机器接口中补充正式制作的当前业务版本、下一步可用操作和可回查的结果证据。 |
| 参考学习与知识 | 图片和视频先做参考观察、复现、实际渲染、独立对照评审。换内容由用户认可确切候选后另行发起。采用默认作品、换内容验证和 WikiSkill 发布各有独立身份。 [换内容规则](user-approved-learning-transfer.md) · [WikiSkill 存储](../animation_wikiskill_store.py) | 正式项目可记录固定的 WikiSkill 发布版、实际读取及运行证据。实验的参考、学习结果和候选各沿用自己的生命周期。 |

《雨霁江渚》归档了 300 秒、7200 帧、静音、完整解码和既有 WikiSkill 发布版实际读取证据。该次长片导出超过原一小时限制，恢复复用了 12 个已有模块。归档同时记录了当时的视觉问题和人工连续审阅范围。这是历史正式制作的技术交付实例，所用镜像、分支和录音条件以该次回执为准。 [交付归档](../../docs/codex-work/operations/ink-long-video-20261120/formal/attempt8/DELIVERY.md)

## 第一批优化

### 1. 将视频学习渲染移出协调循环

41 条 B 站参考的运行观察中，`BV1nXJY6yEMn` 的实验 `eb98fb63081749309b59f0d8a2e4c7a4`、操作 `-2` 对应的 8 秒、192 帧样片耗时约 602 秒。另一例 `BV1PanH6WE4o` 的评审已结束，随后约 9 分 34 秒才写回业务状态。视频学习的协调线程会等待当前渲染返回，再推进循环中的其他任务。 [协调循环](../animation_creation_http.py) · [同步渲染](../video_learning_service.py)

- **用同一任务状态记录各阶段。** 记录入队、获配、首帧、最后一帧、编码完成、产物可读、评审完成和业务写回时间。对比入队到首个可审阅版本、末帧到产物可读、评审完成到结果可见。在状态 API 区分渲染执行和等待写回，按短样片、长片及不同后端统计中位数和 P95。
- **独立执行渲染。** 协调器登记持久化渲染操作后返回，渲染器按资源容量限并发执行。长渲染期间，协调器继续提交其他任务的分析，回收创作和评审结果，并更新取消、停止及恢复状态。
- **把结果写回作为有独立指标的步骤。** 以原有运行和产物身份幂等重放写回。产物完成后可以单独暴露其可读状态，有待写回的任务恢复时继续查找原身份。验收同时核对真实停止、同一版本的产物绑定和用户可见状态。

验收时并行运行长渲染和另一项短任务，证明短任务在长渲染结束前完成分析、评审或结果写回。另测执行器重启、重复结果、取消与真实停止。记录排队、渲染和写回的时间，以及产物版本和摘要。 [渲染传输与核验](hyperframes-film-execution-transport.md) · [正式制作账本](production-sequence-ledger.md)

### 2. 所有正式项目共用一个 GitHub 制作仓库

工作台与机器 API 共用 `zmhhaha/video-production-workspace`。正式视频以项目 ID 写入 `projects/<project-id>/`。同一部影片的原始制作、修订及后续评审沿用该项目目录，通过 Git 提交以及业务的 `sequence_id`、`run_id`、`version_id` 关联各版记录。 [正式视频制作仓库](https://github.com/zmhhaha/video-production-workspace)

每个项目可记录原稿和创作简报、已采用方案、逐镜目标、实际出片源码、共享组件或规则版本、输入资产清单、渲染环境、评审报告及最终产物摘要。视频、WAV 和大型资产继续由已有产物服务提供，Git 中的记录携带经授权的稳定定位与 SHA-256。平台开通人或 Agent 的读取与写入仍以现有业务账号和授权范围为准。一次提交应能追到确切业务版本，报错重试应能找到原提交并检查内容。项目之间的并行发布可合并非冲突内容，同一项目的并发修订按既有项目版本冲突语义处理。 [正式版本及序列合同](production-sequence-ledger.md) · [整片输入清单](hyperframes-film-project-contract-20261114.md)

先选一个正式项目，验证初稿和一次修订进入同一项目目录，从 commit 可以回查版本、源码和媒体摘要。对另一项目使用相同目录约定，校验两次写入各自关联的业务项目，并验证旧提交仍可完全回读。

### 8. 每个正式镜头写明表达目标

在统筹方案中让每个镜头形成一句可判断的表达目标，并附支持它的旁白语义、画面主体及关键变化、要传达的因果或数量关系和观众应能复述的内容。示例是「观众能说清预填充可并行处理输入，而解码逐词依赖前序结果」。相应画面先展示输入同时进入计算，再按顺序点亮输出 token，让评审可以检查画面是否在对应旁白时刻显示这两种机制。

采用整片方案时冻结逐镜目标及相应的方案版本。给作者、评审和定向修订提供同一目标，问题记录关联镜头和证据帧。已存在的项目可在重新采用方案或显式修订时补充目标。用户在现有逐镜或整片方案审阅中查看和修改目标，Agent 用同一字段读取。验收至少覆盖两个相邻镜头的目标边界，以及一次不改变旁白语义的局部画面修订。 [统筹与采用](../web/index.html) · [逐镜制作快照](../production_run_store.py)

## 后续优化

| 编号 | 优化 | 实施重点 |
| --- | --- | --- |
| 3 | 可点击的结构化检查问题 | 首轮做字幕截断和安全区。报告提供实际帧或时间段、问题位置、阈值与媒体版本，点击即可把草稿播放器定位到该处。再独立扩展对比度、响度及图解清晰度。几何规则、采样视觉评审和人工审阅分别记录已覆盖范围。 [打磨界面](../web/refinements.mjs) · [场景几何检查](../scene_space_preview.py) |
| 4 | 按依赖局部打磨并定向复验 | 由所选问题确定受影响镜头、转场、依赖素材和音轨范围。共享资产、相邻状态或统一时钟被影响时扩大重检范围。保留前后版本，工作台可按同一时间位置对比。调用现有修订账本及其额度。 [定向打磨接口](../production_refinement_http.py) · [正式制作账本](production-sequence-ledger.md) |
| 5 | 机器可读的下一步 | 在业务 `/api/v1` 的设计中返回当前版本、卡点、已有证据、当前可调用的下一步和需要用户决定的项。沿用共享账号。DSH、Hermes 与 Pi 的报告保留同一个业务操作标识和可回查证据。人继续在现有项目界面操作。 [效果库 API](animation-lab-agent-api.md) · [通用执行接口](../../agent_service/README.md) |
| 6 | 用已采用实录支撑词级节拍 | 从确切录音版本计算或导入对齐，绑定 WAV 摘要，分别记录实际对齐、估算和人工核对。需要跟词出现的字幕、标注与动画读取同一时间轴。换录音后重新检查受影响段落。 [现有音频时钟实验](audio-clock-foundation.md) · [raea 字词同步](https://raea.io/docs/guides/words.md) |
| 7 | 保存并可撤销人工编辑 | 保留人工修改的来源版本、字段或时间范围、原值、新值与记录身份。新候选可与人工修改逐项对比，优先保留已确认的编辑。通过显式操作回到某个历史版本，使用预期 revision 处理并发。 [序列版本规则](production-sequence-ledger.md) · [raea 时间线编辑](https://raea.io/docs/reference/sdk/editor.md) |
| 9 | 分层交付可编辑时间线 | 在核准完整成片的基础上，提供共用全局时钟的分轨画面、旁白或其他实际音轨、SRT、素材与片段索引。首轮核对每轨起止与静音区间、转场及组合回放时长。按明确交付需要再定义可选版本。 [全局帧与音频合同](hyperframes-film-project-contract-20261114.md) · [raea 分轨导出](https://raea.io/docs/reference/cli/export.md) |

正式制作沿用稳定的序列身份及已记录的评审边界。已有整片自动轮次一次、用户追加整片轮次最多两次，明确问题另走定向修改。派生 run、Git 新提交、原录音复用与重新编码继续绑定原序列。技术检查、工具或模型基于采样的评审、人工完整播放及采用分别保留证据。图片和视频参考学习的复现认可、显式换内容验证、默认作品采用和 WikiSkill 发布按各自业务动作记录。 [正式制作序列](production-sequence-ledger.md) · [参考学习规则](user-approved-learning-transfer.md)
