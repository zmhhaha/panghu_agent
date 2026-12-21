# 跨镜头角色升级与复核（M3.3）

升级是人工授权的制作操作，不由发布新角色自动触发。限定当前 owner/project/run，原角色和新角色均须是本项目已完成独立评价及人工发布许可的不可变角色锁；旧锁允许解析已发布父版本，新锁必须是当前有效版本。角色 ID 是任务局部 ID，不能直接比较两个随机 ID 判断同一身份。操作明确记录用户确认的旧、新角色归属映射。

## 操作

`POST /api/v1/production-runs/{run_id}/character-upgrade` 使用既有人类操作权限、制作开关及 `Idempotency-Key`。请求字段为：

```json
{"expected_revision":1,"old_candidate_id":"旧已发布候选","new_candidate_id":"新已发布候选","confirm_same_character":true,"approve_reproduction":true}
```

只接受当前、已完成且全片镜头均已授权的制作。新锁不会覆盖原发布对象。操作保留旧稿、旧调用及旧派单，按宿主真实调用定位受影响镜头及两侧衔接；镜头非相邻也全部扫描。仅对应镜头重新派单，新幂等键不会撞旧任务。未涉及的模块、录音、旁白、film 和制作时间轴保留。既有序列结果仍留在原序列，新结果作为该序列后继绑定，不能借升级重置序列额度。

调用证据来自实际预览浏览器、最终源码归一化摘要、帧号和最终稿图片，经模型收图账本核对，由已签名 worker usage 经 Dispatcher 存入私有角色证据表，再由工作台用认证客户端取回。作者写的计数不算证据。未挂载角色资源的已校验包可确认无引用；旧 worker 没有该回执仍能重放，但已挂载角色且缺调用证据的历史镜头标为 unknown，升级暂停，不能推断无关或自动全片重录。

重建完成后状态为 `needs_input / character_continuity`。普通 GET production run 返回 `character_upgrade`、其摘要及各镜头 `character_call_evidence`。旧内部派单和旧整份镜头对象不暴露给前端。尚未通过的升级不能提交正式全片渲染。

`POST /api/v1/production-runs/{run_id}/character-continuity-review` 使用同样的人类权限，提交当前 revision、`upgrade_sha256`、按 affected_indices 顺序的 scenes 和按 seams 顺序的衔接检查。每个场景带 scene_id、新稿 receipt_sha256、checks；每个衔接带 indices、当前两边 module_version_ids、checks。checks 必须完整提供 appearance、lighting、gaze、action_direction、prop_holding、story_state 六项，每项为 `{"passed":true,"observation":"实际观察"}`。任一项未通过、缺证据或错版均阻断。复核通过后继续原制作流程，普通人工交付权限不变。

保留镜头的旧前驱摘要只可通过服务器从已复核记录建立专用组装许可：绑定当前全部包、旧保留版本、新调用、两边版本、film 和时钟；还要求旧新前驱故事/对象状态完全相同且无过渡模块。仅更新组装边界来源摘要，不修改不可变包。普通组装保持严格前驱一致性。状态改变或带过渡的衔接需要进一步返修支持，当前明确阻断。保留包的旧素材仍从其旧 operation 角色锁和原 Git commit 读取。

当前不支持已有 module_reuse、module_retries、layer_manifests 或 layer_team_budget 的复杂制作升级；一个 run 仅接受一次升级。历史引用缺证时保留原片并报需补证，不伪造回执、不自动追加付费观察。未运行线上、付费模型或真实视频导出；测试使用受控浏览器/传输、停止的合成模型输出与真实本地生产 journal/组装。
