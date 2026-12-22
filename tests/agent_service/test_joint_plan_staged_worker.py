"""Exercise the staged Pi dispatch and stopped-worker handoff with a fixture runtime."""

from datetime import datetime, timedelta, timezone
from shutil import copytree
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.engines import EngineRequest, PiDriver, StopEvidence
from agent_service.execution_budget import MODEL_REQUEST_BUDGET_CODES
from agent_service.profiles import video_joint_plan_staged as profile
from agent_service.staging import ExecutionContext, stage_inputs
from agent_service.profiles.video_joint_plan_staged_contract import (
    CREATIVE_STAGES, creative_step_input, creative_wikiskill_uses, make_creative_input,
    make_creative_result, make_creative_step_input, validate_creative_partial_result,
    validate_creative_result, validate_creative_step_result,
)
from agent_service.profiles.video_joint_plan_staged_scenes import visual_setting_sha256
from agent_service.runtime.adapter import PiRuntime, RuntimeExecutionError, RuntimeSettings
from test_joint_plan_profile import document


@pytest.mark.parametrize(('profile_name', 'step', 'code', 'expected'), [
    (profile.CREATIVE_PROFILE, 'script', 'joint_plan_source_quote_not_found', 'joint_plan_source_quote_not_found'),
    (profile.CREATIVE_PROFILE, None, 'joint_plan_source_quote_not_found', 'joint_plan_source_quote_not_found'),
    (profile.CREATIVE_PROFILE, 'storyboard', 'joint_plan_source_quote_not_found', 'engine_error'),
    (profile.TECHNICAL_PROFILE, None, 'joint_plan_source_quote_not_found', 'engine_error'),
    (profile.CREATIVE_PROFILE, 'script', 'PRIVATE_EXCEPTION_CODE', 'engine_error'),
])
def test_native_script_outcome_retains_only_reviewed_contract_code(tmp_path, caplog,
        profile_name, step, code, expected):
    def fail(*_args):
        error = ServiceError(code, 422)
        error.args = ('PRIVATE_SOURCE_QUOTATION',)
        raise error

    def wire(request):
        return dict(timeout_seconds=request.timeout_seconds,
                    execution_deadline_at=request.deadline_at.isoformat())

    runtime = SimpleNamespace(profile=SimpleNamespace(execute_native_stages=fail))
    stopped = []
    stopper = SimpleNamespace(stop=stopped.append,
        prove_stopped=lambda identity: StopEvidence(identity, True, ('fixture-writer',)))
    driver = PiDriver(runtime, stopper, enabled=True, wire_builder=wire)
    request = EngineRequest(str(uuid4()), profile_name, {} if step is None else {'step': step}, 60,
        datetime.now(timezone.utc) + timedelta(seconds=90))
    outcome = driver.execute(request, tmp_path, lambda _event: None, Event())
    assert outcome.status == 'failed' and outcome.error_code == expected
    assert outcome.stopped and stopped == [request.execution_id]
    assert 'PRIVATE_SOURCE_QUOTATION' not in caplog.text
    assert 'PRIVATE_EXCEPTION_CODE' not in caplog.text
    if expected == 'joint_plan_source_quote_not_found':
        assert expected in caplog.text


@pytest.mark.parametrize('interruption',
    [None, 'invalid', 'timed_out', 'cancelled', *MODEL_REQUEST_BUDGET_CODES])
@pytest.mark.parametrize('revision', [profile._LEGACY_INSTRUCTION_REVISION,
    profile.CREATIVE_EVIDENCE_INSTRUCTION_REVISION, *profile.MULTI_SHOT_INSTRUCTION_REVISIONS])
