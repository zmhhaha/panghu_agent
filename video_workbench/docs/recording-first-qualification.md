# 录音前置：M1 离线对齐验收

对应 [v0.5 设计 §7.2](../../agent_service/docs/joint-plan-recording-first-design-20261213.md) 和 OpenSpec `add-recording-first-video-planning`。本工具不创建场景、采用方案或开启试点。只有独立集逐组达标、错配拒绝和超时恢复证据都通过，才允许进入 M2。

## 第二轮独立验收（2026-12-13）

实验根目录 `D:\codex-work\operations\recording-first-m1-20261213`。保留第一轮失败和冻结文件，将其 13 段校准、6 段验收合并为第二轮校准回归集（19 段、75 点）。第二轮另录 11 段、54 点，按 PCM 去重。门槛仍为各组最近秩 P95 ≤ 160 ms、最大 ≤ 200 ms，单条 ≤ 60 秒，外部费用上限 0。结论只适用于下列音色、语言及模型，不是人耳感知测试或线上放量授权。

纯中文使用 [WeNet 单字 CTC](../alignment_wenet.py)，固定 40 ms 发射时钟，直接取强制路径真实帧。模型来自 [k2-fsa 官方发布](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-wenetspeech-yue-u2pp-conformer-ctc-zh-en-cantonese-int8-2025-09-10.tar.bz2)，权重和词表摘要见模块及 `automatic/third/manifest.json`。英文缩写仍走 SenseVoice。只按播读文本预选，不按测量结果挑选模型。纯中文校准回归中，“片刻之后”从提前 210 ms 变为晚 30 ms，“二百七十三公里”从提前 180 ms 变为提前 60 ms。

| 预选主模型 / 独立参照 | 新录音 | 词点 | P95 / 最大分歧 (ms) |
| --- | ---: | ---: | ---: |
| 慧慧英文缩写：SenseVoice / SAPI | 2 | 10 | 155 / 155 |
| 慧慧中文：WeNet / SAPI | 4 | 19 | 65 / 65 |
| 云健中文：WeNet / SenseVoice | 5 | 25 | 120 / 160 |

独立集 3 组均通过，0 漏点、0 人工，最长单次 4.701 秒。英文缩写组样本少且接近上限，不能外推到其他语言或云健混读。证据在 `round2/`：`calibration.json`、`frozen.json`（含模块摘要）、`acceptance.json`。从仓库根目录复核冻结证据，不重新推理：

```powershell
$d = 'D:\codex-work\operations\recording-first-m1-20261213\round2'
$sha = 'bc4cec16a53055cd207f239beb548afb7a227de22cabaf0b563c78a4827ac0a8'
python -B -m video_workbench.alignment_qualification evaluate "$d\holdout.json" "$d\primary\observations.json" --frozen "$d\frozen.json" --sha256 $sha --output "$d\acceptance-recheck.json"
```

报告规范化摘要应为 `0f002cd26576ec683c431cead1b2f11b57bf4fc5987061fce956f862bba086c9`。

第二轮控制实验见 `round2/controls/summary.json`：11 段分别变更音频摘要、播读摘要、节拍摘要、一个样本时长及最后一个词单元，55/55 拒绝。WeNet 子进程实际超时，未对账时零重发，确认停止后用同一 WAV 重试一次，输出摘要不变，新增合成 0 次。M1 自动评价通过，尚未开启 M2 线上试点。

## 第一轮证据（历史）

本地实验根目录为 `D:\codex-work\operations\recording-first-m1-20261213`。录音、模型及人工参考不放入源码库。另存第一轮结果，后续试验不得覆盖。

