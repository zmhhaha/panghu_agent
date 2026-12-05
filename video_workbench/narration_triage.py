"""Collect local, timestamped evidence for human review of short narration WAVs."""

from difflib import SequenceMatcher
import hashlib
import io
import math
import wave

import numpy as np

from agent_service.contracts import ServiceError
from .sound_reference_audio import SoundReferenceAudio, _characters, _pcm
from .speech import inspect_wav


_QUIET_DBFS = -45
_QUIET_LEVEL = 10 ** (_QUIET_DBFS / 20)
_LONG_PAUSE_SECONDS = 0.8
_IMPULSE_PEAK_DBFS = -24
_IMPULSE_CONTEXT_DBFS = -50
_MAX_ISSUES_PER_KIND = 8
_MAX_REVIEW_SECONDS = 120
_TARGET_HZ = (9590, 9610)
_NEIGHBOR_HZ = ((9550, 9570), (9630, 9650))


def _native_samples(wav, info):
    with wave.open(io.BytesIO(wav), 'rb') as audio:
        data = audio.readframes(info.frame_count)
    width = info.sample_width
    if width == 1:
        values = np.frombuffer(data, dtype='u1').astype(np.int16) - 128
    elif width == 3:
        octets = np.frombuffer(data, dtype='u1').reshape(-1, 3).astype(np.int32)
        values = octets[:, 0] | (octets[:, 1] << 8) | (octets[:, 2] << 16)
        values = (values ^ 0x800000) - 0x800000
    else:
        values = np.frombuffer(data, dtype=f'<i{width}')
    return values.reshape(-1, info.channels).astype(np.float32) / (1 << (width * 8 - 1))


def _true_spans(mask):
    edges = np.flatnonzero(np.diff(mask, prepend=False, append=False))
    return edges.reshape(-1, 2)


def _quiet_spans(samples, rate):
    frame = round(rate / 100)
    whole = len(samples) // frame * frame
    values = samples[:whole].reshape(-1, frame, samples.shape[1])
    rms = np.sqrt(np.mean(values ** 2, axis=1)).max(axis=1)
    active = np.flatnonzero(rms >= _QUIET_LEVEL)
    spans = [(int(left) * frame / rate, int(right) * frame / rate)
             for left, right in _true_spans(rms < _QUIET_LEVEL)
             if left > 0 and right < len(rms) and (right - left) * frame >= 0.12 * rate]
    active_end = (int(active[-1]) + 1) * frame / rate if len(active) else None
    return spans, active_end


def _quiet_impulses(samples, rate):
    level = np.max(np.abs(samples), axis=1)
    above = np.flatnonzero(level >= 10 ** (_IMPULSE_PEAK_DBFS / 20))
    if not len(above):
        return []
    merge_samples = max(1, round(rate * 0.003))
    starts = np.r_[0, np.flatnonzero(np.diff(above) > merge_samples) + 1]
    ends = np.r_[starts[1:] - 1, len(above) - 1]
    flank = round(rate * 0.025)
    guard = round(rate * 0.003)
    events = []
    context_power = 10 ** (_IMPULSE_CONTEXT_DBFS / 10)
    for left, right in zip(above[starts].tolist(), above[ends].tolist()):
        if right - left > rate * 0.002 or left < flank or right + flank >= len(level):
            continue
        before = level[left - flank:left - guard]
        after = level[right + guard + 1:right + flank + 1]
        if max(float(np.mean(before ** 2)), float(np.mean(after ** 2))) >= context_power:
            continue
        peak = int(left) + int(np.argmax(level[left:right + 1]))
        events.append(('quiet_impulse', (left - flank) / rate, (right + flank + 1) / rate,
                       dict(peak_seconds=peak / rate, peak_dbfs=round(20 * math.log10(level[peak]), 2),
                            context_threshold_dbfs=_IMPULSE_CONTEXT_DBFS)))
        if len(events) == _MAX_ISSUES_PER_KIND:
            break
    return events