@pytest.mark.parametrize('selected_step', [None, 'narration'])
def test_creative_job_launches_only_steps_with_validated_upstream(
        tmp_path, monkeypatch, interruption, revision, selected_step):
    trace = []
    attempt_id = str(uuid4())
    source = document()
    source['schema_version'] = 'video-joint-plan-input.v2'
    source['narrative_wikiskill_sources'] = [
        dict(id='order', library='script', title='排序'), dict(id='visual', library='storyboard', title='画面'),
    ]
    sound = dict(id='test-pause', library='sound_narration', title='停顿', technique='在变化前停顿',
                 evidence={'state': 'source_observation'})
    sound['sha256'] = digest(sound)
    staging = revision == profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION
    input_doc = make_creative_input(source, dict(instruction_revision=revision,
        **(dict(actor_staging_guidance=profile.ACTOR_STAGING_GUIDANCE) if staging else {}),
        prompt_sha256s=profile._PROMPT_SHA256S_BY_REVISION[revision], use_wikiskill=True, whole_script_guidance='先讲水滴。',
        sound_references=[sound], narrative_reference_versions=[
            dict(id='order', library='script', sha256='a' * 64),
        ]))
    script = dict(summary='水滴扩散', understanding_goal='理解扩散', visual_style='蓝色水面',
        continuity='同一滴水', segments=[dict(segment_id='s1', source_scene_ids=[], title='水滴',
            understanding='理解波纹扩散', key_points=['扩散'], source_quotes=['先看水滴。'],
            duration_seconds=8)])
    script['wikiskill_uses'] = [dict(id='order', library='script', segment_id='s1', excerpt='理解波纹扩散',
                                     reason='先用水滴让听众理解变化对象。')]
    narration = dict(segments=[dict(segment_id='s1', narration='先看水滴。', pronunciation={},
                                   duration_seconds=8)],
        wikiskill_uses=[dict(id='test-pause', library='sound_narration', segment_id='s1',
                           excerpt='先看水滴。', reason='给听众留出观察时间。')])
    visual = dict(segment_id='s1', visual_description='水滴落下，圆形波纹扩散。',
        visual_steps=['水滴落下', '波纹向外扩散'], visual_relation='波纹由水滴落点向外扩散',
        spatial_review=None, expression='用连续的波纹表现扩散', delivery_note='')
    if revision in profile.MULTI_SHOT_INSTRUCTION_REVISIONS:
        storyboard = dict(shots=[dict(visual, shot_id='drop', start_seconds=0, end_seconds=8,
            narration_start=0, narration_end=5, cue=dict(id='drop-cue', start=0, end=5, excerpt='先看水滴。', at_seconds=2),
            technique_priority='ordinary', technique_reason='')])
        if revision == profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION:
            storyboard['visual_setting_sha256'] = visual_setting_sha256(source, script)
            state = dict(objects='一滴水', lighting='漫射光', palette='蓝色水面', typography='白色无衬线标签')
            storyboard['shots'][0].update(entry_state=state, exit_state=state, change_reason='')
    else:
        storyboard = dict(scenes=[dict(visual, narration_excerpt='先看水滴。')])
    storyboard['wikiskill_uses'] = [dict(id='visual', library='storyboard', segment_id='s1',
        excerpt='圆形波纹扩散', reason='先保持落点位置，再展示扩散。')]
    outputs = dict(zip(CREATIVE_STAGES, (script, narration, storyboard)))
    if selected_step:
        step_input = make_creative_step_input(input_doc, selected_step, {'script': script},
            feedback=dict(notes=['前半段更自然。'], previous_result=narration, segment_id='s1'))
        input_file = InlineFile.from_bytes(profile.CREATIVE_INPUT_NAME, canonical_bytes(step_input))
        task = profile.creative_step_task(step_input, input_file.sha256)
    else:
        input_file = InlineFile.from_bytes(profile.CREATIVE_INPUT_NAME, canonical_bytes(input_doc))
        task = profile.creative_task(input_doc, input_file.sha256)
    if interruption == 'invalid':
        outputs['narration'] = {'segments': []}

    class FixtureMount:
        def __init__(self, workspace, context):
            self.workspace = workspace
            self.context = context

        def prepare(self):
            assert self.workspace.parent == tmp_path
            assert self.context.inputs.root.parent == control_dir / 'input-sources'
            root = self.workspace / 'inputs'
            copytree(self.context.inputs.root / 'inputs', root)

        def close(self):
            trace.append(('unmount', self.workspace.name))

    monkeypatch.setattr(profile, 'ReadOnlyInputs', FixtureMount)
    monkeypatch.setattr(profile, 'stage_inputs',
        lambda *args, **kwargs: stage_inputs(*args, require_root=False, **kwargs))
    monkeypatch.setattr('agent_service.domain_runtime.ReadOnlyInputs', FixtureMount)
    monkeypatch.setattr('agent_service.domain_runtime.implementation',
                        lambda *_args: profile.VideoJointPlanCreativeProfile())
    domain = DomainExecutionProfile(SimpleNamespace(name=profile.CREATIVE_PROFILE, revision='1',
        runtime_revision='fixture', max_timeout_seconds=60, execution_binding=None),
        profile.BUNDLE_REVISION)
    workspace = tmp_path / attempt_id
    control_dir = tmp_path / 'agent-control'
    domain.control_root = control_dir
    original = stage_inputs(control_dir / 'input-sources', attempt_id, [input_file],
                            max_bytes=profile.CREATIVE_STEP_INPUT_MAX_BYTES, max_files=1,
                            require_root=False, subtree='inputs')

    class FixtureRuntime:
        def __init__(self):
            self.profile = domain

        def execute(self, wire, workdir, sink, _cancel):
            workdir.mkdir()
            stage = wire.pop('_model_step')
            assert workdir == workspace.with_name(f'{attempt_id}-{stage}')
            trace.append(('run', stage, wire['timeout_seconds'], wire['execution_deadline_at']))
            domain.prepare_workspace(wire, workdir)
            prompt = domain.build_prompt(wire)
            view = profile.decode_video_json((workdir / 'inputs' / input_file.name).read_bytes())
            assert (profile.ACTOR_STAGING_PROMPT in prompt) == (staging and stage == 'storyboard')
            assert ('actor_staging_guidance' in view['binding']) == (staging and stage == 'storyboard')
            if revision == profile._LEGACY_INSTRUCTION_REVISION:
                assert view == input_doc
            else:
                assert view == creative_step_input(input_doc, stage)
                assert ('sound_references' in view['binding']) == (stage == 'narration')
                assert ('whole_script_guidance' in view['binding']) == (stage == 'script')
                assert 'wikiskill_uses' in prompt
            if selected_step:
                assert '前半段更自然。' in prompt and 'previous_result' in prompt
            if stage == 'storyboard' and revision == profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION:
                assert storyboard['visual_setting_sha256'] in prompt
                assert 'entry_state' in prompt and 'exit_state' in prompt
            for prior in CREATIVE_STAGES[:CREATIVE_STAGES.index(stage)]:
                assert not workspace.with_name(f'{attempt_id}-{prior}').exists()
                record = workspace / 'creative-steps' / (prior + '.json')
                if selected_step:
                    assert not record.exists()
                else:
                    assert profile.decode_video_json(record.read_bytes())['result'] == outputs[prior]
                assert f'"{prior}":' in prompt
            (workdir / 'output.json').write_bytes(canonical_bytes(outputs[stage]))
            if stage == 'narration' and interruption not in {None, 'invalid'}:
                raise RuntimeExecutionError(interruption, 'fixture interruption after unvalidated write')
            sink({'type': 'runtime_finished'})

    class Stopper:
        def stop(self, identity):
            assert identity == attempt_id
            trace.append(('final_stop', identity))

        def prove_stopped(self, identity):
            return StopEvidence(identity, True, ('fixture',))

    driver = PiDriver(FixtureRuntime(), Stopper(), enabled=True, wire_builder=domain.make_wire)
    deadline = datetime.now(timezone.utc) + timedelta(seconds=120)
    request = EngineRequest(attempt_id, profile.CREATIVE_PROFILE, task, 60, deadline)
    outcome = driver.execute_with_context(request, workspace, lambda _event: None, Event(),
        context=ExecutionContext(inputs=original))
    expected_stages = (selected_step,) if selected_step else (CREATIVE_STAGES[:2] if interruption else CREATIVE_STAGES)
    stage_seconds = (50,) if selected_step else (17, 17, 16)
    assert [row for row in trace if row[0] == 'run'] == [
        ('run', name, seconds, (deadline - timedelta(seconds=10)).isoformat())
        for name, seconds in zip(expected_stages, stage_seconds)]
    assert trace.count(('final_stop', attempt_id)) == 1
    assert outcome.stopped is True
    assert (workspace / 'creative-steps' / 'script.json').exists() == (selected_step is None)
    if interruption:
        assert not (workspace / 'creative-steps' / 'narration.json').exists()
    envelope = SimpleNamespace(attempt_id=attempt_id, profile=profile.CREATIVE_PROFILE,
        profile_revision='1', task=task, inputs=[input_file], checkpoint_inputs=[],
        checkpoint_ref=None)
    if interruption in ('timed_out', *MODEL_REQUEST_BUDGET_CODES):
        assert outcome.status == 'needs_input'
        assert outcome.error_code == ('creative_step_timed_out' if interruption == 'timed_out' else interruption)
        result_file, = domain.impl.collect_output(workspace, envelope, Stopper().prove_stopped(attempt_id))
        assert result_file.name == profile.CREATIVE_PARTIAL_NAME
        result = profile.decode_video_json(result_file.content())
        assert validate_creative_partial_result(result, input_doc) == result
        assert result['reason'] == outcome.error_code
        assert result['blocked_step'] == 'narration'
        assert [row['output_sha256'] for row in result['stages']] == [digest(script)]
        result['stages'][0]['output_sha256'] = 'f' * 64
        with pytest.raises(ServiceError, match='result_binding_mismatch'):
            validate_creative_partial_result(result, input_doc)
    elif interruption:
        assert outcome.status == ('cancelled' if interruption == 'cancelled' else 'failed')
        assert not (workspace / 'creative-steps' / 'blocked.json').exists()
    elif selected_step:
        assert outcome.status == 'completed'
        result_file, = domain.impl.collect_output(workspace, envelope, Stopper().prove_stopped(attempt_id))
        assert result_file.name == profile.CREATIVE_STEP_RESULT_NAME
        result = profile.decode_video_json(result_file.content())
        assert validate_creative_step_result(result, step_input) == result
        assert result['stage'] == make_creative_result(input_doc, outputs)['stages'][1]
        rebound = make_creative_step_input(input_doc, selected_step, {'script': script},
            feedback=dict(notes=['不要改某个片段。'], previous_result=narration, segment_id='s1'))
        with pytest.raises(ServiceError, match='step_result_binding_mismatch'):
            validate_creative_step_result(result, rebound)
    else:
        assert outcome.status == 'completed'
        result_file, = domain.impl.collect_output(workspace, envelope, Stopper().prove_stopped(attempt_id))
        assert result_file.name == profile.CREATIVE_RESULT_NAME
        result = profile.decode_video_json(result_file.content())
        assert validate_creative_result(result, input_doc) == result
        assert [row['output_sha256'] for row in result['stages']] == [digest(outputs[name]) for name in expected_stages]
        uses = creative_wikiskill_uses(input_doc, result)
        assert [(row['step'], row['source_sha256']) for row in uses] == [
            ('script', 'a' * 64), ('narration', sound['sha256']),
            ('storyboard', digest(source['narrative_wikiskill_sources'][1]))]
        script['wikiskill_uses'][0]['excerpt'] = '先看水滴。'
        with pytest.raises(ServiceError, match='use_excerpt_mismatch'):
            make_creative_result(input_doc, outputs)
    driver.release_context(request)
    assert list((control_dir / 'input-sources').iterdir()) == [original.root]
    assert trace[-1] == ('unmount', attempt_id)


