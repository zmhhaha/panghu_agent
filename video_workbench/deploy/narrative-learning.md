# 剧本和分镜学习库部署

两库由 `video-workbench` 进程处理，任务、校正历史和逐条发布记录写在工作台 PVC 的 `/data/workbench-narrative/libraries.db`。源码和媒体草稿共用工作台镜像的发布周期。生产镜像使用 `video-workbench:latest@sha256:…`，以 Git 修订和镜像摘要标记部署。

## 中断恢复与验证选材

工作台在同一学习库中保存任务租约和阶段结果，每 30 秒续约一次。工作进程退出后，接替进程可在 90 秒租约过期时接管任务。自动接管沿用原任务的一小时时限。已完成的原片获取、模型回答、目标选择和对照结果按任务及输入摘要复用。完成、失败或转入等待新素材后清理临时结果。升级前的任务缺少保存点，仍按原有时限处理。

模型请求发出后若未收到可保存的答复，接替进程会保留此前的结果 24 小时。学习详情页提示再次计费风险。确认重试时，界面调用受鉴权保护的 `POST /learning-libraries/{library}/resume`，提交原任务的 `kind`、`job` 和新的 `request_id`。相同请求重复提交只恢复一次。

自动选材先检查异题材的目录摘要。若没有匹配，最多再检查八个已有稿件的片段。初选样本缺少画面证据时，跳过并记录原因，每轮最多验证三个样本。找不到合适素材后等待新来源。明确指定的目标保留原选材，只有用户选择“解除指定并自动选材”后才重新匹配。

## 工作台配置

| 变量 | 启用时的配置 |
| --- | --- |
| `VIDEO_NARRATIVE_LEARNING_ENABLED` | `1` 启用新任务，默认 `0` 可读已有记录和已发布技法。 |
| `VIDEO_NARRATIVE_PUBLICATION_MODE` | `automatic` 在剧本或分镜学习成功后自动收录有原片依据的技法，供正式制作选用。切回 `reviewed` 可恢复对照验证和人工批准流程。未配置时为 `reviewed`。 |
| `VIDEO_NARRATIVE_SOURCE_DNS` | 集群用 `alidns`，由工作台的媒体客户端使用可信 DoH 常量解析公开 B 站与 CDN 地址。本地默认 `system`，也支持 `cloudflare` 和 `google`。 |
| `NARRATIVE_ASR_MODEL_DIR` | 只读挂载模型目录，生成器使用 `/opt/video-narrative-asr`。 |
| `LLM_BASE_URL` | 集群内 `http://llm-service.llm.svc.cluster.local`。 |
| `LLM_MODEL` | 已验收文本和图像输入的 Responses 别名，例如 `custom-guarded`。 |
| `LLM_SERVICE_TOKEN_FILE` | 工作台专用 caller token 的只读文件，生成器使用 `/run/secrets/video-narrative-llm/token`。本地进程可改用 `LLM_SERVICE_TOKEN`。 |
| `VIDEO_NARRATIVE_REVIEW_CALIBRATED` | 默认 `0`。验收评语与人工判断的一致性达到要求后，可设为 `1` 启用文字复评。 |

当启用值、DNS 选择、模型凭据、媒体工具或 ASR 资产配置不完整时，应用在启动时报告对应错误。模型的网络和能力需要在部署环境中实测。禁用新任务时，查询和既有数据的人工验收仍可继续。

启用自动收录时，工作台也会根据已有的成功学习记录补录技法，供正式制作当即检索。

模型客户端向配置的 origin 发送 `POST /v1/responses`。集群中该请求经过 `llm-service` 的 Service TCP 80 端口，转发至 Pod 的 TCP 8000。当前集群的 `custom-guarded` 别名指向原生 Responses 的 `gpt-6.2-sol`。切换或启用专用 caller 后需要实测它能接受文本和内嵌图片。

## 转写资产