| 文件 | 含义 |
| --- | --- |
| verified-index.json、verified-inputs.json | 9 段原片实录 108 秒，已核对作业输入和 WAV；另有数字、英文缩写、多音字与长停顿 4 段 |
| calibration-report.json | Zipformer 单模型：原片 9/9，扩展 3/4；英文缩写词表不支持，缺 4 点 |
| calibration-routed-report.json | 按文本预选：含英文缩写的慧慧录音用 SenseVoice，其他用 Zipformer。三个组 13/13 段、49/49 点通过结构校验，尚无人工精度结论 |
| controls/negative.json、controls/timeout.json | 第一轮有结果的 12 段分别错配音频摘要、播读文本摘要、节拍、样本时长、单元覆盖，60/60 拒绝；用真实 WAV 限时终止进程，对账后仅重试一次对齐，未重录 |
| holdout/holdout.json | 6 段新录音，26 点，覆盖相同 3 个分组；原始 PCM 不重复。已按下述机器参照完成独立验收 |

## 自动评价（默认）

按本轮决议，用独立机器证据替代全量人工标注，仅在另做听感研究时使用下方盲听流程。自动模式报告 `measure=machine_agreement`、`reviewed=false`。它判定两套起点是否一致，不能证明发音完全正确或人耳无法察觉。每个点的 `delta_ms` 是主模型减参照，负数表示提前。

清单中每条样本都新增相对路径 `automatic_reference`，原 `reference` 仅提供未标注的原文范围。云健采用另一套模型的完整词级证据；慧慧采用同一音色、文本和 WAV 摘要完全相同的重放事件，按原文字位取 `ticks/10000` 毫秒。不截取词内位置，不插值，不混用人工真值。按主模型、音色、参照来源及版本分组。自动模式的 limits 还必须有 `max_ms`；校准超限不得冻结。

本轮校准发现连续编码中文时强制路径跨过静音。Zipformer 改为逐字保留词首标记，9 段云健的 35 点 P95 从 620 降至 140 ms，最大分歧从 1380 降至 200 ms。保留原报告 `automatic/calibration-report.json` 和复测 `automatic/probe/report.json`。独立评测先固定 `automatic/policy.json`、音频清单及算法，再生成独立参照，封存 `automatic/frozen.json` 后才运行主模型。冻结摘要为 `f2dbd11a0b19277ea2392d0e60be123ef8436722056b5fdd69719c9950f0aee0`。

| 独立验收组 | 点数 | P95 / 最大分歧 (ms) | 冻结门槛 P95 ≤ 160、最大 ≤ 200 ms |
| --- | ---: | ---: | --- |
| 慧慧：SenseVoice / 原生起点 | 5 | 130 / 130 | 通过 |
| 慧慧：Zipformer / 原生起点 | 13 | 210 / 210 | “片刻之后”提前 210 ms |
| 云健：Zipformer / SenseVoice | 8 | 180 / 180 | “二百七十三公里”提前 180 ms |

证据 `automatic/acceptance.json`：6 段均有结果，无漏点，24/26 点分歧不超过 160 ms。各组不足 20 点，最近秩 P95 等于最大值。**第一轮未通过。** 两个异常留作回归样本，修复后另选未见样本，不在本轮结果上重设阈值。

从仓库根目录复算（只读已采集证据，输出文件不得已存在）：

```powershell
$d = 'D:\codex-work\operations\recording-first-m1-20261213'
$sha = 'f2dbd11a0b19277ea2392d0e60be123ef8436722056b5fdd69719c9950f0aee0'
python -B -m video_workbench.alignment_qualification calibrate "$d\calibration-auto.json" "$d\probe.json" --output "$d\automatic\calibration-recheck.json"
python -B -m video_workbench.alignment_qualification evaluate "$d\holdout-auto.json" "$d\automatic\primary\observations.json" --frozen "$d\automatic\frozen.json" --sha256 $sha --output "$d\automatic\acceptance-recheck.json"
```

中文 Zipformer 与双语 SenseVoice 均为**离线**实验，不在生产环境自动回退。后者使用固定版本、16 kHz 单声道 PCM16 和 60 ms 发射帧，仅处理中文及受限大写英文缩写。强制路径与自由识别不等价；缩写样本自由识别漏字，需要额外确认录音是否读全。不能把模型输出抄成人工标注。样本过少、漏读或无法独立判断时先暂停补样。

