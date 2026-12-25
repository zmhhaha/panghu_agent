"""Coverage, independent narration and compositing in staged v2 adaptation."""
from copy import deepcopy
from shutil import copytree
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.animation_skills_contract import bundle_files, freeze_skill_catalog
from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.engines import StopEvidence
from agent_service.profiles import video_joint_plan_staged as profile
from agent_service.profiles.video_joint_plan_mixed_contract import planning_method_task
from agent_service.profiles.video_joint_plan_staged_contract import (
    TECHNICAL_RESULT_SCHEMA, make_creative_input, make_creative_result, make_creative_step_input,
    make_creative_step_result, make_technical_input, validate_creative_input, validate_technical_result,
)
from agent_service.profiles.video_joint_plan_staged_scenes import (
    adapt_production_scenes, validate_storyboard_shots, visual_setting_sha256,
)
from agent_service.staging import ExecutionContext, stage_inputs

from test_joint_plan_profile import document


def choices(engine, features=()):
    return dict(schema='video.rendering-choices.v1', preferred_engine=engine,
        options=[dict(schema='video.spatial-rendering-intent.v1', engine=engine, space_mode='planar',
            camera_mode='static', required_features=list(features), optional_features=[],
            quality=dict(structural_errors='block', optional_degradation='declared'))])


def scene_group(shot_ids, start, end, engine, *, mode='independent', features=()):
    return dict(shot_ids=shot_ids, narration_start=start, narration_end=end, recording_mode=mode,
        rendering_choices=choices(engine, features),
        options=[dict(engine=engine, reason='All assigned shots share one module.', case_package_sha256=None)])


@pytest.fixture
def staged_shots():
    first, second = '先看🌀。', '再听SDK。'
    text = first + second
    cut = len(first)
    segment = dict(segment_id='queue', title='排队', source_scene_ids=['original-scene'],
        source_quotes=['先听讲解。'], key_points=['同一任务'], understanding='理解任务何时离开队列')
    script = dict(segments=[segment])
    recording = dict(segment_id='queue', narration=text, pronunciation={'SDK': '艾斯迪开'}, duration_seconds=8)
    narration = dict(segments=[recording])
    shots = [
        dict(segment_id='queue', shot_id='wait', start_seconds=0, end_seconds=3.5,
            narration_start=0, narration_end=cut, cue=dict(id='enter', start=0, end=cut, excerpt=first, at_seconds=1),
            visual_description='队列出现', visual_steps=['卡片入队'], visual_relation='卡片移到队尾',
            spatial_review=None, expression='保持卡片可辨认', delivery_note='',
            technique_priority='ordinary', technique_reason=''),
        dict(segment_id='queue', shot_id='take', start_seconds=3.5, end_seconds=8,
            narration_start=cut, narration_end=len(text),
            cue=dict(id='leave', start=cut, end=len(text), excerpt=second, at_seconds=5),
            visual_description='执行器出现', visual_steps=['执行器取走卡片'], visual_relation='卡片离开队头',
            spatial_review=None, expression='延续同一张卡片', delivery_note='',
            technique_priority='key', technique_reason='取走时图层需要同步'),
    ]
    groups = [scene_group(['wait'], 0, cut, 'html-svg'),
              scene_group(['take'], cut, len(text), 'canvas', features=['coverage'])]
    selections = [
        dict(shot_id='wait', rendering_choices=choices('html-svg'), layers=[], resource_needs=[],
            implementation='用 DOM 标注队尾。'),
        dict(shot_id='take', rendering_choices=choices('canvas', ['coverage']),
            layers=[dict(engine='html-svg', purpose='显示任务标签')], resource_needs=['预制曲线用于卡片路径'],
            implementation='用同一时钟移动卡片并刷新标签。'),
    ]
    return script, narration, dict(shots=shots), selections, groups


def adapt(value, *, reads=()):
    return adapt_production_scenes(*value, allowed_engines=['html-svg', 'canvas'], read_package_sha256s=set(reads))


