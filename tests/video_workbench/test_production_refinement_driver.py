"""Real formal-film stores retain original module/audio/Skill identities.

The existing fixture executes frozen contracts with synthetic peers/media;
it does not constitute animation, continuous playback or speech evaluation.
"""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_review import REVIEW_PACKED_PROFILE
from video_workbench.production_refinement_driver import ProductionRefinementDriver
from test_film_creation_workflow import OWNER, env, completed_modules, render_request


def baseline(env):
    modules = completed_modules(env)
    operation = env.workflow.start_render(OWNER, env.project['id'], render_request(env, modules), 'refinement-baseline')
    env.workflow.tick()
    operation = env.workflow.get_render(OWNER, operation['id'])
    assert operation['status'] == 'completed'
    return dict(run_id='production-whole-film', version_id=operation['id'], sha256=operation['sha256'])


def driver(env, tmp_path):
    return ProductionRefinementDriver(env.store, env.workflow,
        SimpleNamespace(profile=REVIEW_PACKED_PROFILE, preflight=lambda deadline: dict(ready=True)), tmp_path / 'evidence')


def state(context, index=0):
    return dict(id='ad6634f3-b322-400f-8e56-b33213ef111e', kind='user_requested',
        children=[dict(stage='module', index=index, key='refine-module-' + str(index), status='reserved')],
        module_version_ids=deepcopy(context['module_version_ids']),
        request=dict(instruction='让对象更易辨认。', items=None),
        review=dict(issues=[], limitations=['仅观察了抽帧，未听取音频。']))


def test_real_source_media_snapshot_and_module_context_are_frozen(env, tmp_path):
    source = baseline(env)
    context = driver(env, tmp_path).freeze(OWNER, env.project['id'], source)
    assert context['source'] == source and context['film'] == env.film
    assert context['film_sha256'] == digest(env.film)
    assert context['module_targets'] == [render_request(env, [])['module_targets'][i] for i in range(2)]
    assert len(context['modules']) == 2
    assert context['configuration_sha256'] == env.creation.configuration_sha256
    assert context['review_profile'] == REVIEW_PACKED_PROFILE
    assert 'actor_staging_review' not in context
    assert len(env.renderer.calls) == 1


def test_staging_review_is_frozen_for_required_actor_even_without_pose_helper(env, tmp_path, monkeypatch):
    from video_workbench.film_direction import ACTOR_STAGING_REVIEW
    from video_workbench.character_motion_review import VISUAL_MOTION_REVIEW
    source = baseline(env)
    real = driver(env, tmp_path)
    operation = real.film.operation

    def actor_module(kind, *args):
        op = operation(kind, *args)
        if kind == 'module' and op['request']['current_scene_index'] == 0:
            return dict(op, request=dict(op['request'], require_online_character=True))
        return op

    monkeypatch.setattr(real.film, 'operation', actor_module)
    context = real.freeze(OWNER, env.project['id'], source)
    assert 'pose_character_shots' not in context
    assert context['actor_staging_review'] == ACTOR_STAGING_REVIEW
    goal = real._timeline_goal(context)
    assert '动作自然' in context['review_priorities'] and context['review_priorities'] in goal
    assert '【短暂遮字】' in goal
    assert goal.count(VISUAL_MOTION_REVIEW) == 1 and ACTOR_STAGING_REVIEW not in goal
    assert '不能声称连续播放' in goal
    old = dict(context)
    old.pop('actor_motion_review')
    old.pop('performance_character_shots')
    assert real._timeline_goal(old).count(ACTOR_STAGING_REVIEW) == 1
    assert '人物姿态镜头' not in goal
    findings = [dict(id='contact', problem='穿胸', expected='握点连贯', time_seconds=[1.25])]
    verify = real._timeline_goal(dict(context, verification_findings=findings))
    assert '允许等效表演' in verify and 'uncertain-' in verify and '握点连贯' in verify
    assert len(verify) <= len(real._verification_goal(findings))


