"""Verify missing positive citations against the same rendered frames and skills."""
from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_review import (
    MAX_FRAMES, validate_required_visual_checks, validate_visual_checks,
)
from .production_clip_review import ProductionClipReview
from .production_creative_revision import positive_evidence

MISSING = '同帧对照未保留首稿已观察到的亮点'
FULL_MISSING = '完整引用帧补查未通过'
DISPUTE = '争议亮点完整核对未通过'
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


def _complete_clock(report):
    clock = _clock(report)
    if (not 1 <= len(clock) <= MAX_FRAMES or len(clock) != len(report['frames'])
            or list(clock.values()) != sorted(set(clock.values()))
            or any(abs(f['time_seconds'] * 24 - clock[f['frame_id']]) > .0001 for f in report['frames'])):
        raise ValueError('invalid comparison clock')
    return clock


def _retention_results(new, extra, *, disputed_axis=None, retained_advisory=False, incidental_axis=None):
    """Both the check and the aesthetic opinion must cite every requested position."""
    result, proposal = extra['result'], extra['plan']
    report = result['clip']
    clock = _complete_clock(new)
    if (result['state'] != 'completed' or result.get('comparison') is not None
            or any(c.get('status') == 'needs_revision' for c in new.get('visual_checks', ()))
            or report['frames'] != new['frames'] or report['source'] != new['source'] or not new['source']
            or any(not new.get(k) or report.get(k) != new[k] for k in SKILLS)
            or set(report['aesthetics']) != set(new['aesthetics'])):
        return {}
    for review, advisory in ((new, disputed_axis), (report, disputed_axis if retained_advisory else incidental_axis)):
        if (review['state'] != 'completed' or review['stop_proven'] is not True or review['issues'] != []
                or not review.get('model_frame_receipt_sha256')
                or any(a['status'] != ('advisory' if k == advisory else 'positive')
                       or not a['frame_ids'] or None in _times(clock, a)
                       for k, a in review['aesthetics'].items())):
            return {}
    required = validate_required_visual_checks(proposal['checks'])
    checks = {c['id']: c for c in validate_visual_checks(report['visual_checks'], clock, required)}
    if checks.keys() != {'retain_' + k for k in proposal['differences']}:
        return {}
    statuses = {}
    for key, item in proposal['differences'].items():
        check = checks['retain_' + key]
        positions = item['positions']
        opinion = report['aesthetics'][key]
        if retained_advisory and (not check['reason'].strip() or not opinion['evidence'].strip()
                or set(positions) != _times(clock, check) or set(positions) != _times(clock, opinion)):
            return {}
        if (check['status'] not in {'passed', 'insufficient_evidence'}
                or not 1 <= len(positions) <= MAX_FRAMES or positions != sorted(set(positions))
                or any(type(n) is not int for n in positions)
                or not set(positions) <= _times(clock, check) & _times(clock, report['aesthetics'][key])):
            return {}
        statuses[key] = check['status']
    return statuses


def _unresolved_strengths(row):
    """Recover uncertainty only when a complete positive citation set adds evidence."""
    extra = row['strength_review']
    intent = extra['intent']
    progress = row['review_progress']
    report = extra['result']['clip']
    if (progress['state'] != 'completed' or intent['clip'] != row['clip']
            or intent['frame_indices'] != list(_complete_clock(progress['clip']).values())
            or dict(freeze(row, extra['plan'], intent['deadline_at']), result=extra['result']) != extra
            or report['review_id'] != 'clip-review-' + ProductionClipReview._identity(intent, 'clip')):
        return set()
    statuses = _retention_results(progress['clip'], extra)
    return {key for key, status in statuses.items() if status == 'insufficient_evidence'}


def _full_checks(differences, clock):
    ids = {n: k for k, n in clock.items()}
    checks = []
    for key, item in sorted(differences.items()):
        targets = '、'.join(ids[n] for n in item['positions'])
        description = (
            f'请结合 {targets} 逐帧核实 {key} 的原有优点是否保留。不同镜次分别观察可见内容，'
            '按完整动作和构图关系核对，不要求所有细节同时出现在一帧。'
            '在本检查项逐一引用指定帧。若该维度确为正向，在对应美学维度也须引用这些帧。'
            '缺失、损害或证据不足时据实标明。以下原评价仅供定位，按当前图片独立判断。\n'
            + '\n'.join(item['observations']))
        checks.append(dict(id='retain_' + key, description=description))
    return dict(differences=differences, checks=validate_required_visual_checks(checks))


