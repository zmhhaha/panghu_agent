"""One delivery per voice and the same sample clock for review and production."""
from __future__ import annotations

from hashlib import sha256
import io
import math
import subprocess
import wave

from agent_service.contracts import ServiceError
from . import candidate_recording_review, narrator_acoustics, production_timeline
from .hyperframes_film_limits import FPS, MAX_SECONDS

STYLES = {
    'conversational': '用自然亲切的普通话叙述，像在给朋友讲故事，音色和语速保持稳定，吐字清晰。',
    'neutral': '用清晰、平稳的普通话叙述，音色和语速保持稳定，语气克制。',
    'lively': '用明快自然的普通话叙述，音色和语速保持稳定，轻松有活力。',
}
GAP_SECONDS = .60
TARGET_GRACE_SECONDS = 30


def master_take(wav, seconds, timeout):
    """Apply only static gain, before pinning the official audio hash and alignment."""
    take = dict(source_audio_sha256=sha256(wav).hexdigest(), mix_gain_db=0.)
    try:
        features = narrator_acoustics.analyze(wav)
    except ValueError:
        return wav, dict(take, measurement_warning='unmeasured')
    take['acoustics'] = features
    if not features['active_seconds']:
        return wav, take
    try:
        if timeout <= 0:
            raise ValueError('measurement timeout')
        raw = candidate_recording_review._measure(wav, seconds, min(timeout, 15))
        metrics = {m['metric']: m['value'] for m in raw}
        if metrics['integrated_loudness'] is None or metrics['true_peak'] is None:
            raise ValueError('unmeasurable loudness')
        features.update(lufs=metrics['integrated_loudness'], true_peak_dbtp=metrics['true_peak'])
        gain = narrator_acoustics.assess([features], ['narrator'])[0]['gain_db']
        if gain:
            mastered = narrator_acoustics.apply_gain(wav, gain)
            measured = narrator_acoustics.analyze(mastered)
            features.update(leading_seconds=measured['leading_seconds'], trailing_seconds=measured['trailing_seconds'])
            take['mix_gain_db'] = gain
            return mastered, take
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        # Measurement is advisory. A missing meter must not cost another GPU call.
        take['measurement_warning'] = 'unmeasured'
    return wav, take


def review_voices(state):
    items = [u for u in state['units'] if u.get('acoustics')]
    results = narrator_acoustics.assess([u['acoustics'] for u in items],
        [u.get('voice', state['voice']) for u in items])
    for unit, result in zip(items, results, strict=True):
        unit['voice_warnings'] = result['warnings']
    for unit in state['units']:
        if unit.get('measurement_warning'):
            unit['voice_warnings'] = [unit['measurement_warning']]


def pauses(units):
    """Top up each real inter-phrase silence once. Never trim a sample."""
    holds = []
    spare = [math.floor((production_timeline.MAX_SEGMENT_SECONDS-u['duration_seconds'])*FPS+1e-8)
             for u in units]
    for index, (left, right) in enumerate(zip(units, units[1:])):
        if 'acoustics' not in left or 'acoustics' not in right:
            continue
        seconds = left['duration_seconds']
        rounding = production_timeline._frame_count(seconds, []) / FPS - seconds
        gap = left['acoustics']['trailing_seconds'] + right['acoustics']['leading_seconds'] + rounding
        needed = max(0, round((GAP_SECONDS-gap)*FPS))
        # If the preceding scene is already 60 s long, use the start of the next one.
        for pos, slot in [('after', index), ('before', index+1)]:
            frames = min(needed, spare[slot])
            if frames > 0:
                holds.append(dict(segment_id=units[slot]['segment_id'], position=pos,
                    event_id='narration-gap-'+str(index+1), seconds=frames/FPS))
                spare[slot] -= frames
                needed -= frames
    return holds


def clock_rows(units, holds):
    rows = []
    for u in units:
        key = u['segment_id']
        events = [dict(event_id=h['event_id'], position=h['position'], seconds=h['seconds'])
                  for h in holds if h['segment_id'] == key]
        rows.append(dict(segment_id=key, clock_source='recording', audio_sha256=u['audio_sha256'],
                         audio_seconds=u['duration_seconds'], holds=events))
    return rows


def preview_pcm(clock, waves):
    """Render only recorded PCM and silence at absolute frame offsets."""
    if clock['total_frames'] > MAX_SECONDS * FPS:
        raise ServiceError('production_timeline_duration_exceeded', 422)
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as dest:
        for row, wav in zip(clock['segments'], waves, strict=True):
            with wave.open(io.BytesIO(wav), 'rb') as src:
                fmt = src.getnchannels(), src.getsampwidth(), src.getframerate()
                if not row['start_frame']:
                    dest.setnchannels(fmt[0])
                    dest.setsampwidth(fmt[1])
                    dest.setframerate(fmt[2])
                if fmt != (dest.getnchannels(), dest.getsampwidth(), dest.getframerate()):
                    raise ServiceError('candidate_recording_changed', 409)
                width, rate = fmt[0]*fmt[1], fmt[2]
                start = row['start_frame'] * rate // FPS
                end = row['end_frame'] * rate // FPS
                lead = math.floor(row['leading_seconds'] * rate)
                tail = end - start - lead - src.getnframes()
                if tail < 0:
                    raise ServiceError('candidate_recording_changed', 409)
                dest.writeframesraw(bytes(width * lead))
                dest.writeframesraw(src.readframes(src.getnframes()))
                dest.writeframesraw(bytes(width * tail))
    return buf.getvalue()
