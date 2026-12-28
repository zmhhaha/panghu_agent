"""Local PCM measurements for pacing, voice drift advisories and playback gain.

Pitch and broad-band energy vary with delivery. They cannot establish a
speaker's identity. All gain adjustments leave the original time base intact.
"""
from __future__ import annotations

import math
import struct

import numpy as np

from .speech import inspect_wav


_PEAK_LIMIT = -1.5  # dBTP when measured, otherwise sample peak in dBFS
_MAX_GAIN = 6.0
_QUIET_POWER = 10 ** (-45 / 10)


def _pcm(wav):
    info = inspect_wav(wav, max_duration_seconds=60)
    if info.channels != 1 or info.sample_width != 2:
        raise ValueError('narration_pcm_unsupported')
    # inspect_wav validates chunk sizes, padding and the unique data chunk.
    # Preserve ancillary chunks, including any following the audio payload.
    pos = 12
    while wav[pos:pos + 4] != b'data':
        size = struct.unpack_from('<I', wav, pos + 4)[0]
        pos += 8 + size + size % 2
    pcm = np.frombuffer(wav, dtype='<i2', count=info.frame_count, offset=pos + 8)
    return pcm, info.sample_rate, pos + 8


def _voice_profile(signal, rate):
    """Sample at most 256 overlapping 40 ms windows, regardless of clip length."""
    width = round(.04 * rate)
    frames = np.lib.stride_tricks.sliding_window_view(signal, width)[::width // 2]
    if len(frames) > 256:
        frames = frames[np.linspace(0, len(frames) - 1, 256, dtype=int)]
    frames = frames - frames.mean(axis=1, keepdims=True)
    windowed = frames * np.hanning(width)
    fft_size = 1 << (2 * width - 1).bit_length()
    power = abs(np.fft.rfft(windowed, n=fft_size)) ** 2
    hz = np.fft.rfftfreq(fft_size, d=1 / rate)
    edges = np.searchsorted(hz, [90, 330, 650, 1200, 2000, 3200, 4000])
    bands = np.array([power[:, a:b].sum() for a, b in zip(edges, edges[1:])])
    spectrum = 10 * np.log10(np.maximum(bands / max(bands.sum(), 1e-10), 1e-5))

    # Estimate fundamental frequency from periodic energy below 1 kHz.
    # Unvoiced windows have no reliable autocorrelation peak.
    power[:, (hz < 70) | (hz > 1000)] = 0
    corr = np.fft.irfft(power, n=fft_size)
    lo, hi = round(rate / 400), round(rate / 75)
    lag = corr[:, lo:hi].argmax(axis=1) + lo
    voiced = ((corr[np.arange(len(corr)), lag] > .52 * corr[:, 0])
              & (corr[:, 0] > width * _QUIET_POWER / 3) & (lag > lo) & (lag < hi - 1))
    pitch = round(float(np.median(rate / lag[voiced])), 1) if voiced.sum() >= 5 else None
    return pitch, spectrum.round(2).tolist()


def analyze(wav: bytes) -> dict:
    """Measure edge quiet in 10 ms bins, excluding it from the RMS fallback."""
    pcm, rate, _ = _pcm(wav)
    signal = pcm.astype(np.float32) / 32768
    step = round(rate / 100)
    starts = np.arange(0, len(signal), step)
    lengths = np.minimum(step, len(signal) - starts)
    power = np.add.reduceat(signal * signal, starts) / lengths
    active = np.flatnonzero(power > _QUIET_POWER)
    samples = int(lengths[active].sum())
    if samples:
        lead = int(starts[active[0]])
        tail = max(0, len(signal) - int(starts[active[-1]]) - step)
        rms = math.sqrt(float(np.average(power[active], weights=lengths[active])))
    else:
        # The same all-quiet interval can only contribute once to the timeline.
        lead, tail, rms = len(signal) // 2, len(signal) - len(signal) // 2, 0.
    pitch, spectrum = _voice_profile(signal, rate) if samples >= rate * .2 else (None, [])
    peak = float(np.max(np.abs(signal)))
    return dict(leading_seconds=round(lead / rate, 6), trailing_seconds=round(tail / rate, 6),
                active_seconds=round(samples / rate, 6), pitch_hz=pitch, spectrum_db=spectrum,
                active_dbfs=round(20 * math.log10(max(rms, 1e-6)), 2),
                peak_dbfs=round(20 * math.log10(max(peak, 1e-6)), 3))


def assess(features: list[dict], voices: list[str]) -> list[dict]:
    """Compare each voice against its own cohort. Warnings only prompt listening.

    Supply lufs and true_peak_dbtp from the existing FFmpeg review when available.
    Otherwise match active RMS to the group median, without guessing LUFS.
    """
    groups = {}
    result = []
    for index, (clip, voice) in enumerate(zip(features, voices, strict=True)):
        item = dict(gain_db=0., warnings=[])
        result.append(item)
        if clip['active_seconds'] >= .2:
            groups.setdefault(voice, []).append(index)
        elif not clip['active_seconds']:
            item['warnings'].append('quiet_signal')
    for group in groups.values():
        measured = all(features[i].get('lufs') is not None and math.isfinite(features[i]['lufs'])
                       for i in group)
        target = -23. if measured else float(np.median([features[i]['active_dbfs'] for i in group]))
        for i in group:
            clip = features[i]
            level = clip['lufs'] if measured else clip['active_dbfs']
            peak = clip.get('true_peak_dbtp')
            peak = max(peak, clip['peak_dbfs']) if peak is not None and math.isfinite(peak) else clip['peak_dbfs']
            desired = max(-_MAX_GAIN, min(_MAX_GAIN, target - level))
            allowed = _PEAK_LIMIT - peak
            if allowed < desired:
                result[i]['warnings'].append('peak_limited')
            result[i]['gain_db'] = round(max(-_MAX_GAIN, min(desired, allowed)), 3)

        voiced = [i for i in group if features[i]['pitch_hz'] and features[i]['active_seconds'] >= 1]
        if len(voiced) < 3:
            continue
        # Robust centres avoid letting a single odd take set the reference.
        pitches = np.array([features[i]['pitch_hz'] for i in voiced])
        pitch_delta = abs(12 * np.log2(pitches / np.median(pitches)))
        bands = np.array([features[i]['spectrum_db'] for i in voiced])
        spectral_delta = np.sqrt(np.mean((bands - np.median(bands, axis=0)) ** 2, axis=1))
        for deltas, floor, warning in ((pitch_delta, 3., 'pitch_shift'),
                                      (spectral_delta, 2., 'spectrum_shift')):
            threshold = max(floor, 3 * np.median(deltas))
            for i, delta in zip(voiced, deltas):
                if delta > threshold:
                    result[i]['warnings'].append(warning)
    return result


def apply_gain(wav: bytes, gain_db: float) -> bytes:
    """Apply constant gain to a playback copy while preserving PCM frame offsets."""
    if type(gain_db) not in (int, float) or not math.isfinite(gain_db) or abs(gain_db) > _MAX_GAIN:
        raise ValueError('narration_gain_invalid')
    if not gain_db:
        return wav
    samples, _, offset = _pcm(wav)
    peak = max(1, abs(int(samples.min())), abs(int(samples.max())))
    limit = math.floor(32768 * 10 ** (_PEAK_LIMIT / 20))
    factor = min(10 ** (gain_db / 20), limit / peak)
    adjusted = np.rint(samples * factor).astype('<i2').tobytes()
    return wav[:offset] + adjusted + wav[offset + len(adjusted):]
