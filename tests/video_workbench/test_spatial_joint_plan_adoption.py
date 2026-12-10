from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.mixed_rendering_contract import CHOICES_SCHEMA
from agent_service.spatial_rendering_contract import foundation_guidance
from agent_service.profiles.video_joint_plan_mixed_contract import validate_joint_plan_result
from agent_service.profiles.video_joint_plan_contract import validate_joint_plan_result as validate_historical_result
from video_workbench.production_film_context import freeze_production_inputs
from video_workbench.animejs_library import enable_in_capabilities
from video_workbench.animation_runtime_capabilities import SCHEMA
from video_workbench.spatial_rendering_route import planning_capabilities
from test_joint_plan_api import env, start, adopt, proposal
from test_spatial_rendering_route import intent


def choices(*engines, required_features=None):
    return dict(schema=CHOICES_SCHEMA, preferred_engine=engines[0], options=[
        intent(engine=engine, space_mode='planar', camera_mode='static',
            required_features=required_features or ['scale', 'coverage'], optional_features=[])
        for engine in engines])


def test_each_scene_choices_are_frozen_and_survive_adoption(env):
    client,app,gateway,project=env
    app.state.joint_plan_store.rendering_foundation=True
    app.state.joint_plan_store.allowed_engines=['html-svg', 'canvas']
    original=gateway.collect
    checks = [
        dict(id='lighting', description='Window frame shadows keep their direction as sunlight brightens.'),
        dict(id='spatial_structure', description='Compare depth using two floorboards of equal width.'),
    ]

    def collect(job_id,input_sha256,document):
        result=original(job_id,input_sha256,document)
        assert document['schema_version']=='video-joint-plan-input.v2'
        assert 'rendering_foundation' not in document
        result['scenes'][0]['rendering_choices']=choices('html-svg', 'canvas')
        result['scenes'][1]['rendering_choices']=choices('canvas')
        result['scenes'][0]['spatial_review'] = deepcopy(checks)
        result['scenes'][1]['spatial_review'] = None
        return result
    gateway.collect=collect
    assert start(client,project).status_code==202
    app.state.joint_plan_workflow.tick()
    state=app.state.joint_plan_store.project('local-developer',project['id'])
    candidate=state['versions'][0]
    assert 'rendering_intent' not in candidate['result']
    expected=[scene['rendering_choices'] for scene in candidate['result']['scenes']]
    adopted=adopt(client,app,project,candidate)
    assert adopted.status_code==200
    assert 'rendering_intent' not in adopted.json()['joint_plan']
    assert [scene['joint_plan']['rendering_choices'] for scene in adopted.json()['scenes']]==expected
    assert expected[0]['preferred_engine']=='html-svg' and expected[1]['preferred_engine']=='canvas'
    project = adopted.json()
    assert project['scenes'][0]['joint_plan']['spatial_review'] == checks
    assert project['scenes'][1]['joint_plan']['spatial_review'] is None
    frozen = freeze_production_inputs(app.state.store, project, film_aware=True)
    assert frozen['scenes'][0]['spatial_review'] == checks
    assert 'spatial_review' not in frozen['scenes'][1]
    assert checks[0]['description'] in frozen['scenes'][0]['visual_intent']

    project['scenes'][0]['visual_description'] = 'Reframed by the user.'
    edited = freeze_production_inputs(app.state.store, project, film_aware=True)
    assert 'spatial_review' not in edited['scenes'][0]
    assert checks[0]['description'] not in edited['scenes'][0]['visual_intent']


