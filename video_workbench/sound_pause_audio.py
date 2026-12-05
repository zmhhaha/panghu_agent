"""Measure and extend a single verified quiet interval in a narration WAV."""
import hashlib
import io
import re
import subprocess
import wave

import numpy as np

from agent_service.contracts import ServiceError

from .speech import SpeechError, inspect_wav


GENERIC_PAUSE_EXTENSION_MS = 300
MAX_RECIPE_PAUSE_MS = 5000
QUIET_THRESHOLD_DBFS = -50
MIN_QUIET_MS = 120
_MAX_QUIET_SPANS = 64
_SPLICE_STEP_LIMIT = 32
_SPLICE_LOOKAROUND_MS = 5
_SPLICE_BATCH_FRAMES = 8192
_EBUR128_VALUE = {
    'integrated_lufs': re.compile(r'^\s*I:\s*(-?\d+(?:\.\d+)?)\s+LUFS\s*$', re.MULTILINE),
    'true_peak_dbtp': re.compile(r'^\s*Peak:\s*(-?\d+(?:\.\d+)?)\s+dBFS\s*$', re.MULTILINE),
}


def _frames(milliseconds, rate):
    return (milliseconds * rate + 500) // 1000


def _quiet_spans(peak, rate, identity):
    threshold = int(32768 * 10 ** (QUIET_THRESHOLD_DBFS / 20))
    quiet = peak <= threshold
    boundaries = np.flatnonzero(np.diff(quiet, prepend=False, append=False))
    minimum = _frames(MIN_QUIET_MS, rate)
    spans = []
    for start, end in boundaries.reshape(-1, 2):
        if start == 0 or end == quiet.size or end - start < minimum:
            continue
        start, end = int(start), int(end)
        spans.append(dict(id=f'pause-{identity[:16]}-{start}-{end}', start_frame=start, end_frame=end,
                          duration_frames=end - start, start_seconds=start / rate, end_seconds=end / rate,
                          duration_ms=(end - start) * 1000 / rate))
        if len(spans) == _MAX_QUIET_SPANS:
            break
    return spans


def _read_baseline(wav):
    try:
        info = inspect_wav(wav)
    except SpeechError:
        raise ServiceError('sound_pause_wav_invalid', 422) from None
    if info.sample_width != 2:
        raise ServiceError('sound_pause_pcm16_required', 422)
    with wave.open(io.BytesIO(wav), 'rb') as reader:
        pcm = reader.readframes(info.frame_count)
    samples = np.frombuffer(pcm, dtype='<i2').reshape(-1, info.channels).astype(np.int32)
    identity = hashlib.sha256(wav).hexdigest()
    peak = np.abs(samples).max(axis=1)
    if int(peak.max()) <= int(32768 * 10 ** (QUIET_THRESHOLD_DBFS / 20)):
        raise ServiceError('sound_pause_wav_silent', 422)
    baseline = dict(wav_sha256=identity, duration_seconds=info.duration_seconds,
                    sample_rate=info.sample_rate, channels=info.channels, frame_count=info.frame_count,
                    quiet_threshold_dbfs=QUIET_THRESHOLD_DBFS, minimum_quiet_ms=MIN_QUIET_MS,
                    quiet_spans=_quiet_spans(peak, info.sample_rate, identity))
    return baseline, pcm, samples