def test_merge_preserves_frozen_storyboard_and_lower_engine_layers(staged_shots):
    script, narration, storyboard, selections, _ = staged_shots
    recording = narration['segments'][0]
    merged = scene_group(['wait', 'take'], 0, len(recording['narration']), 'canvas', features=['coverage'])
    scenes, adaptation = adapt((script, narration, storyboard, selections, [merged]))
    assert len(scenes) == 1
    scene = scenes[0]
    assert scene['segment_id'] == 'queue' and scene['source_scene_ids'] == ['original-scene']
    assert scene['narration'] == recording['narration'] and scene['duration_seconds'] == 8
    assert scene['visual_steps'] == ['卡片入队', '执行器取走卡片']
    assert 'html-svg — 显示任务标签' in scene['expression']
    assert '预制曲线用于卡片路径' in scene['expression']
    assert scene['pronunciation'] == recording['pronunciation']
    assert adaptation['status'] == 'ready' and adaptation['reason'] is None
    mapping = adaptation['scenes'][0]
    assert mapping['shot_ids'] == ['wait', 'take']
    assert mapping['narration_sha256'] == digest(recording)
    assert mapping['options'][0]['preview_status'] == 'pending'


def test_split_uses_unique_stable_ids_and_exact_unicode_ranges(staged_shots):
    _, narration, _, _, _ = staged_shots
    scenes, adaptation = adapt(staged_shots)
    assert scenes == adapt(deepcopy(staged_shots))[0]
    assert scenes[0]['segment_id'] != scenes[1]['segment_id']
    assert all(scene['segment_id'] != 'queue' for scene in scenes)
    assert ''.join(scene['narration'] for scene in scenes) == narration['segments'][0]['narration']
    assert [scene['duration_seconds'] for scene in scenes] == [3.5, 4.5]
    assert [scene['pronunciation'] for scene in scenes] == [{}, {'SDK': '艾斯迪开'}]
    for index, (scene, row) in enumerate(zip(scenes, adaptation['scenes'])):
        assert row['segment_id'] == 'queue' and row['scene_segment_id'] == scene['segment_id']
        assert row['order'] == index
        assert row['narration_end'] - row['narration_start'] == len(scene['narration'])


def test_shared_recording_keeps_checked_draft_with_no_production_permission(staged_shots):
    _, narration, _, _, groups = staged_shots
    for group in groups:
        group.update(recording_mode='shared', narration_start=0,
                     narration_end=len(narration['segments'][0]['narration']))
    scenes, adaptation = adapt(staged_shots)
    assert len(scenes) == 2 and scenes[0]['narration'] == scenes[1]['narration']
    assert adaptation['status'] == 'pending_adaptation'
    assert adaptation['reason'] == 'shared_recording_mapping_required'


def recorded_timeline(narration, storyboard):
    recording = narration['segments'][0]
    recording['recording_hint'] = dict(multi_shot_expected=True, unit_plan='single',
        reason='Both views use the same continuous narration.', break_offsets=[])
    first, second = storyboard['shots']
    cut = second['narration_start']
    second['end_seconds'] = 10.25
    second['cue']['at_seconds'] = second['start_seconds']
    return dict(narration_sha256=digest(narration), segments=[
        dict(segment_id=recording['segment_id'], recording_sha256='b' * 64, duration_seconds=10.25,
            anchors=[dict(start=0, end=cut, start_seconds=first['cue']['at_seconds']),
                     dict(start=cut, end=cut + 2, start_seconds=second['start_seconds']),
                     dict(start=cut + 2, end=second['narration_end'], start_seconds=5.75)])])


@pytest.fixture
def recording_plan(staged_shots):
    script, narration, board, selections, groups = staged_shots
    planning = dict(document(), schema_version='video-joint-plan-input.v2')
    script.update(summary='A queue', understanding_goal='Show movement', visual_style='Cards', continuity='Same card')
    script['segments'][0].update(source_scene_ids=[], source_quotes=[planning['project']['script']], duration_seconds=8)
    board['visual_setting_sha256'] = visual_setting_sha256(planning, script)
    state = dict(objects='Card', lighting='Soft', palette='Blue', typography='Sans')
    for shot in board['shots']:
        shot.update(entry_state=state, exit_state=state, change_reason='')
    creative = make_creative_input(planning, dict(
        instruction_revision=profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION, prompt_sha256s=profile.PROMPT_SHA256S,
        timing_source=profile.CONFIRMED_RECORDING, recording_prompt_sha256s=profile.RECORDING_PROMPT_SHA256S),
        recording_timeline=recorded_timeline(narration, board))
    return creative, dict(script=script, narration=narration), board, selections, groups


