"""Visual acting review guidance, frozen only for newly admitted reviews."""

from agent_service.contracts import ServiceError, digest


VISUAL_MOTION_REVIEW = (
    '核对用户明示要求、剧情事实、词点时序、动作因果及前镜已建立的持物状态，允许满足原意的等效表演。'
    '未指定的用手、站位、朝向与可移动道具位置由作者决定。'
    '仅评价已供有序帧中有表演的人物及其可见局部，混剪中的空镜不做人体专项。'
    '同景别追踪肩肘腕连接与肢体比例，结合透视、躯干朝向和前后帧区分合理缩短、遮挡与断开。'
    '核对接触前、接触、离开时的握点、物体跟随、脚底支撑、穿插和交接；单帧重叠不等于碰撞。'
    '区分人物左右、画面左右和远近侧，追踪远肩、上臂与前臂的遮挡层次及跨层动作解释。'
    '结合动机检查重心、预备与缓冲、表情节制和画风一致性，不按动作幅度评分。'
    '允许角色原生动作、自绘或其他等效实现，不指定骨架、关节算法、画法或持物手。'
    '引用可见问题帧与期待结果；缺少相关前中后帧时写明未能观察的动作并记证据不足。'
    '角色锁、实际调用、源码或几何报告均不证明连续观看或画面通过。'
)


def verified_performance_calls(calls, version_id):
    """Use the existing authenticated receipt, never a library's availability."""
    if calls.get('status') != 'verified' or calls.get('module_version_id') != version_id:
        return False
    receipt = calls.get('receipt') or {}
    if digest(receipt) != calls.get('sha256'):
        raise ServiceError('character_calls_changed', 409)
    return (receipt.get('schema') == 'canvas-character-calls.v1'
            and any(row.get('frames') for row in receipt.get('calls', ())))


def required_performance(core, request=None):
    """The current frozen task's required actor is evidence of review scope."""
    online = core.get('constraints', {}).get('online_characters') or {}
    return online.get('required') is True or (request or {}).get('require_online_character') is True
