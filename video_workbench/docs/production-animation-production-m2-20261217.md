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

## 本地验证

新增 `tests/video_workbench/test_production_animatic.py`：

- 共享原声、帧窗、内容和预算的两版方案可以保存、读取和幂等重放。
- 关键姿态少于 3 张或超过 5 张、节拍超出帧窗、两个方案节拍安排相同都被拒绝。
- 选择必须绑定审阅凭证和所选节拍；选择不会把粗样提升为正式来源。
- HTTP 接口验证项目归属、列表和选择路径。

当前记录 4 项测试通过。尚未实现真实关键姿态绘制、动画合成、两版可播放粗样生成和工作台入口；因此 M2 任务 2.1.2 仍保持未勾选。
