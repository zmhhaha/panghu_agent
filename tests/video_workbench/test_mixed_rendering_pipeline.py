"""Current per-shot admission and immutable historical custody, without models."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.mixed_rendering_contract import make_rendering_offer, validate_rendering_selection
from video_workbench.animation_runtime_capabilities import validate_runtime_capabilities
from video_workbench.film_composition_library import descriptor, enable_in_capabilities, attach_composition_library
from video_workbench.film_creation_store import FilmCreationStore
from video_workbench.joint_plan_store import JointPlanStore
from video_workbench.mixed_rendering import (
    admit_scene_choices, default_choices, rendering_offer, validate_core_task,
)
from video_workbench.production_run_store import ProductionRunStore
from test_animation_method_service import runtime_capabilities
from test_creative_film_module_contract import core, stage, collected
from test_production_film_runs import env, begin
from test_production_runs import OWNER


def test_each_shot_keeps_its_own_choices_in_the_hyperframes_route_and_request():
    capabilities = runtime_capabilities(['html-svg', 'canvas', 'three'])
    project = dict(scenes=[dict(id='first', joint_plan=dict(rendering_choices=default_choices(['three']))),
        dict(id='second', joint_plan=dict(rendering_choices=default_choices(['canvas', 'html-svg'])))])
    route = admit_scene_choices(project, dict(configuration_sha256='c' * 64), capabilities)
    assert route['route'] == 'hyperframes-film'
    assert [row['choices']['preferred_engine'] for row in route['scenes']] == ['three', 'canvas']
    run = dict(film=dict(scenes=[{}, {}]), film_sha256='f' * 64,
        items=[dict(scene_id='first', module_version_id='first-v'), dict(scene_id='second')],
        module_targets=[{}, {}], rendering_route=route,
        film_creation_configuration=dict(configuration_sha256='c' * 64))
    first = ProductionRunStore._film_module_request(run, 0, 1)
    second = ProductionRunStore._film_module_request(run, 1, 1)
    assert first['rendering_choices'] == project['scenes'][0]['joint_plan']['rendering_choices']
    assert second['rendering_choices'] == project['scenes'][1]['joint_plan']['rendering_choices']
    assert 'rendering_intent' not in first and first['rendering_choices'] != second['rendering_choices']


def test_preference_is_not_a_singleton_and_components_do_not_expand_primary_options():
    caps = runtime_capabilities(['html-svg', 'canvas', 'three'])
    choices = default_choices(['canvas', 'three'])
    offer = rendering_offer(choices, caps)
    assert offer['choices']['preferred_engine'] == 'canvas'
    selected = dict(primary_engine='three', techniques=[dict(engine='three', purpose='geometry'),
        dict(engine='canvas', purpose='cached texture'), dict(engine='html-svg', purpose='annotation')],
        reason='The same goal needs actual perspective.')
    assert validate_rendering_selection(selected, offer, {'engine': 'three'}) == selected
    with pytest.raises(ServiceError):
        validate_rendering_selection(dict(selected, primary_engine='html-svg'), offer, {'engine': 'html-svg'})
    assert FilmCreationStore._spatial_offer({}, caps)['choices'] == default_choices(caps['allowed_engines'])


@pytest.mark.parametrize('preferred_engine', ['three', 'canvas'])
def test_unsupported_canvas_option_does_not_block_frozen_three_plan(preferred_engine):
    caps = runtime_capabilities(['canvas', 'three'])
    choices = default_choices(['three', 'canvas'])
    choices['preferred_engine'] = preferred_engine
    three, canvas = choices['options']
    three['required_features'].extend(['form', 'perspective_camera', 'viewpoint_change'])
    canvas.update(space_mode='layered', camera_mode='static')
    canvas['required_features'].extend(['form', 'lighting', 'texture'])
    original = deepcopy(choices)
    version = dict(result=dict(schema_version='video-joint-plan-result.v2',
        scenes=[dict(segment_id='earth', rendering_choices=choices)]))
    routes = dict(routes=[
        dict(engine='three', route='hyperframes-film',
            features=['form', 'scale', 'coverage', 'perspective_camera', 'viewpoint_change']),
        dict(engine='canvas', route='hyperframes-film', features=['scale', 'coverage']),
        dict(engine='canvas', route='scene-space', features=['form', 'scale', 'coverage', 'lighting', 'texture']),
    ])
    admission = JointPlanStore._rendering_admission(version, routes)
    project = dict(scenes=[dict(id='earth', joint_plan=dict(rendering_choices=choices))])
    route = admit_scene_choices(project, dict(configuration_sha256='c' * 64), caps)
    frozen = route['scenes'][0]
    assert admission['compatible'] and admission['compatible_engines'] == ['three']
    assert admission['scene_choices']['earth'] == frozen['choices']
    assert frozen['choices'] == dict(original, preferred_engine='three', options=[original['options'][0]])
    assert frozen['choices_sha256'] == digest(frozen['choices'])
    assert FilmCreationStore._spatial_offer(dict(rendering_choices=frozen['choices'],
        rendering_qualities=frozen['qualities']), caps)['choices'] == frozen['choices']
    assert choices == original


def test_no_option_can_proceed_when_its_required_features_are_unavailable():
    caps = runtime_capabilities(['html-svg', 'canvas'])
    choices = default_choices(['html-svg', 'canvas'])
    choices['options'][0]['required_features'].append('perspective_camera')
    choices['options'][1]['required_features'].append('lighting')
    with pytest.raises(ServiceError, match='spatial_rendering_required_features_unavailable') as rejected:
        rendering_offer(choices, caps)
    assert rejected.value.details == {'missing_features': ['perspective_camera']}


def test_current_helper_is_frozen_as_an_asset_without_admitting_new_engines_or_clocks():
    original = runtime_capabilities(['html-svg', 'canvas', 'three'])
    capabilities = enable_in_capabilities(original)
    assert capabilities['allowed_engines'] == original['allowed_engines']
    assert capabilities['runtime_identity'] == original['runtime_identity']
    assert capabilities['composition_libraries'] == {'film-composition': descriptor()}
    task = core(allowed_engines=['html-svg'])
    task['assets']['assets/film_composition.mjs'] = descriptor()['assets']['film_composition.mjs']
    decorated = attach_composition_library(task, capabilities)
    assert 'geometry-owner' in decorated['scene']['instruction']
    assert 'no contexts or clocks' in decorated['scene']['instruction']
    bad = deepcopy(capabilities)
    bad['assets']['film_composition.mjs'] = 'f' * 64
    with pytest.raises(ServiceError):
        validate_runtime_capabilities(bad)


def test_frozen_helper_capability_does_not_consult_current_asset_bytes(monkeypatch):
    from video_workbench import film_composition_library as library
    capabilities = enable_in_capabilities(runtime_capabilities(['html-svg']))
    monkeypatch.setattr(library, 'read_assets', lambda: (_ for _ in ()).throw(
        AssertionError('A frozen capability must retain its original asset pin.')))
    assert validate_runtime_capabilities(capabilities) == capabilities


def test_historical_package_revalidation_is_not_reinterpreted_as_current(tmp_path):
    package = collected(stage(tmp_path))[2]
    before = digest(package)
    from video_workbench.creative_film_module_contract import validate_module_package
    assert validate_module_package(package)['profile']['name'] == 'video.animation-film-module.v1'
    assert package['input_document']['schema'] == 'video.animation-film-module-input.v1'
    assert digest(package) == before


def test_new_core_rejects_broadening_a_frozen_choice_or_changing_its_quality():
    task = core(allowed_engines=['html-svg'])
    caps = runtime_capabilities(['html-svg', 'canvas'])
    offer = rendering_offer(default_choices(['html-svg']), caps)
    task['constraints']['spatial_rendering'] = offer
    assert validate_core_task(task) == task
    changed = deepcopy(task)
    changed['constraints']['allowed_engines'].append('canvas')
    with pytest.raises(ServiceError, match='film_module_choices_engine_mismatch'):
        validate_core_task(changed)
    requested = dict(rendering_choices=offer['choices'], rendering_qualities=deepcopy(offer['qualities']))
    requested['rendering_qualities']['html-svg']['status'] = 'degraded'
    with pytest.raises(ServiceError, match='film_creation_rendering_quality_changed'):
        FilmCreationStore._spatial_offer(requested, caps)


def test_new_formal_run_requires_current_choices_while_exact_replay_does_not_replan(env):
    original_project = env.store.project(OWNER, env.project['id'])
    request = dict(expected_revision=original_project['revision'], joint_plan_version_id='adopted-plan-1')
    first = env.runs.start(OWNER, original_project['id'], request, 'exact-original-current-run')
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        for scene in project['scenes']:
            scene['joint_plan'].pop('rendering_choices')
        env.store._save(db, project)
    # An already-created run is still its own frozen history.
    assert env.runs.start(OWNER, env.project['id'], request, 'exact-original-current-run')['id'] == first['id']
    with pytest.raises(ServiceError, match='production_rendering_choices_required'):
        begin(env, key='new-run-from-obsolete-plan')


def test_new_joint_gateway_rejects_missing_skill_catalog_before_uploading():
    from video_workbench.joint_plan_gateway import JointPlanAgentGateway
    from test_joint_plan_gateway import document
    current = dict(document(), schema_version='video-joint-plan-input.v2')
    with pytest.raises(ServiceError, match='joint_plan_skill_catalog_required'):
        JointPlanAgentGateway(object()).upload(current)


def test_store_revision_can_switch_backend_without_replacing_goal_recordings_or_original(tmp_path, monkeypatch):
    import test_film_creation_workflow as fixtures
    from video_workbench.film_creation_workflow import FilmCreationWorkflow
    from video_workbench.creative_film_module_contract import validate_module_package
    from video_workbench.hyperframes_film_project import module_identity
    from agent_service.contracts import canonical_bytes
    case = fixtures.env.__wrapped__(tmp_path)
    before_creation = case.creation
    caps = deepcopy(before_creation.runtime_capabilities)
    caps['allowed_engines'] = ['html-svg', 'canvas']
    case.creation = FilmCreationStore(case.store, runtime_capabilities=caps,
        runtime_fingerprint=before_creation.runtime, host_files=before_creation.host_files,
        trusted_host_sha256=before_creation.hosts, image=before_creation.image, assets={}, enabled=True)
    case.gateway = fixtures.StoppedGateway(case.creation, case.adapter, tmp_path / 'current-workers')
    case.renderer = fixtures.WholeRenderer(case.creation)
    case.workflow = FilmCreationWorkflow(case.creation, case.gateway, case.adapter, case.renderer,
        enabled=True, render_readiness=lambda: True)
    first = fixtures.start_module(case)
    case.workflow.tick()
    first = case.workflow.get_module(fixtures.OWNER, first['id'])
    assert first['status'] == 'completed'
    original = case.workflow.module_package(fixtures.OWNER, first['version_id'])
    original_bytes = canonical_bytes(original)
    original_result = fixtures.raw_result

    def canvas_revision(document):
        result = original_result(document)
        module = result['module']
        module['engine'] = 'canvas'
        module['files'][module['entry']] = (
            'let node,ctx; export async function mount(root,context){'
            'node=document.createElement("canvas");node.id="subject";node.width=1280;node.height=720;'
            'root.append(node);ctx=node.getContext("2d");}'
            'export async function renderAt(context){ctx.clearRect(0,0,1280,720);'
            'ctx.fillStyle="#123";ctx.fillRect(context.global_frame,20,40,40);}'
            'export async function dispose(){node?.remove();node=null;ctx=null;}')
        result['rendering_selection'] = dict(primary_engine='canvas',
            techniques=[dict(engine='canvas', purpose='Native Canvas drawing')],
            reason='Preserve the same subject and goal using a cached native drawing surface.')
        return result

    monkeypatch.setattr(fixtures, 'raw_result', canvas_revision)
    request = dict(fixtures.module_request(case), base_module_version_id=first['version_id'],
        instruction='Keep the exact goal, subject and recording; improve the same movement.')
    second = case.workflow.start_module(fixtures.OWNER, case.project['id'], case.project['scenes'][0]['id'],
        request, 'same-goal-canvas-revision')
    case.workflow.tick()
    second = case.workflow.get_module(fixtures.OWNER, second['id'])
    assert second['status'] == 'completed' and second['version_id'] != first['version_id']
    changed = validate_module_package(case.workflow.module_package(fixtures.OWNER, second['version_id']))
    assert changed['engine'] == 'canvas' and original['engine'] == 'html-svg'
    assert module_identity(changed['result']['module']) != module_identity(original['result']['module'])
    for key in ('film_context', 'assets'):
        assert changed['input_document'][key] == original['input_document'][key]
    assert changed['input_document']['scene']['audio_sha256'] == original['input_document']['scene']['audio_sha256']
    assert changed['input_document']['constraints'] == original['input_document']['constraints']
    assert changed['input_document']['base_module'] == original['result']['module']
    assert canonical_bytes(case.workflow.module_package(fixtures.OWNER, first['version_id'])) == original_bytes
    with case.store.transaction() as db:
        assert db.execute('SELECT count(*) FROM audio_versions').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM film_module_versions').fetchone()[0] == 2
    changed_goal = deepcopy(request)
    changed_goal['film']['scenes'][0]['visual_intent'] = 'An unrelated visual objective.'
    changed_goal['film_sha256'] = digest(changed_goal['film'])
    with pytest.raises(ServiceError, match='film_creation_project_binding_mismatch'):
        case.workflow.start_module(fixtures.OWNER, case.project['id'], case.project['scenes'][0]['id'],
            changed_goal, 'do-not-change-frozen-goal')

    def outside_choices(document):
        result = canvas_revision(document)
        result['module']['engine'] = 'three'
        result['rendering_selection']['primary_engine'] = 'three'
        return result
    monkeypatch.setattr(fixtures, 'raw_result', outside_choices)
    third = case.workflow.start_module(fixtures.OWNER, case.project['id'], case.project['scenes'][0]['id'],
        request, 'reject-unoffered-primary')
    case.workflow.tick()
    assert case.workflow.get_module(fixtures.OWNER, third['id'])['status'] == 'failed'
    with case.store.transaction() as db:
        assert db.execute('SELECT count(*) FROM film_module_versions').fetchone()[0] == 2
