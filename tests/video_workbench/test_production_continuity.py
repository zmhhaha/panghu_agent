"""Cut-point and memory continuity checks keep unexplained changes visible."""
import pytest

from agent_service.contracts import ServiceError
from agent_service.production_continuity import (
    FIELDS, check_cut, check_memory, check_seams,
)
from agent_service.profiles.video_joint_plan_staged_scenes import _validate_visual_transition


def state(**changes):
    value = {field: f'{field}-value' for field in FIELDS}
    value.update(changes)
    return value


def visual_state(**changes):
    value = dict(objects='same objects', lighting='same light',
        palette='same palette', typography='same type')
    value.update(changes)
    return value


def test_matching_cut_states_pass_without_a_reason():
    result = check_cut(state(), state())
    assert result['status'] == 'passed'
    assert result['changed_fields'] == []


def test_changed_cut_with_a_reason_is_declared_and_without_one_fails():
    changed = state(stance='new stance', facing='new facing')
    declared = check_cut(state(), changed, change_reason='the character turns')
    assert declared['status'] == 'declared'
    assert declared['changed_fields'] == ['facing', 'stance']
    failed = check_cut(state(), changed)
    assert failed['status'] == 'failed'
    assert {row['field'] for row in failed['issues']} == {'stance', 'facing'}
    assert {row['code'] for row in failed['issues']} == {'undeclared_continuity_change'}


def test_unused_reason_and_missing_side_are_not_silently_passed():
    assert check_cut(state(), state(), change_reason='not needed')['status'] == 'failed'
    pending = check_cut(None, state())
    assert pending['status'] == 'pending'
    assert pending['issues'] == [dict(code='missing_continuity_side')]


def test_memory_checks_recall_and_return_separately():
    recalled = state(gaze='looks at the shoe')
    returned = state(camera='wider return')
    declared = check_memory(state(), recalled, state(), returned,
        change_reason='the memory shows what was seen and the present returns wider')
    assert declared['status'] == 'declared'
    assert declared['recall']['status'] == 'declared'
    assert declared['return_']['status'] == 'declared'
    failed = check_memory(state(), state(), state(), returned)
    assert failed['status'] == 'failed'
    assert failed['return_']['status'] == 'failed'
    assert failed['issues'][0]['scope'] == 'return'
    pending = check_memory(None, state(), state(), state())
    assert pending['status'] == 'pending' and pending['recall']['status'] == 'pending'


def test_sequence_seams_report_changed_and_missing_sides():
    shots = [
        dict(shot_id='a', exit_state=state()),
        dict(shot_id='b', entry_state=state(), exit_state=state()),
        dict(shot_id='c', entry_state=state(stance='jumped position')),
    ]
    seams = check_seams(shots)
    assert [row['status'] for row in seams] == ['passed', 'failed']
    assert seams[1]['from_shot'] == 'b' and seams[1]['to_shot'] == 'c'
    missing = check_seams([
        dict(shot_id='a'),
        dict(shot_id='b', entry_state=state()),
    ])
    assert missing[0]['status'] == 'pending'


def test_existing_storyboard_transition_uses_the_continuity_checker():
    before = visual_state()
    changed = visual_state(lighting='brighter light')
    shot = dict(entry_state=changed, exit_state=changed, change_reason='')
    with pytest.raises(ServiceError, match='joint_plan_storyboard_visual_transition_invalid'):
        _validate_visual_transition(shot, before)
    shot['change_reason'] = 'a lamp turns on'
    _validate_visual_transition(shot, before)
    same = dict(entry_state=before, exit_state=before, change_reason='')
    _validate_visual_transition(same, before)
    same['change_reason'] = 'not needed'
    with pytest.raises(ServiceError, match='joint_plan_storyboard_visual_transition_invalid'):
        _validate_visual_transition(same, before)
    first = dict(entry_state=before, exit_state=before, change_reason='first shot')
    with pytest.raises(ServiceError, match='joint_plan_storyboard_visual_transition_invalid'):
        _validate_visual_transition(first, None)
