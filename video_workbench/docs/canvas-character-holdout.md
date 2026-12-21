# M3 离线留出审计

本工具不调用模型、渲染器、发布或学习库。它复用 `calibrate_canvas_characters.calibrate`：仅纳入明确 `offline-review` 授权、`revoked: false` 的记录；角色不能跨校准与留出集合，同组未明确表达的排名不推断。盲评与实景复核分别统计偏好一致性、误读和保留率。缺失观察返回 null，不能当作零误读。

从仓库根目录运行：

```powershell
python -m scripts.evaluate_canvas_holdout video_workbench/docs/evidence/canvas-character-20261220/preference-calibration.json
python -m pytest tests/video_workbench/test_canvas_holdout.py tests/video_workbench/test_canvas_character_calibration.py -q
node --test tests/video_workbench/canvas-candidate-controls.test.mjs
```

第一条只读取现存授权复盘。没有独立留出样本时输出空 groups/runs，不能用校准样本冒充留出结果。单测中的 synthetic 样本仅验证计算与拒绝路径，不代表真实用户或角色效果。

有真实离线留出证据后，沿用原 groups 结构，以 `split: "holdout"` 标记未经调参的角色。可在同一 JSON 添加 runs，每个 group_id 最多一项：

```json
{
  "group_id": "actual-authorized-holdout-group",
  "requests": null,
  "renders": null,
  "images": null,
  "cost_usd": null,
  "rollback": {"outcome": "unobserved"},
  "replay": {"new_creation_enabled": false}
}
```

requests/renders/images 和 cost_usd 只填已核实实际用量；未知保持 null。费用不从请求数推算。回退 outcome 可为 not-needed、restored、blocked、unobserved；restored 必须附有效 64 位小写 source_sha256 与 evidence_id。只计入有授权留出组的运行记录，撤销后用量与判断都退出本报告。

关闭新建后，在本地冻结任务重放测试中实际记录 `frozen_input_before_sha256`、`frozen_input_after_sha256`、`output_before_sha256`、`output_after_sha256`。工具要求两对有效摘要分别一致且 new_creation_enabled 严格为 false 才置 replay_verified。布尔相等声明不能替代摘要。此字段核验的是输入离线记录的一致性，工具不会独立证明摘要来源；保留原始运行日志以供追溯。缺少运行记录列入 missing_runs。

当前没有新增真实用户留出结论、没有付费请求，不能声称泛化或上线效果。工作台晋级按钮只给予该稿完整动作制作权限，发布仍须原有许可。

## 工作台本地控件验收路径

手动项目 → 素材阶段 → 导演方案 → 自绘试画 → 独立小稿数量选择“两份”。另行勾选共用预算授权、两作者/四评审授权，使用“填入双稿预算建议”只填写数值，不会勾选任何授权。默认按每次评审 60 分钟估算：总额 10 项任务、136 次请求、12 次渲染、78 张图片、600 分钟；其中终审预留 3 项、48 次请求、4 次渲染、26 张图片、180 分钟，恢复保留原 1 项、16 请求、4 渲染、24 图片、60 分钟。每任务请求上限和评审时限改变时重新计算；若服务端评审超时高于估算，仍需提高额度。具体缺口显示当前值和最低值。

双稿完成后以候选 A/B 显示独立盲读和风格适配理由。仅当前任务、待选阶段可否决或晋级；等待选择期间不能新建委托，可明确放弃原任务。晋级不是发布许可。

正式制作结果 → “已发布角色升级与跨镜头复核”：仅当前且引用自绘角色的相关运行显示。点击读取本项目已发布角色，查看版本与源码摘要，选择新版本，分别确认同角色映射与付费重做授权，再明确确认。重做完成后，按实际调用证据显示受影响段的版本/回执和相关衔接版本；每个段和每个衔接的造型、受光、视线、动作方向、持物、故事状态均需手工选择通过并填实际观察，默认均为未核实。缺证据、任一未填或未通过时不允许继续。

`production-runs-ui.test.mjs` 从真实 index.html 的控件 ID 建立测试 DOM，通过实际 createProductionRunsPanel 绑定的事件走完上述路径；包括非相邻第 1/3 段与两处衔接分别填写 24 项。此验证为 DOM 控件路径测试，不冒充浏览器视觉验收或真实付费演练。