def test_revision_submits_original_exact_module_with_same_target_audio_and_predecessor(env, tmp_path):
    source = baseline(env)
    real = driver(env, tmp_path)
    context = real.freeze(OWNER, env.project['id'], source)
    current = state(context)
    checksum, submit = real.prepare('module', 'formal-refine-module-0', context, current)
    admitted = submit()
    durable = env.creation.operation('module', admitted['id'])
    request = durable['request']
    assert context['repair_priorities'] in request['instruction']
    assert digest(request) == checksum
    assert request['base_module_version_id'] == context['module_version_ids'][0]
    assert request['target'] == context['module_targets'][0]
    assert request['film'] == env.film and request['film_sha256'] == digest(env.film)
    assert durable['document']['core_task']['base_module'] == env.workflow.module_package(
        OWNER, context['module_version_ids'][0])['result']['module']
    env.workflow.tick()
    receipt = real.lookup('module', 'formal-refine-module-0', context, current)
    assert receipt['state'] == 'completed' and receipt['stop_proven'] is True
    current['module_version_ids'][0] = receipt['output']['version_id']
    current['children'] = [dict(stage='module', index=1, status='reserved')]
    _, submit = real.prepare('module', 'formal-refine-module-1', context, current)
    second = submit()
    assert env.creation.operation('module', second['id'])['request']['predecessor_version_id'] == current['module_version_ids'][0]


@pytest.mark.parametrize('source', ['original', 'repainted', None])
def test_refinement_rebinds_art_across_a_skipped_shot_without_using_obsolete_base(tmp_path, source):
    asset = dict(id='desk', kind='scene', brief='书桌')
    original_hash = sha256(b'original').hexdigest()
    direction = dict(assets=[asset], components={'desk': dict(version_id='v0', sha256=original_hash)})
    context = dict(owner=OWNER, project_id='project', expected_revision=1, film_sha256='film',
        module_targets=[dict(namespace=f's{i}') for i in range(3)],
        module_version_ids=['v0', 'v1', 'v2'], library_binding=None, configuration_sha256='config',
        film=dict(scenes=[dict(scene_id=f's{i}', start_seconds=i, end_seconds=i+1) for i in range(3)]),
        modules=[{}, {}, dict(art_direction=direction, resource_references=[], require_online_character=True,
            art_lock={'series_id':'series'}, rendering_choices={'preferred_engine':'canvas'},
            rendering_qualities={'canvas': {}})])
    current = state(context, 2)
    current['module_version_ids'][:2] = ['new0', 'new1']
    def package(owner, version_id):
        assert (owner, version_id) == (OWNER, 'new0')
        return dict(input_document=dict(target=context['module_targets'][0],
                         film_context=dict(film_sha256='film'), art_direction=dict(assets=[asset])),
                    result=dict(module=dict(files={'modules/s0/art/desk.mjs': source})))
    driver = ProductionRefinementDriver(None, SimpleNamespace(module_package=package),
        SimpleNamespace(profile=REVIEW_PACKED_PROFILE), tmp_path)
    if source is None:
        with pytest.raises(ServiceError, match='direction_component_missing'):
            driver._request('module', context, current)
        return
    request = driver._request('module', context, current)
    assert request['predecessor_version_id'] == 'new1'
    assert request['art_direction']['components']['desk'] == dict(version_id='new0',
        sha256=sha256(source.encode()).hexdigest())
    assert request['require_online_character'] and request['art_lock'] == {'series_id':'series'}
    assert direction['components']['desk'] == dict(version_id='v0', sha256=original_hash)
    if source == 'original':
        assert request['base_module_version_id'] == 'v2'
    else:
        assert 'base_module_version_id' not in request
        assert request['rendering_choices'] == context['modules'][2]['rendering_choices']
        assert request['rendering_qualities'] == context['modules'][2]['rendering_qualities']


def with_communication_objectives(env):
    from video_workbench.production_film_context import freeze_production_inputs
    objectives = []
    for i, scene in enumerate(env.project['scenes']):
        objective = dict(understanding=f'理解第 {i + 1} 镜目标', narration_excerpt=scene['narration'],
                         visual_relation=f'画面显示第 {i + 1} 镜的关系')
        scene['joint_plan'] = dict(communication_objective=deepcopy(objective))
        objectives.append(objective)
    with env.store.transaction() as db:
        env.store._save(db, env.project)
    env.film['content_binding_sha256'] = digest(freeze_production_inputs(env.store, env.project, film_aware=True))
    return objectives


