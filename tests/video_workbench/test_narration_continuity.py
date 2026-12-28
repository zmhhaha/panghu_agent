import io
import wave

import pytest

from test_recording_first_api import recording_run
from video_workbench import candidate_recording as rec, gpu_speech
from video_workbench import narration_continuity as mix
from video_workbench import production_timeline as clock


def unit(i, seconds, *, quiet=.08):
    return dict(segment_id=f's{i}', voice='Serena', audio_sha256='a'*64,
                duration_seconds=seconds, status='aligned',
                acoustics=dict(active_seconds=seconds-quiet*2, leading_seconds=quiet,
                    trailing_seconds=quiet, pitch_hz=220., spectrum_db=[1., 2., 3.],
                    active_dbfs=-24., peak_dbfs=-12.))


def test_timing_mentions_distinguish_history_from_own_duration():
    lines = ['这次发言长达四小时二十九分钟。', '这期节目介绍一位政治人物。',
             '咱们这期四分半，够放将近六十遍。', '本片时长约 4 分 30 秒。']
    assert rec.duration_mentions(dict(segments=[dict(narration=t) for t in lines])) == [3, 4]
    assert '本片' in rec.writing_guidance(dict(model=gpu_speech.MODEL))
    assert '本片' in rec.writing_guidance(dict(model='kokoro-rk3588'))


@pytest.mark.parametrize('actual,expected,warn', [
    (300, 'awaiting_confirmation', False), (300+1/24, 'awaiting_confirmation', True),
    (600, 'awaiting_confirmation', True), (600+1/24, 'duration_exceeded', True)])
def test_target_warning_and_render_cap(actual, expected, warn):
    state = dict(units=[], duration_policy=dict(mode='target', seconds=270))
    rec._duration(dict(binding={}, recording_first=state), dict(segments=[], total_seconds=actual))
    assert state['status'] == expected
    assert state['duration_check']['target_warning'] is warn


def test_pause_budget_is_shared_with_preview_and_hard_limit():
    units = [unit(1, 60), unit(2, 2), unit(3, 2, quiet=.65)]
    state = dict(voice='Serena', units=units, duration_policy=dict(mode='maximum', seconds=64))
    rec._settle(dict(binding={}, recording_first=state))
    assert state['status'] == 'duration_exceeded'
    assert units[1]['pause_before_seconds'] == 11/24
    assert units[1]['pause_after_seconds'] == units[2]['pause_after_seconds'] == 0
    assert len(state['holds']) == 1
    tl = clock.build(mix.clock_rows(units, state['holds']))
    assert tl['total_seconds'] == state['total_seconds'] == (64*24+11)/24
    def tone(seconds):
        output = io.BytesIO()
        with wave.open(output, 'wb') as dest:
            dest.setparams((1, 2, 24000, 0, 'NONE', 'PCM'))
            dest.writeframes(b'\x10\x00'*(24000*seconds))
        return output.getvalue()
    with wave.open(io.BytesIO(mix.preview_pcm(tl, [tone(60), tone(2), tone(2)])), 'rb') as rendered:
        assert rendered.getnframes() == tl['total_frames']*1000
        rendered.setpos(60*24000)
        assert rendered.readframes(11000) == bytes(22000)
        assert rendered.readframes(1) == b'\x10\x00'


def test_preview_is_bound_to_active_state_and_matches_confirmed_clock(tmp_path):
    with recording_run(tmp_path) as run:
        assert run.action('start').is_success
        run.workflow.tick()
        run.workflow.tick()
        state = run.recording()
        url = state['preview_url']
        assert url.endswith(state['sha256'])
        res = run.client.get(url)
        assert res.status_code == 200 and 'no-store' in res.headers['cache-control']
        with wave.open(io.BytesIO(res.content), 'rb') as wav:
            assert wav.getnframes() / wav.getframerate() == pytest.approx(state['total_seconds'], abs=.0001)
        hold = dict(segment_id=state['units'][0]['segment_id'], event_id='outro', position='after', seconds=.5)
        assert run.action('confirm_timeline', holds=[hold]).is_success
        assert run.client.get(url).status_code == 409
        final = run.recording()
        assert final['total_seconds'] == state['total_seconds'] + .5
        assert final['units'][0]['pause_after_seconds'] == .5
        assert run.client.get(final['preview_url']).is_success


def test_delivery_frozen_across_batch_and_rerecord():
    provider = dict(model=gpu_speech.MODEL, voice='Serena', voices=['Serena'])
    rows = [dict(segment_id=f's{i}', narration='同一位讲述者。', pronunciation={}, estimated_seconds=2,
                 recording_hint={}, recording_unit_id=f'u{i}', status='pending') for i in range(3)]
    state = dict(provider, speed=1., calls=0, status='ready', units=rows)
    rec._configure_batch(state, dict(narration_style='conversational'), provider)
    assert {u['instruction'] for u in state['units']} == {mix.STYLES['conversational']}
    assert rec._fresh(state['units'][0])['instruction'] == mix.STYLES['conversational']
    with pytest.raises(rec.ServiceError):
        rec._configure_batch(state, dict(narration_style='neutral', segment_instructions={'s1':'变声'}), provider)
    with pytest.raises(rec.ServiceError):
        rec._configure_batch(state, dict(segment_instructions={'s1':'变声'}), provider)


def test_mastered_audio_is_the_take_used_for_review_and_alignment(monkeypatch):
    import hashlib
    import numpy as np
    raw = io.BytesIO()
    with wave.open(raw, 'wb') as dest:
        dest.setparams((1, 2, 24000, 0, 'NONE', 'PCM'))
        signal = np.sin(np.arange(24000) * 2 * np.pi * 220 / 24000)
        dest.writeframes((signal * 1900).astype('<i2').tobytes())
    wav = raw.getvalue()
    monkeypatch.setattr(mix.candidate_recording_review, '_measure', lambda *args: [
        dict(metric='integrated_loudness', value=-27.), dict(metric='true_peak', value=-15.)])
    audio, metrics = mix.master_take(wav, 1, 30)
    assert metrics['source_audio_sha256'] == hashlib.sha256(wav).hexdigest()
    assert metrics['mix_gain_db'] == 4
    assert len(audio) == len(wav) and audio != wav
    assert rec._wav(audio).duration_seconds == 1
    unchanged, result = mix.master_take(wav, 1, 0)
    assert unchanged == wav and result['measurement_warning'] == 'unmeasured'
