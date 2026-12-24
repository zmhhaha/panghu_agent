"""The recording-first workflow binds director guidance to the actual job."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_staged import creative_step_task, technical_task, _creative_prompt
from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_input
from agent_service.profiles.video_storyboard_narrative import STORYBOARD_NARRATIVE_GUIDANCE, STORYBOARD_NARRATIVE_REVISION
from test_recording_first_api import recording_run


def test_recorded_director_binding_and_legacy_replay_through_real_workflow(tmp_path):
    with recording_run(tmp_path, recording_first=True) as run:
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        assert run.action('confirm_timeline').status_code == 200
        run.workflow.tick()
        board = list(run.independent.inputs.values())[-1]
        assert board['step'] == 'storyboard'
        task = creative_step_task(board, digest(board))
        assert task['storyboard_narrative_revision'] == STORYBOARD_NARRATIVE_REVISION
        assert STORYBOARD_NARRATIVE_GUIDANCE in _creative_prompt('storyboard', task)

        tampered = deepcopy(board)
        tampered['creative_input']['binding']['storyboard_narrative_revision'] = '0' * 64
        with pytest.raises(ServiceError):
            creative_step_task(tampered, digest(tampered))

        legacy = deepcopy(board)
        del legacy['creative_input']['binding']['storyboard_narrative_revision']
        legacy = make_creative_step_input(legacy['creative_input'], 'storyboard',
            {row['step']: row['result'] for row in legacy['prior']})
        old_task = creative_step_task(legacy, digest(legacy))
        assert 'storyboard_narrative_revision' not in old_task
        assert STORYBOARD_NARRATIVE_GUIDANCE not in _creative_prompt('storyboard', old_task)

        run.confirm('storyboard')
        run.workflow.tick()
        op = run.store.operation(run.operation_id)
        assert op['status'] == 'completed', op['error']
        technical, = run.technical.inputs.values()
        assert 'storyboard_narrative_revision' not in technical_task(technical, digest(technical))
