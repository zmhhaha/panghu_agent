# 有声影片的失败阶段续做

使用现有 video-service 服务身份访问 `GET /api/v1/production-api` 查看合同。
`GET /api/v1/production-api/docs` 返回本说明。公开 `/api/v1` 入口由服务网关转发，
认证后的读取不创建任务。写操作仍使用现有服务写权限和 `Idempotency-Key`。

## 读取正式制作状态

`GET /api/v1/projects/{project_id}/production-status` 返回
`video.production-status.v1`。默认显示与当前内容一致的最近 run，找不到时
显示最近的历史 run。传入 `?run_id=...` 可查看同一项目的指定 run。
两种读取均通过 `selection.adopted` 返回项目采用的正式版本和播放地址，
并在 `links.adopted_video` 提供播放入口。

- `project` 给出当前 revision 和已采用方案。 `planning`、`run` 和
  `refinements` 保留各自的状态、阶段、错误及原操作链接。
- `next_actions` 给出运行中任务的读取路径和可用写接口。写接口附有已知的精确输入、
  仍需提供的字段和幂等键位置。
  `required_input` 中的点号用于表示嵌套字段，例如 `findings.issue_ids`。
  需要人工决策的采用和精修操作带有 `requires_human_confirmation`。
- `recovery` 报告旁白、模块和导出接口的本地预检结果。 `eligible` 表示原件及停止
  条件符合该预检。实际执行仍由旧接口重新核对 revision、原件和远端准入。
- `links` 提供原录音、模块包及已完成草稿。 `confirmations` 给出待采用的
  方案或待完整观看的草稿。整片播放入口只供人工查看，评审发现沿用原证据身份。

响应丢失时读取同一个项目和 run。写操作重放沿用原请求及原幂等键。

## 采用正式视频版本

`GET /api/v1/projects/{project_id}/production-selection` 返回当前 `revision`、
已采用的 `adopted`、可用版本和采用历史。每个版本包含原 run、正式制作序列、
影片版本、文件 SHA-256 和播放路径。首次采用前，`revision` 为 `0`，
`adopted` 为 `null`。

人工观看并确认版本后，向同一个路径 POST 所选的 `version_id` 和读取到的
`expected_selection_revision`，并提供 `Idempotency-Key`。采用记录有自己的
revision，由独立的读写接口保存。发生 revision 冲突时，重新读取得到当前采用结果。
采用影片后，状态 API 提供的 Agent 精修动作使用该影片的确切来源。Git 改动登记版本
可采用和播放，其素材来源暂不支持 Agent 精修。

## 续做缺失镜头

先读取项目及原任务，使用**当前项目 revision**：

```http
GET /api/v1/projects/{project_id}
GET /api/v1/production-runs/{run_id}
GET /api/v1/production-runs/{run_id}/retry-module
POST /api/v1/production-runs/{run_id}/retry-module
Idempotency-Key: <one persistent recovery request key>
Content-Type: application/json

{"expected_revision":26}
```

`26` 仅为请求示例。该操作继续原 run，不重新生成方案、配音或已完成的镜头。
GET 预检只覆盖本地指令超限失败的原产物和恢复条件，不创建工作，
`eligible=true` 也不代表远端执行当前可用。POST 会重新检查项目 revision
及全部证据；后续普通制作流程会在实际新增任务前重新检查远端准入。
已提交后因期限取消的旧 POST 分支保持原合同，不由这项 GET 预检背书。
支持已提交模块因期限取消且有真实停止证明的恢复，也支持前镜完整源码交接
在本地准入前报 `film_appearance_reference_instruction_too_large` 的恢复。
其他失败不能仅凭错误名称相似调用。

服务在准入前校验所有录音的真实 WAV 字节、SHA、时长、文本、设置及原音频任务
的完成/停止证据，校验连续已完成模块的原源码包、资产、前驱、输入、目标和配置。
本地失败必须确实没有模块操作或远端提交，也不能有活动、未知或孤立的写入。
项目、冻结方案和原影片时钟必须一致。失败不会自动重配音或从头重做。

恢复会保存原失败意图和摘要，生成新的后缀请求键，并记录旧配置与实际继续配置
的受限交接。已完成模块仍保留原创作身份。只对缺失镜头使用当前准入的结构化
前镜交接；完整前镜源码、依赖和状态放入类型化上下文，保持旧录音时钟及 film SHA，
不截断源码，不改成静音，也不把源码塞回有限长度的指令。
类型化输入上限为 2MiB，单份源码文件上限为 512KiB；超限仍会明确拒绝，
恢复不会通过截断原件降低输入大小。

响应丢失时，先 GET 原 run，再用**相同**幂等键和原请求正文重放来恢复同一次请求。
不得通过换键、新建项目或新建 run 猜测性重试。revision 冲突或完整性拒绝应保留
证据并调查原因，不能修改数据库状态绕过。

