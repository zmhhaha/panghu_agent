# 离线核对角色偏好

在仓库根目录用 Python 3 运行，无需数据库、模型服务或网络。依据[复盘](../../canvas-character-experiments-20261220.md)核对[样例](preference-calibration.json)，需查图证摘要时查看 [audit.json](audit.json)。

```powershell
python scripts/calibrate_canvas_characters.py video_workbench/docs/evidence/canvas-character-20261220/preference-calibration.json
python scripts/calibrate_canvas_characters.py video_workbench/docs/evidence/canvas-character-20261220/preference-calibration.json --split holdout
python -m pytest -q tests/video_workbench/test_canvas_character_calibration.py
```

两组数据均来自方一鸣，限本轮授权的像素方块人物实验复盘。工具按组独立输出。造型组仅有一对可比选择，用户选 B，模型选 A。表情组的两条偏好都将本地稿与实验稿比较，两份本地稿之间没有排序。模型对表现力和自然度的分项评语无法换算成整体偏好。五种表情仅记录了两条确定的误读，无法算完整误读率。当前缺少实景复核、保留决定和独立留出角色。

## 录入和读数

- 仅登记明确同意离线复盘的样本，填写来源、稳定角色标识、风格、用户原意和组内候选。只有 `authorization` 为 `offline-review` 且 `revoked` 为 `false` 的组参与统计。撤销时将该组 `revoked` 改为 `true` 并重新统计。此授权仅用于离线复盘，不用于创作、训练、发布或 WikiSkill。
- 在同一清单中用 `split` 区分 `calibration` 和 `holdout`，留出角色须未参与调参。只有显式选择 `--split holdout` 才显示留出结果。相同角色横跨两个集合会报错。
- 先完成无标盲读，再由主持者还原候选编号。分别将盲读和实景复核记录写入 `blind`、`context`。缺失阶段留空，工具不会补全。
- 每个指标返回命中数 `count`、实际观察数 `observed` 和比例 `rate`。无有效分母时比例为 `null`。对比阶段时先核对覆盖对象和分母。

| 指标 | 统计规则 |
|---|---|
| `agreement` | 用户 `user_pairs` 与评审 `pairs` 每对都把较喜欢的稿写在前面。仅统计双方都比较过、判断维度相同的候选对中，选择一致的比例。 |
| `misread` | 预先用 `targets` 声明候选和目标神态。逐项填写 `readings`，记录实际读法和经核对的误读判断。缺失或不确定的观察不填。只有全部覆盖时才计算比例。 |
| `retention` | `decisions` 以候选标识为键，取值为 `keep`、`revise`、`inspect`、`blocked`。只在明确保留或修订的稿件中计算保留比例。补看和技术阻断不进入分母。 |
