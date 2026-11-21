# panghu_agent 的 codex-work 设计整理

日期：2026-11-21。基于视频代码提交 `faaa09affca3205ecfa46b2204f8d6aa2a017362`，整理分支 `codex/organize-video-design-docs`。本次只整理文档，不改应用代码、运行依赖、部署或效果/知识发布。

## 先读这些

- [通用场景空间、分层、全自动镜头与渐进学习设计](../../video_workbench/docs/scene-space-layer-camera-design.md)：已讨论确认的待实施设计。
- [图片学习](../../video_workbench/docs/picture-learning-library.md)、[视频学习](../../video_workbench/docs/video-learning-library.md)、[三库与效果库设计](../../video_workbench/docs/reference-learning-libraries-design.md)、[通用创作协作](../../video_workbench/docs/general-creative-collaboration.md)。
- [全部来源与主题目录](CATALOG.md) · [来源及摘要清单](manifest.json) · [原始资料引用](SOURCE-REFERENCES.md)。

## 后续事实与历史边界

- 2026-11-21 已有 WikiSkill 第 2 版与五分钟静音影片的真实交付记录，见[交付说明](operations/ink-long-video-20261120/formal/attempt8/DELIVERY.md)。技术交付不表示水墨艺术质量获认可，也不表示已完成人工连续五分钟审美播放。
- 场景世界、对象级网格与分层、统一自动镜头及渐进式空间/镜头学习仍是待实施设计；不因复制文档而成为已上线能力。
- 原文中“未部署”“未完成”“下一步”等保留为当次记录；旧命令和旧镜像身份仅供追溯，不能直接执行。
- 有效规格沿用主仓库映射的 OpenSpec 服务，项目 `ec663f5a-53d3-4a0e-9037-933eb788d183`，`https://openspec.panghuer.top/mcp`。本次不修改服务规格。
- `ink-landscape` 独立仓库资料未导入；没有复制视频、截图、数据库、凭据或原始模型输出。

## 整理范围

- 交接共 59 项：5 份设计归入正式文档路径，53 份历史材料新增归档，1 份与已有文档相同而只建立来源映射。
- 原文件及旧场景工作树的 Git 暂存状态保留。原科学分支和它的未提交 README 不受本次视频文档整理影响。
