# 普通正式影片流式捕获上线记录（2026-12-01）

普通正式影片、局部预览和既有 Manim 资源的当前发布配置已上线。最终只读验收返回 `verified=true`，确认 Workbench 能读取本次配置，并通过实际 control 与 creator 的能力接口取得 ordinary、preview、Manim 三项可用结果。原始服务器验收文件 SHA-256 为 `f9f5945f26dbed6622f08248b77f28df1f3a29b183b72858decbc7d40ae98110`。

本记录覆盖执行能力、技术准入和发布后验。它不表示新正式影片已经完成，也不表示视觉效果、连续观看、配音听感或艺术质量获得认可。结构化摘要及实际证据身份见 [ordinary-film-streaming-20261201.json](evidence/ordinary-film-streaming-20261201.json)；配置契约见 [ordinary-film-streaming.md](ordinary-film-streaming.md)。

## 当前发布身份

所有镜像继续使用 `latest` 标签，以实际 digest 和源码 revision 区分发布。

| 组件 | 实际镜像 digest（SHA-256） |
| --- | --- |
| 普通影片 renderer | `d011818fb29d612d96ad0e665c0aaf28cdec6357410ba5f819a2eda43ccd0e5c` |
| 局部 preview renderer | `5f3ec37616c433450f526be01312f8836c9cf9e5bbcfb56fc958ca06b9057a51` |
| Workbench | `d4ad0689885c27ce75d6b76ef7eba0ef00b42fea1c13056b2bd47abb1ce2898c` |
| creator | `b8bf85d464c1aa9caff618ca65f07b0097648c06873b19f304268cf7c5080333` |
| control | `04e7e1e5f9637e8034c97ed3fedffdffd8b05afd510209dcac604bb34a22a3e9` |

Workbench 和两类 renderer 的源码 revision 为 `fa3cfefff5ad3942f2445fd85cbab2cced9f4eb2`；creator 为 `83d410c1f1b11523973e37ca9edb6c023569307d`。当前配置 SHA 为 `07e9a3c204b4e31c05b58a73d93883e288aeed5893175a8f1b125b3acc1e5ae5`，最终两角色发布计划 SHA 为 `891f8dbef0a19f99ac3dd80bfa2abd62d2c76db2e9fad994d8e764249c37f4cf`。

控制服务的镜像保持原身份；此次更新它加载的受信 runtime、host、普通与预览技术准入文件。creator 的镜像和显式 Manim admission 参数在独立步骤完成切换，后续 Workbench/control 发布继续将 creator 作为受保护服务。

## 实际执行与独立媒体核验

技术材料来自同一份既有、已停止的 16 秒 / 384 帧源项目，保留其模块、资源、原始录音和全局时钟。没有为本次技术准入新增作者、评审或 Cairo 资源生成任务。

| 场景 | 实际证据 |
| --- | --- |
| 普通完整导出 | 新 native 镜像完成 384 帧 / 16 秒，原录音与时钟绑定通过；独立验证器完整解码 AV，核对逐帧捕获和导出收据，并成功停止。 |
| 局部预览完整导出 | 新 preview 镜像完成全局帧区间 `[204,216)`，输出 12 帧 / 0.5 秒；保留原全局时间和对应旁白区间，独立 AV/收据核验通过且验证器停止。 |
| native 取消 | 观察到同一实际 Pod 内的 browser 与 `ffmpeg image2pipe` 后，使用原 Job UID 前置条件执行 foreground delete，并确认 Job 和所属 Pod 均不存在。 |
| preview 取消 | 独立 replacement scope 使用原内容的 `[0,384)` 区间；同进程观察实际 browser/encoder 后立即检查仍在运行、执行一次 UID foreground delete，并取得物理不存在证明。 |

第一次 preview 取消样例只有 48 帧。虽然真实观察到 browser/encoder，它在 DELETE 准入前已正常完成；保护条件拒绝了操作，未写 DELETE intent，也没有发送 DELETE。该事实按 `completed_not_cancelled` 保留，不能计作取消成功。replacement 使用新 Job、Pod、快照和独立计划；没有改写旧样例或重新运行两个完整导出。

完成媒体与成功取消的证据经独立核对后，得到 native 技术准入 `6f7029d5c29f212669fee481000a26d9732c569ad32980126a33a95f884dc1ee`、preview 技术准入 `e41d327f678d94e45a973ba87017510b4baa9d97e1357f9b22c15034d70ea712`。这些身份表示实际执行与停止能力，不授予作者角色能力或人工认可。

## 复用同一次 native 输出建立 Manim consumer 证据

本次复用上述已完成的 native MP4、capture、快照和收据，结合既有 producer 的真实 `get` / `envelope` 结果及原 consumer package，纯计算构建新 consumer admission。没有为封存 admission 再生成一份影片或 Manim 资源，也未构造业务 Store/服务来伪造验证。

