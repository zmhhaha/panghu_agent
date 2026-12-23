"""A late Pi failure can only salvage the last complete, contracted storyboard."""
from copy import deepcopy
from hashlib import sha256
import json
from shutil import copytree, which
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import InlineFile, canonical_bytes
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.engines import StopEvidence
from agent_service.execution_budget import MODEL_REQUEST_BUDGET_CODES
from agent_service.profiles import video_joint_plan_staged as staged
from agent_service.profiles.video_joint_plan_staged_contract import (
    make_creative_step_input, make_creative_step_result, validate_creative_partial_result,
    validate_creative_step_result,
)
from agent_service.runtime.adapter import PiRuntime, RuntimeExecutionError, RuntimeSettings
from agent_service.staging import ExecutionContext, stage_inputs
from test_joint_plan_staged_scenes import recording_plan, staged_shots


def replay(tmp_path, monkeypatch, document, raw, error, *, fault=None):
    class FakeMount:
        def __init__(self, workspace, context):
            self.workspace = workspace
            self.context = context

        def prepare(self):
            copytree(self.context.inputs.root / 'inputs', self.workspace / 'inputs')

        def close(self):
            pass

    monkeypatch.setattr(staged, 'ReadOnlyInputs', FakeMount)
    monkeypatch.setattr('agent_service.domain_runtime.ReadOnlyInputs', FakeMount)
    monkeypatch.setattr(staged, 'stage_inputs',
        lambda *args, **kwargs: stage_inputs(*args, require_root=False, **kwargs))
    attempt = str(uuid4())
    workspace, control = tmp_path / attempt, tmp_path / 'control'
    source = InlineFile.from_bytes(staged.CREATIVE_INPUT_NAME, canonical_bytes(document))
    inputs = stage_inputs(control / 'input-sources', attempt, [source],
        max_bytes=staged.CREATIVE_STEP_INPUT_MAX_BYTES, max_files=1, require_root=False, subtree='inputs')
    task = staged.creative_step_task(document, source.sha256)
    policy = SimpleNamespace(name=staged.CREATIVE_PROFILE, revision='1',
        runtime_revision='fixture', engine='pi', max_timeout_seconds=1800, execution_binding=None)
    domain = DomainExecutionProfile(policy, staged.BUNDLE_REVISION)
    domain.control_root = control
    wire = dict(schema_version='1', task_id=attempt, runtime_revision=policy.runtime_revision,
        skill_bundle_revision=staged.BUNDLE_REVISION, timeout_seconds=1800,
        execution_deadline_at='2030-01-02T00:00:00Z', task=task)
    calls = []

    def execute(native_wire, directory):
        if fault == 'native':
            from test_art_studio_runtime_completion import CLI
            node = which('node')
            if not node:
                pytest.skip('Node required for Pi event replay')
            cli = tmp_path / 'worker-cli.mjs'
            cli.write_text(CLI + 'write("final", ' + json.dumps(raw.decode()) + ');' +
                'emit({type:"message_end", message:{...assistant,stopReason:"error",'
                'errorMessage:"429 ' + json.dumps(dict(code=error)).replace('"', '\\"') + '"}});',
                encoding='utf-8')
            skill = tmp_path / 'SKILL.md'
            skill.write_text('Offline fixture', encoding='utf-8')
            runtime = PiRuntime(RuntimeSettings(command=(node, str(cli)), node_command=(node,),
                provider='fixture', model='fixture-model', fixture_mode=True, compact_events=True,
                model_step_tokens={'storyboard': 'fixture'}, model_api='openai-responses',
                model_base_url='https://fixture.invalid/v1',
                skill_paths=(skill,), skill_hashes=(sha256(skill.read_bytes()).hexdigest(),),
                skill_bundle_revision=staged.BUNDLE_REVISION, runtime_revision=policy.runtime_revision),
                profile=domain)
            return runtime.execute(native_wire, directory, lambda _: None, Event())
        calls.append(native_wire.pop('_model_step'))
        assert calls == ['storyboard']
        directory.mkdir()
        domain.prepare_workspace(native_wire, directory)
        output = directory / 'output.json'

        def write(name, text, *, save=True, end=True):
            domain.observe_native_tool_event(dict(type='tool_execution_start', toolName='write',
                toolCallId=name, args=dict(path='output.json', content=text)))
            if save:
                output.write_bytes(text.encode())
            if end:
                domain.observe_native_tool_event(dict(type='tool_execution_end', toolName='write',
                    toolCallId=name, isError=not save))

        if fault == 'unobserved':
            output.write_bytes(raw)
        else:
            write('original', raw.decode(), end=fault != 'pending')
            if fault == 'failed-replacement':
                write('revision', '{}', save=False)
            if fault == 'modified':
                output.write_bytes(raw + b' ')
            if fault == 'invalid-final':
                write('revision', '{"shots":[]}')
            if fault == 'second-valid':
                board = staged.decode_video_json(raw)
                board['shots'][0]['expression'] = 'Second version'
                write('revision', canonical_bytes(board).decode())
        if error == 'deadline':
            domain.native_completion.validate_stopped_output(allow_pending=True)
        elif error:
            raise RuntimeExecutionError(error, 'interrupted')

    with domain.execution_context(ExecutionContext(inputs=inputs)):
        reason = domain.execute_native_stages(execute, wire, workspace)
        proof = StopEvidence(attempt, True, ('fixture-writer',))
        envelope = SimpleNamespace(attempt_id=attempt, profile=policy.name, profile_revision='1',
            task=task, inputs=[source], checkpoint_inputs=[], checkpoint_ref=None)
        file, = domain.impl.collect_output(workspace, envelope, proof)
        result = staged.decode_video_json(file.content())
        if reason:
            assert file.name == staged.CREATIVE_PARTIAL_NAME
            return validate_creative_partial_result(result, document['creative_input'])
        assert file.name == staged.CREATIVE_STEP_RESULT_NAME
        return validate_creative_step_result(result, document)