def test_recording_first_cannot_be_smuggled_into_a_legacy_task(recording_plan):
    creative, prior, _, _, _ = recording_plan
    binding = creative['binding']
    timeline = creative.pop('recording_timeline')
    binding['recording_prompt_sha256s'] = {}
    request = make_creative_step_input(creative, 'script', {})
    with pytest.raises(ServiceError, match='instruction_binding_mismatch'):
        profile.creative_step_task(request, digest(request))
    del binding['timing_source']
    with pytest.raises(ServiceError, match='timing_source_invalid'):
        validate_creative_input(creative)
    del binding['recording_prompt_sha256s']
    binding['recording_timeline'] = timeline
    with pytest.raises(ServiceError, match='timing_source_invalid'):
        validate_creative_input(creative)
    del binding['recording_timeline']
    request = make_creative_step_input(creative, 'narration', {'script': prior['script']})
    with pytest.raises(ServiceError):
        make_creative_step_result(request, prior['narration'])


def test_confirmed_recording_is_required_only_after_narration(recording_plan):
    creative, prior, board, _, _ = recording_plan
    before = deepcopy(creative)
    timeline = before.pop('recording_timeline')
    with pytest.raises(ServiceError, match='recording_timeline_required'):
        make_creative_step_input(before, 'storyboard', prior)
    with pytest.raises(ServiceError, match='staged_task_invalid'):
        profile.creative_task(before, digest(before))
    steps = []
    for name, sources in [('script', {}), ('narration', {'script': prior['script']})]:
        request = make_creative_step_input(before, name, sources)
        assert request == make_creative_step_input(creative, name, sources)
        assert 'recording_timeline' not in profile.creative_step_input(creative, name)
        task = profile.creative_step_task(request, digest(request))
        assert task['timing_source'] == profile.CONFIRMED_RECORDING
        if name == 'narration':
            assert 'recording_hint' in profile.VideoJointPlanCreativeProfile().build_prompt(task)
        steps.append(make_creative_step_result(request, prior[name])['stage'])
    request = make_creative_step_input(creative, 'storyboard', prior)
    task = profile.creative_step_task(request, digest(request))
    assert 'recording_timeline' in profile.VideoJointPlanCreativeProfile().build_prompt(task)
    assert request['prior'] == steps
    raw = deepcopy(board)
    for shot in raw['shots']:
        del shot['cue']['at_seconds']
    profile.stamp_recording_cue_times(raw, timeline)
    assert raw == board
    steps.append(make_creative_step_result(request, raw)['stage'])
    result = make_creative_result(creative, dict(prior, storyboard=board))
    assert result['stages'] == steps
    assert make_technical_input(creative, result)['creative_input']['recording_timeline'] == timeline


@pytest.mark.parametrize('change', [
    dict(multi_shot_expected=1), dict(reason=''), dict(unit_plan='unsupported'), dict(unit_plan='split'),
    dict(break_offsets=[False]), dict(break_offsets=[0]), dict(break_offsets=[10]), dict(break_offsets=[7]),
    dict(break_offsets=[4, 4]), dict(break_offsets=[4, 1]),
])
def test_recording_advice_rejects_invalid_breaks_and_reasons(recording_plan, change):
    creative, prior, _, _, _ = recording_plan
    request = make_creative_step_input(creative, 'narration', {'script': prior['script']})
    hint = prior['narration']['segments'][0]['recording_hint']
    hint.update(change)
    with pytest.raises(ServiceError):
        make_creative_step_result(request, prior['narration'])
    hint.update(unit_plan='split', break_offsets=[4], reason='Independent readings.', multi_shot_expected=True)
    assert make_creative_step_result(request, prior['narration'])['stage']['result'] == prior['narration']


