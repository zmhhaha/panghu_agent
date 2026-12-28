"""One canonical 24 fps production clock derived from confirmed recordings.

The candidate recording timeline, adopted holds and production film clock are
separate historical records. This module builds the single playback table that
the production run can reuse for preview, draft and export, while preserving
word-point evidence and the rounding remainder separately from the author's
requested duration.
"""
from copy import deepcopy
from decimal import Decimal, ROUND_CEILING
import math

from agent_service.contracts import ServiceError, digest


SCHEMA = 'video.production-timeline.v1'
FPS = 24
MAX_SEGMENTS = 24
MAX_SEGMENT_SECONDS = 60
POSITIONS = frozenset({'before', 'after'})


def require(value, code='production_timeline_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _number(value, *, positive=False):
    require(type(value) in (int, float) and math.isfinite(value)
        and (value > 0 if positive else value >= 0), 'production_timeline_time_invalid')
    return value


def _identity(value, maximum=100):
    require(type(value) is str and 0 < len(value) <= maximum, 'production_timeline_identity_invalid')
    return value


def _holds(segment):
    """Normalize explicit holds and deduplicate by segment, event and position."""
    explicit = segment.get('holds')
    if explicit is not None:
        require(type(explicit) is list and len(explicit) <= 32, 'production_timeline_holds_invalid')
        rows = []
        for hold in explicit:
            require(type(hold) is dict and set(hold) == {'event_id', 'position', 'seconds'},
                'production_timeline_holds_invalid')
            event = _identity(hold['event_id'], 100)
            require(hold['position'] in POSITIONS, 'production_timeline_hold_position_invalid')
            rows.append(dict(event_id=event, position=hold['position'],
                seconds=_number(hold['seconds'])))
    else:
        rows = []
        if segment.get('leading_seconds', 0):
            rows.append(dict(event_id='leading', position='before',
                seconds=_number(segment['leading_seconds'])))
        if segment.get('trailing_seconds', 0):
            rows.append(dict(event_id='trailing', position='after',
                seconds=_number(segment['trailing_seconds'])))
    unique = {}
    for row in rows:
        key = (row['event_id'], row['position'])
        previous = unique.get(key)
        if previous is not None:
            require(previous['seconds'] == row['seconds'],
                'production_timeline_hold_conflict', 409)
            continue
        unique[key] = row
    return [unique[key] for key in sorted(unique, key=lambda item: (item[1] != 'before', item[0]))]


def normalize_holds(segment):
    """Public canonicalization used by adoption and production journals."""
    return _holds(segment)


def _frame_count(audio_seconds, holds):
    total = audio_seconds + sum(hold['seconds'] for hold in holds)
    require(total <= MAX_SEGMENT_SECONDS, 'production_timeline_segment_too_long')
    # A whole-frame pause such as 11/24 can round a few ulps above its boundary.
    frames = Decimal(str(total)) * FPS
    return max(1, int((frames - Decimal('1e-10')).to_integral_value(rounding=ROUND_CEILING)))


def _policy(value):
    if value is None:
        return None
    require(type(value) is dict and set(value) <= {'mode', 'range_seconds', 'maximum_seconds'}
        and value.get('mode') in {'reference', 'hard'}, 'production_timeline_policy_invalid')
    result = dict(mode=value['mode'])
    if 'range_seconds' in value and value['range_seconds'] is not None:
        bounds = value['range_seconds']
        require(type(bounds) in (list, tuple) and len(bounds) == 2
            and all(type(item) in (int, float) and math.isfinite(item) and item > 0 for item in bounds)
            and bounds[0] <= bounds[1], 'production_timeline_policy_invalid')
        result['range_seconds'] = [bounds[0], bounds[1]]
    if 'maximum_seconds' in value and value['maximum_seconds'] is not None:
        result['maximum_seconds'] = _number(value['maximum_seconds'], positive=True)
    return result


def _duration_check(total_seconds, policy):
    if policy is None:
        return None
    low, high = policy.get('range_seconds') or (0, policy.get('maximum_seconds') or math.inf)
    maximum = policy.get('maximum_seconds')
    if maximum is not None and policy['mode'] == 'hard':
        high = min(high, maximum)
    require(math.isfinite(high), 'production_timeline_policy_invalid')
    within = low <= total_seconds <= high
    hard = policy['mode'] == 'hard'
    check = dict(mode=policy['mode'], range_seconds=[low, high],
        actual_seconds=total_seconds, within=within,
        deviation_seconds=max(low - total_seconds, total_seconds - high, 0.0))
    if (hard and not within) or (maximum is not None and total_seconds > maximum):
        error = ServiceError('production_timeline_duration_exceeded', 422)
        error.details = dict(duration_check=check)
        raise error
    return check


def build(segments, *, policy=None):
    require(type(segments) is list and 1 <= len(segments) <= MAX_SEGMENTS,
        'production_timeline_segments_invalid')
    checked_policy = _policy(policy)
    rows, start, seen = [], 0, set()
    for index, segment in enumerate(segments):
        require(type(segment) is dict, 'production_timeline_segment_invalid')
        segment_id = _identity(segment.get('segment_id'))
        require(segment_id not in seen, 'production_timeline_segment_duplicate')
        seen.add(segment_id)
        clock = segment.get('clock_source', 'recording')
        require(clock in {'recording', 'silent'}, 'production_timeline_clock_invalid')
        holds = _holds(segment)
        audio_seconds = _number(segment.get('audio_seconds', 0))
        if clock == 'silent':
            require(audio_seconds == 0, 'production_timeline_silent_audio_invalid')
            require(type(segment.get('frame_count')) is int and segment['frame_count'] > 0,
                'production_timeline_silent_frame_invalid')
            frames = segment['frame_count']
            remainder = 0.0
        else:
            frames = _frame_count(audio_seconds, holds)
            if 'frame_count' in segment:
                require(segment['frame_count'] == frames, 'production_timeline_frame_mismatch', 409)
            remainder = frames / FPS - audio_seconds - sum(hold['seconds'] for hold in holds)
            require(remainder >= -1e-9, 'production_timeline_frame_mismatch', 409)
            remainder = max(0.0, remainder)
        anchors = segment.get('anchors')
        if anchors is not None:
            require(type(anchors) is list and len(anchors) <= 4096,
                'production_timeline_anchors_invalid')
            for anchor in anchors:
                require(type(anchor) is dict and 'start_seconds' in anchor,
                    'production_timeline_anchors_invalid')
                _number(anchor['start_seconds'])
            anchors = deepcopy(anchors)
        row = dict(segment_id=segment_id, scene_id=_identity(segment.get('scene_id', segment_id)),
            title=segment.get('title', ''), clock_source=clock,
            audio_version_id=segment.get('audio_version_id'),
            audio_sha256=segment.get('audio_sha256'),
            audio_seconds=audio_seconds, holds=holds,
            leading_seconds=sum(hold['seconds'] for hold in holds if hold['position'] == 'before'),
            trailing_seconds=sum(hold['seconds'] for hold in holds if hold['position'] == 'after'),
            start_frame=start, end_frame=start + frames, frame_count=frames,
            rounding_remainder_seconds=remainder)
        if anchors is not None:
            row['anchors'] = anchors
        rows.append(row)
        start += frames
    total_seconds = start / FPS
    check = _duration_check(total_seconds, checked_policy)
    timeline = dict(schema=SCHEMA, fps=FPS, segments=rows, total_frames=start,
        total_seconds=total_seconds, policy=checked_policy, duration_check=check)
    timeline['sha256'] = digest(timeline)
    return timeline


def validate(timeline):
    require(type(timeline) is dict and set(timeline) == {'schema', 'fps', 'segments',
        'total_frames', 'total_seconds', 'policy', 'duration_check', 'sha256'},
        'production_timeline_invalid')
    require(timeline['schema'] == SCHEMA and timeline['fps'] == FPS,
        'production_timeline_invalid')
    body = {key: value for key, value in timeline.items() if key != 'sha256'}
    require(digest(body) == timeline['sha256'], 'production_timeline_changed', 409)
    require(type(timeline['segments']) is list and 1 <= len(timeline['segments']) <= MAX_SEGMENTS,
        'production_timeline_invalid')
    start = 0
    for row in timeline['segments']:
        require(type(row) is dict and row.get('start_frame') == start
            and type(row.get('end_frame')) is int and row['end_frame'] > start
            and row['end_frame'] - start == row.get('frame_count'),
            'production_timeline_segment_changed', 409)
        if row.get('clock_source') == 'recording':
            require(_frame_count(row['audio_seconds'], _holds(row)) == row['frame_count'],
                'production_timeline_segment_changed', 409)
        start = row['end_frame']
    require(timeline['total_frames'] == start
        and timeline['total_seconds'] == start / FPS, 'production_timeline_total_changed', 409)
    return deepcopy(timeline)


def match_confirmed(confirmed, adopted):
    """Keep stage-three identity even when adoption assigns module and scene IDs."""
    clock = validate(confirmed)
    require(len(clock['segments']) == len(adopted), 'production_timeline_mapping_changed', 409)
    for segment, item in zip(clock['segments'], adopted, strict=True):
        require(all(segment[key] == item[key] for key in
                    ('segment_id', 'audio_sha256', 'audio_seconds', 'clock_source')),
                'production_timeline_recording_changed', 409)
        require(segment['holds'] == normalize_holds(item),
                'production_timeline_reconfirmation_required', 409)
    return clock
