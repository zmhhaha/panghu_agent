"""Director framing is frozen for new storyboards, never retrofitted on replay."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_director_framing import DIRECTOR_FRAMING_GUIDANCE, DIRECTOR_FRAMING_REVISION
from agent_service.profiles.video_joint_plan_staged import _creative_prompt, creative_step_task
from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_input, creative_step_input
from test_recording_first_api import recording_run
from test_visual_planning_api import _record, _start_visuals, _use_current_visual_setting
from test_staged_silent_candidate import staged
from test_production_film_runs import env
import test_silent_joint_plan_workflow as silent_workflow
from test_technical_retry_api import _current, _first_failure, _retry


@pytest.mark.parametrize('setting,enabled', [(None, False), ('0', False), ('true', False), ('1', True)])
def test_new_recorded_storyboard_freezes_only_explicit_opt_in(tmp_path, monkeypatch, setting, enabled):
    if setting is None:
        monkeypatch.delenv('VIDEO_WORKBENCH_DIRECTOR_FRAMING', raising=False)
    else:
        monkeypatch.setenv('VIDEO_WORKBENCH_DIRECTOR_FRAMING', setting)
    with recording_run(tmp_path, recording_first=True) as run:
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        assert run.action('confirm_timeline').status_code == 200
        run.workflow.tick()
        board = list(run.independent.inputs.values())[-1]
        binding = board['creative_input']['binding']
        assert ('director_framing_revision' in binding) == enabled
        task = creative_step_task(board, digest(board))
        assert (DIRECTOR_FRAMING_GUIDANCE in _creative_prompt('storyboard', task)) == enabled
        if enabled:
            assert binding['director_framing_revision'] == DIRECTOR_FRAMING_REVISION
            for previous in list(run.independent.inputs.values())[:-1]:
                assert previous['step'] in ('script', 'narration')
                assert 'director_framing_revision' not in previous['creative_input']['binding']
            assert 'director_framing_revision' not in creative_step_input(board['creative_input'], 'technical')['binding']
            old = deepcopy(board)
            del old['creative_input']['binding']['director_framing_revision']
            old = make_creative_step_input(old['creative_input'], 'storyboard',
                {row['step']: row['result'] for row in old['prior']})
            old_task = creative_step_task(old, digest(old))
            assert _creative_prompt('storyboard', task) == _creative_prompt('storyboard', old_task) + '\n' + DIRECTOR_FRAMING_GUIDANCE
            for step in ('script', 'narration'):
                assert _creative_prompt(step, task) == _creative_prompt(step, old_task)
            invalid = deepcopy(board)
            invalid['creative_input']['binding']['director_framing_revision'] = '0' * 64
            with pytest.raises(ServiceError):
                creative_step_task(invalid, digest(invalid))
            monkeypatch.setenv('VIDEO_WORKBENCH_DIRECTOR_FRAMING', '0')
            assert creative_step_task(board, digest(board)) == task


@pytest.mark.parametrize('fork', [False, True])
@pytest.mark.parametrize('initial,updated', [('0', '1'), ('1', '0')])
def test_visual_replan_samples_current_switch_and_preserves_recording(tmp_path, monkeypatch, fork, initial, updated):
    monkeypatch.setenv('VIDEO_WORKBENCH_DIRECTOR_FRAMING', initial)
    with recording_run(tmp_path) as run:
        timeline = _record(run)
        if fork:
            from test_visual_planning_api import _cancel
            _cancel(run)
        original = deepcopy(run.store.operation(run.operation_id))
        monkeypatch.setenv('VIDEO_WORKBENCH_DIRECTOR_FRAMING', updated)
        assert _start_visuals(run, 'Paper cutouts.', new_candidate=fork) == timeline
        board = list(run.independent.inputs.values())[-1]
        assert ('director_framing_revision' in board['creative_input']['binding']) == (updated == '1')
        assert ('director_framing_revision' in original['staged']['binding']) == (initial == '1')
        assert len(run.speech.calls) == 1


def test_silent_storyboard_receives_frozen_guidance(staged, env, monkeypatch, tmp_path):
    monkeypatch.setenv('VIDEO_WORKBENCH_DIRECTOR_FRAMING', '1')
    seen = []
    collect = silent_workflow.SilentCreativeGateway.collect
    def capture(self, job_id, input_sha256, document):
        if document['step'] == 'storyboard':
            seen.append(document)
            task = creative_step_task(document, digest(document))
            assert task['audio_mode'] == 'silent'
            assert task['director_framing_revision'] == DIRECTOR_FRAMING_REVISION
            assert DIRECTOR_FRAMING_GUIDANCE in _creative_prompt('storyboard', task)
        return collect(self, job_id, input_sha256, document)
    monkeypatch.setattr(silent_workflow.SilentCreativeGateway, 'collect', capture)
    silent_workflow.test_silent_brief_dispatches_visual_steps_and_adopts_the_frozen_film(
        staged, env, monkeypatch, tmp_path, False)
    assert len(seen) == 1


def test_technical_retry_retains_framing_parent_after_switch_off(tmp_path, monkeypatch):
    monkeypatch.setenv('VIDEO_WORKBENCH_DIRECTOR_FRAMING', '1')
    with recording_run(tmp_path) as run:
        failed = _first_failure(run, monkeypatch)
        first = deepcopy(run.technical.inputs[run.operation_id])
        assert first['creative_input']['binding']['director_framing_revision'] == DIRECTOR_FRAMING_REVISION
        monkeypatch.setenv('VIDEO_WORKBENCH_DIRECTOR_FRAMING', '0')
        assert _retry(run, _current(run)['technical_retry_token']).status_code == 202
        dispatch = run.store.operation(run.operation_id)['staged']['technical_dispatch_id']
        run.workflow.tick()
        assert run.technical.inputs[dispatch] == first
        assert digest(first) == failed['staged']['technical_input_sha256']
