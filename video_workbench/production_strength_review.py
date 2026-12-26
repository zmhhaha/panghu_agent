"""Verify missing positive citations against the same rendered frames and skills."""
from agent_service.contracts import digest
from agent_service.profiles.video_animation_review import validate_required_visual_checks
from .production_clip_review import ProductionClipReview
from .production_creative_revision import positive_evidence

MISSING = '同帧对照未保留首稿已观察到的亮点'
SKILLS = ('evaluation_skill_sha256', 'aesthetics_skill_sha256')


def _clock(report):
    return {f['frame_id']: round(f['time_seconds'] * 24) for f in report.get('frames', ())}


def _times(clock, item):
    return {clock.get(k) for k in item.get('frame_ids', ())}


def gaps(priors, new):
    """Only positive-to-positive differences in cited positions are eligible."""
    current = positive_evidence(new)
    clock = _clock(new)
    result = {}
    for prior in priors:
        if not all(new.get(k) and new[k] == prior.get(k) for k in SKILLS):
            return {}
        before = _clock(prior)
        for dimension, strength in positive_evidence(prior).items():
            if dimension not in current:
                return {}
            missing = _times(before, strength) - _times(clock, current[dimension])
            if not missing:
                continue
            if not missing.issubset(clock.values()):
                return {}
            entry = result.setdefault(dimension, dict(positions=[], observations=[]))
            entry['positions'] = sorted(set(entry['positions']).union(missing))
            entry['observations'].append(strength.get('evidence', '')[:450])
    return result


def plan(row, base):
    progress = row['review_progress']
    old = (progress.get('comparison') or {}).get('baseline', {})
    new = progress.get('clip', {})
    original = base['review_progress']['clip']
    if not old or not new or new.get('issues') or not progress['comparison'].get('aligned_frames'):
        return {}
    differences = gaps((old, original), new)
    if not differences or any(len(d['positions']) > 12 for d in differences.values()):
        return {}
    ids = {v: k for k, v in _clock(new).items()}
    checks = []
    for key, item in sorted(differences.items()):
        targets = '、'.join(ids[n] for n in item['positions'])
        checks.append(dict(id='retain_' + key, description=(
            f'逐帧核实 {key} 在 {targets} 的可见优点是否保留。原评价仅供定位，按当前图片独立判定。'
            '请在该必检项逐一引用所核对的帧。若该维度确为正向，也请在对应美学维度引用这些证据帧。'
            '有损害或证据不足时如实标明，不得推断。原评价摘录如下。' + ' '.join(item['observations']))))
    return dict(differences=differences, checks=validate_required_visual_checks(checks))


def freeze(row, plan, deadline):
    source = row['review_intent']
    intent = dict(source, operation_id=row['id'] + '-strengths', baseline=None, deadline_at=deadline,
                  required_visual_checks=plan['checks'], visual_relation=row['visual_relation'][:3500],
                  visual_check_scope='核实所列样本中的美学优点是否保留。以当前画面为准，逐项引用实际看到的帧。')
    intent.pop('sha256')
    intent['sha256'] = digest(intent)
    return dict(intent=intent, plan=plan, comparison_sha256=digest(row['review_progress']))


def separate_findings(row, prior, report):
    """Additional findings count against the edit. Never trade away a required repair."""
    clock = _clock(report)
    protected = set().union(*row.get('revision_check_frames', {}).values())
    protected.update(i['frame'] for i in row.get('review_sampling', {}).get('concerns', ()) if 'frame' in i)
    original = {i.get('issue_id') for i in prior.get('issues', ())}
    for issue in report.get('issues', ()):
        positions = _times(clock, issue)
        if (issue.get('severity') != 'minor' or not issue.get('issue_id')
                or issue['issue_id'] in original or issue.get('kind') not in ('composition', 'motion', 'continuity')
                or issue.get('required') or issue.get('beat_id') or issue.get('source') in ('beat', 'spatial')
                or issue.get('technique_priority') == 'key' or not positions or None in positions
                or (issue['kind'] in ('motion', 'continuity') and len(positions) < 2)
                or any(min(positions) <= frame <= max(positions) for frame in protected)):
            return False
    return True


def confirmed(row, prior, new):
    """Do not edit either original review. Accept only explicit, same-frame positive evidence."""
    extra = row.get('strength_review') or {}
    result = extra.get('result') or {}
    report = result.get('clip') or {}
    intent = extra.get('intent') or {}
    missing = gaps((prior,), new)
    if not missing or not report or not intent or result.get('state') != 'completed':
        return False
    if (extra.get('comparison_sha256') != digest(row['review_progress'])
            or intent.get('sha256') != digest({k: v for k, v in intent.items() if k != 'sha256'})
            or intent['clip'] != row['clip'] or intent.get('baseline') is not None
            or intent['evaluation_skill_binding'] != row['review_intent']['evaluation_skill_binding']
            or report.get('source') != new.get('source') or not report.get('source')
            or report.get('stop_proven') is not True or not report.get('model_frame_receipt_sha256')
            or report.get('review_id') != 'clip-review-' + ProductionClipReview._identity(intent, 'clip')
            or any(report.get(k) != new.get(k) for k in SKILLS)
            or report.get('state') != 'completed' or report.get('frames') != new.get('frames')
            or any(a['status'] == 'visible_harm' for a in report.get('aesthetics', {}).values())):
        return False
    clock = _clock(report)
    checks = {c['id']: c for c in report.get('visual_checks', ())}
    if any(c.get('status') != 'passed' for c in report.get('visual_checks', ())):
        return False
    for key, item in missing.items():
        check = checks.get('retain_' + key, {})
        positive = positive_evidence(report).get(key)
        if (not positive or check.get('status') != 'passed'
                or not set(item['positions']).issubset(_times(clock, check))
                or not set(item['positions']).issubset(_times(clock, positive))):
            return False
    return True