@pytest.mark.parametrize('change', [
    'stale_narration', 'wrong_segment', 'extra_path', 'duplicate', 'empty', 'bad_digest',
    'overlap', 'replacement', 'nonmonotonic', 'out_of_range', 'unknown_source', 'missing_source',
])
def test_untrusted_recording_timeline_never_reaches_storyboard(recording_plan, change):
    creative, prior, _, _, _ = recording_plan
    timeline = creative['recording_timeline']
    row = timeline['segments'][0]
    anchor = row['anchors'][-1]
    if change == 'stale_narration':
        prior['narration']['segments'][0]['duration_seconds'] = 12
    elif change == 'wrong_segment':
        row['segment_id'] = 'another'
    elif change == 'extra_path':
        row['path'] = 'recording.wav'
    elif change == 'duplicate':
        timeline['segments'].append(row)
    elif change == 'empty':
        row['anchors'] = []
    elif change == 'bad_digest':
        row['recording_sha256'] = 'invalid'
    elif change == 'overlap':
        anchor['start'] = 5
    elif change == 'replacement':
        anchor['start'] = 7
    elif change == 'nonmonotonic':
        anchor['start_seconds'] = 3.5
    elif change == 'out_of_range':
        anchor['start_seconds'] = row['duration_seconds']
    elif change == 'unknown_source':
        creative['binding']['timing_source'] = 'unknown'
    else:
        del creative['binding']['timing_source']
    with pytest.raises(ServiceError):
        make_creative_step_input(creative, 'storyboard', prior)


@pytest.mark.parametrize('change', ['estimate', 'invented_time', 'inside_word', 'wrong_excerpt', 'right_edge'])
def test_confirmed_cues_cannot_move_to_fit_a_shot(recording_plan, change):
    creative, prior, board, _, _ = recording_plan
    first, second = board['shots']
    if change == 'estimate':
        second['end_seconds'] = 8
    elif change == 'invented_time':
        second['cue']['at_seconds'] = 4
    elif change == 'inside_word':
        second['cue'].update(end=5, excerpt=second['cue']['excerpt'][:1])
    elif change == 'wrong_excerpt':
        second['cue']['excerpt'] = first['cue']['excerpt']
    else:
        first['end_seconds'] = second['start_seconds'] = first['cue']['at_seconds']
    with pytest.raises(ServiceError):
        profile.stamp_recording_cue_times(board, creative['recording_timeline'])
        make_creative_result(creative, dict(prior, storyboard=board))


@pytest.mark.parametrize('mode', ['split', 'shared'])
def test_recorded_segment_can_only_be_one_independent_scene(recording_plan, mode):
    creative, prior, board, selections, groups = recording_plan
    if mode == 'shared':
        groups = [scene_group(['wait', 'take'], 0, 10, 'canvas', mode='shared', features=['coverage'])]
    with pytest.raises(ServiceError, match='recording_scene_mapping_required'):
        adapt_production_scenes(prior['script'], prior['narration'], board, selections, groups,
            allowed_engines=['html-svg', 'canvas'], read_package_sha256s=set(),
            recording_timeline=creative['recording_timeline'])


