"""Conservative, versioned first-draft protection using existing review evidence."""
from copy import deepcopy
import json

from .character_motion_review import structure_finding
from .production_revision_evidence import _frame_roles

POLICY_REVISION = 'creative-local-revision-1'
PRIORITIES = (
    '优先保证动作自然、人物结构和物理关系合理，其次保证叙事与教学意图能被理解，'
    '再看构图和整体视觉，最后处理局部细节。'
    '允许自然动作短暂遮住已读文字。遮住关键教学信息、造成语义误解或持续影响阅读时须修正。'
    '用户明确要求、必检项与关键动作仍须满足。'
)
REVIEW_PRIORITIES = PRIORITIES + (
    '逐项引用可见证据。先沿动作核对肩肘腕、握持、接触与重心，区分合理透视与关节扭曲。'
    '发现人物结构或动作物理问题时，在对应 issue 的 problem 最前标【人物结构】或【动作物理】。'
    '核对文字应在何时被读懂、动作前后是否可读，以及遮挡是否真的影响理解。'
    '复核时检查原问题造成的后果是否消除，有无引入更严重的动作问题。'
    '不要把原建议的避让路径当作必检条件。缺少证据写入 limitations，必检项证据不足须如实标记。'
    '自然短暂遮字且前后可读、无语义影响时无需提修订。如需记录为建议，仅此情形可用 minor clarity，'
    '在 problem 最前标【短暂遮字】，随后用异常帧[遮挡帧ID] 对照帧[此前可读帧ID,此后可读帧ID]，'
    '并说明为何不妨碍理解。所有引用必须来自该条按时间排列的 frame_ids。'
)
REPAIR_PRIORITIES = PRIORITIES + (
    '核对动作前中后的肩肘腕、握持和接触。不能为避字扭曲肢体、改变合理握姿或破坏动作轨迹。'
    '修订建议仅供参考。若文字确需看清，先考虑调整取景、排版或阅读时机。'
)
LOCAL_REPAIR_GUIDANCE = (
    '保留首稿已成立的叙事、表演、构图、镜内变化与视觉亮点。只修复有证据的问题及其共同原因，'
    '在所列时段和相邻动作内作必要修改；同一根因反复出现时检查并修复所有受影响动作。'
    '未受影响的画面和节奏沿用原稿。配音词点、关键动作、必要信息和必检项仍须完整实现。'
    '后续镜头仅因前驱绑定变化而重新提交时，保留原画面，只调整确有必要的衔接。'
    '对照首稿的同时间点预览；有证据的亮点是保留依据，不是新增内容指令。'
)


def add_optional_field(payload, key, value, *, limit=16000):
    """Add a whole optional record only if required author input still fits."""
    candidate = dict(payload, **{key: value})
    if len(json.dumps(candidate, ensure_ascii=False, separators=(',', ':'))) > limit:
        return False
    payload[key] = value
    return True


def append_optional_text(instruction, addition, *, limit=16000):
    candidate = instruction + '\n' + addition
    return candidate if len(candidate) <= limit else instruction


def action_risk(issue):
    return (structure_finding(issue)
            or (issue.get('problem') or '').lstrip().startswith('【动作物理】'))


def incidental_occlusion(issue):
    """Require an explicit assessment and cited, readable controls on both sides.

    The review contract validates frame_ids in time order. Neither the duration
    of a gap nor the mere use of words like "遮挡" establishes its significance.
    """
    if (issue.get('severity') != 'minor' or issue.get('kind') != 'clarity'
            or issue.get('source', 'ordinary') != 'ordinary' or issue.get('required') or issue.get('check')
            or issue.get('beat_id') or issue.get('technique_priority') == 'key' or action_risk(issue)
            or not (issue.get('problem') or '').lstrip().startswith('【短暂遮字】')):
        return False
    ids = issue.get('frame_ids') or []
    symptoms, controls = _frame_roles(issue, ids) or ([], [])
    return bool(symptoms and len(controls) == 2 and ids[0] in controls and ids[-1] in controls
                and set(ids[1:-1]) == set(symptoms))


def partition_findings(issues):
    """Defer minor ordinary defects. Unknown clarity impact remains actionable."""
    actionable, advisory = [], []
    for issue in issues:
        required = (issue.get('source') in {'spatial', 'beat'} or issue.get('required') is True
            or issue.get('technique_priority') == 'key' or issue.get('beat_id')
            or action_risk(issue) or issue.get('kind') == 'continuity'
            or issue.get('kind') == 'clarity' and not incidental_occlusion(issue))
        (advisory if issue.get('severity') == 'minor' and not required else actionable).append(issue)
    return actionable, advisory


def positive_evidence(report):
    """Keep only reviewer-cited first-draft strengths, with the original frame ids."""
    return {key: deepcopy(value) for key, value in report.get('aesthetics', {}).items()
            if value.get('status') == 'positive' and value.get('frame_ids')}


def scene_strengths(report, start, end):
    """Read both ordinary and timeline reviews without inventing a common clock."""
    rows = []
    sources = list(report.get('aesthetic_batches', ()))
    sources.append(dict(aesthetics=report.get('aesthetics', {}), times=report.get('aesthetic_times') or
        {f['frame_id']: f['time_seconds'] for f in report.get('frames', ())}))
    for source in sources:
        times = source.get('times', {})
        for dimension, strength in positive_evidence(source).items():
            ids = [key for key in strength['frame_ids'] if key in times and start <= times[key] < end]
            if ids:
                rows.append(dict(dimension=dimension, review_id=source.get('review_id'),
                    frame_ids=ids, global_seconds=[times[key] for key in ids], evidence=strength.get('evidence', '')))
    return rows


def lost_strengths(before, after):
    """Same-frame selection must not pay for minor gains by losing a known strength."""
    before_times = {f['frame_id']: round(f['time_seconds'] * 24) for f in before.get('frames', ())}
    after_times = {f['frame_id']: round(f['time_seconds'] * 24) for f in after.get('frames', ())}
    lost = []
    for key, strength in positive_evidence(before).items():
        revised = after.get('aesthetics', {}).get(key, {})
        old_ids, new_ids = strength['frame_ids'], revised.get('frame_ids', ())
        if (revised.get('status') != 'positive' or set(old_ids) - before_times.keys()
                or {before_times[k] for k in old_ids if k in before_times}
                    - {after_times[k] for k in new_ids if k in after_times}):
            lost.append(key)
    return lost