可下载原始产物自行核验：

- `GET /api/v1/audio-versions/{version_id}/audio` 返回原 WAV。
- `GET /api/v1/film-module-versions/{version_id}/package` 返回经所属项目、源码和摘要校验的完整原模块包。
- `GET /api/v1/projects/{project_id}/production-workspace` 返回已归档的工作区版本。

旧 batch 保持原来冻结的 WikiSkill release；新知识发版不会静默切换旧影片。
本次恢复预算只覆盖缺失镜头和一次整片导出，不自动启动额外改片，也不占用或
伪造自动打磨轮次。调用方以后可以显式请求现有打磨流程。
恢复成功与视觉通过分开记录；未执行独立评价时必须记录为未评价。
成片真正完成后，已有评审流程使用共用采样及原 `production-review` Skill；
视觉模型看的是样帧，配音绑定、时钟和编码检查不等于自动发音或听感评价。

## 所有镜头完成后的单次续导出

若有声影片的全部模块、原录音均已完成，但整片导出失败，可先读取
`GET /api/v1/production-runs/{run_id}/retry-export`。预检只核对本地原件与真实
停止记录，不提交任务、不查询作者或远端准入。实际重试接口为：

```http
POST /api/v1/production-runs/{run_id}/retry-export
Idempotency-Key: one-persistent-export-retry-key
Content-Type: application/json

{"expected_revision":26,"timeout_seconds":3600,"execution_mode":"streaming-png-v2"}
```

请求中明确传入 revision 与执行预算。显式流式续导出不得超过
3600 秒，且不能超过这次精确执行准入授权的预算。原有默认值、历史非流式上限
及旧操作的冻结期限保持原样；续导出会创建独立的新期限。
旧导出必须已处于失败终态且有停止证明，活动、未知、孤立或无停止证据的工作
会阻止重试。项目内容、录音、全部模块包、资产、时钟、目标及 WikiSkill 绑定
均重新校验。服务保留原失败操作、snapshot、期限和完整原 run，持久保存一次
续导出 receipt，然后以新导出键继续同一个 run。响应丢失时复用原幂等键。

该 receipt 只允许 **0 个作者任务、0 份新录音、1 次新整片导出**，不会换项目、
换影片、补画或自动改片。作者配置与原包保持原身份；显式流式捕获走独立准入的
导出配置、执行端与日志。服务未配置这一执行准入时会拒绝，不能将模式字段发给
旧执行端。新导出成功后沿用现有序列登记及评审入口，仍不声称已完成视觉评价。

## 预览 Git 中的镜头改动

用 `GET /api/v1/projects/{project_id}/production-workspace/git-previews` 读取
`bases` 和 `previews`。从已归档基线选出 `base_version_id` 和 `scene_id`，
向同一路径 POST 当前项目的 `expected_revision` 和完整的 40 位小写
`commit_sha`，并提供独立的 `Idempotency-Key`。

用同一路径 GET 观察原预览的状态。完成后读取 `preview_url`。新预览从
`media_start_seconds=0` 播放；`start_seconds` 和 `end_seconds` 是对应的原片时钟，
范围包括受影响的转场。历史预览省略 `media_start_seconds`，播放时使用原片时间。
人工确认后，使用新幂等键向
`POST /api/v1/projects/{project_id}/production-workspace/git-previews/{preview_id}/register`
发送预览请求采用的原 `expected_revision`。新预览会进入 `registering`，从冻结的修改导出整片。
继续轮询到 `registered` 后读取 `registered_version_id`。失败后保留预览，并通过
`registration_error` 返回登记错误。请求响应丢失时，用原幂等键及原请求恢复同一次提交。

## 用实际旁白触发关键词动画

从 `GET /api/v1/audio-versions/{version_id}/word-alignment` 读取录音的时间轴。
使用现有写权限向同一路径 POST `video.word-alignment.v1` 产物。
服务校验录音摘要、实际朗读文本和原文映射。模型时间保留待人工核对状态。
工作台在试听这份录音时同步高亮，并可查看每个单元的字符范围。

调用 `POST /api/v1/projects/{project_id}/production-runs` 时使用已完成的原制作
`reuse_audio_from_run_id`、`audio_mode: "narration"`、当前方案及修订号。
可明确提交 `word_keywords` 数组，每项包含 `scene_id`、`spoken_start`
及右端不包含的 `spoken_end`，按实际朗读文本的 Unicode 字符位置计数。
例如 `{"scene_id":"scene-id","spoken_start":3,"spoken_end":5}`。
所选范围必须与实际时间单元边界一致。HyperFrames 将录音时间加上镜头前留白，
并在该镜的实际帧上显示选定关键词。原任务的录音直接复用。
