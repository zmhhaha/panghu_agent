"""Exercise the silent storyboard and technical planning Worker handoffs."""
from copy import deepcopy
import json
from shutil import copytree
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.animation_skills_contract import bundle_files, freeze_skill_catalog
from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.engines import StopEvidence
from agent_service.profiles import video_joint_plan_staged as profile
from agent_service.profiles import video_python2d_contract as py2d
from agent_service.profiles.video_joint_plan_mixed_contract import planning_method_task
from agent_service.profiles.video_joint_plan_silent_contract import (
    SILENT_PREFAB_RESULT_SCHEMA, SILENT_TECHNICAL_RESULT_SCHEMA, SKIPPED_NARRATION,
    validate_silent_technical_resources,
)
from agent_service.profiles.video_joint_plan_staged_contract import (
    make_creative_input, make_creative_result, make_creative_step_input, make_technical_input,
    validate_creative_step_result, validate_technical_result,
)
from agent_service.profiles.video_joint_plan_staged_scenes import visual_setting_sha256
from agent_service.staging import ExecutionContext, stage_inputs

from test_joint_plan_profile import document
from test_joint_plan_staged_scenes import choices


def prefab(backend='pillow', count=24):
    limits = dict(py2d.default_limits(), backends=[backend], max_frames=count)
    return dict(id='python2d', kind='animation', admitted=True, revision='fixture',
                capabilities=list(py2d.CAPABILITIES), limits=limits,
                description=py2d.description(limits, silent=True))


