"""The silent candidate has its own frozen clock and carries no narration."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles.video_joint_plan_mixed_contract import validate_joint_plan_result
from agent_service.profiles.video_joint_plan_staged_scenes import visual_setting_sha256
from video_workbench import hyperframes_film_project as film_project
from video_workbench.mixed_rendering import default_choices
from video_workbench.staged_silent_candidate import (
    CANDIDATE_SCHEMA, INPUT_SCHEMA, SKIPPED_NARRATION, main, make_silent_candidate,
    plan_silent_resources, validate_silent_candidate,
)

from test_joint_plan_gateway import document
from test_hyperframes_film_project import RUNTIME, module
from test_production_film_runs import env, OWNER


@pytest.fixture
def staged():
    planning = dict(document(), schema_version='video-joint-plan-input.v2')
    source_text = planning['project']['script']
    content = dict(schema_version=INPUT_SCHEMA, project_id='project', candidate_id='candidate',
        planning_input=planning, brief=dict(audio_mode='silent', duration_range_frames=[90, 100]),
        rendering_capabilities=dict(available_engines=['html-svg'], routes=[
            dict(engine='html-svg', route='hyperframes-film', features=['scale', 'coverage'], audio_modes=['silent']),
        ]))
    segments = [dict(segment_id=segment_id, title=title, source_scene_ids=[], source_quotes=[source_text],
        understanding='理解任务如何转入执行阶段。', key_points=['保持同一张任务卡。'], duration_seconds=2)
        for segment_id, title in [('wait', '排队'), ('work', '处理')]]
    script = dict(summary='显示任务经历的两个阶段。', understanding_goal='理解信息流。',
        visual_style='蓝白线描。', continuity='使用同一张任务卡。', segments=segments)
    state = dict(objects='蓝色任务卡', lighting='无阴影', palette='蓝白', typography='中文标签')
    shots = []
    for segment_id, shot_id, start, end in [('wait', 'enter', 0, 24), ('wait', 'hold', 24, 48),
                                            ('work', 'take', 0, 48)]:
        shots.append(dict(segment_id=segment_id, shot_id=shot_id, start_frame=start, end_frame=end,
            visual_description='显示不同状态的任务卡。', visual_steps=['先画出任务卡，再标记状态。'],
            visual_relation='同一张卡片按时间顺序移动。', expression='保持标签清楚。', delivery_note='',
            spatial_review=None, technique_priority='ordinary', technique_reason='', entry_state=state,
            exit_state=state, change_reason='', visual_beats=[
                dict(id='change', start_frame=4, end_frame=end - start, description='卡片移动到指定位置。')],
            cues=[dict(id=f'{shot_id}-cue', beat_id='change', frame=4)]))
    choices = default_choices(['html-svg'])
    selections = [dict(shot_id=shot['shot_id'], rendering_choices=choices,
        layers=[], resource_needs=[], implementation='在指定帧更新位置。') for shot in shots]
    groups = [dict(shot_ids=shot_ids, rendering_choices=choices,
        options=[dict(engine='html-svg', reason='位置和字幕共用 SVG 时钟。', case_package_sha256=None)])
        for shot_ids in [('enter', 'hold'), ('take',)]]
    for group in groups:
        group['shot_ids'] = list(group['shot_ids'])
    outputs = dict(script=script, narration=dict(SKIPPED_NARRATION),
        storyboard=dict(visual_setting_sha256=visual_setting_sha256(planning, script), shots=shots),
        technical=dict(shot_selections=selections, scene_groups=groups,
            resource_placements=[dict(resource_id='card', shot_id='hold', start_frame=4, frame_count=9)]))
    return content, outputs


def test_explicit_silent_handoff_keeps_visual_clock_and_actual_frame_range(staged):
    content, outputs = staged
    candidate = make_silent_candidate(content, outputs)
    assert candidate['schema_version'] == CANDIDATE_SCHEMA
    assert [row['step'] for row in candidate['stages']] == ['script', 'narration', 'storyboard', 'technical']
    assert candidate['stages'][1]['result'] == SKIPPED_NARRATION
    handoff = candidate['handoff']
    assert handoff['fps'] == 24 and handoff['frame_count'] == 96
    film = film_project._film(handoff['film'], handoff['film_sha256'])
    assert [row['clock_source'] for row in film['scenes']] == ['silent', 'silent']
    assert [row['end_seconds'] for row in film['scenes']] == [2, 4]
    assert all(row['narration'] == '' and row['audio_version_id'] is None for row in film['scenes'])
    expected = dict(resource_id='card', shot_id='hold', start_frame=4, frame_count=9,
        scene_id=film['scenes'][0]['scene_id'], scene_start_frame=28, global_start_frame=28)
    assert handoff['resource_placements'] == [expected]
    assert handoff['shot_clock']['hold']['cues'][0]['frame'] == 4
    assert handoff['fact_review']['status'] == 'pending'
    assert validate_silent_candidate(candidate, content) == candidate
    with pytest.raises(ServiceError):
        validate_joint_plan_result(candidate, digest(content['planning_input']), content['planning_input'])


@pytest.mark.parametrize(('change', 'code'), [
    ('narration', 'joint_plan_silent_narration_must_skip'),
    ('brief', 'joint_plan_silent_brief_required'),
    ('bad_quote', 'joint_plan_source_quote_not_found'),
    ('bad_scene_order', 'joint_plan_scene_shot_coverage'),
    ('duration', 'joint_plan_silent_duration_outside_brief'),
    ('wrong_shot_beat', 'joint_plan_silent_cue_invalid'),
    ('beat_edge', 'joint_plan_silent_cue_invalid'),
    ('shot_gap', 'joint_plan_silent_shot_clock_invalid'),
    ('vision_revision', 'joint_plan_storyboard_visual_setting_mismatch'),
    ('resource_crosses_shot', 'joint_plan_silent_resource_placement_invalid'),
    ('renderer', 'joint_plan_silent_rendering_unavailable'),
    ('unread_case', 'joint_plan_scene_option_evidence_invalid'),
])
def test_silent_input_rejects_missing_or_changed_dependencies(staged, change, code):
    content, outputs = staged
    shots = outputs['storyboard']['shots']
    if change == 'narration':
        outputs['narration']['segments'] = []
    elif change == 'brief':
        content['brief']['audio_mode'] = 'narration'
    elif change == 'bad_quote':
        outputs['script']['segments'][0]['source_quotes'] = ['项目原稿没有这句话。']
    elif change == 'bad_scene_order':
        outputs['technical']['scene_groups'].reverse()
    elif change == 'duration':
        content['brief']['duration_range_frames'] = [101, 105]
    elif change == 'wrong_shot_beat':
        shots[0]['cues'][0]['beat_id'] = 'unbound'
    elif change == 'beat_edge':
        shots[0]['cues'][0]['frame'] = 24
    elif change == 'shot_gap':
        shots[1]['start_frame'] += 1
    elif change == 'vision_revision':
        outputs['script']['visual_style'] = '已改版。'
    elif change == 'resource_crosses_shot':
        outputs['technical']['resource_placements'][0]['frame_count'] = 21
    elif change == 'renderer':
        content['rendering_capabilities']['routes'][0]['audio_modes'] = ['narration']
    else:
        outputs['technical']['scene_groups'][0]['options'][0]['case_package_sha256'] = 'a' * 64
    with pytest.raises(ServiceError, match=code):
        make_silent_candidate(content, outputs)


@pytest.mark.parametrize(('implementation', 'error_code'), [
    ('位' * 800, None),
    ('位' * 801, 'invalid_explanation_contract'),
    ('<script>code</script>', 'explanation_executable_content_forbidden'),
    ('无旁白\x00', 'invalid_explanation_contract'),
])
def test_silent_candidate_retains_bounded_implementation_prose(staged, implementation, error_code):
    content, outputs = staged
    outputs['technical']['shot_selections'][0]['implementation'] = implementation
    if error_code is not None:
        with pytest.raises(ServiceError, match=error_code):
            make_silent_candidate(content, outputs)
        return
    candidate = make_silent_candidate(content, outputs)
    assert implementation in candidate['handoff']['film']['scenes'][0]['visual_intent']


def test_changed_predecessor_or_handoff_receipt_cannot_validate(staged):
    content, outputs = staged
    candidate = make_silent_candidate(content, outputs)
    altered = deepcopy(candidate)
    altered['stages'][2]['input_sha256'] = '0' * 64
    with pytest.raises(ServiceError, match='joint_plan_silent_stage_chain_invalid'):
        validate_silent_candidate(altered, content)
    altered = deepcopy(candidate)
    altered['handoff']['resource_placements'][0]['global_start_frame'] = 27
    with pytest.raises(ServiceError, match='joint_plan_silent_stage_chain_invalid'):
        validate_silent_candidate(altered, content)


@pytest.mark.parametrize('backend', ['pillow', 'skia'])
def test_silent_explicit_python2d_uses_frozen_shot_without_audio(staged, backend):
    from video_workbench.python2d_resource import plan_node
    content, outputs = staged
    candidate = make_silent_candidate(content, outputs)
    place, = candidate['handoff']['resource_placements']
    recipe = dict(schema='video.python2d-recipe.v1', backend=backend, width=160, height=90, fps=24,
                  frame_count=9, seed=7, layers=[dict(kind='stroke', width=2, points=[[8, 8], [30, 48]],
                      color=[25, 150, 80, 224], keys=[[0, 0, 0, 0], [8, 10, 0, 1]])])
    node = plan_node('card', place['scene_id'], recipe, 'Hold the mark', start_frame=28)
    definitions = dict(nodes=[node], budget=dict(max_attempts=1, max_attempts_per_node=1))
    plan = plan_silent_resources(candidate, content, definitions, deadline_at=300)
    actual, = plan['nodes']
    assert actual == node and actual['dependencies'] == []
    node['inputs']['recipe']['frame_count'] = 10
    with pytest.raises(ServiceError, match='production_resource_local_clock_required'):
        plan_silent_resources(candidate, content, definitions, deadline_at=300)


def test_silent_resource_graph_uses_the_frozen_shot_interval(staged):
    content, outputs = staged
    candidate = make_silent_candidate(content, outputs)
    node = dict(id='card', kind='animation', producer='manim', objective='Move the task card.',
        inputs=dict(resource_authoring=dict(kind='manim', width=320, height=180,
            frame_count=9, global_start_frame=0, seed=7)),
        dependencies=[], required_capabilities=['manim'], key_effects=[])
    definitions = dict(nodes=[node], budget=dict(max_attempts=1, max_attempts_per_node=1))
    plan = plan_silent_resources(candidate, content, definitions, deadline_at=300)
    planned, = plan['nodes']
    assert planned['placement'] == dict(scene_id=candidate['handoff']['film']['scenes'][0]['scene_id'],
                                         start_frame=28)
    assert planned['local_timing'] == dict(fps=24, frame_count=9)
    assert planned['inputs']['resource_authoring']['global_start_frame'] == 0
    assert planned['dependencies'] == []

    node['placement'] = dict(planned['placement'], start_frame=29)
    with pytest.raises(ServiceError, match='joint_plan_silent_resource_plan_mismatch'):
        plan_silent_resources(candidate, content, definitions, deadline_at=300)
    del node['placement']
    node['inputs']['resource_authoring']['frame_count'] = 10
    with pytest.raises(ServiceError, match='production_resource_local_clock_required'):
        plan_silent_resources(candidate, content, definitions, deadline_at=300)


def test_local_cli_validates_and_emits_the_candidate(staged, tmp_path, monkeypatch, capsys):
    content, outputs = staged
    frozen_input, stage_outputs = tmp_path / 'input.json', tmp_path / 'outputs.json'
    frozen_input.write_bytes(canonical_bytes(content))
    stage_outputs.write_bytes(canonical_bytes(outputs))
    monkeypatch.setattr('sys.argv', ['staged_silent_candidate', str(frozen_input), str(stage_outputs)])
    main()
    result = json.loads(capsys.readouterr().out)
    assert validate_silent_candidate(result, content) == result


def test_validated_silent_candidate_compiles_into_a_film_without_recordings(staged):
    content, outputs = staged
    candidate = make_silent_candidate(content, outputs)
    handoff = validate_silent_candidate(candidate, content)['handoff']
    film, film_sha = handoff['film'], handoff['film_sha256']
    first, last = [scene['scene_id'] for scene in film['scenes']]
    before = module('wait', first, film_sha, exit_state={'x': 1})
    after = module('work', last, film_sha, entry_state={'x': 1})
    retained = digest(dict(x=1))
    boundary = dict(schema=film_project.BOUNDARY_SCHEMA, from_scene_id=first, to_scene_id=last,
        from_module_sha256=film_project.module_identity(before),
        to_module_sha256=film_project.module_identity(after),
        at_frame=handoff['scene_mapping'][0]['end_frame'], transition=None,
        objects=[dict(object_id='subject', outgoing_state_sha256=retained,
            incoming_state_sha256=retained, mode='retain')])
    files = film_project.compile_film_project(film=film, film_sha256=film_sha, modules=[before, after],
        recordings=[], boundaries=[boundary], assets={}, runtime_fingerprint=RUNTIME)
    manifest = film_project.verify_film_project(files, expected_manifest_sha256=digest(
        json.loads(files['manifest.json'])))
    assert manifest['clock']['authority'] == 'explicit_silent_intervals'
    assert manifest['clock']['frame_count'] == handoff['frame_count']
    assert manifest['narration_tracks'] == []
    assert [(row['scene_id'], row['start_frame'], row['end_frame']) for row in manifest['scenes']] == [
        (row['scene_segment_id'], row['start_frame'], row['end_frame']) for row in handoff['scene_mapping']
    ]


def test_confirmed_silent_candidate_adopts_and_admits_the_exact_film_clock(staged, env, tmp_path, monkeypatch, capsys):
    content, outputs = staged
    source = content['planning_input']['project']
    project = env.store.create_project(OWNER, dict(title=source['title'], script=source['script'], style=source['style'],
        production_mode='motion', workflow_mode='manual', workflow_brief_confirmed=True))
    content['project_id'] = project['id']
    content['planning_input'].update(env.joint._content(project))
    outputs['storyboard']['visual_setting_sha256'] = visual_setting_sha256(
        content['planning_input'], outputs['script'])
    env.joint.staged_enabled = True
    monkeypatch.setattr(env.joint, '_rendering_capabilities', lambda *_, **__: content['rendering_capabilities'])
    node = dict(id='card', kind='animation', producer='manim', objective='Move the task card.',
        inputs=dict(resource_authoring=dict(kind='manim', width=320, height=180,
            frame_count=9, global_start_frame=0, seed=7)), dependencies=[],
        required_capabilities=['manim'], key_effects=[])
    definitions = dict(nodes=[node], budget=dict(max_attempts=1, max_attempts_per_node=1))
    candidate = make_silent_candidate(content, outputs)
    frozen_input, stage_outputs, resources = [tmp_path / f'{name}.json' for name in ('input', 'outputs', 'resources')]
    for path, data in zip((frozen_input, stage_outputs, resources), (content, outputs, definitions), strict=True):
        path.write_bytes(canonical_bytes(data))
    monkeypatch.setattr('sys.argv', ['staged_silent_candidate', str(frozen_input), str(stage_outputs),
        '--resources', str(resources), '--register-db', env.store.path, '--owner', OWNER,
        '--expected-revision', str(project['revision'])])
    main()
    saved = json.loads(capsys.readouterr().out)
    assert saved['silent_candidate'] == candidate
    assert 'resource_plan' not in saved
    assert saved['resource_planning']['status'] == 'waiting_facts'
    adopt = dict(expected_revision=project['revision'], version_id=saved['id'], expected_head_version_id=None)
    with pytest.raises(ServiceError, match='joint_plan_fact_confirmation_pending'):
        env.joint.adopt(OWNER, project['id'], adopt)
    review = saved['fact_review']
    env.joint.confirm_staged_candidate_facts(OWNER, project['id'], saved['id'],
        dict(expected_revision=project['revision'], review_sha256=review['review_sha256'],
             fact_ids=[row['id'] for row in review['facts']]))
    assert env.joint.version(OWNER, saved['id'])['rendering_admission']['audio_modes'] == ['silent']
    adopted = env.joint.adopt(OWNER, project['id'], adopt)
    ids = [scene['id'] for scene in adopted['scenes']]
    assert len(ids) == 2 and all(scene['narration'] == '' for scene in adopted['scenes'])
    assert all(scene['audio_input_sha256'] is None for scene in adopted['scenes'])
    assert not adopted['joint_plan']['library_binding']['use_wikiskill']
    resource, = adopted['joint_plan']['resource_plan']['nodes']
    assert resource['placement'] == dict(scene_id=ids[0], start_frame=28)
    ready = dict(expected_revision=adopted['revision'], joint_plan_version_id=saved['id'])
    with pytest.raises(ServiceError, match='joint_plan_silent_source_changed'):
        env.runs.start(OWNER, project['id'], dict(ready, audio_mode='narration'), 'invalid-sound-mode')
    monkeypatch.setattr(env.runs.resource_stage, 'preflight', lambda *_: None)
    run = env.runs.start(OWNER, project['id'], ready, 'start-silent-candidate')
    assert run['audio_mode'] == 'silent' and run['phase'] == 'module'
    with env.store.transaction() as db:
        journal = env.runs._read(db, run['id'], OWNER)
        film = journal['film']
        request = dict(expected_revision=adopted['revision'], film=film, film_sha256=journal['film_sha256'])
        env.creation._film(db, OWNER, project['id'], request)
        assert [row['scene_id'] for row in film['scenes']] == ids
        assert [row['end_seconds'] for row in film['scenes']] == [2, 4]
        assert 'hold / change / hold-cue — scene frame 28' in film['scenes'][0]['visual_intent']
        assert env.creation._recordings(db, adopted, film) == []
        beats = journal['staged_review']['beats'][ids[0]]
        assert [(beat['beat_id'], beat['cue_kind'], round(beat['cue_fraction'] * 48)) for beat in beats] == [
            ('enter/change', 'visual', 4), ('hold/change', 'visual', 28),
        ]
        assert len(journal['staged_review']['outstanding']) == 3
        node, = journal['resource_plan']['nodes']
        assert node['placement'] == resource['placement']
        assert node['dependencies'] == [] and node['local_timing']['frame_count'] == 9
