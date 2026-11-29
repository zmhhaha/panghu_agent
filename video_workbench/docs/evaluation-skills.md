# 原评价内容分组与抽离基线

2026-11-29 开始执行 OpenSpec `improve-video-review-evidence-reliability` 的 P2。P1 共用采样已经验收；本次先清点原内容、保存原件与摘要，并形成第一批可维护的评价 Skill 内容。生产加载、发布和任务冻结接线仍须单独完成验证。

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

内容源基线为应用提交 `84c2f00018b0fea00fba42cc627efee20f082208`。实际服务运行代码仍为已验收的 `528bfd4da2fa791e4ca86588b2117ff6454e2899`；本轮尚未部署新运行代码，也没有替换服务内 WikiSkill 发布版本。

内容仓初始提交 `e07aae4` 已推送，包含五组入口、35 个逐字原文片段及 32 份审计基线。格式、原文/AST 字符串选择、来源 Git 字节与摘要校验通过；独立副本篡改被拒，重新从 Git 检出后再次校验通过。该结果只证明内容可追溯，不证明新内容已被运行任务读取。

制作知识尚未迁移。它现有的规划、作者基础、绘制/段落制作、水墨等领域内容和 WikiSkill 编译流程仍使用原发布、pin 和任务冻结机制。以后可在同一 Git 仓中按用途管理，但不能把评价内容直接混入创作 release。

## 音频的真实边界

正式制作现有视觉模型只接收 PNG/JPEG 样帧。音频已有 WAV/PCM 读取、原录音/旁白绑定、voice/model 一致性、实际时长、混音格式和共同时间线/编码核验；旧 motion 路径另有用户对 alignment 的明确核实。这些检查保持原样。

目前没有可原样抽离的自动听感、发音或自然度评价入口，也不能由编码成功推导出完整声画语义匹配。第一批没有创建一个虚构的“音频听感评价 Skill”，不把技术代码检查改成模型意见。

## 后续接线边界

图片/视频学习虽有 `skill_search/skill_read`，目前读取的是制作知识的冻结目录，不代表已经接入独立评价 Skill。效果评价和正式样帧评价只有 `read_inputs/write`；能力 A/B 走直接模型消息。后续需要在各原入口冻结并交付确切评价内容，不能假定它们已经共用同一种读取工具。

任务必须固定实际评价内容、版本/摘要、原 profile、任务目标和可选领域知识；重启按原件恢复。制作 WikiSkill 关闭不能关闭核心评价，任务明确要求也不能被领域经验覆盖。首次加载改造需要按实际执行组合校验和准入；本地文件或 Git 提交不代表生产已经加载、模型已经读取或评价质量已经改进。

本次没有模型请求、历史付费复评、作品生成、准入任务或生产操作。原评分/比较、问题、停止和门禁含义未改。源文件清单及只读核对材料位于 `D:/codex-work/operations/video-review-skill-extraction-20261129/`。
