"""Bounded evidence checks for gaps inside a shot on the 24 fps review clock."""
from bisect import bisect_right
from math import isclose

from agent_service.contracts import ServiceError
from agent_service.profiles.video_animation_review import (
    MAX_FRAMES, validate_required_visual_checks, validate_visual_checks,
)


def _evidence(report, indices, checks):
    """Reject missing or shifted samples, including a changed reference order."""
    if (report.get('state') != 'completed' or report.get('stop_proven') is not True
            or report.get('issues') != [] or any(
                a['status'] == 'visible_harm' for a in report.get('aesthetics', {}).values())):
        return {}
    frames = report['frames']
    if (not 1 <= len(indices) <= MAX_FRAMES or len(frames) != len(indices)
            or indices != sorted(set(indices)) or any(type(i) is not int or i < 0 for i in indices)):
        return {}
    clock = {}
    for i, frame in zip(indices, frames):
        if not isclose(frame['time_seconds'] * 24, i, abs_tol=0.0001, rel_tol=0):
            return {}
        clock[frame['frame_id']] = i
    if len(clock) != len(indices):
        return {}
    results = validate_visual_checks(report['visual_checks'], clock, checks)
    if any(c['status'] == 'needs_revision' for c in results):
        return {}
    return {c['id']: (c['status'], {clock[k] for k in c['frame_ids']}) for c in results}


def _samples(left, right):
    """Bracket both ends and the middle. A brief contact can fall near either end."""
    mid = (left + right) // 2
    step = min(3, max(1, (right - left) // 4))  # at most 1/8 second
    return list(dict.fromkeys(n for n in (
        mid, right - 2 * step, right - step, left + step, mid - step, mid + step,
        (left + mid) // 2, (mid + right) // 2,
    ) if left < n < right))


def _plan(row):
    sampling = row['review_sampling']
    intent = row['review_intent']
    indices = sampling['frame_indices']
    if sampling['incomplete'] or indices != intent['frame_indices']:
        return {}
    original = validate_required_visual_checks(intent['required_visual_checks'])
    results = _evidence(row['review_progress']['clip'], indices, original)
    if not results:
        return {}
    revision = row.get('revision_check_frames', {})
    spatial = {q['id'] for q in row.get('required_visual_checks', ())}
    # Staged beats and technique decisions retain their own assessment.
    cited = {key: refs.union(revision.get(key, ())) for key, (status, refs) in results.items()
             if status == 'insufficient_evidence' and (key in spatial or key in revision)}
    if not cited:
        return {}
    manifest = row['snapshot_manifest']
    offset = manifest['frame_window']['start_frame']
    start = max(manifest['shot_start_frame'], (manifest.get('incoming_transition') or {}).get('end_frame', 0))
    end = manifest['shot_end_frame']
    chosen = set().union(*cited.values())
    if not chosen.issubset(indices) or any(not start <= i + offset < end for i in chosen):
        return {}

    # Prefer a gap independently cited by several checks. Never interpolate across a cut.
    cuts = set(sampling.get('action_cuts', ()))
    cuts.update(round(t * 24) for t in (row.get('diagnostics') or {}).get('transitions', ()))
    gaps = []
    for a, b in zip(indices, indices[1:]):
        if b - a < 4 or any(a < cut <= b for cut in cuts):
            continue
        keys = {k for k, refs in cited.items() if {a, b} <= refs}
        if keys:
            gaps.append((a, b, keys))
    required = {}
    context = []
    while pending := cited.keys() - required.keys():
        if not gaps:
            return {}
        a, b, keys = max(gaps, key=lambda g: (len(g[2] & pending), g[1] - g[0]))
        if not keys & pending:
            return {}
        additions = _samples(a, b)
        # A single terminal pose can hide a brief contact just before release.
        chosen.update(additions[:3])
        context.extend(additions[3:])
        for key in keys & pending:
            required[key] = sorted(cited[key].union(additions[:3]))
    if len(chosen) > MAX_FRAMES:
        return {}
    chosen.update(context[:MAX_FRAMES - len(chosen)])
    return _proposal(original, required, chosen)


def _proposal(original, required, chosen):
    checks = []
    for original_check in original:
        key = original_check['id']
        if key not in required:
            continue
        times = '、'.join(f'{n / 24:.6f}' for n in required[key])
        description = (
            f'按本次图片独立复核。依据片段时间，逐一引用 {times} 秒的对应帧，并引用判断所需的其他帧。'
            '分镜后只核对当前可见部位，用同镜动作前后核实体积、连接、遮挡与接触顺序。'
            '画外部位不能推断。原问题缺少可比视图、关键时刻或接触证据时，仍记证据不足。'
            '下列原检查中的旧帧编号仅供定位，引用本次帧 ID。\n' + original_check['description'])
        checks.append(dict(id=key, description=description))
    return dict(frame_indices=sorted(chosen), checks=validate_required_visual_checks(checks),
                required_frames=required)


def plan(row):
    try:
        return _plan(row)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, ServiceError):
        return {}


def passed(row, proposal, report):
    """Only a verified supplement can close all the targeted evidence gaps."""
    return _passed(plan(row), proposal, report)


def _passed(expected, proposal, report):
    if not proposal or proposal != expected:
        return False
    try:
        results = _evidence(report, proposal['frame_indices'], proposal['checks'])
        return all(results[k][0] == 'passed' and set(required) <= results[k][1]
                   for k, required in proposal['required_frames'].items())
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, ServiceError):
        return False


