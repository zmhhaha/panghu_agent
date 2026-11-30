# 普通正式影片的流式捕获默认值

普通制作可在受信的 `VIDEO_FILM_PRODUCTION_RELEASE_FILE` 中设置以下完整字段。它是运维发布配置，不是模型输出或公开制作请求中的自由参数。

```json
{
  "capture_policy": {
    "schema": "video.film-capture-policy.v1",
    "capture_mode": "streaming-png-v2",
    "capture_lifecycle": "persistent-active-modules-v1",
    "short_timeout_seconds": 3600,
    "long_timeout_seconds": 10800
  }
}
```

该片段应加入原有 `video.film-production-release.v1` 发布文件，其他镜像、runtime、host、资源及技术准入字段仍须准确匹配。模式、生命周期和预算必须与上述值完全一致；未知字段或其他预算会拒绝加载。应用加载后将策略计入制作配置 SHA，并通过 readiness 固定在新运行中。

采用该策略的新普通运行显式使用 `streaming-png-v2` 与持久活动模块，短片（不超过 60 秒）导出预算为 3600 秒；较长影片仍沿用 10800 秒。正常评审的 600 秒是另一项预算，此改动不延长评审、不更换评价 Skill，也不改变统一采样。自动修订的整片导出沿用其源导出的冻结预算。

未包含策略的历史配置保持原身份；其短片预算仍为 600 秒，旧快照、捕获模式、请求摘要及已保存上下文不会被补写或重新解释。运行继续核对其冻结配置，不能通过重启或换当前配置为旧任务取得新预算。低层编译器和 `render_timeout()` 的原默认值保持，显式旧请求不会被静默改写。

普通策略通过受信配置选择模式。现有 `execution_mode` 请求字段仍专用于受精确来源政策约束的 recorded-export 恢复，不能借它绕过普通发布身份，也不能将某次旧运行的恢复授权用于新片。策略本身不授予镜像/runtime/host 技术准入；上线还需核验实际执行器及相应资源准入。

部署这些受信 JSON 时，ConfigMap 应显式设置 `defaultMode: 420`（0644），并将每个文件通过单独的只读 `volumeMounts[].subPath` 挂载到配置路径。整目录 ConfigMap 投影中的文件是符号链接，会被现有 `_ordinary` 文件校验拒绝；不能为迁就挂载而放宽该校验。控制器对应 runtime、hosts、native admission、preview release 四个文件，Workbench 对应 production release、preview release、Manim admission 三个文件。

2026-12-01 已按配置 `07e9a3c204b4e31c05b58a73d93883e288aeed5893175a8f1b125b3acc1e5ae5` 上线并完成实际技术验证：普通全片、局部预览和 Manim capability/readiness 均通过，短片 3600 秒与长片 10800 秒策略生效，业务数据库、历史记录、原 e07 评价与统一采样逻辑保留。当前普通流程停用旧 source/recorded authority selector，旧证据及挂载归档保留。镜像、技术准入、首次挂载失败与严格回退、逐文件挂载修复和实际校验摘要见[本次发布记录](ordinary-film-streaming-release-20261201.md)及其精简证据。

发布时发现的换行差异单独留证：四个采样/评价模块的实际旧/新 raw SHA 与 LF canonical SHA 分开记录，仅允许逐字节 `CRLF` 转 `LF` 后完全相同，原 expected 保留。五个协议模块按本次已审新协议的固定 LF 常量核对，其 83d 实现修复单独保留。正式 DSH 重制影片及其完整音视频、原标准评价和用户艺术认可仍需独立交付验证；本次运行准入和基础设施上线不代替这些结果。