def full_plan(row, base):
    """Include the full positive context from each prior, never just the citation gap."""
    try:
        pending = _unresolved_strengths(row)
        if not pending or row['strength_review']['plan'] != plan(row, base):
            return {}
        progress = row['review_progress']
        old, new = progress['comparison']['baseline'], progress['clip']
        original = base['review_progress']['clip']
        clock = _complete_clock(new)
        if (list(_complete_clock(old).values()) != list(clock.values())
                or ProductionClipReview._comparison(new, old)['aligned_frames'] != progress['comparison']['aligned_frames']
                or len(progress['comparison']['aligned_frames']) != len(clock)):
            return {}
        differences = {}
        for key in sorted(pending):
            positions, observations = set(), []
            for prior in (old, original):
                if prior['state'] != 'completed' or prior['stop_proven'] is not True:
                    return {}
                strength = prior['aesthetics'][key]
                if strength['status'] == 'positive':
                    if not strength['frame_ids'] or not strength['evidence'].strip():
                        return {}
                    positions.update(_times(_complete_clock(prior), strength))
                    observations.append(strength['evidence'])
            missing = row['strength_review']['plan']['differences'][key]['positions']
            if not set(missing) < positions or not positions.issubset(clock.values()):
                return {}
            differences[key] = dict(positions=sorted(positions), observations=observations)
        return _full_checks(differences, clock)
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, ServiceError):
        return {}


def full_confirmed(row, base=None):
    """Keep the original verdicts intact and verify only the separate full-citation report."""
    try:
        extra = row['full_strength_review']
        new = row['review_progress']['clip']
        differences = extra['plan']['differences']
        pending = _unresolved_strengths(row)
        if (not pending or pending != differences.keys()
                or extra['plan'] != _full_checks(differences, _complete_clock(new))):
            return False
        for key, item in differences.items():
            missing = row['strength_review']['plan']['differences'][key]['positions']
            if not set(missing) < set(item['positions']):
                return False
        report = extra['result']['clip']
        advice = [k for k, a in report['aesthetics'].items() if a['status'] == 'advisory']
        axis = None
        if advice:
            # An incidental observation must never demote an earlier strength
            # or stand in for a requested positive citation on either pass.
            axis, = advice
            original = base['review_progress']['clip']
            old = row['review_progress']['comparison']['baseline']
            if (axis in row['strength_review']['plan']['differences'] or axis in differences
                    or any(r['aesthetics'][axis]['status'] not in {'advisory', 'visible_harm'}
                           for r in (original, old))
                    or not report['aesthetics'][axis]['evidence'].strip()):
                return False
        statuses = _retention_results(new, extra, incidental_axis=axis)
        return statuses == {key: 'passed' for key in pending}
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, ServiceError):
        return False


def _disputed_axis(original, old, new):
    """Only one advisory can be rechecked, where the two original verdicts disagree."""
    if any(set(r['aesthetics']) != set(new['aesthetics']) for r in (original, old)):
        return None
    keys = [k for k, a in new['aesthetics'].items() if a['status'] != 'positive']
    if len(keys) != 1:
        return None
    key = keys[0]
    pair = {r['aesthetics'][key]['status'] for r in (original, old)}
    if (pair in ({'positive', 'visible_harm'}, {'positive', 'advisory'})
            and new['aesthetics'][key]['status'] == 'advisory'):
        return key
    return None


