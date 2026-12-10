"""Bind frozen narration cues to measured recording timestamps."""
from decimal import Decimal
import re

from agent_service.contracts import ServiceError, digest

from .audio_store import narration_binding, speech_options
from .motion import make_beats, text_sha256
from .word_alignment import resolve_word_anchor, validate_word_alignment


DEFAULT_DURATION_TOLERANCE = {
    'relative': 0.15, 'short_estimate_seconds': 8.0, 'short_absolute_seconds': 1.5,
}
TEXT_MAP_SCHEMA = 'video.staged-narration-text-map.v1'
CUE_ALIGNMENT_SCHEMA = 'video.staged-recording-cues.v1'
_SHA256 = re.compile(r'[0-9a-f]{64}')


def _require(condition, code):
    if not condition:
        raise ServiceError(code, 422)


def _seconds(value, maximum, *, floor=0):
    return type(value) in (int, float) and floor <= value <= maximum


def _binding(value):
    return dict(value, sha256=digest(value))


def build_narration_text_map(narration, pronunciation, *, spoken_text=None):
    """Build code-point spans with the same longest-match TTS substitutions."""
    _require(type(narration) is str and 0 < len(narration) <= 10000 and narration.strip(),
             'staged_narration_invalid')
    rules = speech_options(pronunciation=pronunciation)['pronunciation']
    # Surrogate code points cannot be encoded in the canonical JSON handoff.
    _require(not any(0xD800 <= ord(character) <= 0xDFFF for character in narration),
             'staged_narration_invalid')
    spans, pieces = [], []
    source_offset, spoken_offset = 0, 0

    def append(end, replacement, kind):
        nonlocal source_offset, spoken_offset
        if end == source_offset:
            return
        next_spoken = spoken_offset + len(replacement)
        spans.append(dict(source_start=source_offset, source_end=end,
                          spoken_start=spoken_offset, spoken_end=next_spoken, kind=kind))
        source_offset, spoken_offset = end, next_spoken
        pieces.append(replacement)

    if rules:
        pattern = '|'.join(re.escape(key) for key in sorted(rules, key=len, reverse=True))
        for match in re.finditer(pattern, narration):
            token = match.group()
            replacement = rules[token]
            if token == replacement:
                continue
            append(match.start(), narration[source_offset:match.start()], 'verbatim')
            append(match.end(), replacement, 'pronunciation')
    append(len(narration), narration[source_offset:], 'verbatim')
    effective = ''.join(pieces)
    _require(spoken_text is None or effective == spoken_text, 'staged_spoken_text_changed')
    return _binding(dict(schema=TEXT_MAP_SCHEMA, source_sha256=text_sha256(narration),
                         spoken_sha256=text_sha256(effective), pronunciation_sha256=digest(rules), spans=spans))


def _spoken_boundary(text_map, boundary):
    for span in text_map['spans']:
        start, end = span['source_start'], span['source_end']
        if not start <= boundary <= end:
            continue
        if boundary == end:
            return span['spoken_end']
        if boundary == start or span['kind'] == 'verbatim':
            return span['spoken_start'] + boundary - start
        return None
    return None


def _alignment_beats(source, spoken, text_map):
    try:
        legacy = make_beats(source, spoken)
    except ServiceError as error:
        if error.code != 'motion_beats_need_explicit_mapping':
            raise
    else:
        if all(_spoken_boundary(text_map, row['source_start']) == row['spoken_start']
               and _spoken_boundary(text_map, row['source_end']) == row['spoken_end']
               for row in legacy['segments']):
            return legacy
    # Word alignment consumes exact spoken characters. One explicit full
    # span retains that evidence when pronunciation alters sentence breaks.
    segment = dict(id='beat_' + text_map['source_sha256'][:16], source_start=0, source_end=len(source),
                   spoken_start=0, spoken_end=len(spoken), source_text=source, spoken_text=spoken)
    return dict(schema='video.beats.v1', source_text=source, spoken_text=spoken, segments=[segment])


