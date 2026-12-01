# DSH 镜头输出格式失败的同运行恢复

本记录对应原项目 `067e2006-bcb2-4681-b833-ba4efbf98641` 的原 run
`1db2f88d-b683-4ffc-ab4a-e7ad04b70f95`。2026-12-01 的正式恢复入口已接受一次
第三镜头替换意图；提交后观察为 `running/module`、`error=null`，仍未生成本轮整片。
五段录音及前两个完成模块保全。这里确认恢复启动，不确认成片、视觉改善或评价通过。

## 原失败与实现边界

旧第三模块 `e5c32377-711e-4de7-af15-b5232d46b599` 对应 native job
`a47a3309-993a-432b-80d8-1c78a3d5a1f5`。它在期限之前以
`failed/worker_output_invalid` 停止；事件只证实 `collect_output` 的
`invalid_json/strict_json`，没有保留可用的错误输出或更精确语法位置。
artifact 清单为空，manifest、checkpoint 和模块版本均不存在。
旧任务实际执行了 6 次请求，输入 166037、输出 11131、合计 177168 token；
用量完整且具有真实停止证明。没有把这次失败改标为超时或取消。

新增分支沿现有 `GET/POST /api/v1/production-runs/{run_id}/retry-module`，
只允许经过上述证据核实、无有效产物的输出格式失败，每场景最多一次已提交模块重试。
网络只读证据与写事务分离，回写再校验 revision、原 run/child、录音、前序包、
冻结输入及活动/孤立任务。相同幂等键重放返回同一次回执。旧 deadline 和本地
appearance 准入前恢复保持原语义；其他 `agent_failed` 不因此获得重试许可。

## 代码、测试与真实部署

代码基于实际 WB 应用的文档后继 `a32acff73084fdd22dd964fec1a76fb743267565`，
实现提交为 `126bc377d22c2253a9bbc091941edc1a0e160fb3`，最终源码为
`060a37cfe514d828e28fa235c46b2e378ab50c8b`；最后一次提交仅修正测试断言。
六个应用文件是 terminal retry helper、run/store/workflow 接线、历史子任务校验与
API discovery。作者 prompt、profile、Wiki 编译、评价标准和采样实现没有改动。

主回归为 98 项通过，耗时 701.63 秒。最终 GET/discovery 另验 5 项通过，
完整恢复链路、创作指令变更拒绝及 GET-only workflow 另验 2 项通过。
合计 **99 个不同检查、105 次通过执行**，不是单轮 99 项测试。
两次中间失败均为新增测试断言问题，已修正并重跑；本地合成 native 证据及非媒体
导出 fixture 不证明实际模型或画面质量。既有依赖发出一次弃用警告。

只构建、推送并通过完整 Deployment spec CAS 更新一个 WB，使用正常 `latest` 标签，
镜像标签和部署注解记录源码与发行身份，实际部署固定到：

`arm-cluster-master:5000/video-workbench:latest@sha256:c9d78f60673207071c802d2a0b89457f1f789f2d67a61e9364e769ee12a6b932`

健康及就绪检查通过，实际 Pod Ready 且无重启。93 个其他 Deployment 的身份、配置、
Pod 和镜像保全；7 份挂载 ConfigMap 保全。去除投影路径及重复 catalog 后，
16 份原评价文件与 4 份统一采样/交付代码文件的身份保持，业务指纹也通过保全核查。
冻结 Pi/control 源码没有修改或重新发布。

## 正式入口的唯一恢复提交

发布后的只读预检 `terminal-module-retry-preflight-1796100267222850200.json`
确认 eligible、五段录音和两个前序模块。经审查后，调用原正式 POST 一次：

- 项目 revision：`56`。
- 幂等键：`dsh-terminal-module-retry-20261201-1db2f88d-scene3-r1`。
- receipt SHA：`849765d2fc4a4426bfad3844776ed077deb40c1be3820e245fbc806bdfc6dc99`。
- 新第三模块：`3f56be2b-e3b9-4dac-9433-7cabe7b2421a`。
- 原 film SHA：`13dcc2b4394f7862a224f0e709aa295c28c1303197922fb6f5423121978838de`。
- 原 Wiki release：sequence 9，`37347e8c-494f-4aa3-bdc4-9085ca02439e`，SHA
  `1ba4bee11992893b5d7a5f513d1e853b071bffb75bfcde8555b14f80696be52f`。

新 consumer 应绑定 `video-film-module:3f56be2b-e3b9-4dac-9433-7cabe7b2421a`，
旧 consumer 仍属于旧模块。原完整输入 SHA
`5038ce4f4de415c14a139cf3f0812f7f923e1139605a006e87f588b383616eff` 保留；
新完整输入 SHA 可随新 consumer 及 catalog 自摘要合法改变，不能宣称两次输入完全相同。
框架在新本地任务创建和完整输入持久化前校验创作 core，其原 SHA 为
`b45a410c62e58b17193d9bd2fa09423ab7ad9794e25d2faaec18bfd18d15c8ec`；
catalog 除 consumer 和自摘要外必须相同。该发布/提交证据没有收录新完整输入的实际
SHA 或新模型用量，后续应按原任务如实追加。

恢复后 `draft_render_id=null`。OpenSpec 的 12.2、12.3 可记完成；12.4、原影片
9.1/9.2 及原评价 6.3 继续待办。第二影片的九点条件已经关闭，本次不创建第二影片。
本轮未采样、未评价、未修改旧视频，也未声明 WikiSkill 已带来画面改善。

机器可读的证据索引见
[恢复发布与提交记录](terminal-module-recovery-release-20261201.json)。

以上保留恢复启动时的观察。后续原运行、普通自动精修和成片交付核验已完成，见
[WikiSkill 9 正式影片完成记录](dsh-wikiskill9-film-completion-20261201.md)；
最终版没有再次评审或人工认可，不能把流程完成解释为艺术验收通过。
