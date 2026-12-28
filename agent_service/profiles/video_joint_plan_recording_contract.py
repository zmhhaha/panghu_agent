"""Model-safe narration advice and confirmed, segment-local recording clocks."""
from decimal import Decimal, ROUND_CEILING
import re

from ..contracts import digest
from .video_explanation_contract import _fields, _number, _require, _text


CONFIRMED_RECORDING = 'confirmed_recording_v1'
_CLOCK_FIELDS = ('holds', 'leading_seconds', 'trailing_seconds', 'start_frame',
    'end_frame', 'frame_count', 'rounding_remainder_seconds')
_PRODUCTION_CLOCK_FIELDS = {'schema', 'fps', 'segments', 'total_frames',
    'total_seconds', 'policy', 'duration_check', 'sha256'}


def spoken_substitutions(recording):
    rules = recording['pronunciation']
    if not rules:
        return []
    pattern = '|'.join(re.escape(key) for key in sorted(rules, key=len, reverse=True))
    return [match.span() for match in re.finditer(pattern, recording['narration'])]


def _interior_offsets(recording):
    return {point for start, end in spoken_substitutions(recording) for point in range(start + 1, end)}


def validate_recording_hint(recording):
    hint = recording['recording_hint']
    code = 'joint_plan_recording_hint_invalid'
    _fields(hint, {'multi_shot_expected', 'unit_plan', 'reason', 'break_offsets'})
    multi, plan, offsets = hint['multi_shot_expected'], hint['unit_plan'], hint['break_offsets']
    _require(type(multi) is bool and plan in ('single', 'split') and type(offsets) is list
             and (plan != 'split' or offsets), code)
    _text(hint['reason'], 500, empty=not multi and plan == 'single', prose=True)
    text = recording['narration']
    blocked = _interior_offsets(recording)
    previous = 0
    for point in offsets:
        _require(type(point) is int and previous < point < len(text) and point not in blocked
                 and text[previous:point].strip(), code)
        previous = point
    _require(text[previous:].strip(), code)


def validate_recording_timeline(timeline, narration=None):
    """Accept only original-text boundaries, not file paths or provider payloads."""
    code = 'joint_plan_recording_timeline_invalid'
    _require(type(timeline) is dict
             and {'narration_sha256', 'segments'} <= set(timeline)
             <= {'narration_sha256', 'segments', 'production_timeline'}, code)
    segments = timeline['segments']
    _require(type(timeline['narration_sha256']) is str and re.fullmatch('[0-9a-f]{64}', timeline['narration_sha256'])
             and type(segments) is list and 1 <= len(segments) <= 24, code)
    clock = timeline.get('production_timeline')
    if clock is not None:
        _validate_production_clock(clock, segments)
    if narration is not None:
        _require(timeline['narration_sha256'] == digest(narration)
                 and len(segments) == len(narration['segments']), 'joint_plan_recording_narration_mismatch')
    seen = set()
    for index, row in enumerate(segments):
        fields = {'segment_id', 'recording_sha256', 'duration_seconds', 'anchors'}
        if clock is None:
            _fields(row, fields)
        else:
            _require(type(row) is dict and fields <= set(row) <= fields | set(_CLOCK_FIELDS), code)
        identifier, sha, anchors = row['segment_id'], row['recording_sha256'], row['anchors']
        _require(type(identifier) is str and re.fullmatch('[a-z][a-z0-9_-]{0,39}', identifier)
                 and identifier not in seen and type(sha) is str and re.fullmatch('[0-9a-f]{64}', sha)
                 and type(anchors) is list and 1 <= len(anchors) <= 2000, code)
        seen.add(identifier)
        duration = row['duration_seconds']
        _number(duration, 1, 60)
        limit, blocked = 2000, set()
        if narration is not None:
            recording = narration['segments'][index]
            _require(identifier == recording['segment_id'], 'joint_plan_recording_narration_mismatch')
            limit, blocked = len(recording['narration']), _interior_offsets(recording)
        previous_end, previous_time = 0, -1
        for anchor in anchors:
            _fields(anchor, {'start', 'end', 'start_seconds'})
            start, end, time = anchor['start'], anchor['end'], anchor['start_seconds']
            _number(time, 0, duration)
            _require(type(start) is int and type(end) is int and previous_end <= start < end <= limit
                     and start not in blocked and end not in blocked and previous_time < time < duration, code)
            previous_end, previous_time = end, time
        if clock is not None:
            _require(all(row[key] == clock['segments'][index][key] for key in _CLOCK_FIELDS), code)


def _validate_production_clock(value, segments):
    code = 'joint_plan_recording_timeline_invalid'
    _fields(value, _PRODUCTION_CLOCK_FIELDS)
    _require(value['schema'] == 'video.production-timeline.v1' and value['fps'] == 24, code)
    _require(value['sha256'] == digest({key: item for key, item in value.items()
        if key != 'sha256'}), 'joint_plan_recording_timeline_changed')
    rows = value['segments']
    _require(type(rows) is list and len(rows) == len(segments), code)
    start = 0
    for row, recording in zip(rows, segments, strict=True):
        _require(type(row) is dict and row.get('segment_id') == recording['segment_id']
            and row.get('clock_source') == 'recording'
            and row.get('audio_seconds') == recording['duration_seconds']
            and row.get('audio_sha256') == recording['recording_sha256'], code)
        holds = row.get('holds')
        _require(type(holds) is list and len(holds) <= 32, code)
        for hold in holds:
            _fields(hold, {'event_id', 'position', 'seconds'})
            _require(type(hold['event_id']) is str and 0 < len(hold['event_id']) <= 100
                and hold['position'] in {'before', 'after'}
                and type(hold['seconds']) in {int, float} and hold['seconds'] >= 0, code)
        total = recording['duration_seconds'] + sum(hold['seconds'] for hold in holds)
        # Match the workbench clock at repeating decimal frame boundaries.
        exact = Decimal(str(total)) * 24
        frames = max(1, int((exact - Decimal('1e-10')).to_integral_value(rounding=ROUND_CEILING)))
        _require(row.get('start_frame') == start and row.get('frame_count') == frames
            and row.get('end_frame') == start + frames, code)
        _require(row.get('leading_seconds') == sum(
            hold['seconds'] for hold in holds if hold['position'] == 'before')
            and row.get('trailing_seconds') == sum(
                hold['seconds'] for hold in holds if hold['position'] == 'after'), code)
        start += frames
    _require(value['total_frames'] == start and value['total_seconds'] == start / 24, code)


def stamp_recording_cue_times(storyboard, timeline):
    """Supply missing model cue times from confirmed word starts, never repair excerpts or offsets."""
    if type(storyboard) is not dict or type(storyboard.get('shots')) is not list:
        return
    times = {(row['segment_id'], anchor['start']): anchor['start_seconds']
             for row in timeline['segments'] for anchor in row['anchors']}
    for shot in storyboard['shots']:
        if type(shot) is not dict or type(shot.get('segment_id')) is not str:
            continue
        cue = shot.get('cue')
        if type(cue) is dict and type(cue.get('start')) is int:
            key = shot['segment_id'], cue['start']
            _require(key in times, 'joint_plan_recording_cue_mismatch')
            cue.setdefault('at_seconds', times[key])
