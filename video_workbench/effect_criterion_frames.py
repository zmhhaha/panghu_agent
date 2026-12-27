"""Criterion time points for the effect library's 24 fps native JPEG review."""
from __future__ import annotations

import re

from agent_service.contracts import ServiceError
from agent_service.profiles.video_animation_method import MAX_FRAMES
from .animation_observation import MAX_FRAME_TOTAL_BYTES, MAX_IMAGE_BYTES
from .visual_sampling import uniform_indices


FPS = 24
OVERVIEW = 12
_NUMBER = r'[0-9]{1,6}(?:\.[0-9]{1,6})?'
_POINT = re.compile(
    rf'(?<![\d.:\-−])(?P<list>{_NUMBER}(?:\s*(?:、|,|，|和|与|及|至|到|–|—|~|～|-)\s*{_NUMBER}){{0,23}})'
    r'\s*(?P<unit>毫秒|秒|ms\b|s(?:ec(?:onds?)?)?(?![a-z])|(?=(?:和|与|及)\s*(?:末帧|最后一帧)))'
    r'|(?P<edge>首帧|第一帧|(?<=[比较与])开场|末帧|最后一帧|\b(?:first|last|final) frame\b)', re.I)


def criterion_times(standards):
    """Only explicit times/edges. No estimates from prose, durations or coordinates."""
    rows = {}
    for item in standards:
        times = {}
        for field in ('description', 'observation'):
            text = item.get(field, '')
            for match in _POINT.finditer(text):
                edge = match['edge']
                if edge:
                    times[0 if edge.lower() in ('首帧', '第一帧', '开场', 'first frame') else 'last'] = None
                    continue
                prefix = text[:match.start()].rstrip()
                if prefix.endswith(('持续', '历时', '时长', '停留', '保持', '间隔', '每隔', '每', '长达')):
                    continue
                scale = 1000 if match['unit'].lower() in ('毫秒', 'ms') else 1
                for value in re.findall(_NUMBER, match['list']):
                    times[float(value) / scale] = None
        if times:
            rows[item['id']] = list(times)
    return rows


def _frame(seconds, count):
    if seconds == 'last':
        return count - 1
    if not 0 <= seconds < count / FPS:
        return None
    return min(round(seconds * FPS), count - 1)


def review_indices(times, inventories, *, shares=1):
    """Prioritize small time groups and charge both receipts to one image budget."""
    if not times or any(sizes is None for sizes in inventories):
        return None
    count = len(inventories[0])
    if not count or any(len(sizes) != count for sizes in inventories):
        return None
    capacity = MAX_FRAMES // (len(inventories) * shares)
    remaining = MAX_FRAME_TOTAL_BYTES // shares
    chosen = set()

    def add(index):
        nonlocal remaining
        if index in chosen or len(chosen) >= capacity:
            return
        sizes = [sizes[index] for sizes in inventories]
        if min(sizes) > 0 and max(sizes) <= MAX_IMAGE_BYTES and sum(sizes) <= remaining:
            chosen.add(index)
            remaining -= sum(sizes)

    groups = [sorted({i for t in values if (i := _frame(t, count)) is not None})
              for values in times.values()]
    # Cover one-point checks before spending the budget on long comparison lists.
    for group in sorted(groups, key=len):
        for index in group:
            add(index)
    for index in (0, count - 1):
        add(index)
    # Fill gaps up to the existing overview size, without adding 12 extra images.
    grid = set(uniform_indices(count, min(count, OVERVIEW))) - chosen
    while grid and len(chosen) < OVERVIEW:
        index = max(grid, key=lambda i: (min((abs(i - j) for j in chosen), default=0), -i))
        add(index)
        grid.remove(index)
    if not chosen:
        raise ServiceError('animation_method_review_image_budget', 413)
    return sorted(chosen)


def review_coverage(times, counts, entries, comparison):
    """Bind the criterion map to delivered timestamps, never to ordinal or image hash."""
    if not times:
        return None
    by_time = {(row['candidate_id'], row['timestamp_seconds']): row['frame_id'] for row in entries}
    rows = []
    for criterion_id, values in times.items():
        targets = []
        for seconds in values[:MAX_FRAMES]:
            target = dict(seconds=seconds)
            for role, key in (('candidate', comparison['candidate_id']),
                              ('baseline', comparison['baseline_candidate_id'])):
                if key is None:
                    continue
                index = _frame(seconds, counts[key])
                prefix = '' if role == 'candidate' else 'baseline_'
                target[prefix + 'frame'] = index
                if index is None:
                    target[prefix + 'missing'] = 'outside_clip'
                    continue
                target[prefix + 'timestamp_seconds'] = index / FPS
                frame_id = by_time.get((key, index / FPS))
                if frame_id is None:
                    target[prefix + 'missing'] = 'not_sampled'
                else:
                    target[role] = frame_id
            targets.append(target)
        rows.append(dict(criterion_id=criterion_id, targets=targets, omitted=len(values) - len(targets)))
    return dict(schema='video.effect-review-times.v1', fps=FPS, criteria=rows,
                instruction='Use each referenced frame at its actual timestamp. The nearest frame on the '
                '24 fps clock represents a requested instant. Missing or omitted times are not evidence. '
                'Judge visible content separately. Still frames cannot establish continuous motion or sound.')