def _disputed_plan(row, base):
    progress = row['review_progress']
    old, new = progress['comparison']['baseline'], progress['clip']
    original = base['review_progress']['clip']
    axis = _disputed_axis(original, old, new)
    if (not axis or row.get('strength_review') or row.get('full_strength_review')
            or progress['state'] != 'completed' or base['review_progress']['state'] != 'completed'
            or new['issues'] != [] or any(c['status'] == 'needs_revision' for c in new.get('visual_checks', ()))
            or not original.get('source') or original['source'] != old['source']):
        return {}
    clock = _complete_clock(new)
    before = _complete_clock(original)
    aligned = _complete_clock(old)
    if (list(clock.values()) != row['review_intent']['frame_indices']
            or list(clock.values()) != list(aligned.values())
            or len(progress['comparison']['aligned_frames']) != len(clock)
            or ProductionClipReview._comparison(new, old)['aligned_frames'] != progress['comparison']['aligned_frames']):
        return {}
    for review in (original, old, new):
        if (review['state'] != 'completed' or review['stop_proven'] is not True
                or not review.get('model_frame_receipt_sha256')
                or any(not new.get(k) or review[k] != new[k] for k in SKILLS)):
            return {}
    # The first assessment may use other sample IDs. Match original images by time.
    hashes = {before[f['frame_id']]: f.get('sha256') for f in original['frames']}
    if any(f.get('sha256') != hashes[n] for f in old['frames']
           if (n := aligned[f['frame_id']]) in hashes):
        return {}

    ids = {n: k for k, n in clock.items()}
    differences = {}
    for key, current in new['aesthetics'].items():
        if not current['frame_ids'] or None in _times(clock, current):
            return {}
        positions, observations = set(), []
        for label, review, times in (('原片初评', original, before), ('原片同帧复评', old, aligned),
                                     ('修订主评', new, clock)):
            opinion = review['aesthetics'][key]
            if key != axis and (review is new or opinion['status'] != 'positive'):
                continue
            cites = _times(times, opinion)
            if not cites or not cites.issubset(ids) or not opinion['evidence'].strip():
                return {}
            positions.update(cites)
            note = f"{label}（{opinion['status']}）{opinion['evidence']}"
            if review is new:
                if not opinion['suggestion'].strip():
                    return {}
                targets = '、'.join(ids[n] for n in sorted(cites))
                note += f"\n原建议涉及 {targets}。{opinion['suggestion']} 请依据画面独立判断，保留异议。"
            observations.append(note)
        if positions:
            differences[key] = dict(positions=sorted(positions), observations=observations)
    return _full_checks(differences, clock)


def disputed_plan(row, base):
    """Keep the frozen clock and cite both sides of a single disputed aesthetic axis."""
    try:
        return _disputed_plan(row, base)
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, ServiceError):
        return {}


def _repaired_continuity(row, base, axis):
    """An advisory can coexist with retaining an explicitly rechecked strength.

    Only allow the original minor continuity defect at its exact cited times,
    with the same failed check and a documented repair on the revision.
    """
    old = row['review_progress']['comparison']['baseline']
    original = base['review_progress']['clip']
    new = row['review_progress']['clip']
    report = row['disputed_strength_review']['result']['clip']
    damage = original['aesthetics'][axis]
    before, paired, clock = map(_complete_clock, (original, old, new))
    positions = _times(before, damage)
    if (damage['status'] != 'visible_harm' or old['aesthetics'][axis]['status'] != 'positive'
            or not report['aesthetics'][axis]['suggestion'].strip()
            or len(positions) < 2 or positions != _times(clock, new['aesthetics'][axis])
            or not positions <= _times(paired, old['aesthetics'][axis])):
        return False
    for source, times in ((original, before), (old, paired)):
        issue, = source['issues']
        if (not issue['issue_id'] or issue['issue_id'] != original['issues'][0]['issue_id']
                or issue['severity'] != 'minor' or issue['kind'] != 'continuity'
                or issue.get('required') or issue.get('beat_id') or issue.get('technique_priority') == 'key'
                or None in _times(times, issue) or not positions <= _times(times, issue)
                or (source is original and positions != _times(times, issue))):
            return False
    prior = {c['id']: c for c in old['visual_checks']}
    revised = {c['id']: c for c in new['visual_checks']}
    for key, targets in row['revision_check_frames'].items():
        failed, fixed = prior[key], revised[key]
        if (targets and set(targets) <= positions and failed['status'] == 'needs_revision'
                and positions <= _times(paired, failed) and None not in _times(paired, failed)
                and fixed['status'] == 'passed' and fixed['reason'].strip() and _times(clock, fixed) == positions):
            return True
    return False


def disputed_confirmed(row, base):
    """Require explicit double citations without changing either advisory or its score."""
    try:
        proposal = disputed_plan(row, base)
        extra = row['disputed_strength_review']
        if not proposal or proposal != extra['plan']:
            return False
        new = row['review_progress']['clip']
        axis = _disputed_axis(base['review_progress']['clip'], row['review_progress']['comparison']['baseline'], new)
        retained = extra['result']['clip']['aesthetics'][axis]['status'] == 'advisory'
        if retained and not _repaired_continuity(row, base, axis):
            return False
        statuses = _retention_results(new, extra, disputed_axis=axis, retained_advisory=retained)
        return statuses == {k: 'passed' for k in proposal['differences']}
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, ServiceError):
        return False