## 盲听标注（可选，另用副本）

在 Windows 上用真实标注人署名。实验批次先后打开校准集和独立集，不读取识别结果；不带 `--reviewer` 可查进度。

```powershell
$d = 'D:\codex-work\operations\recording-first-m1-20261213'
python -X utf8 -B "$d\listen.py" --reviewer "标注人姓名"
```

输入起点毫秒或两个毫秒值试听，`+20`、`-20` 微调；回车重播，`b` 听起点前，`m` 保存该词首个可听音的起点，`q` 暂停。以同一署名续标。若无法确认，不要猜测或用估时比例补点。

其他批次用 `python -m video_workbench.alignment_listening prepare` 创建单条参考，再用 `listen` 盲听。输入锚点为按原文 Unicode 码点递增且不相交的 `{start,end,excerpt}` 半开区间；参考绑定 WAV 摘要，逐条填写 `reference_ms` 并记录 `reviewer`。

## 人工模式校准与冻结

以下从代码库根目录运行。报告仅允许新建，不覆盖前次结果。

```powershell
python -B -m video_workbench.alignment_qualification calibrate "$d\calibration-routed.json" "$d\observations-routed.json" --output "$d\measured.json"
python -B -m video_workbench.alignment_qualification freeze "$d\calibration-routed.json" "$d\observations-routed.json" --holdout "$d\holdout\holdout.json" --limits "$d\limits.json" --output "$d\frozen.json"
```

- 清单根为 `samples` 数组。每行含唯一 `id`、`voice`、`audio`、`reference`、`audio_input`、`source`、`tags`。路径相对于清单目录。保留原文、实际播读文本和读音映射。校准至少含 9 条 `original`，两集均覆盖 `number/acronym/polyphone/pause`。
- 观测文件根为 `results` 数组，逐条提供相同 ID、`alignment`（相对路径的词级证据，失败为 null）、`manual`、`elapsed_ms` 和 `cost_micros`（约定币种的百万分之一）。保留每次试验的外部调用与墙钟回执，不以推理耗时代替。人工修正不得报为自动成功。
- `reference_pending` 代表缺真值，`incomplete` 代表对齐缺失，均不可冻结。只有 `measured` 后才能评议精度与样本量。按音色、来源、供应商、模型和版本分组，误差为绝对起点差，P95 取升序第 ceil(0.95 × n) 项；不足 20 点时该算法取最大值。
- 审核后创建 `limits.json`，记录整数 `p95_ms`、单次 `timeout_ms`、每组 `max_cost_micros`。100 ms 仅为起始建议。将样本量理由、校准报告及冻结命令打印的规范化 SHA-256 独立留档；不得在正式测量后重新选阈值或模型。

## 独立验收

冻结后才能对独立集按已选来源运行。使用 `video_workbench.alignment_zipformer` 或 `video_workbench.alignment_sensevoice` 的 CLI（本地依赖 NumPy、PyTorch、torchaudio、ONNX Runtime，前者还需要 SentencePiece）。两者要求 `--audio --spoken-text --model-directory --output`；模型与词表需满足模块固定摘要。保留原始报告并将其中的 `alignment` 对象单独写入证据文件。不可因某段测量失败更换该段模型。

```powershell
python -B -m video_workbench.alignment_qualification evaluate "$d\holdout\holdout.json" "$d\holdout\results.json" --frozen "$d\frozen.json" --sha256 $approvedDigest --output "$d\acceptance.json"
```

`$approvedDigest` 必须来自独立留档。任何组缺点、需人工、超时、超预算或超精度门槛均失败。样本、参考、冻结策略或版本不匹配直接拒绝。通过报告仍须附上错配与超时恢复证据。新增模型、音色和来源须重新校准；本轮不能推断其他音色或英文语句也可用。
