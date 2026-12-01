# 原评审帧与统一采样记录的本地映射

这里保存 D 盘本地取证修正中的纯映射函数副本及一个只读 CLI，不是服务代码或评价
Skill。原函数字节 SHA 为
`07e9fbc8cd49685016fac3748d66f8e577f69a1efa30f8c784ba74b85df89520`。
副本与已验证的本地函数逐字节一致，没有修改框架、原工具或原留存证据。

评审输入的 `frame_id/file_name/time_seconds/sha256` 与采样器的
`frame_id/original.file_name/timestamp_seconds/sha256` 是不同 schema；应核对
明确映射、原字节、尺寸、mode、RGBA 摘要和时钟语义，不能对两种字典要求全等。
采样时间仍是 requested decode grid，不声称测得源视频原始 PTS。

在保留相应私有证据的本机，可以只读复核已经留存的 23 张 JPEG：

```powershell
$proofRoot = 'D:/codex-work/operations/video-case-quality-20261130/implementation-video-r1/formal-artifact-verification/dsh-review-b3af48e8-20261201-r2-captured-proof'
python -B ./verify_saved_frames.py --review-input "$proofRoot/bundle/inputs/animation-review-input.json" --sampler-manifest "$proofRoot/retained/creation/sampling-manifest.json" --images "$proofRoot/bundle/inputs"
```

CLI 只核对这两组帧记录及已有图片，不访问服务，不抽取新帧、不转码、不执行场景
源码、不提交模型，也不写回原件。Pillow 用于解码已有图片。它不替代完整的来源、
e07、真实 native 图像传输或最终媒体审计，尤其不能把初稿评审推广为最终版评审。

完整本地复现仍使用原 D 盘工具，先按完成记录的机器证据索引核对其 SHA：

- `formal-artifact-verification/collect_captured_retained_review_r2.py` 从明确选中的不可变只读捕获重新组织证据，不联网。
- `formal-artifact-verification/audit_saved_review_r2.py` 对原 retained review 和实际成片 lineage 做完整独立审计。
- `formal-artifact-verification/verify_collected_media.py` 核查已收集媒体，完整音视频及 WAV 解码有单独回执。
- `formal-artifact-verification/test_retained_frame_binding_r2.py` 已验证实际 23 帧及错误字段、字节、语义和绑定的拒绝。

实际审计报告保留 `review_covers_final_source=false`、`audio_listened=false`、
`continuous_playback_watched=false` 和 `artistic_acceptance=false`。这里不提交私有
捕获、图片、视频、模型响应或服务凭据；没有这些原件时，不能冒称复现成功。