@pytest.mark.parametrize('prefix', ['429 ', 'task-model API error (429): ', 'task-model API error (429): 429 '])
@pytest.mark.parametrize('code', MODEL_REQUEST_BUDGET_CODES)
@pytest.mark.parametrize('nested', [False, True])
def test_staged_runtime_classifies_fixed_budget_exhaustion(prefix, code, nested):
    error_body = dict(code=code)
    body = dict(error=error_body) if nested else error_body
    message = dict(provider='task-model', stopReason='error',
        errorMessage=prefix + canonical_bytes(body).decode('utf-8'))
    error = PiRuntime._model_request_error(message, staged=True)
    assert (error.code, error.retryable) == (code, False)
    assert PiRuntime._model_request_error(message).code != error.code
    message['errorMessage'] += ' unexpected text'
    assert PiRuntime._model_request_error(message, staged=True).code != error.code


def test_only_current_step_proxy_token_enters_environment(tmp_path):
    from agent_service.engine_profiles import WorkspaceTaskProfile

    tokens = {name: name + '-fixture-token' for name in CREATIVE_STAGES}
    settings = RuntimeSettings(model_step_tokens=tokens)
    runtime = PiRuntime(settings, profile=WorkspaceTaskProfile(runtime_revision='fixture',
        skill_bundle_revision='fixture'))
    assert 'AGENT_MODEL_API_KEY' not in runtime._environment(tmp_path, tmp_path, tmp_path)
    for step, token in tokens.items():
        env = runtime._environment(tmp_path, tmp_path, tmp_path, model_step=step)
        assert env['AGENT_MODEL_API_KEY'] == token
        assert set(tokens.values()) & set(env.values()) == {token}
    assert 'fixture-token' not in repr(settings)