@pytest.mark.parametrize('directed,backend', [(False, None), (True, None), (True, 'pillow'), (True, 'skia')])
def test_silent_workers_publish_frozen_visual_and_technical_artifacts(tmp_path, monkeypatch, directed, backend):
    class FixtureMount:
        def __init__(self, workspace, context):
            self.workspace = workspace
            self.context = context

        def prepare(self):
            copytree(self.context.inputs.root / 'inputs', self.workspace / 'inputs')

        def close(self):
            pass

    monkeypatch.setattr(profile, 'ReadOnlyInputs', FixtureMount)
    monkeypatch.setattr('agent_service.domain_runtime.ReadOnlyInputs', FixtureMount)
    monkeypatch.setattr(profile, 'stage_inputs',
        lambda *args, **kwargs: stage_inputs(*args, require_root=False, **kwargs))

    def run_worker(profile_name, task, inputs, output, inspect, *, technical=False):
        attempt = str(uuid4())
        workspace = tmp_path / attempt
        control = tmp_path / 'control'
        original = stage_inputs(control / 'input-sources', attempt, inputs,
            max_bytes=profile.TECHNICAL_INPUT_MAX_BYTES, max_files=len(inputs),
            require_root=False, subtree='inputs')
        domain = DomainExecutionProfile(SimpleNamespace(name=profile_name, revision='1',
            runtime_revision='fixture', max_timeout_seconds=60, execution_binding=None), profile.BUNDLE_REVISION)
        domain.control_root = control
        envelope = SimpleNamespace(attempt_id=attempt, profile=profile_name, profile_revision='1',
            task=task, inputs=inputs, checkpoint_inputs=[], checkpoint_ref=None)
        proof = StopEvidence(attempt, True, ('fixture-writer',))
        wire = dict(schema_version='1', task_id=attempt, runtime_revision='fixture',
            skill_bundle_revision=profile.BUNDLE_REVISION, timeout_seconds=60,
            execution_deadline_at='2030-01-02T00:00:00Z', task=task)

        def execute(native_wire, directory):
            stage_wire = dict(native_wire)
            assert stage_wire.pop('_model_step', 'technical') == ('technical' if technical else 'storyboard')
            directory.mkdir()
            domain.prepare_workspace(stage_wire, directory)
            prompt = domain.build_prompt(stage_wire)
            view = profile.decode_video_json((directory / 'inputs' / inputs[0].name).read_bytes())
            inspect(prompt, view)
            (directory / 'output.json').write_bytes(canonical_bytes(output))

        with domain.execution_context(ExecutionContext(inputs=original)):
            domain.execute_native_stages(execute, wire, workspace)
            unbound = {key: value for key, value in task.items() if key != 'audio_mode'}
            with pytest.raises(ServiceError, match='joint_plan_instruction_binding_mismatch'):
                domain.impl.validate_inputs(workspace, unbound)
            if technical:
                evidence = domain.collect_tool_evidence(attempt)
                artifacts = domain.impl.collect_output_with_host_evidence(workspace, envelope, proof, evidence)
                return {item.name: profile.decode_video_json(item.content()) for item in artifacts}
            artifact, = domain.impl.collect_output(workspace, envelope, proof)
            assert artifact.name == profile.CREATIVE_STEP_RESULT_NAME
            return profile.decode_video_json(artifact.content())

    planning = dict(document(), schema_version='video-joint-plan-input.v2')
    catalog = freeze_skill_catalog([], recipient_owner='owner', consumer_id='silent-plan',
        task_sha256=digest(planning_method_task(planning)), allowed_engines=planning['allowed_engines'])
    planning['skill_catalog'] = catalog
    hashes = profile.SILENT_PREFAB_PROMPT_SHA256S if backend else profile.SILENT_PROMPT_SHA256S
    creative = make_creative_input(planning, dict(
        **(dict(direction_prompt_sha256s=profile.DIRECTION_PROMPT_SHA256S,
                actor_staging_guidance=profile.ACTOR_STAGING_GUIDANCE) if directed else {}),
        instruction_revision=profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION,
        prompt_sha256s=profile._PROMPT_SHA256S_BY_REVISION[profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION],
        silent_prompt_sha256s=hashes,
        silent_brief=dict(audio_mode='silent', duration_range_frames=[48, 48]),
        silent_manim_available=not backend,
        **(dict(silent_python2d=prefab(backend)) if backend else {}),
    ))
    script = dict(summary='水滴带起水波。', understanding_goal='看到水波如何扩散。',
        visual_style='蓝白图解。', continuity='从头到尾保持同一个落点。',
        segments=[dict(segment_id='drop', title='落点', source_scene_ids=[], source_quotes=['先看水滴。'],
            understanding='看到落点与波纹中心重合。', key_points=['波纹从落点向外扩散。'], duration_seconds=2)])
    prior = dict(script=script, narration=SKIPPED_NARRATION)
    with pytest.raises(ServiceError, match='joint_plan_silent_narration_must_skip'):
        make_creative_step_input(creative, 'narration', {'script': script})
    step = make_creative_step_input(creative, 'storyboard', prior)
    storyboard_input = InlineFile.from_bytes(profile.CREATIVE_INPUT_NAME, canonical_bytes(step))
    board_task = profile.creative_step_task(step, storyboard_input.sha256)
    state = dict(objects='水滴与水面', lighting='漫射光', palette='蓝白', typography='无衬线')
    setting = visual_setting_sha256(planning, script)
    board = dict(visual_setting_sha256=setting, shots=[dict(
        segment_id='drop', shot_id='ring', start_frame=0, end_frame=48,
        visual_description='落点产生波纹。', visual_steps=['从落点画出扩散的圆环。'],
        visual_relation='波纹与落点同心。', expression='蓝白线描。', delivery_note='',
        spatial_review=None, technique_priority='ordinary', technique_reason='', entry_state=state,
        exit_state=state, change_reason='',
        visual_beats=[dict(id='expand', start_frame=6, end_frame=40, description='波纹扩散。')],
        cues=[dict(id='ring-cue', beat_id='expand', frame=6)],
    )])

    if directed:
        board['direction'] = dict(guide=dict(style='Blue',continuity='Fixed center',assets=[]),lead='',
            shots=[dict(shot_id='ring',action='Spread',blocking='Outward',camera='Wide',
                        actor=False,uses=[],handoff='Still')])
        with pytest.raises(ServiceError, match='joint_plan_direction_required'):
            make_creative_result(creative,dict(prior,storyboard={k:v for k,v in board.items() if k!='direction'}))

    def inspect_storyboard(prompt, view):
        assert ('direction.shots' in prompt) == directed
        assert (profile.ACTOR_STAGING_PROMPT in prompt) == directed
        assert ('actor_staging_guidance' in view['binding']) == directed
        assert 'The narration step is skipped.' in prompt and 'visual_beats' in prompt
        assert setting in prompt and canonical_bytes(SKIPPED_NARRATION).decode() in prompt
        assert view['binding']['silent_prompt_sha256s'] == hashes
        assert 'silent_python2d' not in view['binding']

    assert board_task['audio_mode'] == 'silent'
    story = run_worker(profile.CREATIVE_PROFILE, board_task, [storyboard_input], board, inspect_storyboard)
    assert validate_creative_step_result(story, step)['stage']['result'] == board
    assert story['stage']['output_sha256'] == digest(board)

    full = make_creative_result(creative, dict(prior, storyboard=story['stage']['result']))
    technical = make_technical_input(creative, full)
    technical_input = InlineFile.from_bytes(profile.TECHNICAL_INPUT_NAME, canonical_bytes(technical))
    tech_task = profile.technical_task(technical, technical_input.sha256)
    assert ('silent_prefab_revision' in tech_task) == bool(backend)
    assert profile.SILENT_PROMPT_SHA256S['technical'] == '634026d88b196584e2279f8ae27a9446c8953008853464aa7e5472e56c53acca'
    changed = dict(tech_task, silent_prefab_revision=profile.SILENT_PREFAB_PROMPT_SHA256S['technical'])
    if backend:
        del changed['silent_prefab_revision']
    with pytest.raises(ServiceError, match='joint_plan_instruction_binding_mismatch'):
        profile._verify_instruction_binding(creative, changed)
    rendering = choices('html-svg')
    layer_purposes = ['从落点画圆环。', '标出落点位置。', '扩散后保留画面。']
    result = dict(schema_version=SILENT_TECHNICAL_RESULT_SCHEMA, input_sha256=technical_input.sha256,
        shot_selections=[dict(shot_id='ring', rendering_choices=rendering,
            layers=[dict(engine='html-svg', purpose=purpose) for purpose in layer_purposes],
            resource_needs=[],
            implementation='从第六帧开始播放同心波纹。')],
        scene_groups=[dict(shot_ids=['ring'], rendering_choices=rendering,
            options=[dict(engine='html-svg', reason='在共用时钟下合成波纹和落点。', case_package_sha256=None)])],
        resource_placements=[dict(resource_id='wave', shot_id='ring', start_frame=6, frame_count=24)],
        resource_goals={'wave': '围绕落点展开两道同心波纹。'}, skill_decisions=[], warnings=[])

    if directed:
        result['direction_work'] = dict(depth='direct',reason='One ring is enough.')
    if backend:
        result['schema_version'] = SILENT_PREFAB_RESULT_SCHEMA
        result['resource_goals']['wave'] = json.loads(creative['binding']['silent_python2d']['description'].splitlines()[1])

    def inspect_technical(prompt, view):
        assert ('direction_work' in prompt) == directed
        assert (profile.ACTOR_STAGING_PROMPT in prompt) == directed
        assert ('actor_staging_guidance' in view['creative_input']['binding']) == directed
        assert result['schema_version'] in prompt and technical_input.sha256 in prompt
        assert ('silent_python2d.description' in prompt) == bool(backend)
        if backend:
            offer = view['creative_input']['binding']['silent_python2d']
            assert offer == prefab(backend) and 'segment_id' not in offer['description']
        assert 'resource_placements' in prompt and 'relative to the referenced shot' in prompt
        assert view['creative_result']['stages'][1]['result'] == SKIPPED_NARRATION
        assert view['creative_result']['stages'][2]['result'] == board

    assert tech_task['audio_mode'] == 'silent'
    artifacts = run_worker(profile.TECHNICAL_PROFILE, tech_task, [technical_input, *bundle_files(catalog, {})],
        result, inspect_technical, technical=True)
    evidence = artifacts[profile.TECHNICAL_EVIDENCE_NAME]
    artifact = artifacts[profile.TECHNICAL_RESULT_NAME]
    assert evidence['input_sha256'] == technical_input.sha256
    expected = deepcopy(result)
    expected['shot_selections'][0]['layers'] = [dict(engine='html-svg', purpose='\n'.join(layer_purposes))]
    assert artifact == dict(expected, skill_tool_evidence_sha256=evidence['sha256'])
    with pytest.raises(ServiceError, match='joint_plan_technical_layer_invalid'):
        validate_technical_result(dict(result, skill_tool_evidence_sha256=evidence['sha256']), technical)
    checked = validate_technical_result(artifact, technical, tool_evidence_sha256=evidence['sha256'])
    assert checked['silent_technical_result'] == artifact
    if backend:
        with pytest.raises(ServiceError, match='joint_plan_input_binding_mismatch'):
            validate_technical_result(dict(artifact, schema_version=SILENT_TECHNICAL_RESULT_SCHEMA), technical)
        invalid = deepcopy(technical)
        invalid['creative_input']['binding']['silent_prompt_sha256s'] = profile.SILENT_PROMPT_SHA256S
        with pytest.raises(ServiceError):
            profile.technical_task(invalid, digest(invalid))
    if directed:
        assert checked['direction']['plan']['scenes'][0]['shots'] == [dict(at=0,camera='Wide')]
        with pytest.raises(ServiceError, match='joint_plan_direction_depth_mismatch'):
            validate_technical_result(dict(artifact,direction_work=dict(depth='assets',reason='Extra')),technical)
    for engine, purposes, error_code in [
        ('canvas', layer_purposes[:2], 'joint_plan_technical_layer_invalid'),
        ('html-svg', ['水' * 120, '波' * 120], 'invalid_explanation_contract'),
    ]:
        invalid = deepcopy(artifact)
        invalid['shot_selections'][0]['layers'] = [dict(engine=engine, purpose=purpose) for purpose in purposes]
        profile.canonicalize_silent_technical_layers(invalid)
        assert invalid['shot_selections'][0]['layers'] == [dict(engine=engine, purpose='\n'.join(purposes))]
        with pytest.raises(ServiceError, match=error_code):
            validate_technical_result(invalid, technical)
    with pytest.raises(ServiceError, match='joint_plan_input_binding_mismatch'):
        validate_technical_result(dict(artifact, input_sha256='e' * 64), technical)