def staged_recording_alignment_beats(audio_input):
    source, spoken = audio_input['narration'], audio_input['spoken_text']
    mapping = build_narration_text_map(source, audio_input['settings']['pronunciation'], spoken_text=spoken)
    return _alignment_beats(source, spoken, mapping)


def compare_recording_duration(estimated_seconds, recorded_seconds, policy=None):
    """Compare narration estimate and recording duration, excluding outer holds."""
    policy = DEFAULT_DURATION_TOLERANCE if policy is None else policy
    _require(_seconds(estimated_seconds, 300, floor=0.001) and _seconds(recorded_seconds, 300, floor=0.001)
             and type(policy) is dict and set(policy) == set(DEFAULT_DURATION_TOLERANCE)
             and _seconds(policy['relative'], 1) and _seconds(policy['short_estimate_seconds'], 300)
             and _seconds(policy['short_absolute_seconds'], 300), 'staged_narration_tolerance_invalid')
    estimate, measured = map(lambda value: Decimal(str(value)), (estimated_seconds, recorded_seconds))
    tolerance = estimate * Decimal(str(policy['relative']))
    if estimate < Decimal(str(policy['short_estimate_seconds'])):
        tolerance = max(tolerance, Decimal(str(policy['short_absolute_seconds'])))
    deviation = measured - estimate
    return _binding(dict(status='within_tolerance' if abs(deviation) <= tolerance else 'out_of_tolerance',
        estimated_seconds=estimated_seconds, recorded_seconds=recorded_seconds, tolerance_seconds=float(tolerance),
        deviation_seconds=float(deviation), policy=dict(policy)))


def _recording_alignment(audio_input, recording, word_alignment, text_map):
    if recording is None:
        return None, 'staged_cue_recording_missing'
    checksum = recording.get('sha256')
    if (type(recording.get('id')) is not str or not recording['id'].isascii() or not recording['id']
            or type(checksum) is not str or not _SHA256.fullmatch(checksum)
            or not _seconds(recording.get('duration_seconds'), 300, floor=0.001)
            or recording.get('stale') is True
            or recording.get('spoken_text') != audio_input['spoken_text']
            or ('input_sha256' in recording and recording['input_sha256'] != narration_binding(audio_input))):
        return None, 'staged_cue_recording_changed'
    if word_alignment is None:
        return None, 'staged_cue_alignment_missing'
    if (word_alignment.get('audio_version_id') != recording['id']
            or word_alignment.get('audio_sha256', checksum) != checksum):
        return None, 'staged_cue_alignment_changed'
    try:
        beats = _alignment_beats(audio_input['narration'], audio_input['spoken_text'], text_map)
        if word_alignment.get('beats') != beats:
            return None, 'staged_cue_alignment_changed'
        alignment = validate_word_alignment(word_alignment.get('alignment'), beats)
    except ServiceError:
        return None, 'staged_cue_alignment_changed'
    if alignment['audio_sha256'] != checksum or alignment['audio_seconds'] != recording['duration_seconds']:
        return None, 'staged_cue_alignment_changed'
    return (beats, alignment), None


