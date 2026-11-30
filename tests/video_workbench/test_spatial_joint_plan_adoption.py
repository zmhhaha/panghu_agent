from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.spatial_rendering_contract import foundation_guidance
from agent_service.profiles.video_joint_plan_contract import validate_joint_plan_result
from test_joint_plan_api import env, start, adopt, proposal
from test_spatial_rendering_route import intent


def test_planning_offer_is_frozen_and_required_intent_survives_adoption(env):
    client,app,gateway,project=env
    app.state.joint_plan_store.rendering_foundation=True
    original=gateway.collect
    def collect(job_id,input_sha256,document):
        result=original(job_id,input_sha256,document)
        assert document['rendering_foundation']==foundation_guidance()
        result['rendering_intent']=intent(engine='html-svg',space_mode='planar',
            required_features=['scale','coverage'],optional_features=[])
        return result
    gateway.collect=collect
    assert start(client,project,preserve_script=True).status_code==202
    app.state.joint_plan_workflow.tick()
    state=app.state.joint_plan_store.project('local-developer',project['id'])
    candidate=state['versions'][0]
    assert candidate['result']['rendering_intent']['space_mode']=='planar'
    adopted=adopt(client,app,project,candidate)
    assert adopted.status_code==200
    assert adopted.json()['joint_plan']['rendering_intent']==candidate['result']['rendering_intent']


def test_new_offer_rejects_missing_intent_while_legacy_result_remains_valid(env):
    client,app,gateway,project=env
    assert start(client,project,preserve_script=True).status_code==202
    op=app.state.joint_plan_store.project('local-developer',project['id'])['operation']
    with app.state.store.transaction() as db:
        saved=app.state.joint_plan_store._op(db,op['id'])
    document=saved['document'];result=proposal(document,digest(document))
    assert validate_joint_plan_result(result,digest(document),document)
    fresh=deepcopy(document);fresh['rendering_foundation']=foundation_guidance()
    result['input_sha256']=digest(fresh)
    with pytest.raises(ServiceError):
        validate_joint_plan_result(result,digest(fresh),fresh)


def test_incompatible_rendering_intent_blocks_adoption_and_guides_regeneration(env):
    client, app, gateway, project = env
    plans = app.state.joint_plan_store
    plans.rendering_foundation = True
    plans.rendering_capabilities = lambda owner, project_id: dict(available_engines=['canvas', 'html-svg'],
        routes=[dict(engine='html-svg', route='hyperframes-film', features=['coverage', 'scale'],
                     audio_modes=['narration', 'silent']),
                dict(engine='canvas', route='scene-space', features=['coverage', 'form', 'scale'],
                     audio_modes=['silent'])])
    submitted = []

    def collect(job_id, input_sha256, document):
        submitted.append(document)
        result = proposal(document, input_sha256)
        engine = 'html-svg' if 'html-svg' in document['allowed_engines'] else 'canvas'
        result['rendering_intent'] = intent(engine=engine, space_mode='geometric',
            required_features=['form'], optional_features=[])
        return result

    gateway.collect = collect
    route = f"/api/projects/{project['id']}/joint-plan"
    assert start(client, project, preserve_script=True).status_code == 202
    app.state.joint_plan_workflow.tick()
    state = client.get(route).json()
    assert state['rendering_capabilities']['available_engines'] == ['canvas', 'html-svg']
    assert state['instruction'] == ''
    assert 'canvas (scene-space, silent): coverage, form, scale' in submitted[0]['instruction']
    assert submitted[0]['allowed_engines'] == ['canvas', 'html-svg']
    candidate, = state['versions']
    assert not candidate['stale'] and not candidate['adoptable']
    assert candidate['rendering_admission'] == dict(compatible=False, audio_modes=[],
        error='spatial_rendering_required_features_unavailable', missing_features=['form'],
        compatible_engines=['canvas'])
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
    assert compatible['adoptable'] and compatible['rendering_admission']['audio_modes'] == ['silent']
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
        result['rendering_intent'] = intent(engine='html-svg', space_mode='planar',
            required_features=['coverage'], optional_features=[])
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