@pytest.mark.parametrize('mode,revision,interrupted', [
    (mode, revision, False) for mode in ['merged', 'independent', 'shared']
    for revision in profile.MULTI_SHOT_INSTRUCTION_REVISIONS
] + [('recorded', profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION, failed) for failed in (False, True)])
def test_stopped_worker_artifact_reproduces_v2_projection(
        tmp_path, monkeypatch, staged_shots, mode, revision, interrupted):
    script, narration, storyboard, selections, groups = staged_shots
    recording = narration['segments'][0]
    if mode in ('merged', 'recorded'):
        groups = [scene_group(['wait', 'take'], 0, len(recording['narration']), 'canvas', features=['coverage'])]
    elif mode == 'shared':
        for group in groups:
            group.update(recording_mode='shared', narration_start=0, narration_end=len(recording['narration']))
    planning = dict(document(), schema_version='video-joint-plan-input.v2')
    script.update(summary='从提交到执行', understanding_goal='理解队列', visual_style='清晰标注', continuity='同一张卡片')
    script['segments'][0].update(source_scene_ids=[], source_quotes=['先看水滴。'], duration_seconds=8)
    catalog = freeze_skill_catalog([], recipient_owner='owner', consumer_id='plan',
        task_sha256=digest(planning_method_task(planning)), allowed_engines=planning['allowed_engines'])
    planning['skill_catalog'] = catalog
    creative = make_creative_input(planning, dict(instruction_revision=revision,
        prompt_sha256s=profile._PROMPT_SHA256S_BY_REVISION[revision]))
    if mode == 'recorded':
        creative['binding'].update(timing_source=profile.CONFIRMED_RECORDING,
                                  recording_prompt_sha256s=profile.RECORDING_PROMPT_SHA256S)
        creative['recording_timeline'] = recorded_timeline(narration, storyboard)
    uses_visual_continuity = revision == profile.VISUAL_CONTINUITY_INSTRUCTION_REVISION
    if uses_visual_continuity:
        storyboard['visual_setting_sha256'] = visual_setting_sha256(planning, script)
        first = dict(objects='蓝色任务卡在队尾', lighting='漫射灯', palette='蓝白', typography='无衬线黑字')
        second = dict(first, objects='同一张卡位于队头')
        storyboard['shots'][0].update(entry_state=first, exit_state=first, change_reason='')
        storyboard['shots'][1].update(entry_state=second, exit_state=second, change_reason='切到队头展示被取走的卡片。')
    outputs = dict(script=script, narration=narration, storyboard=storyboard)
    result = make_creative_result(creative, outputs)
    if uses_visual_continuity:
        changed = deepcopy(outputs)
        changed['script']['visual_style'] = '手绘风格'
        with pytest.raises(ServiceError, match='joint_plan_storyboard_visual_setting_mismatch'):
            make_creative_result(creative, changed)
    technical = make_technical_input(creative, result)
    main = InlineFile.from_bytes(profile.TECHNICAL_INPUT_NAME, canonical_bytes(technical))
    files = [main, *bundle_files(catalog, {})]
    task = profile.technical_task(technical, main.sha256)
    attempt_id = str(uuid4())
    envelope = SimpleNamespace(attempt_id=attempt_id, profile=profile.TECHNICAL_PROFILE,
        profile_revision='1', task=task, inputs=files, checkpoint_inputs=[], checkpoint_ref=None)
    raw = dict(schema_version=TECHNICAL_RESULT_SCHEMA, input_sha256=main.sha256, shot_selections=selections,
        scene_groups=groups, skill_decisions=[], warnings=[])
    proof = StopEvidence(attempt_id, True, ('fixture-writer',))
    control = tmp_path / 'agent-control'
    source_parent = control / 'input-sources'
    workspace = tmp_path / attempt_id
    original = stage_inputs(source_parent, attempt_id, files, max_bytes=profile.TECHNICAL_INPUT_MAX_BYTES,
                            max_files=len(files), require_root=False, subtree='inputs')

    class FixtureMount:
        def __init__(self, target, context):
            self.target, self.context = target, context

        def prepare(self):
            assert self.target.parent == tmp_path and self.context.inputs.root.parent == source_parent
            copytree(self.context.inputs.root / 'inputs', self.target / 'inputs')

        def close(self):
            assert self.context.inputs.root.exists()

    monkeypatch.setattr(profile, 'ReadOnlyInputs', FixtureMount)
    monkeypatch.setattr(profile, 'stage_inputs', lambda *args, **kwargs: stage_inputs(*args, require_root=False, **kwargs))
    monkeypatch.setattr('agent_service.domain_runtime.ReadOnlyInputs', FixtureMount)
    domain = DomainExecutionProfile(SimpleNamespace(name=profile.TECHNICAL_PROFILE, revision='1',
        runtime_revision='fixture', max_timeout_seconds=60, execution_binding=None), profile.BUNDLE_REVISION)
    domain.control_root = control
    wire = dict(schema_version='1', task_id=attempt_id, runtime_revision='fixture',
        skill_bundle_revision=profile.BUNDLE_REVISION, timeout_seconds=60,
        execution_deadline_at='2030-01-02T00:00:00Z', task=task)

    def execute(native_wire, directory):
        assert directory == workspace.with_name(f'{attempt_id}-technical')
        directory.mkdir()
        domain.prepare_workspace(native_wire, directory)
        assert (workspace / 'inputs' / main.name).read_bytes() == main.content()
        if mode == 'recorded':
            view = profile.decode_video_json((directory / 'inputs' / main.name).read_bytes())
            assert view['creative_input']['recording_timeline'] == creative['recording_timeline']
        if interrupted:
            from agent_service.runtime.adapter import RuntimeExecutionError
            duplicate = deepcopy(raw)
            choices = duplicate['scene_groups'][0]['rendering_choices']
            choices['space_mode'] = choices['options'][0]['space_mode']
            payload = canonical_bytes(duplicate)
            write = dict(toolName='write', toolCallId='technical-write')
            domain.observe_native_tool_event(dict(write, type='tool_execution_start',
                args=dict(path='output.json', content=payload.decode())))
            (directory / 'output.json').write_bytes(payload)
            domain.observe_native_tool_event(dict(write, type='tool_execution_end', isError=False))
            raise RuntimeExecutionError('model_error', 'Failed final acknowledgement')
        (directory / 'output.json').write_bytes(canonical_bytes(raw))

    with domain.execution_context(ExecutionContext(inputs=original)):
        domain.execute_native_stages(execute, wire, workspace)
        assert not workspace.with_name(f'{attempt_id}-technical').exists()
        assert (workspace / 'technical' / 'run' / 'output.json').is_file()
        assert list(source_parent.iterdir()) == [original.root]
        evidence = domain.collect_tool_evidence(attempt_id)
        output, output_evidence = domain.impl.collect_output_with_host_evidence(workspace, envelope, proof, evidence)
    worker = domain.impl
    prompt = worker.build_prompt(task)
    assert 'scene_groups' in prompt and 'Legacy result contract' not in prompt
    assert output.name == profile.TECHNICAL_RESULT_NAME and output_evidence.name == profile.TECHNICAL_EVIDENCE_NAME
    artifact = profile.decode_video_json(output.content())
    assert artifact == dict(raw, skill_tool_evidence_sha256=evidence['sha256'])
    checked = validate_technical_result(artifact, technical, read_package_sha256s=set(),
        tool_evidence_sha256=evidence['sha256'])
    assert checked['technical_result'] == artifact
    assert checked['result']['schema_version'] == 'video-joint-plan-result.v2'
    assert checked['result']['input_sha256'] == digest(planning)
    assert len(checked['result']['scenes']) == (1 if mode in ('merged', 'recorded') else 2)
    if mode == 'recorded':
        assert 'recording_timeline' in prompt and 'choose recording_mode shared' not in prompt
        assert checked['result']['scenes'][0]['duration_seconds'] == 10.25
        assert checked['scene_adaptation']['scenes'][0]['scene_segment_id'] == 'queue'
        assert narration['segments'][0]['duration_seconds'] == 8
        tampered = deepcopy(technical)
        tampered['creative_input']['recording_timeline']['segments'][0]['recording_sha256'] = 'd' * 64
        with pytest.raises(ServiceError, match='joint_plan_creative_result_binding_mismatch'):
            validate_technical_result(artifact, tampered)
    assert checked['scene_adaptation']['status'] == ('pending_adaptation' if mode == 'shared' else 'ready')
    if uses_visual_continuity:
        assert checked['scene_adaptation']['visual_setting_sha256'] == storyboard['visual_setting_sha256']
        source_shot = storyboard['shots'][-1]
        assert checked['scene_adaptation']['storyboard_shots'][-1] == {key: source_shot[key] for key in (
            'segment_id', 'shot_id', 'start_seconds', 'end_seconds', 'cue', 'technique_priority')}
        final_scene = checked['scene_adaptation']['scenes'][-1]
        assert final_scene['shot_continuity'][-1] == dict(shot_id='take', entry_state=second, exit_state=second,
            change_reason='切到队头展示被取走的卡片。')
        assert '切到队头展示被取走的卡片。' in checked['result']['scenes'][-1]['expression']
    artifact['input_sha256'] = 'f' * 64
    with pytest.raises(ServiceError, match='joint_plan_input_binding_mismatch'):
        validate_technical_result(artifact, technical, read_package_sha256s=set(),
            tool_evidence_sha256=evidence['sha256'])