def test_local_refinement_carries_exact_objective_for_second_shot(env, tmp_path):
    objectives = with_communication_objectives(env)
    real = driver(env, tmp_path)
    context = real.freeze(OWNER, env.project['id'], baseline(env))
    current = state(context, index=1)
    _, submit = real.prepare('module', 'targeted-shot-objective', context, current)
    operation = env.creation.operation('module', submit()['id'])
    author = operation['document']['core_task']
    author_context = author['film_context']
    assert author_context['current_scene_index'] == 1
    assert author_context['film']['joint_plan_version_id'] == env.film['joint_plan_version_id']
    assert author['scene']['communication_objective'] == objectives[1]
    assert author['scene']['narration'] == env.project['scenes'][1]['narration']
    assert author_context['film'] == env.film and author_context['film_sha256'] == context['film_sha256']
    assert all('communication_objective' not in row for row in author_context['film']['scenes'])
    assert '冻结表达目标' in operation['request']['instruction']


def test_final_render_uses_original_run_lineage_and_checked_real_bytes(env, tmp_path):
    source = baseline(env)
    real = driver(env, tmp_path)
    context = real.freeze(OWNER, env.project['id'], source)
    current = state(context)
    _, submit = real.prepare('render', 'formal-refine-render-key', context, current)
    admitted = submit()
    assert env.creation.operation('render', admitted['id'])['request']['production_run_id'] == source['run_id']
    env.workflow.tick()
    receipt = real.lookup('render', 'formal-refine-render-key', context, current)
    assert receipt['state'] == 'completed' and receipt['stop_proven'] is True
    assert receipt['output']['source']['run_id'] == source['run_id']
    assert receipt['output']['source']['version_id'] == admitted['id']
    assert receipt['output']['source']['sha256'] == source['sha256']


def test_source_sha_owner_and_project_cannot_be_swapped(env, tmp_path):
    source = baseline(env)
    real = driver(env, tmp_path)
    with pytest.raises(ServiceError, match='production_refinement_source_changed'):
        real.freeze(OWNER, env.project['id'], dict(source, sha256='f' * 64))
    with pytest.raises(ServiceError, match='not_found'):
        real.freeze('different-owner', env.project['id'], source)
    with pytest.raises(ServiceError, match='production_refinement_source_not_completed'):
        real.freeze(OWNER, env.project['id'], dict(source, run_id='invented-origin'))


def test_source_current_content_change_rejected_before_new_child(env, tmp_path):
    source = baseline(env)
    real = driver(env, tmp_path)
    scene = env.project['scenes'][0]
    env.store.save_scene(OWNER, env.project['id'], dict(title='Different understanding goal',
        narration=scene['narration'], visual_description=scene['visual_description'], duration_seconds=1,
        format='html'), scene_id=scene['id'], expected_revision=env.project['revision'])
    with pytest.raises(ServiceError, match='film_creation_project_binding_mismatch'):
        real.freeze(OWNER, env.project['id'], source)


def test_no_implicit_review_profile_or_unbounded_instruction(env, tmp_path):
    with pytest.raises(ServiceError, match='production_refinement_review_profile_required'):
        ProductionRefinementDriver(env.store, env.workflow, SimpleNamespace(profile='anything'), tmp_path)
    source = baseline(env)
    real = driver(env, tmp_path)
    context = real.freeze(OWNER, env.project['id'], source)
    current = state(context)
    current['request']['instruction'] = 'x' * 16000
    with pytest.raises(ServiceError, match='production_refinement_instruction_too_large'):
        real.prepare('module', 'formal-refine-oversized', context, current)


@pytest.mark.parametrize('kind', ['automatic', 'requirements'])
def test_point_issues_reach_author_at_start_next_scene_boundary_and_film_end(kind):
    context = dict(film=dict(scenes=[dict(start_seconds=0, end_seconds=3),
        dict(start_seconds=3, end_seconds=6)]))
    issues = [dict(issue_id='point-' + str(point), start_seconds=point, end_seconds=point,
        problem='Visible overlap.', change_target='Separate objects.') for point in (0, 3, 6)]
    request = dict(instruction=None, items=[dict(scope=dict(kind='time_range', start_seconds=3, end_seconds=6),
        problem='Boundary overlap.', expected='Clear objects.')] if kind == 'requirements' else None)
    current = dict(kind=kind, request=request, review=dict(issues=issues, limitations=[]))
    first = json.loads(ProductionRefinementDriver._instruction(context, current, 0))['observed_issues']
    second = json.loads(ProductionRefinementDriver._instruction(context, current, 1))['observed_issues']
    assert [row['issue_id'] for row in first] == ([] if kind == 'requirements' else ['point-0'])
    assert [row['issue_id'] for row in second] == ['point-3', 'point-6']
