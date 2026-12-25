"""Technical visibility belongs to the technical input, including retries."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles.video_joint_plan_staged import technical_task, VideoJointPlanTechnicalProfile, TECHNICAL_INPUT_NAME
from agent_service.profiles.video_joint_plan_staged_contract import make_technical_input, validate_creative_input, validate_technical_input
from agent_service.profiles.video_technical_visibility import TECHNICAL_VISIBILITY_GUIDANCE, TECHNICAL_VISIBILITY_REVISION
from test_recording_first_api import recording_run
from test_technical_retry_api import _current, _first_failure, _retry
from test_staged_silent_candidate import staged
from test_production_film_runs import env
import test_silent_joint_plan_workflow as silent_workflow


def _assert_prompt_and_binding(technical, tmp_path):
    profile = VideoJointPlanTechnicalProfile()
    task = technical_task(technical, digest(technical))
    old = deepcopy(technical)
    del old['technical_binding']
    old_task = technical_task(old, digest(old))
    new_prompt = profile.build_prompt(task).replace(task['input_sha256'], '<input>')
    old_prompt = profile.build_prompt(old_task).replace(old_task['input_sha256'], '<input>')
    assert new_prompt == old_prompt.replace('\nTechnical task SHA-256:',
        '\n' + TECHNICAL_VISIBILITY_GUIDANCE + '\nTechnical task SHA-256:')
    inputs = tmp_path / 'technical-inputs'
    inputs.mkdir(exist_ok=True)
    (inputs / TECHNICAL_INPUT_NAME).write_bytes(canonical_bytes(technical))
    mismatched = dict(task)
    del mismatched['technical_visibility_revision']
    with pytest.raises(ServiceError, match='joint_plan_instruction_binding_mismatch'):
        profile._input(tmp_path, mismatched, input_root=inputs)


@pytest.mark.parametrize('setting,enabled', [(None, False), ('0', False), ('true', False), ('1', True)])
def test_technical_binding_is_isolated_and_reconstructible(tmp_path, monkeypatch, setting, enabled):
    if setting is None:
        monkeypatch.delenv('VIDEO_WORKBENCH_TECHNICAL_VISIBILITY', raising=False)
    else:
        monkeypatch.setenv('VIDEO_WORKBENCH_TECHNICAL_VISIBILITY', setting)
    with recording_run(tmp_path) as run:
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        assert run.action('confirm_timeline').status_code == 200
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        technical, = run.technical.inputs.values()
        parent = deepcopy(technical['creative_input'])
        result = deepcopy(technical['creative_result'])
        assert 'technical_binding' not in parent
        assert 'technical_visibility_revision' not in parent['binding']
        assert ('technical_binding' in technical) == enabled
        task = technical_task(technical, digest(technical))
        assert ('technical_visibility_revision' in task) == enabled
        if enabled:
            binding = {'technical_visibility_revision': TECHNICAL_VISIBILITY_REVISION}
            assert technical['technical_binding'] == binding
            _assert_prompt_and_binding(technical, tmp_path)
            assert make_technical_input(parent, result, technical_binding=binding) == technical
            old = make_technical_input(parent, result)
            assert old == {k: v for k, v in technical.items() if k != 'technical_binding'}
            assert 'technical_visibility_revision' not in technical_task(old, digest(old))
            for invalid in ({}, {'technical_visibility_revision': '0' * 64}, dict(binding, extra=True)):
                broken = deepcopy(technical)
                broken['technical_binding'] = invalid
                with pytest.raises(ServiceError):
                    validate_technical_input(broken)
            for key, value in [('technical_binding', binding), ('technical_visibility_revision', TECHNICAL_VISIBILITY_REVISION)]:
                polluted = deepcopy(parent)
                polluted['binding'][key] = value
                with pytest.raises(ServiceError):
                    validate_creative_input(polluted)
            assert technical['creative_input'] == parent and technical['creative_result'] == result


@pytest.mark.parametrize('initial, updated', [('1', '0'), ('0', '1')])
def test_retry_replays_frozen_technical_binding_after_switch_changes(tmp_path, monkeypatch, initial, updated):
    monkeypatch.setenv('VIDEO_WORKBENCH_TECHNICAL_VISIBILITY', initial)
    with recording_run(tmp_path) as run:
        failed = _first_failure(run, monkeypatch)
        first = deepcopy(run.technical.inputs[run.operation_id])
        assert ('technical_binding' in first) == (initial == '1')
        monkeypatch.setenv('VIDEO_WORKBENCH_TECHNICAL_VISIBILITY', updated)
        assert _retry(run, _current(run)['technical_retry_token']).status_code == 202
        dispatch = run.store.operation(run.operation_id)['staged']['technical_dispatch_id']
        run.workflow.tick()
        assert run.technical.inputs[dispatch] == first
        assert digest(first) == failed['staged']['technical_input_sha256']


def test_silent_technical_receives_independent_binding(staged, env, monkeypatch, tmp_path):
    monkeypatch.setenv('VIDEO_WORKBENCH_TECHNICAL_VISIBILITY', '1')
    seen = []
    collect = silent_workflow.SilentTechnicalGateway.collect
    def capture(self, job_id, input_sha256, document):
        seen.append(document)
        task = technical_task(document, digest(document))
        assert task['audio_mode'] == 'silent'
        assert task['technical_visibility_revision'] == TECHNICAL_VISIBILITY_REVISION
        assert 'technical_visibility_revision' not in document['creative_input']['binding']
        _assert_prompt_and_binding(document, tmp_path)
        return collect(self, job_id, input_sha256, document)
    monkeypatch.setattr(silent_workflow.SilentTechnicalGateway, 'collect', capture)
    silent_workflow.test_silent_brief_dispatches_visual_steps_and_adopts_the_frozen_film(
        staged, env, monkeypatch, tmp_path, False)
    assert len(seen) == 1
