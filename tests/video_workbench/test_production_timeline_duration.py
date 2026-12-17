"""Reference ranges report deviation while hard limits still block."""
import pytest

from agent_service.contracts import ServiceError
from video_workbench import candidate_recording
from video_workbench.joint_plan_store import JointPlanStore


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