def test_visual_transition_is_checked_across_script_segments(staged_shots):
    script, narration, storyboard, _, _ = staged_shots
    script['segments'].append(dict(script['segments'][0], segment_id='next'))
    recordings = []
    for shot, segment in zip(storyboard['shots'], script['segments']):
        excerpt = shot['cue']['excerpt']
        shot.update(segment_id=segment['segment_id'], start_seconds=0, end_seconds=4,
            narration_start=0, narration_end=len(excerpt))
        shot['cue'].update(start=0, end=len(excerpt), at_seconds=1)
        recordings.append(dict(segment_id=segment['segment_id'], narration=excerpt, duration_seconds=4))
    narration['segments'] = recordings
    first, second = storyboard['shots']
    state = dict(objects='任务卡', lighting='正面光', palette='深蓝底', typography='白色细体')
    altered = dict(state, lighting='侧光')
    first.update(entry_state=state, exit_state=state, change_reason='')
    second.update(entry_state=altered, exit_state=altered, change_reason='')
    with pytest.raises(ServiceError, match='joint_plan_storyboard_visual_transition_invalid'):
        validate_storyboard_shots(storyboard['shots'], script, narration, visual_continuity=True)
    second['change_reason'] = '切到队列侧面，让观众看见卡片的排列。'
    validate_storyboard_shots(storyboard['shots'], script, narration, visual_continuity=True)
    second['entry_state'] = state
    with pytest.raises(ServiceError, match='joint_plan_storyboard_visual_transition_invalid'):
        validate_storyboard_shots(storyboard['shots'], script, narration, visual_continuity=True)


