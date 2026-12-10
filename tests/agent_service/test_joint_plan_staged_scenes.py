"""Coverage, independent narration and compositing in staged v2 adaptation."""
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.animation_skills_contract import bundle_files, freeze_skill_catalog
from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.engines import StopEvidence
from agent_service.profiles import video_joint_plan_staged as profile
from agent_service.profiles.video_joint_plan_mixed_contract import planning_method_task
from agent_service.profiles.video_joint_plan_staged_contract import (
    TECHNICAL_RESULT_SCHEMA, make_creative_input, make_creative_result, make_technical_input,
    validate_technical_result,
)
from agent_service.profiles.video_joint_plan_staged_scenes import adapt_production_scenes
from agent_service.skill_tool_evidence import SkillToolObserver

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


@pytest.mark.parametrize('mode', ['merged', 'independent', 'shared'])
def test_stopped_worker_artifact_reproduces_v2_projection(tmp_path, staged_shots, mode):
    script, narration, storyboard, selections, groups = staged_shots
    recording = narration['segments'][0]
    if mode == 'merged':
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
    creative = make_creative_input(planning, dict(instruction_revision=profile.STAGED_INSTRUCTION_REVISION,
        prompt_sha256s=profile.PROMPT_SHA256S))
    result = make_creative_result(creative, dict(script=script, narration=narration, storyboard=storyboard))
    technical = make_technical_input(creative, result)
    main = InlineFile.from_bytes(profile.TECHNICAL_INPUT_NAME, canonical_bytes(technical))
    files = [main, *bundle_files(catalog, {})]
    for file in files:
        target = tmp_path / 'frozen' / 'inputs' / file.name
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(file.content())
    task = profile.technical_task(technical, main.sha256)
    attempt_id = str(uuid4())
    envelope = SimpleNamespace(attempt_id=attempt_id, profile=profile.TECHNICAL_PROFILE,
        profile_revision='1', task=task, inputs=files, checkpoint_inputs=[], checkpoint_ref=None)
    raw = dict(schema_version=TECHNICAL_RESULT_SCHEMA, input_sha256=main.sha256, shot_selections=selections,
        scene_groups=groups, skill_decisions=[], warnings=[])
    output_dir = tmp_path / 'technical' / 'run'
    output_dir.mkdir(parents=True)
    (output_dir / 'output.json').write_bytes(canonical_bytes(raw))
    observer = SkillToolObserver(catalog, {}, input_sha256=main.sha256)
    evidence = observer.finish(attempt_id)
    proof = StopEvidence(attempt_id, True, ('fixture-writer',))
    worker = profile.VideoJointPlanTechnicalProfile()
    prompt = worker.build_prompt(task)
    assert 'scene_groups' in prompt and 'Legacy result contract' not in prompt
    output, output_evidence = worker.collect_output_with_host_evidence(tmp_path, envelope, proof, evidence)
    assert output.name == profile.TECHNICAL_RESULT_NAME and output_evidence.name == profile.TECHNICAL_EVIDENCE_NAME
    artifact = profile.decode_video_json(output.content())
    assert artifact == dict(raw, skill_tool_evidence_sha256=evidence['sha256'])
    checked = validate_technical_result(artifact, technical, read_package_sha256s=set(),
        tool_evidence_sha256=evidence['sha256'])
    assert checked['technical_result'] == artifact
    assert checked['result']['schema_version'] == 'video-joint-plan-result.v2'
    assert checked['result']['input_sha256'] == digest(planning)
    assert len(checked['result']['scenes']) == (1 if mode == 'merged' else 2)
    assert checked['scene_adaptation']['status'] == ('pending_adaptation' if mode == 'shared' else 'ready')
    artifact['input_sha256'] = 'f' * 64
    with pytest.raises(ServiceError, match='joint_plan_input_binding_mismatch'):
        validate_technical_result(artifact, technical, read_package_sha256s=set(),
            tool_evidence_sha256=evidence['sha256'])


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
