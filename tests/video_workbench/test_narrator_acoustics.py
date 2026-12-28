"""CPU checks for narration continuity without model downloads or synthesis."""
import io
import json
import math
import struct
import wave

import numpy as np
import pytest

from video_workbench.narrator_acoustics import analyze, apply_gain, assess
from video_workbench.speech import inspect_wav


def wav(samples, rate=24000, channels=1):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setparams((channels, 2, rate, 0, 'NONE', ''))
        w.writeframes(np.asarray(samples, dtype='<i2').tobytes())
    return buf.getvalue()


def tone(freq=220, amplitude=4000, rate=24000):
    return amplitude * np.sin(np.arange(2 * rate) * (2 * math.pi * freq / rate))


@pytest.mark.parametrize('rate', [8000, 24000, 44100, 96000])
def test_mono_timing_and_pitch(rate):
    f = analyze(wav(np.pad(tone(rate=rate), (rate // 5, rate // 10)), rate))
    assert (f['leading_seconds'], f['trailing_seconds'], f['active_seconds']) == (.2, .1, 2.)
    assert f['pitch_hz'] == pytest.approx(220, abs=5)
    json.dumps(f, allow_nan=False)


def test_quiet_and_partial_windows_never_make_nonfinite_reports():
    quiet = analyze(wav(np.full(241, 128)))
    loud = analyze(wav([-32768]))
    assert quiet['leading_seconds'] + quiet['trailing_seconds'] == pytest.approx(241 / 24000, abs=1e-6)
    assert quiet['active_seconds'] == 0 and loud['active_seconds'] > 0
    assert quiet['pitch_hz'] is loud['pitch_hz'] is None
    assert loud['peak_dbfs'] == 0
    result = assess([quiet, loud], ['a', 'a'])
    assert result == [dict(gain_db=0., warnings=['quiet_signal']), dict(gain_db=0., warnings=[])]
    json.dumps([quiet, loud, result], allow_nan=False)


def test_pitch_and_spectrum_drift_are_advisory_and_voice_scoped():
    normal = analyze(wav(tone()))
    low = analyze(wav(tone(150)))
    bright = analyze(wav(tone() + tone(2200)))
    group = [normal, normal, normal, low, bright]
    flagged = assess(group, ['a'] * 5)
    assert flagged[0]['warnings'] == []
    assert 'pitch_shift' in flagged[3]['warnings']
    assert 'spectrum_shift' in flagged[4]['warnings']
    mixed = assess(group, ['a', 'a', 'a', 'b', 'b'])
    assert not any(item['warnings'] for item in mixed)
    with pytest.raises(ValueError):
        assess(group, ['a'])


def test_active_rms_fallback_excludes_silence_and_respects_each_voice():
    loud = analyze(wav(tone()))
    quiet = analyze(wav(np.pad(tone(amplitude=2000), 24000)))
    report = assess([loud, loud, quiet, quiet], ['a', 'a', 'a', 'b'])
    assert [item['gain_db'] for item in report] == [0., 0., 6., 0.]
    assert assess([], []) == []


def test_lufs_target_and_true_peak_override_the_pcm_estimate():
    clip = analyze(wav(tone()))
    f = [dict(clip, lufs=-28., true_peak_dbtp=-3.),
         dict(clip, lufs=-27., true_peak_dbtp=-10.),
         dict(clip, lufs=-13., true_peak_dbtp=-2.)]
    result = assess(f, ['a'] * 3)
    assert result[0] == dict(gain_db=1.5, warnings=['peak_limited'])
    assert result[1] == dict(gain_db=4., warnings=[])
    assert result[2] == dict(gain_db=-6., warnings=[])
    unknown = dict(clip, lufs=float('nan'), true_peak_dbtp=float('inf'))
    json.dumps(assess([unknown], ['a']), allow_nan=False)


def test_gain_preserves_header_metadata_and_frames_and_caps_both_peak_signs():
    source = wav([20000, -32768, 0, 32767, 1])
    odd = b'JUNK' + struct.pack('<I', 3) + b'abc\0'
    source = source[:4] + struct.pack('<I', len(source) - 8 + 2 * len(odd)) + source[8:36] + odd + source[36:] + odd
    assert apply_gain(source, 0) == source
    out = apply_gain(source, 6)
    assert inspect_wav(out) == inspect_wav(source)
    assert out[:56] == source[:56] and out[-12:] == source[-12:]
    values = np.frombuffer(out[56:-12], dtype='<i2')
    assert -27572 <= values.min() < -27000 and 27000 < values.max() <= 27572
    assert values[2] == 0
    quieter = analyze(apply_gain(wav(tone()), -3))
    assert quieter['active_dbfs'] == pytest.approx(analyze(wav(tone()))['active_dbfs'] - 3, abs=.02)


@pytest.mark.parametrize('gain', [None, True, 6.1, -7., float('inf'), float('nan')])
def test_reject_bad_gain_and_unsupported_pcm(gain):
    with pytest.raises(ValueError, match='narration_gain_invalid'):
        apply_gain(wav([1]), gain)
    with pytest.raises(ValueError, match='narration_pcm_unsupported'):
        analyze(wav([1, 2], channels=2))