def test_new_plan_requires_scene_choices_while_frozen_historical_contract_remains_valid(env):
    client,app,gateway,project=env
    assert start(client,project).status_code==202
    op=app.state.joint_plan_store.project('local-developer',project['id'])['operation']
    with app.state.store.transaction() as db:
        saved=app.state.joint_plan_store._op(db,op['id'])
    document=saved['document'];result=proposal(document,digest(document))
    assert validate_joint_plan_result(result,digest(document),document)
    with pytest.raises(ServiceError, match='joint_plan_spatial_review_decision_missing'):
        validate_joint_plan_result(result, digest(document), document, require_spatial_review=True)
    explicit = deepcopy(result)
    for scene in explicit['scenes']:
        scene['spatial_review'] = None
    assert validate_joint_plan_result(explicit, digest(document), document, require_spatial_review=True)
    with_invalid_checks = deepcopy(result)
    with_invalid_checks['scenes'][0]['spatial_review'] = [
        dict(id='lighting', description='The shadow remains fixed.'),
        dict(id='lighting', description='The color warms.'),
    ]
    with pytest.raises(ServiceError, match='joint_plan_spatial_review_invalid'):
        validate_joint_plan_result(with_invalid_checks, digest(document), document)
    with_invalid_checks['scenes'][0]['spatial_review'] = [
        dict(id='lighting', description='See https://example.invalid/unprovided.'),
    ]
    with pytest.raises(ServiceError, match='video_reference_not_in_input'):
        validate_joint_plan_result(with_invalid_checks, digest(document), document)
    missing=deepcopy(result);missing['scenes'][0].pop('rendering_choices')
    with pytest.raises(ServiceError):
        validate_joint_plan_result(missing,digest(document),document)
    legacy=deepcopy(document);legacy['schema_version']='video-joint-plan-input.v1'
    legacy['rendering_foundation']=foundation_guidance()
    historical=deepcopy(result);historical.update(schema_version='video-joint-plan-result.v1',
        input_sha256=digest(legacy), rendering_intent=choices('html-svg')['options'][0])
    for scene in historical['scenes']:
        scene.pop('rendering_choices')
    assert validate_historical_result(historical,digest(legacy),legacy)
    with pytest.raises(ServiceError):
        validate_joint_plan_result(historical,digest(document),document)


@pytest.mark.parametrize('availability', ['admitted', 'absent', 'unavailable'])
def test_planner_learns_only_current_manim_layer_and_keeps_primary_engines(env, availability):
    client, app, _, project = env
    from test_resource_planning import producers
    store = app.state.joint_plan_store
    offered = []
    def current_catalog(owner):
        offered.append(owner)
        if availability == 'unavailable':
            raise ServiceError('film_resource_not_admitted', 503)
        return producers() if availability == 'admitted' else []
    store.resource_producer_catalog = current_catalog
    engines = ['canvas', 'html-svg', 'three']
    store.rendering_capabilities = lambda owner, project_id: dict(
        available_engines=engines, routes=[dict(engine=e, route='hyperframes-film',
        audio_modes=['silent'], features=['coverage']) for e in engines])
    endpoint = f"/api/projects/{project['id']}/joint-plan"
    body = dict(expected_revision=project['revision'], instruction='Use a clear silhouette.')
    key = {'Idempotency-Key': 'resource-note-test'}
    response = client.post(endpoint, json=body, headers=key)
    assert response.status_code == 202
    operation = store.operation(response.json()['id'])
    assert operation['document']['allowed_engines'] == engines
    note = operation['document']['instruction']
    assert ('Manim' in note) == (availability == 'admitted')
    if availability == 'admitted':
        assert 'transparent PNG layer' in note and 'resource planner decides' in note
    assert client.get(endpoint).json()['instruction'] == body['instruction']
    assert client.post(endpoint, json=body, headers=key).json()['id'] == operation['id']
    assert offered == ['local-developer']


@pytest.mark.parametrize(('include_anime', 'instruction'), [
    (True, 'Keep the movement legible.'),
    (False, 'Keep the movement legible.'),
    (True, 'a' * 2000),
])
def test_planner_freezes_admitted_motion_tools_within_instruction_budget(env, include_anime, instruction):
    client, app, _, project = env
    runtime = dict(schema=SCHEMA, allowed_engines=['html-svg', 'canvas'],
        assets={'gsap.min.js': 'a' * 64},
        runtime_identity=dict(image_digest='sha256:' + 'b' * 64, host_sha256='c' * 64,
            engine_runtime_sha256='d' * 64, admission_id='test-motion-tools'))
    if include_anime:
        runtime = enable_in_capabilities(runtime)
    film = SimpleNamespace(enabled=True, configuration=dict(runtime_capabilities=runtime),
        freeze_configuration=lambda owner, project_id: dict(available=True, renderer_mode='hyperframes-film'))
    store = app.state.joint_plan_store
    store.rendering_capabilities = lambda owner, project_id: planning_capabilities(owner, project_id, film, None)
    response = start(client, project, instruction=instruction)
    assert response.status_code == 202
    document = store.operation(response.json()['id'])['document']
    assert document['allowed_engines'] == ['canvas', 'html-svg']
    if len(instruction) == 2000:
        assert document['instruction'] == instruction
    else:
        assert document['instruction'].startswith(instruction + '\n\n')
        assert ('GSAP or Anime.js' if include_anime else 'Use GSAP where useful') in document['instruction']
        assert 'HyperFrames timeline' in document['instruction']
        assert ('Anime.js' in document['instruction']) == include_anime