@pytest.fixture
def fixture_board(recording_plan):
    creative, prior, board, _, _ = recording_plan
    document = make_creative_step_input(creative, 'storyboard', prior)
    raw = deepcopy(board)
    for shot in raw['shots']:
        del shot['cue']['at_seconds']
    return document, raw, board


@pytest.mark.parametrize('error', ['timed_out', 'deadline', 'model_error', *MODEL_REQUEST_BUDGET_CODES])
def test_last_complete_board_is_recovered_with_recording_anchors(
        tmp_path, monkeypatch, fixture_board, error, caplog):
    document, raw, expected = fixture_board
    fault = 'pending' if error == 'deadline' else 'second-valid'
    if fault == 'second-valid':
        expected['shots'][0]['expression'] = 'Second version'
    result = replay(tmp_path, monkeypatch, document, canonical_bytes(raw), error, fault=fault)
    assert result == make_creative_step_result(document, expected)
    assert 'storyboard_output_recovered' in caplog.text
    assert result['stage']['output_sha256'] in caplog.text
    assert 'Second version' not in caplog.text


@pytest.mark.parametrize('fault', ['failed-replacement', 'modified', 'invalid-final', 'unobserved', 'pending'])
def test_never_reuse_an_older_or_unverified_write(tmp_path, monkeypatch, fixture_board, fault):
    document, raw, _ = fixture_board
    with pytest.raises(RuntimeExecutionError) as exc:
        replay(tmp_path, monkeypatch, document, canonical_bytes(raw), 'model_error', fault=fault)
    assert exc.value.code == 'model_error'


@pytest.mark.parametrize('error', ['cancelled', 'model_mismatch', 'process_safety_unverified', 'runtime_protocol_error'])
def test_unsafe_failures_and_cancellation_are_never_recovered(tmp_path, monkeypatch, fixture_board, error):
    document, raw, _ = fixture_board
    with pytest.raises(RuntimeExecutionError) as exc:
        replay(tmp_path, monkeypatch, document, canonical_bytes(raw), error)
    assert exc.value.code == error


@pytest.mark.parametrize('error', ['timed_out', *MODEL_REQUEST_BUDGET_CODES])
def test_invalid_cue_preserves_original_partial_result(tmp_path, monkeypatch, fixture_board, error):
    document, raw, _ = fixture_board
    raw['shots'][0]['cue']['at_seconds'] = 99
    result = replay(tmp_path, monkeypatch, document, canonical_bytes(raw), error)
    assert result['reason'] == ('creative_step_timed_out' if error == 'timed_out' else error)
    assert result['blocked_step'] == 'storyboard'
    assert result['stages'] == document['prior']


def test_non_storyboard_tasks_keep_the_original_protocol(tmp_path):
    impl = staged.VideoJointPlanCreativeProfile()
    for task in [{}, {'step': 'script'}, {'step': 'narration'}]:
        assert impl.create_native_completion(tmp_path, task) is None


def test_compacted_pi_write_then_proxy_denial(tmp_path, monkeypatch, fixture_board, caplog):
    document, raw, board = fixture_board
    code = 'model_job_output_limit_exceeded'
    result = replay(tmp_path, monkeypatch, document, canonical_bytes(raw), code, fault='native')
    assert result == make_creative_step_result(document, board)
    assert f'reason={code}' in caplog.text
