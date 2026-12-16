"""Additional sampling targets derived only from known times and optional retained pixels."""
from bisect import bisect_right
from io import BytesIO

from .visual_sampling import (
    MAX_FRAMES, MAX_IMAGE_BYTES, MAX_TOTAL_BYTES, VISUAL_SIGNAL_SIZE, _number, local_change_score, require,
)


# A planning hint, independent of the decoder's actual frame rate and PTS.
MIN_SPACING = 1 / 24
PTS_TOLERANCE = 1e-6
CHANGE_THRESHOLD = 4.0


def _thumbnail(raw):
    from PIL import Image
    try:
        with Image.open(BytesIO(raw), formats=('JPEG', 'PNG')) as image:
            if image.width * image.height > 64 * 1024 * 1024:
                return None
            image.draft('RGB', VISUAL_SIGNAL_SIZE)
            return image.resize(VISUAL_SIGNAL_SIZE, Image.Resampling.BILINEAR).convert('RGB')
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def _measure(observations, duration):
    frames = {}
    remaining = MAX_TOTAL_BYTES
    decodes = 0
    for row in observations:
        require(type(row) is dict and _number(row.get('time')) and 0 <= row['time'] <= duration,
                'visual_sampling_observation_invalid')
        time = row['time']
        frames.setdefault(time, None)
        raw = row.get('bytes')
        if (frames[time] is None and type(raw) is bytes and 0 < len(raw) <= min(MAX_IMAGE_BYTES, remaining)
                and decodes < MAX_FRAMES):
            remaining -= len(raw)
            decodes += 1
            frames[time] = _thumbnail(raw)

    times = sorted(frames)
    changes = []
    for left, right in zip(times, times[1:]):
        a, b = frames[left], frames[right]
        if a is None or b is None:
            continue
        score = local_change_score(a, b)
        if score >= CHANGE_THRESHOLD:
            changes.append(dict(start_seconds=left, end_seconds=right, score=round(score, 6)))
    return times, changes


def _exclusions(ranges, duration):
    intervals = []
    for pair in ranges:
        require(type(pair) in (list, tuple) and len(pair) == 2 and all(_number(t) for t in pair)
                and 0 <= pair[0] < pair[1] <= duration, 'visual_sampling_exclusion_invalid')
        intervals.append(tuple(pair))
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _split(left, right, count):
    step = (right - left) / (count + 1)
    # Two neighboring PTS rounded to microseconds can shrink a gap by 1 us.
    # Aim just before the only free frame for first-PTS-at-or-after decoders.
    inset = PTS_TOLERANCE if step <= MIN_SPACING + PTS_TOLERANCE else 0
    return [left + i * step - inset for i in range(1, count + 1)]


def plan_incremental(duration_seconds, max_frames, observations, *, exclude_ranges=()):
    require(_number(duration_seconds) and duration_seconds > 0, 'visual_sampling_duration_invalid')
    require(type(max_frames) is int and 1 <= max_frames <= MAX_FRAMES, 'visual_sampling_frame_budget_invalid')
    require(type(observations) in (list, tuple) and type(exclude_ranges) in (list, tuple),
            'visual_sampling_selection_invalid')
    times, changes = _measure(observations, duration_seconds)
    excluded = _exclusions(exclude_ranges, duration_seconds)
    edges = [t for pair in excluded for t in pair]
    points = sorted({0, duration_seconds, *edges, *times})
    scores = {item['start_seconds']: item['score'] for item in changes}
    gaps = []
    for left, right in zip(points, points[1:]):
        if right - left + PTS_TOLERANCE < 2 * MIN_SPACING:
            continue
        previous = bisect_right(times, left) - 1
        score = scores.get(times[previous], 0) if previous >= 0 else 0
        gaps.append((left, right, score, bisect_right(edges, left) % 2))

    coverage, focused = [], []
    if not gaps and not times:
        coverage.append(0.0)

    def insert(gap, count, targets):
        gaps.remove(gap)
        left, right, score, learned = gap
        new = _split(left, right, count)
        targets.extend(new)
        for a, b in zip([left, *new], [*new, right]):
            if b - a + PTS_TOLERANCE >= 2 * MIN_SPACING:
                gaps.append((a, b, score, learned))

    # Two probes in the strongest sparse interval distinguish this pass
    # from uniform midpoint sampling, even with equally spaced observations.
    reserve = round(max_frames / 3)
    density_floor = duration_seconds / (len(times) + max_frames)
    for gap in sorted(gaps, key=lambda g: (-g[2], g[0] - g[1], g[0])):
        left, right, score, learned = gap
        if not reserve or not score:
            break
        if learned or right - left < density_floor:
            continue
        count = 2 if reserve >= 2 and right - left + PTS_TOLERANCE >= 3 * MIN_SPACING else 1
        insert(gap, count, focused)
        reserve -= count

    while gaps and len(coverage) + len(focused) < max_frames:
        widest = min(gaps, key=lambda g: (g[3], g[0] - g[1], g[0]))
        insert(widest, 1, coverage)

    return dict(times=sorted(coverage + focused), changes=changes,
                coverage_times=sorted(coverage), change_times=sorted(focused),
                evidence_scope='sampled_pixel_difference_not_cut_or_continuous_motion')