def test_incompatible_scene_choice_blocks_adoption_and_allows_regeneration(env):
    client, app, gateway, project = env
    plans = app.state.joint_plan_store
    plans.rendering_foundation = True
    plans.rendering_capabilities = lambda owner, project_id: dict(available_engines=['canvas', 'html-svg'],
        routes=[dict(engine='html-svg', route='hyperframes-film', features=['coverage', 'scale'],
                     audio_modes=['narration', 'silent']),
                dict(engine='canvas', route='hyperframes-film', features=['coverage', 'form', 'scale'],
                     audio_modes=['narration', 'silent'])])
    submitted = []

    def collect(job_id, input_sha256, document):
        submitted.append(document)
        result = proposal(document, input_sha256)
        engine = 'html-svg' if 'html-svg' in document['allowed_engines'] else 'canvas'
        for scene in result['scenes']:
            scene['rendering_choices'] = choices(engine, required_features=['form'])
        return result

    gateway.collect = collect
    route = f"/api/projects/{project['id']}/joint-plan"
    assert start(client, project).status_code == 202
    app.state.joint_plan_workflow.tick()
    state = client.get(route).json()
    assert state['rendering_capabilities']['available_engines'] == ['canvas', 'html-svg']
    assert state['instruction'] == ''
    assert 'canvas (hyperframes-film, narration/silent): coverage, form, scale' in submitted[0]['instruction']
    assert submitted[0]['allowed_engines'] == ['canvas', 'html-svg']
    candidate, = state['versions']
    assert not candidate['stale'] and not candidate['adoptable']
    assert candidate['rendering_admission'] == dict(compatible=False,
        error='spatial_rendering_required_features_unavailable', missing_features=['form'],
        compatible_engines=[])
    before = app.state.store.project('local-developer', project['id'])
    rejected = adopt(client, app, project, candidate)
    assert rejected.status_code == 409
    assert rejected.json()['detail']['missing_features'] == ['form']
    assert app.state.store.project('local-developer', project['id']) == before
    assert client.get(route).json()['versions'] == [candidate]
    rejected_engine = start(client, before, rendering_engine='three', key='not-offered')
    assert rejected_engine.status_code == 409
    assert rejected_engine.json()['detail']['code'] == 'spatial_rendering_engine_unavailable'
    regenerated = start(client, before, rendering_engine='canvas', key='canvas-plan')
    assert regenerated.status_code == 202, regenerated.text
    app.state.joint_plan_workflow.tick()
    assert submitted[1]['allowed_engines'] == ['canvas']
    compatible = client.get(route).json()['versions'][-1]
    assert compatible['adoptable'] and compatible['rendering_admission']['compatible']
    assert all(scene['rendering_choices']['preferred_engine']=='canvas' for scene in compatible['result']['scenes'])
    assert adopt(client, app, project, compatible).status_code == 200


def test_rendering_capability_reads_reuse_snapshot_while_mutations_check_live(env):
    client, app, gateway, project = env
    owner, project_id = 'local-developer', project['id']
    plans = app.state.joint_plan_store
    plans.rendering_foundation = True
    capabilities = dict(available_engines=['html-svg'], routes=[
        dict(engine='html-svg', route='hyperframes-film', features=['coverage', 'scale'],
             audio_modes=['narration', 'silent'])])
    calls = []

    def read_capabilities(owner, project_id):
        calls.append((owner, project_id))
        return capabilities

    plans.rendering_capabilities = read_capabilities
    original = gateway.collect

    def collect(job_id, input_sha256, document):
        result = original(job_id, input_sha256, document)
        for scene in result['scenes']:
            scene['rendering_choices'] = choices('html-svg', required_features=['coverage'])
        return result

    gateway.collect = collect
    route = f'/api/projects/{project_id}/joint-plan'
    first = client.get(route).json()
    assert client.get(route).json() == first
    with pytest.raises(ServiceError, match='not_found'):
        plans.project('another-owner', project_id)
    assert calls == [(owner, project_id)]

    assert start(client, project).status_code == 202
    app.state.joint_plan_workflow.tick()
    candidate, = client.get(route).json()['versions']
    assert plans.version(owner, candidate['id']) == candidate
    assert candidate['rendering_admission']['compatible'] and len(calls) == 2

    capabilities = dict(available_engines=[], routes=[])
    assert client.get(route).json()['versions'][0]['adoptable']
    assert adopt(client, app, project, candidate).status_code == 409
    assert len(calls) == 3
    _, cached = plans._rendering_capabilities_cache[(owner, project_id)]
    plans._rendering_capabilities_cache[(owner, project_id)] = (0, cached)
    assert not client.get(route).json()['versions'][0]['adoptable']
    assert len(calls) == 4