@pytest.mark.parametrize('change, code', [
    ('missing_shot', 'joint_plan_scene_shot_coverage'),
    ('reordered_shots', 'joint_plan_scene_shot_coverage'),
    ('duplicate_id', 'joint_plan_storyboard_shot_id_invalid'),
    ('wrong_cue_text', 'joint_plan_storyboard_cue_binding_mismatch'),
    ('time_gap', 'joint_plan_storyboard_shot_time_invalid'),
    ('narration_gap', 'joint_plan_scene_narration_coverage'),
    ('pronunciation_cut', 'joint_plan_scene_narration_coverage'),
    ('weak_alternative', 'joint_plan_scene_option_does_not_cover_shots'),
    ('unread_case', 'joint_plan_scene_option_evidence_invalid'),
])
def test_invalid_storyboard_or_adaptation_cannot_enter_production(staged_shots, change, code):
    _, narration, storyboard, _, groups = staged_shots
    shots = storyboard['shots']
    if change == 'missing_shot':
        groups.pop()
    elif change == 'reordered_shots':
        groups.reverse()
    elif change == 'duplicate_id':
        shots[1]['shot_id'] = shots[0]['shot_id']
    elif change == 'wrong_cue_text':
        shots[0]['cue']['excerpt'] = '不是原文'
    elif change == 'time_gap':
        shots[1]['start_seconds'] = 4
    elif change == 'narration_gap':
        shots[0].update(narration_end=3, cue=dict(shots[0]['cue'], end=3, excerpt='先看🌀'))
        groups[0]['narration_end'] = 3
    elif change == 'pronunciation_cut':
        text = narration['segments'][0]['narration']
        boundary = text.index('SDK') + 1
        shots[0].update(narration_end=boundary)
        shots[1].update(narration_start=boundary, cue=dict(shots[1]['cue'],
            start=boundary, excerpt=text[boundary:]))
        groups[0]['narration_end'] = groups[1]['narration_start'] = boundary
    elif change == 'weak_alternative':
        group = scene_group(['wait', 'take'], 0, len(narration['segments'][0]['narration']),
                            'canvas', features=['coverage'])
        group['rendering_choices']['options'].extend(choices('html-svg')['options'])
        group['options'].append(dict(engine='html-svg', reason='备选', case_package_sha256=None))
        groups[:] = [group]
    elif change == 'unread_case':
        groups[0]['options'][0]['case_package_sha256'] = 'a' * 64
    with pytest.raises(ServiceError, match=code):
        adapt(staged_shots)

