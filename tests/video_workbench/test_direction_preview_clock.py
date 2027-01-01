"""The director's listening guide follows the same clock as the playable WAV."""
from copy import deepcopy
import io
import wave

import pytest

from video_workbench import candidate_recording as recording


@pytest.fixture
def state():
    return dict(status='awaiting_confirmation', model='kokoro-rk3588', voices=['zm_yunjian'],
        voice='zm_yunjian', speed=1., total_seconds=45/24,
        units=[dict(segment_id='first', audio_sha256='a'*64, duration_seconds=1.01, narration='上句。'),
               dict(segment_id='next', audio_sha256='b'*64, duration_seconds=.2, narration='下句。')],
        holds=[dict(segment_id='first', event_id='breath', position='after', seconds=.5),
               dict(segment_id='next', event_id='intro', position='before', seconds=.125)])


@pytest.mark.parametrize('status', ['awaiting_confirmation', 'confirmed'])
def test_direction_clock_is_display_only_and_matches_wav(state, status, monkeypatch):
    state['status'] = status
    old = deepcopy(state)
    plain = recording.public(state, operation_id='op')
    directed = recording.public(state, operation_id='op', direction=True)
    assert state == old
    clock = directed.pop('preview_clock')
    assert plain == directed
    assert clock == dict(fps=24, segments=[
        dict(segment_id='first', start_frame=0, end_frame=37),
        dict(segment_id='next', start_frame=37, end_frame=45)])

    def row(db, op, unit):
        output = io.BytesIO()
        with wave.open(output, 'wb') as wav:
            wav.setparams((1, 2, 24000, 0, 'NONE', 'PCM'))
            wav.writeframes(b'\x10\x00' * round(unit['duration_seconds'] * 24000))
        return dict(wav=output.getvalue())

    monkeypatch.setattr(recording, '_row', row)
    preview = recording.preview(None, dict(staged=dict(recording_first=state)), directed['sha256'])
    with wave.open(io.BytesIO(preview), 'rb') as wav:
        assert wav.getnframes() == clock['segments'][-1]['end_frame'] * 1000
        wav.setpos(clock['segments'][1]['start_frame'] * 1000)
        assert wav.readframes(3000) == bytes(6000)  # leading hold belongs to the second segment
        assert wav.readframes(1) == b'\x10\x00'


@pytest.mark.parametrize('operation_id,changes', [
    (None, {}), ('op', dict(status='recording')), ('op', dict(status='duration_exceeded')),
    ('op', dict(total_seconds=601)), ('op', dict(total_seconds=2))])
def test_no_cue_sheet_for_unavailable_or_stale_preview(state, operation_id, changes):
    state.update(changes)
    result = recording.public(state, operation_id=operation_id, direction=True)
    assert not {'preview_url', 'preview_clock'}.intersection(result)
