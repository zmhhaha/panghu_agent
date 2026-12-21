# Canvas 多候选执行开关与接口

`VIDEO_CANVAS_CANDIDATES_ENABLED=0` 关闭双候选的新建；默认 `1`。
也可在 `DirectionStudio(..., canvas_candidates_enabled=False)` 中设置。
开关只在新建的幂等查询之后检查，不改变已冻结任务的继续执行或重放。
单角色旧任务、结构化角色的请求指纹和执行路径保持不变。

显式双候选请求增加 `canvas_candidates: 2`，必须同时包含
`creation_method: canvas-author`、`approve_canvas: true`、`approve_review: true`
和 `canvas_budget`。授权的 `final_review` 至少预留完整动作作者加两次审阅：
3 个任务、3 倍单任务请求上限、4 次渲染、26 张图片，以及 3600 秒加两次
审阅时限；`recovery` 另行保留。两个小稿原子预留共享账号，分别使用独立
namespace、独立请求键、相同简报和空白源码上下文。每稿模型请求上限为授权值与 4 的较小值；执行端每稿硬限两次
渲染（每次至多六图），只要求 frame 0 静态画面及同源表情/全身试画。
小稿沿用 Pi、正式沙箱、图像传输回执和版本库，不使用模拟作者。

工作台响应 `canvas_candidates.items` 展示候选 ID、状态、源码摘要、版本、
可读的独立盲读与风格复核、人工否决。两个独立结论都通过才可晋级。
`selection_sha256` 用于防过期选择；不按提交次序、修订数或差异幅度排序。
候选图：`GET directions/{job_id}/canvas/candidates/{candidate_id}/blind.png`。

`POST directions/{job_id}/canvas/candidates/selection` 使用独立幂等键和：

```json
{"candidate_id":"待选ID或null","rejected_ids":[],"selection_sha256":"当前摘要","approve":true}
```

仅否决时 `candidate_id: null, approve: false`，之后可用新幂等键明确选择另一稿。
同一键只允许重放原操作。否决不可被覆盖。选择前重新检查来源、图片摘要、
两个不同审阅任务的真实收图与源码。晋级表示明确许可进入完整动作制作，
不表示准许发布。只有晋级者作为 `base_module` 进入完整动作，宿主校验角色
源码完全相同。随后仍须独立实景审阅和人工发布许可。M2 派生修订采用自己的
受控编辑边界，可改授权角色范围，保留原观察条件；不会重新选择未晋级稿。

未知供应商用量停止新增付费动作，保留已得图片与错误。一个小稿失败不抹除
另一稿。候选等待期间可用既有 abandon 入口放弃，解除新委托阻塞。
远程响应丢失按原模块请求键和审阅 Commission 操作键查询，禁止另建付费键。