新 admission 为 `54feb58d28c85a5cdda6a8986e156efa827d3ae04f889830d87e08a2d645775d`。六个证据文件写入独立的内容寻址目录：新目录 `0755`、六文件 `0444`；既有目录只允许精确回读，不覆盖、补写或改权限。随后使用实际 creator `b8bf…` 镜像，以 UID/GID `10001` 将已安装的 leaf 目录直接只读绑定，运行纯 `validate_admission` 并取得成功退出及停止证明。creator 启动时再次验证实际目录，能力接口报告加载相同 admission。

Workbench 镜像声明的匿名 `/data` 卷曾触发纯封存验证器的精确 mount 检查。后续检查仅接受已创建容器对应的那一个实际匿名、本地、独占且为空的卷，前后均留证；没有重建 seal 容器或把业务 PVC 作为该例外。creator 验证镜像不声明这一自动卷。

## 上线恢复与路径检查

首次 control 发布将新 ConfigMap 整目录投影。Kubernetes 补入 `defaultMode=420`，且目录内文件通过 symlink 投影，现有普通文件路径检查因此拒绝加载，control 未正常启动。路径检查保持严格，没有改成允许 symlink。

该次原计划、单次 intent 与失败证据保留。运维通过带 UID、resourceVersion 和原 spec 测试的严格 CAS，将 control 恢复到原模板并确认恢复，再从原就绪基线建立独立的新计划。最终两角色均显式设置 `defaultMode=420`，将这一批新配置的每个 JSON 文件分别用 `subPath`、`readOnly` 挂载；其他旧挂载和历史证据继续保留。

发布门禁读取实际数据库的只读事务和逻辑行摘要。Workbench 覆盖主库、production runs、refinement、sequence 工作表、资源节点、Git preview 与 outbox；control 明确读取 `motion-render-jobs.db` 的 `motion_operations` / `motion_scenes.state` 和 `cleanup_pending`。历史 sequence events 不被误当作活动任务；缺表、未知状态和未完成 drain 均不会被归为 idle。最终验收记录业务数据库与历史保全。

最后一次只读验证器清理阶段发现 `ManimFilmResourceClient` 没有 `close()` 方法。修正仅将验证器的唯一 `finally:client.close()` 改为 `finally:pass`，保留该客户端按单次请求管理连接的实际语义；其他验证代码字节未改，应用、数据库和业务规则均未改。重跑只读后验取得上述 `verified=true` 收据。

## 捕获策略、原评价和字节身份

当前普通制作显式使用 `streaming-png-v2`、`persistent-active-modules-v1`。不超过 60 秒的导出预算为 3600 秒；较长普通影片为 10800 秒。实际能力验证覆盖 720/1080/1440 帧返回 3600 秒、1800/7200 帧返回 10800 秒。控制端仍报告最大 300 秒影片能力。预算加载与时钟策略验证不等于已生成五分钟成片；本次实际技术媒体仍是上述 16 秒全片和 0.5 秒预览。

原 `production-review@e07`、音频评价范围与统一采样分工保持。运行时可用、技术 completed、AV 可解码或 Wiki 绑定均不替代实际评价，更不等于用户艺术认可。

四个受保护模块 `native_sampling.py`、`visual_sampling.py`、`evaluation_skill_delivery.py`、`learning_review_reliability.py` 的实际旧/新原文字节分别留存。新镜像由 LF 变为 CRLF，raw SHA 确实变化；只做 将 CRLF 字节对转换为 LF 后逐字节相等，不解码、裁剪或替换其他字符，双方裸 CR 均为零。后验分别记录 `raw unchanged=false` 和 `CRLF-only preserved=true`，没有修改原 expected 摘要或伪称 raw 未变。

五个共享制作协议模块则核对本次新 runtime 的既定 LF source pins。这是此次协议对齐的验证，不能据此声称它们与旧 creator 源码均未变化。实际镜像的 raw CRLF 摘要与 LF canonical 摘要分别记录；其 LF canonical 值与原冻结 expected pins 相等。评价 Skill 的逻辑文件也逐项核验，投影目录时间戳变化不被当作内容变化。

## 此记录尚未完成的工作

本记录时 Full R2 仅有正常入口一次 `mode=full` 启动证据，发布、正文、来源与 reader 后验由其独立任务负责，本文不声明它已 published。DSH 原项目《阳光的八分二十秒》的新版正式制作验证仍为 pending，尚未启动；它须在真实全量知识验收后，通过新策划明确冻结获验的新 release，并按原评价和音频标准完成正式交付。技术上线和现有测试媒体不替代这项正式验证。
