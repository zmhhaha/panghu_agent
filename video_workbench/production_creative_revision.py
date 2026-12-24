"""Conservative, versioned first-draft protection using existing review evidence."""
from copy import deepcopy
import json

POLICY_REVISION = 'creative-local-revision-1'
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


def partition_findings(issues):
    """Defer only explicitly minor ordinary defects; required checks remain binding.

    Clarity and established continuity can carry essential information even if a
    reviewer understates severity. Unknown severity is never silently downgraded.
    """
    actionable, advisory = [], []
    for issue in issues:
        required = (issue.get('source') in {'spatial', 'beat'} or issue.get('required') is True
            or issue.get('technique_priority') == 'key' or issue.get('beat_id')
            or issue.get('kind') in {'clarity', 'continuity'})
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
