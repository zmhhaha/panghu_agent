"""Reference ranges report deviation while hard limits still block."""
import pytest

from agent_service.contracts import ServiceError
from video_workbench import candidate_recording
from video_workbench.joint_plan_store import JointPlanStore
from test_recording_adoption import adopt
from test_production_film_runs import env


def settled(mode, *, seconds=13, bounds=(1, 12), policy=None):
    state = dict(units=[dict(status='aligned', duration_seconds=seconds)],
        duration_policy=policy)
    staged = dict(binding=dict(duration_range_seconds=list(bounds),
        duration_range_mode=mode), recording_first=state)
    candidate_recording._settle(staged)
    return state


def test_reference_range_reports_deviation_without_blocking():
    state = settled('reference')
    assert state['status'] == 'awaiting_confirmation'
    assert state['duration_check'] == dict(mode='reference', range_seconds=[1, 12],
        actual_seconds=13, within=False, deviation_seconds=1)


def test_hard_limit_blocks_and_a_maximum_policy_remains_hard_in_reference_mode():
    assert settled('hard')['status'] == 'duration_exceeded'
    state = settled('reference', policy=dict(mode='maximum', seconds=12))
    assert state['status'] == 'duration_exceeded'
    assert state['duration_check']['mode'] == 'hard'
    target = settled('reference', policy=dict(mode='target', seconds=12))
    assert target['status'] == 'awaiting_confirmation'


def test_reference_mode_allows_an_explicit_hold_beyond_the_reference_range():
    recordings = [dict(segment_id='guess', alignment=dict(audio_seconds=9.12),
        leading_seconds=0, trailing_seconds=0)]
    staged = dict(binding=dict(duration_range_seconds=[1, 12], duration_range_mode='reference'),
        recording_first=dict(duration_policy=None))
    JointPlanStore._apply_recording_tails(staged, recordings, {'guess': 4})
    assert recordings[0]['trailing_seconds'] == 4


def test_hard_mode_still_rejects_the_same_explicit_hold():
    recordings = [dict(segment_id='guess', alignment=dict(audio_seconds=9.12),
        leading_seconds=0, trailing_seconds=0)]
    staged = dict(binding=dict(duration_range_seconds=[1, 12], duration_range_mode='hard'),
        recording_first=dict(duration_policy=None))
    with pytest.raises(ServiceError, match='joint_plan_trailing_duration_exceeded'):
        JointPlanStore._apply_recording_tails(staged, recordings, {'guess': 4})


def test_explicit_hold_and_legacy_tail_are_counted_once():
    recordings = [dict(segment_id='guess', alignment=dict(audio_seconds=9.12),
        leading_seconds=0, trailing_seconds=0)]
    staged = dict(binding=dict(duration_range_seconds=[1, 60], duration_range_mode='reference'),
        recording_first=dict(duration_policy=None))
    JointPlanStore._apply_recording_tails(staged, recordings, {'guess': 4}, holds=[
        dict(segment_id='guess', event_id='trailing', position='after', seconds=4)])
    assert recordings[0]['leading_seconds'] == 0
    assert recordings[0]['trailing_seconds'] == 4
    assert recordings[0]['holds'] == [
        dict(event_id='trailing', position='after', seconds=4)]


def test_late_tail_keeps_a_confirmed_hold_event_id():
    recordings = [dict(segment_id='guess', alignment=dict(audio_seconds=9.12),
        leading_seconds=0, trailing_seconds=4,
        holds=[dict(event_id='guess', position='after', seconds=4)])]
    staged = dict(binding=dict(duration_range_seconds=[1, 60], duration_range_mode='reference'),
        recording_first=dict(duration_policy=None))
    JointPlanStore._apply_recording_tails(staged, recordings, {'guess': 1})
    assert recordings[0]['holds'] == [
        dict(event_id='guess', position='after', seconds=4),
        dict(event_id='trailing', position='after', seconds=1)]
    assert recordings[0]['trailing_seconds'] == 5


def test_explicit_leading_and_after_holds_keep_event_identity_and_conflict_fails():
    recordings = [dict(segment_id='guess', alignment=dict(audio_seconds=9.12),
        leading_seconds=0, trailing_seconds=0)]
    staged = dict(binding=dict(duration_range_seconds=[1, 60], duration_range_mode='reference'),
        recording_first=dict(duration_policy=None))
    JointPlanStore._apply_recording_tails(staged, recordings, {}, holds=[
        dict(segment_id='guess', event_id='question', position='before', seconds=1.0),
        dict(segment_id='guess', event_id='rumination', position='after', seconds=4.0)])
    assert recordings[0]['leading_seconds'] == 1
    assert recordings[0]['trailing_seconds'] == 4
    assert [row['event_id'] for row in recordings[0]['holds']] == ['question', 'rumination']
    with pytest.raises(ServiceError, match='production_timeline_hold_conflict'):
        JointPlanStore._apply_recording_tails(staged, recordings, {'guess': 4}, holds=[
            dict(segment_id='guess', event_id='trailing', position='after', seconds=3)])


def test_recording_adoption_receipt_preserves_explicit_hold_ids(env):
    def change(recordings, shots, rows):
        recordings[0]['holds'] = [
            dict(event_id='question', position='before', seconds=.25),
            dict(event_id='rumination', position='after', seconds=.1)]

    project = adopt(env, change=change)
    row = project['joint_plan']['recording_adoption']['recordings'][0]
    assert row['holds'] == [
        dict(event_id='question', position='before', seconds=.25),
        dict(event_id='rumination', position='after', seconds=.1)]


def test_confirmed_hold_fills_lower_bound_and_reference_is_independent():
    from video_workbench.production_timeline import build
    from video_workbench.production_animatic_render import audio_with_holds
    import io
    import wave
    assert settled('hard', seconds=9.12, bounds=(12, 15))['status'] == 'awaiting_confirmation'
    assert settled('reference', seconds=140, bounds=(110,130),
        policy=dict(mode='maximum', seconds=150))['status'] == 'awaiting_confirmation'
    stage = build([dict(segment_id='guess', audio_seconds=9.12,
        holds=[dict(event_id='wait', position='after', seconds=4)])],
        policy=dict(mode='hard', range_seconds=[12, 15]))
    assert stage['total_frames'] == 315
    buffer = io.BytesIO()
    samples = bytes([1, 2]) * 218880
    with wave.open(buffer, 'wb') as w:
        w.setparams((1, 2, 24000, 0, 'NONE', ''))
        w.writeframes(samples)
    audio = audio_with_holds(buffer.getvalue(), frame_window=dict(start_frame=0,end_frame=315),
        offset_seconds=0, holds=[dict(start_frame=219,end_frame=315)])
    with wave.open(io.BytesIO(audio)) as w:
        assert w.readframes(315000) == samples + bytes(96120 * 2)


def test_stage_three_clock_survives_adoption_metadata_and_rejects_new_holds():
    from video_workbench.production_timeline import build, match_confirmed
    source = dict(segment_id='guess', audio_seconds=9.12, audio_sha256='b'*64,
        clock_source='recording', holds=[dict(event_id='wait',position='after',seconds=4)])
    clock = build([source])
    adopted = dict(source, scene_id='scene-6', title='Guess', audio_version_id='version6')
    assert match_confirmed(clock, [adopted]) == clock
    with pytest.raises(ServiceError, match='reconfirmation_required'):
        match_confirmed(clock, [dict(adopted, holds=[])])
