"""Sample-accurate pause comparison tests with synthetic PCM."""
import hashlib
import io
import json
import shutil
import wave

import numpy as np
import pytest

from agent_service.contracts import ServiceError
from video_workbench.sound_pause_audio import inspect_pause_baseline, render_pause_versions


pytestmark = pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='FFmpeg EBU R128 is required')


def _wav(*, rate=24000, channels=1, quiet=0, gap_ms=200):
    times = np.arange(rate // 2) / rate
    tone = (8500 * np.cos(2 * np.pi * 440 * times)).astype('<i2')
    gap = np.full(rate * gap_ms // 1000, quiet, dtype='<i2')
    track = np.concatenate((np.zeros(rate // 10, dtype='<i2'), tone, gap, tone,
                            np.zeros(rate // 5, dtype='<i2')))
    data = np.repeat(track[:, None], channels, axis=1).tobytes()
    with io.BytesIO() as output:
        with wave.open(output, 'wb') as writer:
            writer.setparams((channels, 2, rate, 0, 'NONE', 'not compressed'))
            writer.writeframes(data)
        return output.getvalue()


def _pcm(wav):
    with wave.open(io.BytesIO(wav), 'rb') as reader:
        return reader.readframes(reader.getnframes())


@pytest.mark.parametrize('rate,channels', [(24000, 1), (44100, 2)])
def test_exact_pause_frames_and_pcm_retention(rate, channels):
    original = _wav(rate=rate, channels=channels)
    baseline = inspect_pause_baseline(original)
    assert baseline == inspect_pause_baseline(original)
    assert baseline['sample_rate'] == rate
    assert baseline['channels'] == channels
    assert baseline['quiet_threshold_dbfs'] == -50
    assert len(baseline['quiet_spans']) == 1
    span = baseline['quiet_spans'][0]
    assert span['start_frame'] == rate * 6 // 10
    assert span['end_frame'] == rate * 8 // 10
    assert span['duration_ms'] == 200
    generic, recipe, measurement = render_pause_versions(original, span['id'], 487)
    pcm = _pcm(original)
    samples_per_ms = rate / 1000
    assert measurement['baseline'] == baseline
    assert measurement['selected_span'] == span
    assert not measurement['identical_treatment']
    for wav, record, duration_ms in (
        (generic, measurement['generic'], 500),
        (recipe, measurement['recipe'], 487),
    ):
        target = round(duration_ms * samples_per_ms)
        assert record['actual_pause_frames'] == record['target_pause_frames'] == target
        assert record['frame_count'] == baseline['frame_count'] + record['added_frames']
        assert record['wav_sha256'] == hashlib.sha256(wav).hexdigest()
        assert record['true_peak_dbtp'] == baseline['true_peak_dbtp']
        assert -45 < record['integrated_lufs'] < -5
        assert record['gain_db'] == 0
        assert record['splice']['step_before_silence_pcm'] == record['splice']['step_after_silence_pcm'] == 0
        assert span['start_frame'] < record['splice']['frame'] < span['end_frame']
        byte_cut = record['splice']['frame'] * channels * 2
        byte_delta = record['added_frames'] * channels * 2
        assert _pcm(wav) == pcm[:byte_cut] + bytes(byte_delta) + pcm[byte_cut:]
        edited_span = inspect_pause_baseline(wav)['quiet_spans'][0]
        assert edited_span['duration_frames'] == target
    json.dumps(measurement, allow_nan=False)


def test_identical_generic_and_recipe_treatment():
    original = _wav()
    span = inspect_pause_baseline(original)['quiet_spans'][0]
    generic, recipe, result = render_pause_versions(original, span['id'], 500)
    assert generic == recipe
    assert result['identical_treatment']
    assert result['generic']['wav_sha256'] == result['recipe']['wav_sha256']


def test_equal_recipe_duration_reuses_baseline_and_shortening_rejected():
    original = _wav()
    span = inspect_pause_baseline(original)['quiet_spans'][0]
    generic, recipe, result = render_pause_versions(original, span['id'], 200)
    assert recipe == original and generic != original
    assert result['recipe']['added_frames'] == 0
    assert result['recipe']['splice'] is None
    with pytest.raises(ServiceError, match='sound_pause_recipe_shortening_unsupported'):
        render_pause_versions(original, span['id'], 199)


def test_splice_rejects_quiet_but_offset_pcm():
    original = _wav(quiet=80)
    span = inspect_pause_baseline(original)['quiet_spans'][0]
    with pytest.raises(ServiceError, match='sound_pause_splice_unsafe'):
        render_pause_versions(original, span['id'], 500)


def test_rejects_stale_span_and_invalid_wav():
    original = _wav()
    span_id = inspect_pause_baseline(original)['quiet_spans'][0]['id']
    with pytest.raises(ServiceError, match='sound_pause_span_invalid'):
        render_pause_versions(_wav(quiet=1), span_id, 500)
    with pytest.raises(ServiceError, match='sound_pause_wav_invalid'):
        inspect_pause_baseline(original[:-2])