def _loudness(wav):
    try:
        result = subprocess.run(
            ['ffmpeg', '-nostdin', '-hide_banner', '-nostats', '-f', 'wav', '-i', 'pipe:0',
             '-af', 'ebur128=peak=true:framelog=verbose', '-f', 'null', '-'],
            input=wav, capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ServiceError('sound_pause_loudness_unavailable', 503) from None
    summary = result.stderr.decode('utf-8', errors='replace').rsplit('Summary:', 1)
    measurements = {}
    if result.returncode == 0 and len(summary) == 2:
        for field, pattern in _EBUR128_VALUE.items():
            match = pattern.search(summary[1])
            if match:
                measurements[field] = float(match[1])
    if set(measurements) != set(_EBUR128_VALUE):
        raise ServiceError('sound_pause_loudness_unavailable', 503)
    return measurements


def inspect_pause_baseline(wav: bytes) -> dict:
    """Find bounded low-amplitude intervals with time and PCM frame coordinates."""
    baseline, _, _ = _read_baseline(wav)
    return baseline | _loudness(wav)


def _splice_for(samples, span, rate):
    # A cut inserts zero PCM. The two boundary steps and surrounding DC must
    # remain small in every channel, regardless of the length of the extension.
    guard = _frames(_SPLICE_LOOKAROUND_MS, rate)
    first = span['start_frame'] + guard
    last = span['end_frame'] - guard
    center = (span['start_frame'] + span['end_frame']) / 2
    best_key, best = None, None
    for batch_start in range(first, last + 1, _SPLICE_BATCH_FRAMES):
        batch_end = min(batch_start + _SPLICE_BATCH_FRAMES, last + 1)
        count = batch_end - batch_start
        window = samples[batch_start - guard:batch_end + guard - 1]
        sums = np.pad(np.cumsum(window, axis=0, dtype=np.int32), ((1, 0), (0, 0)))
        dc = np.abs(sums[guard:] - sums[:-guard]).max(axis=1) / guard
        before_dc, after_dc = dc[:count], dc[guard:guard + count]
        peak = np.abs(samples[batch_start - 1:batch_end]).max(axis=1)
        step = np.maximum(peak[:-1], peak[1:])
        offsets = np.flatnonzero(np.maximum(step, np.maximum(before_dc, after_dc)) <= _SPLICE_STEP_LIMIT)
        if not offsets.size:
            continue
        order = np.lexsort((np.abs(offsets + batch_start - center), step[offsets]))
        offset = offsets[order[0]]
        frame = batch_start + int(offset)
        key = (int(step[offset]), abs(frame - center))
        if best_key is None or key < best_key:
            best_key = key
            best = dict(frame=frame, at_seconds=frame / rate,
                        original_step_pcm=int(np.abs(samples[frame] - samples[frame - 1]).max()),
                        step_before_silence_pcm=int(peak[offset]), step_after_silence_pcm=int(peak[offset + 1]),
                        before_dc_pcm=round(float(before_dc[offset]), 4), after_dc_pcm=round(float(after_dc[offset]), 4),
                        splice_step_limit_pcm=_SPLICE_STEP_LIMIT, dc_window_ms=_SPLICE_LOOKAROUND_MS)
    if best is None:
        raise ServiceError('sound_pause_splice_unsafe', 422)
    return best


def _validate_variant(wav, original, original_pcm, expected_frames, span, splice, added_frames):
    try:
        info = inspect_wav(wav)
    except SpeechError:
        raise ServiceError('sound_pause_output_invalid', 422) from None
    if (info.frame_count, info.sample_rate, info.channels, info.sample_width) != (
            expected_frames, original['sample_rate'], original['channels'], 2):
        raise ServiceError('sound_pause_output_invalid', 422)
    frame_size = 2 * info.channels
    cut = splice['frame'] * frame_size
    inserted_end = cut + added_frames * frame_size
    with wave.open(io.BytesIO(wav), 'rb') as reader:
        pcm = reader.readframes(info.frame_count)
    if pcm[:cut] != original_pcm[:cut] or any(pcm[cut:inserted_end]) or pcm[inserted_end:] != original_pcm[cut:]:
        raise ServiceError('sound_pause_output_invalid', 422)
    # The original gap remains bounded by the same original samples. Its
    # measured frame length therefore increases by the actual PCM frame delta.
    return span['duration_frames'] + info.frame_count - original['frame_count']


def _render_variant(wav, pcm, baseline, span, splice, target):
    rate, channels = baseline['sample_rate'], baseline['channels']
    added = target - span['duration_frames']
    frame_size = 2 * channels
    if added:
        cut = splice['frame'] * frame_size
        with io.BytesIO() as output:
            with wave.open(output, 'wb') as writer:
                writer.setparams((channels, 2, rate, 0, 'NONE', 'not compressed'))
                writer.writeframesraw(pcm[:cut])
                writer.writeframesraw(bytes(added * frame_size))
                writer.writeframesraw(pcm[cut:])
            variant = output.getvalue()
    else:
        variant = wav
    expected_frames = baseline['frame_count'] + added
    actual = _validate_variant(variant, baseline, pcm, expected_frames, span, splice, added)
    return variant, dict(
        wav_sha256=hashlib.sha256(variant).hexdigest(), frame_count=expected_frames,
        duration_seconds=expected_frames / rate, target_pause_frames=target, actual_pause_frames=actual,
        target_pause_ms=target * 1000 / rate, actual_pause_ms=actual * 1000 / rate,
        added_frames=added, gain_db=0.0, splice=splice if added else None,
        **_loudness(variant),
    )


def render_pause_versions(wav: bytes, span_id: str, recipe_total_ms: int) -> tuple[bytes, bytes, dict]:
    """Compare a generic 300 ms extension with the proposed total pause duration."""
    if type(recipe_total_ms) is not int or not MIN_QUIET_MS <= recipe_total_ms <= MAX_RECIPE_PAUSE_MS:
        raise ServiceError('sound_pause_recipe_duration_invalid', 422)
    baseline, pcm, samples = _read_baseline(wav)
    span = next((item for item in baseline['quiet_spans'] if item['id'] == span_id), None)
    if span is None:
        raise ServiceError('sound_pause_span_invalid', 422)
    original = span['duration_frames']
    rate = baseline['sample_rate']
    recipe_target = _frames(recipe_total_ms, rate)
    if recipe_target < original:
        raise ServiceError('sound_pause_recipe_shortening_unsupported', 422)
    generic_target = original + _frames(GENERIC_PAUSE_EXTENSION_MS, rate)
    splice = _splice_for(samples, span, rate)
    generic_wav, generic = _render_variant(wav, pcm, baseline, span, splice, generic_target)
    identical = generic_target == recipe_target
    if identical:
        recipe_wav, recipe = generic_wav, generic.copy()
    else:
        recipe_wav, recipe = _render_variant(wav, pcm, baseline, span, splice, recipe_target)
    recipe['requested_total_ms'] = recipe_total_ms
    return generic_wav, recipe_wav, dict(
        baseline=baseline | _loudness(wav), selected_span=span, generic=generic, recipe=recipe,
        gain_db=0.0, identical_treatment=identical,
    )