def test_silent_prefabs_validate_frozen_clock_producer_and_mixed_budget():
    offer = prefab('skia', 96)
    goal = json.loads(offer['description'].splitlines()[1])
    manim = dict(producer='manim', objective='Grow two rings')
    board = dict(shots=[dict(shot_id=key, start_frame=0, end_frame=120) for key in ('a', 'b')])
    groups = [(None, [key], None, None, None) for key in ('a', 'b')]

    def check(n, m=0, *, allowed=True, shot='b', recipe=None):
        rows = [dict(shot_id='a', start_frame=1, frame_count=n, resource_id='wave')]
        if recipe is None:
            layer = dict(goal['recipe']['layers'][0], keys=[[0, 0, 0, 1]])
            recipe = dict(goal['recipe'], frame_count=n, layers=[layer])
        goals = dict(wave=dict(goal, recipe=recipe))
        if m:
            rows.append(dict(shot_id=shot, start_frame=0, frame_count=m, resource_id='rings'))
            goals.update(rings=manim)
        validate_silent_technical_resources(rows, goals, board, groups, manim=allowed, python2d_offer=offer)

    check(96, allowed=False)
    check(48, 48)
    check(8, 54, shot='a')
    for n, m, extra, error in [
        (49, 48, {}, 'resource_budget_exceeded'),
        (9, 54, dict(shot='a'), 'module_budget_exceeded'),
        (48, 12, dict(allowed=False), 'resource_placement_invalid'),
        (35, 0, dict(recipe=goal['recipe']), 'local_timing_invalid'),
        (36, 0, dict(recipe=dict(goal['recipe'], backend='pillow')), 'python2d_recipe_invalid'),
        (36, 0, dict(recipe=dict(goal['recipe'], code='no')), 'python2d_recipe_invalid'),
    ]:
        with pytest.raises(ServiceError, match=error):
            check(n, m, **extra)