def test_storyboard_worker_anchors_only_unique_frozen_excerpts():
    from agent_service.profiles.video_joint_plan_staged_scenes import pin_storyboard_cue_offsets

    text = '🌀折纸桥。折纸桥。硬币更多。'
    narration = {'segments': [{'segment_id': 'bridge', 'narration': text}]}
    samples = [
        (0, len(text), '硬币更多', (9, 13)),
        (0, len(text), '折纸桥', (0, 1)),
        (5, 9, '折纸桥', (5, 8)),
        (0, 9, '硬币更多', (0, 1)),
    ]
    shots = [dict(segment_id='bridge', narration_start=start, narration_end=end,
                  cue=dict(excerpt=excerpt, start=0, end=1))
             for start, end, excerpt, _ in samples]
    result = pin_storyboard_cue_offsets(dict(shots=shots), narration)
    assert [(row['cue']['start'], row['cue']['end']) for row in result['shots']] == [
        ranges for _, _, _, ranges in samples]


def test_technical_animatic_cannot_change_audio_or_exceed_frozen_frames(recording_plan):
    from video_workbench.production_timeline import build
    creative, prior, board, _, _ = recording_plan
    timeline = creative['recording_timeline']
    segment, = timeline['segments']
    clock = build([dict(segment_id=segment['segment_id'], clock_source='recording',
                        audio_sha256=segment['recording_sha256'], audio_seconds=10.25, holds=[])])
    timeline['production_timeline'] = clock
    segment.update(holds=[], leading_seconds=0, trailing_seconds=0)
    for key in ('start_frame','end_frame','frame_count','rounding_remainder_seconds'):
        segment[key] = clock['segments'][0][key]
    result = make_creative_result(creative, dict(prior, storyboard=board))
    selected = dict(segment_id=segment['segment_id'], shot_id=board['shots'][0]['shot_id'],
        recording_sha256=segment['recording_sha256'], selection_id='chosen',
        beats=[dict(beat_id='move', description='move', start_frame=0, end_frame=12)],
        acceptance_conditions=['keep text visible'])
    assert make_technical_input(creative, result, animatic=[selected])['animatic'] == [selected]
    for invalid in [dict(selected, recording_sha256='d'*64), dict(selected, shot_id='unknown'),
                    dict(selected, beats=[dict(selected['beats'][0], end_frame=500)])]:
        with pytest.raises(ServiceError, match='joint_plan_animatic_invalid'):
            make_technical_input(creative, result, animatic=[invalid])


@pytest.mark.parametrize('case', ['missing', 'pending', 'failed', 'superseded', 'tampered',
                                  'other_workspace', 'cancelled', 'process_safety_unverified'])
def test_technical_failed_acknowledgement_requires_a_completed_latest_write(tmp_path, case):
    from agent_service.runtime.adapter import RuntimeExecutionError
    observer = SimpleNamespace(output=profile.LatestOutputWrite(tmp_path, 1024))
    call = dict(toolName='write', toolCallId='one')
    start = dict(call, type='tool_execution_start', args=dict(path='output.json', content='{}'))
    def execute(wire, directory):
        (directory / 'output.json').write_text('[]' if case == 'tampered' else '{}')
        if case != 'missing':
            observer.output.observe(start)
        if case not in ('pending', 'missing'):
            observer.output.observe(dict(call, type='tool_execution_end', isError=case == 'failed'))
        if case == 'superseded':
            observer.output.observe(dict(start, toolCallId='two'))
        code = case if case in ('cancelled', 'process_safety_unverified') else 'model_error'
        raise RuntimeExecutionError(code, 'No handoff')
    target = tmp_path
    if case == 'other_workspace':
        target = tmp_path / 'other'
        target.mkdir()
    if case == 'tampered':
        with pytest.raises(ServiceError, match='joint_plan_output_write_mismatch'):
            profile._technical_delivery(execute, {}, target, observer)
    else:
        with pytest.raises(RuntimeExecutionError):
            profile._technical_delivery(execute, {}, target, observer)


@pytest.mark.parametrize('overrides', [[], [{}], [{'space_mode':'planar'}, {'space_mode':'layered'}]])
def test_technical_duplicate_mode_never_repairs_an_ambiguous_choice(overrides):
    choices = dict(space_mode='planar', options=overrides)
    profile._deduplicate_space_mode(dict(scene_groups=[dict(rendering_choices=choices)]))
    assert choices['space_mode'] == 'planar'