def _uncovered_views(row, prior):
    """Find a cited action interval per missed view. Never bridge a camera cut."""
    sampling = row['review_sampling']
    indices = sampling['frame_indices']
    cuts = sorted(set(sampling.get('action_cuts', ())).union(
        round(t * 24) for t in (row.get('diagnostics') or {}).get('transitions', ())))
    peaks = {w['frame'] for w in sampling.get('visual_motion_windows', ()) if w['kind'] == 'motion'}
    intervals = {}
    for a, b in zip(indices, indices[1:]):
        view = bisect_right(cuts, a)
        if b - a >= 4 and view == bisect_right(cuts, b):
            intervals.setdefault(view, []).append((a, b))
    targets = {}
    for key, required in prior['required_frames'].items():
        for gaps in intervals.values():
            cited = [(a, b) for a, b in gaps if a in required and b in required]
            if not cited or any(a < n < b for a, b in cited for n in prior['frame_indices']):
                continue
            # A measured change at the right endpoint makes the approach worth covering.
            gap = max(cited, key=lambda ab: (ab[1] in peaks, ab[0] in peaks, ab[1] - ab[0]))
            targets.setdefault(gap, set()).add(key)
    return targets


def _expanded(row, prior):
    if 'context_review' in row:
        extra = row['context_review']
        result = extra['result']
        if extra['plan'] != prior or result['state'] != 'completed' or result.get('comparison') is not None:
            return {}
        previous = _evidence(result['clip'], prior['frame_indices'], prior['checks'])
        if not previous or any(status != 'insufficient_evidence' for status, _ in previous.values()):
            return {}
    targets = _uncovered_views(row, prior)
    required = {k: set(v) for k, v in prior['required_frames'].items()}
    chosen = set().union(*required.values())
    if not targets or len(chosen) + len(targets) > MAX_FRAMES:
        return {}
    windows = []
    for (a, b), keys in sorted(targets.items()):
        mid = (a + b) // 2
        step = min(3, max(1, (b - a) // 4))
        positions = [mid, mid - step, mid + step, a + step, b - step, *_samples(a, b)]
        windows.append((keys, list(dict.fromkeys(i for i in positions if a < i < b))))
    # Each uncovered view gets a midpoint before any receives an adjacent pose.
    for level in range(max(len(points) for _, points in windows)):
        for keys, points in windows:
            if level >= len(points) or len(chosen) == MAX_FRAMES:
                continue
            chosen.add(points[level])
            for key in keys:
                required[key].add(points[level])
    # Retain optional old neighbours when the new views leave budget for them.
    for n in prior['frame_indices']:
        if len(chosen) < MAX_FRAMES:
            chosen.add(n)
    return _proposal(row['review_intent']['required_visual_checks'],
                     {k: sorted(v) for k, v in required.items()}, chosen)


def expanded_plan(row):
    """Preserve the first plan's mandatory positions and distribute spare frames among views."""
    try:
        prior = _plan(row)
        return _expanded(row, prior) if prior else {}
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, ServiceError):
        return {}


def expanded_passed(row, proposal, report):
    return _passed(expanded_plan(row), proposal, report)


def valid_contact_frames(frames):
    return (type(frames) is list and 0 < len(frames) <= MAX_FRAMES
            and all(type(n) is int and n >= 0 for n in frames) and frames == sorted(set(frames)))


def _contact_plan(original, required, indices, cuts, frames):
    """Bind each added position to a gap bracketed by two citations from the same view."""
    if not valid_contact_frames(frames) or set(frames).intersection(indices):
        return {}
    covered, refs = set(), {}
    for key, cited in required.items():
        anchors = sorted(cited)
        added = {n for a, b in zip(anchors, anchors[1:]) if not any(a < c <= b for c in cuts)
                 for n in frames if a < n < b}
        if not added:
            return {}
        covered.update(added)
        refs[key] = sorted(cited | added)
    chosen = set().union(*refs.values())
    if covered != set(frames) or len(chosen) > MAX_FRAMES:
        return {}
    return dict(_proposal(original, refs, chosen), contact_frames=list(frames))


def original_plan(row, *, contact_frames=None):
    """Distribute original-shot spatial checks over cited gaps, including multiple gaps per view."""
    try:
        sampling = row['review_sampling']
        indices = sampling['frame_indices']
        intent = row['review_intent']
        if sampling['incomplete'] or indices != intent['frame_indices'] or row.get('baseline_id'):
            return {}
        original = validate_required_visual_checks(intent['required_visual_checks'])
        results = _evidence(row['review_progress']['clip'], indices, original)
        required = {c['id']: set(results[c['id']][1]) for c in row['required_visual_checks']
                    if c in original and results[c['id']][0] == 'insufficient_evidence'}
        if not required:
            return {}
        manifest = row['snapshot_manifest']
        offset = manifest['frame_window']['start_frame']
        start = manifest['shot_start_frame']
        end = manifest['shot_end_frame']
        visible = max(start, (manifest.get('incoming_transition') or {}).get('end_frame', 0))
        chosen = set().union(*required.values())
        if any(not visible <= i + offset < end for i in chosen):
            return {}
        cuts = set(sampling.get('action_cuts', ()))
        cuts.update(round(t * 24) for t in (row.get('diagnostics') or {}).get('transitions', ()))
        cuts.update(start - offset + round(t * (end - start)) for t in row.get('directed_cuts', ()))
        if contact_frames is not None:
            return _contact_plan(original, required, indices, cuts, contact_frames)
        windows = []
        for a, b in zip(indices, indices[1:]):
            keys = [key for key, refs in required.items() if {a, b} <= refs]
            if not keys or b - a < 4 or any(a < c <= b for c in cuts):
                continue
            mid = (a + b) // 2
            step = min(3, (b - a) // 4)
            windows.append((b - a, keys, (mid, mid - step, mid + step)))
        if (len(chosen) + len(windows) > MAX_FRAMES
                or set(required) != {k for _, keys, _ in windows for k in keys}):
            return {}
        windows.sort(key=lambda w: -w[0])
        for level in range(3):
            for _, keys, positions in windows:
                if len(chosen) < MAX_FRAMES:
                    n = positions[level]
                    chosen.add(n)
                    for key in keys:
                        required[key].add(n)
        return _proposal(original, {k: sorted(v) for k, v in required.items()}, chosen)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, ServiceError):
        return {}


def original_passed(row, proposal, report):
    frames = proposal.get('contact_frames') if isinstance(proposal, dict) else None
    return _passed(original_plan(row, contact_frames=frames), proposal, report)