def _cue_result(cue, *, narration, text_map, source_start, checked, pending_reason, clock):
    evidence = dict(id=cue['id'], segment_id=cue['segment_id'], shot_id=cue['shot_id'],
                    source_start=cue['start'], source_end=cue['end'], excerpt=cue['excerpt'],
                    planned_seconds=cue['at_seconds'])
    window = cue.get('recording_window_seconds')
    if window is not None:
        evidence['recording_window_seconds'] = list(window)
    start, end = cue['start'] - source_start, cue['end'] - source_start
    if not 0 <= start < end <= len(narration) or narration[start:end] != cue['excerpt']:
        return dict(evidence, status='pending', reason='staged_cue_source_changed')
    spoken_start = _spoken_boundary(text_map, start)
    spoken_end = _spoken_boundary(text_map, end)
    if spoken_start is None or spoken_end is None:
        return dict(evidence, status='pending', reason='staged_cue_pronunciation_boundary')
    evidence.update(spoken_start=spoken_start, spoken_end=spoken_end)
    if checked is None:
        return dict(evidence, status='pending', reason=pending_reason)
    beats, alignment = checked
    try:
        unit = resolve_word_anchor(alignment, beats, spoken_start, spoken_end)
    except ServiceError as error:
        return dict(evidence, status='pending', reason=error.code)
    position = clock['scene_start_seconds'] + clock['leading_seconds'] + unit['start']
    evidence.update(recording_start_seconds=unit['start'], recording_end_seconds=unit['end'],
                    production_seconds=position)
    if window is not None and not window[0] <= unit['start'] < window[1]:
        return dict(evidence, status='out_of_range', reason='staged_cue_out_of_range')
    return dict(evidence, status='resolved')


def resolve_recording_cues(cues, *, audio_input, recording, word_alignment=None,
                           scene_start_seconds, leading_seconds=0, source_start=0):
    """Resolve cues against a single frozen production scene and recording.

    Cues use original segment code-point positions. source_start is the
    segment offset of the flattened production scene. An optional cue window
    uses recording-relative seconds and keeps a half-open end. Alignment
    evidence must come from the current recording version's bound record.
    """
    code = 'staged_cue_input_invalid'
    _require(type(cues) is list and len(cues) <= 300
             and type(source_start) is int and 0 <= source_start <= 10000
             and _seconds(scene_start_seconds, 100000) and _seconds(leading_seconds, 300)
             and (recording is None or type(recording) is dict)
             and (word_alignment is None or type(word_alignment) is dict), code)
    identifiers = set()
    for cue in cues:
        _require(type(cue) is dict
                 and {'id', 'segment_id', 'shot_id', 'start', 'end', 'excerpt', 'at_seconds'} <= set(cue)
                 and all(type(cue[key]) is str and 0 < len(cue[key]) <= 100 and cue[key].isascii()
                         for key in ('id', 'segment_id', 'shot_id'))
                 and cue['id'] not in identifiers
                 and type(cue['start']) is int and type(cue['end']) is int
                 and type(cue['excerpt']) is str and 0 < len(cue['excerpt']) <= 10000
                 and not any(0xD800 <= ord(character) <= 0xDFFF for character in cue['excerpt'])
                 and _seconds(cue['at_seconds'], 300), code)
        identifiers.add(cue['id'])
        window = cue.get('recording_window_seconds')
        _require(window is None or (type(window) in (list, tuple) and len(window) == 2
                 and all(_seconds(value, 300) for value in window) and window[0] < window[1]), code)
    narration, spoken = audio_input['narration'], audio_input['spoken_text']
    mapping = build_narration_text_map(narration, audio_input['settings']['pronunciation'], spoken_text=spoken)
    checked, pending_reason = _recording_alignment(audio_input, recording, word_alignment, mapping)
    audio = None
    if recording is not None and pending_reason != 'staged_cue_recording_changed':
        audio = {key: recording[key] for key in ('id', 'sha256', 'duration_seconds')}
    clock = dict(scene_start_seconds=scene_start_seconds, leading_seconds=leading_seconds, source_start=source_start)
    rows = [_cue_result(cue, narration=narration, text_map=mapping, source_start=source_start,
                        checked=checked, pending_reason=pending_reason, clock=clock) for cue in cues]
    return _binding(dict(schema=CUE_ALIGNMENT_SCHEMA, text_map=mapping, recording=audio,
                         alignment_sha256=digest(checked[1]) if checked is not None else None,
                         narration_input_sha256=narration_binding(audio_input), clock=clock, cues=rows))