def _narrowband_events(samples, rate):
    window_size = round(rate * 0.34)
    if rate / 2 <= _NEIGHBOR_HZ[-1][1] or len(samples) < window_size:
        return []
    hop = window_size // 2
    starts = range(0, len(samples) - window_size + 1, hop)
    window = np.hanning(window_size)[:, None]
    frequencies = np.fft.rfftfreq(window_size, 1 / rate)
    bands = [(frequencies >= lo) & (frequencies <= hi)
             for lo, hi in (_TARGET_HZ, *_NEIGHBOR_HZ)]
    scale = 2 / (window_size * np.sum(window ** 2))
    levels, deltas = [], []
    for start in starts:
        power = np.abs(np.fft.rfft(samples[start:start + window_size] * window, axis=0)) ** 2
        target, below, above = [np.maximum(power[band].sum(axis=0) * scale, 1e-20)
                                for band in bands]
        band_dbfs = 10 * np.log10(target)
        excess = 10 * np.log10(target / np.maximum(below, above))
        channel = int(np.argmax(np.where(band_dbfs >= -65, excess, -np.inf)))
        levels.append(band_dbfs[channel])
        deltas.append(excess[channel])

    levels = np.asarray(levels)
    deltas = np.asarray(deltas)
    present = (levels >= -65) & (deltas >= 8)
    # Adjacent 50%-overlapped qualifying windows can touch across one missed hop.
    present[1:-1] |= present[:-2] & present[2:]
    spans = [(left, right) for left, right in _true_spans(present) if right - left >= 2]
    return [
        ('narrowband_9600', starts[left] / rate, (starts[right - 1] + window_size) / rate,
         dict(sample_rate_hz=rate, band_hz=list(_TARGET_HZ), neighbor_bands_hz=[list(band) for band in _NEIGHBOR_HZ],
              peak_band_dbfs=round(float(levels[left:right].max()), 2),
              median_excess_db=round(float(np.median(deltas[left:right])), 2)))
        for left, right in spans[:_MAX_ISSUES_PER_KIND]
    ]


def _missing_suffix(spoken_text, transcript, timed, active_end, duration):
    if not timed or active_end is None or len(spoken_text) > 4096 or '［听不清］' in transcript:
        return None
    expected = _characters(spoken_text)
    observed = ''.join(char for char, _ in timed)
    if not 7 <= len(expected) <= 512 or not observed:
        return None
    matcher = SequenceMatcher(None, expected, observed, autojunk=False)
    if matcher.ratio() < 0.80:
        return None
    expected_at, observed_at, length = matcher.get_matching_blocks()[-2]
    anchor_end = expected_at + length
    suffix = expected[anchor_end:]
    local_text = expected[anchor_end - 6:]
    if (not 1 <= len(suffix) <= 8 or length < 6 or observed_at + length != len(observed)
            or any(not '\u4e00' <= char <= '\u9fff' for char in local_text)):
        return None
    last_onset = float(timed[-1][1])
    if not 0 <= active_end - last_onset <= 0.65:
        return None
    return ('suspected_missing_suffix', max(0, last_onset - 0.15), min(duration, active_end + 0.2),
            dict(expected_suffix=suffix, last_recognized_char=observed[-1],
                 last_character_onset_seconds=round(last_onset, 4), matched_tail_chars=length,
                 alignment_ratio=round(matcher.ratio(), 3)))


def analyze_narration(wav: bytes, spoken_text: str, recognizer=None) -> dict:
    """Measure a narration WAV and optionally decode it with an injected Zipformer.

    Findings are review cues measured on the WAV timeline. A rejected WAV raises
    the existing speech validation error. Zipformer handles its own shorter windows.
    """
    info = inspect_wav(wav)
    duration = info.duration_seconds
    if duration > _MAX_REVIEW_SECONDS:
        raise ServiceError('narration_review_too_long', 422)
    samples = _native_samples(wav, info)
    pauses, active_end = _quiet_spans(samples, info.sample_rate)
    events = [
        ('long_pause', start, end, dict(duration_seconds=round(end - start, 4), threshold_dbfs=_QUIET_DBFS))
        for start, end in pauses if end - start >= _LONG_PAUSE_SECONDS - 1e-8
    ][:_MAX_ISSUES_PER_KIND]
    events.extend(_quiet_impulses(samples, info.sample_rate))
    events.extend(_narrowband_events(samples, info.sample_rate))

    transcript, timed = '', []
    asr_available = False
    decoder = recognizer if isinstance(recognizer, SoundReferenceAudio) else SoundReferenceAudio(recognizer)
    if decoder.transcript_available:
        try:
            if (info.sample_rate, info.channels, info.sample_width) == (16000, 1, 2):
                pcm16 = np.rint(samples[:, 0] * 32768).astype('<i2')
            else:
                pcm16 = _pcm(wav)
            transcript, timed = decoder._recognize(pcm16)
            asr_available = True
        except (ImportError, OSError, RuntimeError, ValueError, ServiceError):
            pass
        suffix = _missing_suffix(spoken_text, transcript, timed, active_end, duration)
        if suffix is not None:
            events.append(suffix)

    fingerprint = hashlib.sha256(wav).hexdigest()[:16]
    issues = [
        dict(id=f'{fingerprint}-{kind}-{round(start * info.sample_rate)}', kind=kind,
             start_seconds=round(start, 6), end_seconds=round(end, 6), details=details)
        for kind, start, end, details in sorted(events, key=lambda event: (event[1], event[0]))
    ]
    return dict(duration_seconds=duration, issues=issues, asr_available=asr_available,
                transcript=transcript, timed_characters=timed, safe_pauses=pauses)