正式制作的 `VIDEO_NARRATIVE_AGENT_INPUT_MODE` 默认为 `structured`，适用于支持 `narrative_wikiskills` 字段的 Worker。现有集群的分镜、解说及联合策划 Worker 使用 `style` 模式。工作台按项目目标选取已收录的技法，在原风格文本末尾附加能放进该路由 4000 字符风格预算的技法摘录，附原片标题与证据时间点。完整原片链接保留在学习库可下载的 `SKILL.md`。操作记录保存实际发送的条目及摘要，后续重放沿用提交时的文档。

联合策划 Worker 的活动路由接入 `video-joint-plan-v9` 后，将工作台的 `VIDEO_JOINT_PLAN_NARRATIVE_ATTRIBUTION_ENABLED` 设为 `1`。新任务会随输入发送可引用的技法和整剧本案例标识。候选方案的「WikiSkill 采用记录」展示策划选用的条目、镜头、成稿摘录和选用理由，并支持人工补记验证。

有公开字幕时优先读取字幕。无可用公开字幕时，使用工作台镜像中固定版本的 `sherpa-onnx` 按音频窗口转写。ARM64 工作台基于 CPython 3.13，构建时从 `PYPI_INDEX_URL` 安装 `sherpa-onnx==2.0.3`、其同版本的原生核心和 `numpy==2.2.6`，再检查 Zipformer CTC 调用入口。模型沿用字词对齐试验使用的 `sherpa-onnx-zipformer-ctc-small-zh-int8-2025-07-16`，包含 `model.int8.onnx`、`tokens.txt` 和 `bbpe.model`。应用每次启用时核对文件长度和 SHA-256，项目的 `alignment_zipformer.py` 记录了预期值。

将这三个文件放到专用模型 PVC 根目录，确保工作台 UID 10001 可读后以只读方式挂载。可在带运行库的环境预检目录。

```sh
python -m video_workbench.narrative_runtime --verify-assets /opt/video-narrative-asr
```

## Kubernetes 配置

新环境可在工作台部署生成器追加 `--narrative-enabled --narrative-model custom-guarded`，并通过 `--narrative-publication-mode automatic` 启用自动收录。默认引用同命名空间中的 `video-narrative-asr` PVC 和 `video-narrative-llm-token` Secret。Secret 键为 `LLM_SERVICE_TOKEN`，凭据应通过现有 Vault 和 ExternalSecret 流程单独投递。需要引用其他名称时，分别使用 `--narrative-asr-claim` 和 `--narrative-token-secret`。

生成器会添加 `llm-client=true` Pod 标签和独立的 `video-workbench-narrative-egress`。后者放行 `llm` 命名空间的 `llm-service` Pod TCP 8000，以及工作台访问公开媒体和选定 DoH 所需的公有 TCP 443。应用层仍按固定来源验证链接、按真实公网地址连接，并校验 TLS。原有工作台策略继续提供集群 DNS 和已接通的业务能力。

现有集群部署已有正式制作、发布快照和评价配置。更新时从生成结果取新增的环境变量、只读卷、`llm-client` 标签和独立网络策略，合并到实时 Deployment，同时更换已验证的新镜像摘要。构建采用日常工作台单角色构建流程，使用指定 Git 修订的 `agent_service`、`video_workbench`、`service_auth` 完整源码和 `video_workbench/Dockerfile`。发布窗口避开任务运行，等待单副本 `Recreate` 就绪后再从实际 Pod 回读镜像摘要。

启用功能的线上验收需要确认专用 PVC 与 caller 就绪，使用该 caller 向 `llm-service` 验证文本和图像输入，再从工作台各提交一条可公开访问的 B 站视频。剧本验收覆盖无公开字幕的学习，分镜验收核对原片时间点。在自动收录模式下，学习完成后检查两库的 `SKILL.md` 和正式制作的技法引用。在人工批准模式下，分镜学习还可检查可播放的 A/B 草稿。
