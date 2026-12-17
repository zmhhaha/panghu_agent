"""Prefab identity, provenance, cache keys and placement-only recomposition."""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_prefabs import ProductionPrefabStore, prefab_cache_key
from video_workbench.store import Store


OWNER = 'local-developer'


def node(key='picture', placement=None, inputs=None, dependencies=()):
    return dict(id=key, kind='animation', producer='fake',
        inputs=deepcopy(inputs if inputs is not None else {'instruction': key}),
        dependencies=list(dependencies), objective='Explain the changing relationship',
        required_capabilities=[], key_effects=[], local_timing={},
        placement=deepcopy(placement if placement is not None else {'start_frame': 0}))


def output(definition, content=None):
    return dict(content=deepcopy(content if content is not None
            else {'source': deepcopy(definition['inputs'])}),
        local_timing=deepcopy(definition['local_timing']),
        capabilities=list(definition['required_capabilities']),
        key_effects=list(definition['key_effects']))


def prefab_request(definition=None, **changes):
    definition = definition or node()
    value = dict(definition=definition, output=output(definition),
        dependencies={}, identity_source='generated', source_sha256='a' * 64,
        rebuild_conditions=['inputs_changed'], built_at=1234.5,
        composition_quality=dict(status='pending', notes=''),
        cost=dict(wall_seconds=1.5, cost_micros=100))
    value.update(changes)
    return value


def setup(tmp_path):
    store = Store(tmp_path / 'prefabs.db')
    prefabs = ProductionPrefabStore(store)
    project = store.create_project(OWNER, dict(title='prefabs', script='write'))
    return prefabs, project


def test_cache_key_ignores_placement_and_tracks_picture_inputs():
    first = node(placement={'start_frame': 0})
    second = node(placement={'start_frame': 24})
    assert prefab_cache_key(first, {}, 'generated', 'a' * 64) == prefab_cache_key(
        second, {}, 'generated', 'a' * 64)
    changed_input = prefab_cache_key(node(inputs={'instruction': 'other'}), {},
        'generated', 'a' * 64)
    assert changed_input != prefab_cache_key(first, {}, 'generated', 'a' * 64)
    changed_dependency = prefab_cache_key(first, {'dep': 'b' * 64}, 'generated',
        'a' * 64)
    assert changed_dependency != prefab_cache_key(first, {'dep': 'c' * 64},
        'generated', 'a' * 64)
    assert prefab_cache_key(first, {}, 'generated', 'b' * 64) != prefab_cache_key(
        first, {}, 'generated', 'a' * 64)
    assert prefab_cache_key(first, {}, 'imported', 'a' * 64) != prefab_cache_key(
        first, {}, 'generated', 'a' * 64)


def test_record_persists_provenance_rebuild_time_quality_and_cost(tmp_path):
    prefabs, project = setup(tmp_path)
    recorded = prefabs.record(OWNER, project['id'], prefab_request(), 'prefab-record-1')
    prefab = recorded['prefab']
    assert prefab['cache_key'] == prefab_cache_key(node(), {}, 'generated', 'a' * 64)
    assert prefab['content_definition']['id'] == 'picture'
    assert 'placement' not in prefab['content_definition']
    assert prefab['identity_source'] == 'generated'
    assert prefab['source_sha256'] == 'a' * 64
    assert prefab['rebuild_conditions'] == ['inputs_changed']
    assert prefab['built_at'] == 1234.5
    assert prefab['composition_quality'] == {'status': 'pending', 'notes': ''}
    assert prefab['cost'] == {'wall_seconds': 1.5, 'cost_micros': 100}
    assert recorded['composition']['placement'] == {'start_frame': 0}
    assert prefabs.record(OWNER, project['id'], prefab_request(),
        'prefab-record-1') == recorded
    assert prefabs.list(OWNER, project['id']) == [prefab]
    assert prefabs.get(OWNER, prefab['id']) == prefab


def test_reusing_a_cache_key_with_a_new_placement_only_adds_a_composition(tmp_path):
    prefabs, project = setup(tmp_path)
    first = prefabs.record(OWNER, project['id'],
        prefab_request(node(placement={'start_frame': 0})), 'prefab-record-2')
    second = prefabs.record(OWNER, project['id'],
        prefab_request(node(placement={'start_frame': 24})), 'prefab-record-3')
    assert second['prefab']['id'] == first['prefab']['id']
    assert second['prefab']['cache_key'] == first['prefab']['cache_key']
    assert second['composition']['id'] != first['composition']['id']
    assert second['composition']['placement'] == {'start_frame': 24}
    assert len(prefabs.list(OWNER, project['id'])) == 1
    assert len(prefabs.compositions(OWNER, project['id'],
        first['prefab']['id'])) == 2
    changed = prefab_request(node(), output=output(node(), content={'source': 'different'}))
    with pytest.raises(ServiceError, match='production_prefab_changed'):
        prefabs.record(OWNER, project['id'], changed, 'prefab-record-4')


def test_recompose_reuses_the_prefab_and_is_idempotent(tmp_path):
    prefabs, project = setup(tmp_path)
    recorded = prefabs.record(OWNER, project['id'], prefab_request(), 'prefab-record-5')
    prefab_id = recorded['prefab']['id']
    composed = prefabs.compose(OWNER, project['id'], prefab_id,
        dict(placement={'start_frame': 48}), 'prefab-compose-1')
    assert composed['prefab_id'] == prefab_id
    assert composed['cache_key'] == recorded['prefab']['cache_key']
    assert composed['placement'] == {'start_frame': 48}
    assert prefabs.compose(OWNER, project['id'], prefab_id,
        dict(placement={'start_frame': 48}), 'prefab-compose-1') == composed
    same = prefabs.compose(OWNER, project['id'], prefab_id,
        dict(placement={'start_frame': 48}), 'prefab-compose-2')
    assert same['id'] == composed['id']
    assert len(prefabs.list(OWNER, project['id'])) == 1
    assert len(prefabs.compositions(OWNER, project['id'], prefab_id)) == 2


def test_prefab_validation_rejects_bad_identity_dependencies_output_and_cost(tmp_path):
    prefabs, project = setup(tmp_path)
    with pytest.raises(ServiceError, match='production_prefab_identity_source_invalid'):
        prefabs.record(OWNER, project['id'], prefab_request(identity_source='unknown'),
            'prefab-invalid-identity')
    with pytest.raises(ServiceError, match='production_prefab_dependencies_invalid'):
        prefabs.record(OWNER, project['id'], prefab_request(
            node(dependencies=['dep'])), 'prefab-invalid-dependencies')
    with pytest.raises(ServiceError, match='production_prefab_definition_invalid'):
        prefabs.record(OWNER, project['id'], prefab_request(
            node(dependencies=['picture'])), 'prefab-invalid-self')
    with pytest.raises(ServiceError, match='resource_plan_output_invalid'):
        prefabs.record(OWNER, project['id'], prefab_request(
            output=output(node(), content={})), 'prefab-invalid-output')
    with pytest.raises(ServiceError, match='production_prefab_cost_invalid'):
        prefabs.record(OWNER, project['id'], prefab_request(
            cost=dict(wall_seconds=-1, cost_micros=1)), 'prefab-invalid-cost')
    with pytest.raises(ServiceError, match='production_prefab_rebuild_conditions_invalid'):
        prefabs.record(OWNER, project['id'], prefab_request(
            rebuild_conditions=['inputs_changed', 'inputs_changed']),
            'prefab-invalid-rebuild')


def test_prefab_http_routes_record_read_compose_and_list(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='prefabs', script='write')).json()
        recorded = client.post(
            f"/api/v1/projects/{project['id']}/production-prefabs",
            json=prefab_request(), headers={'Idempotency-Key': 'prefab-http-record'})
        assert recorded.status_code == 201, recorded.text
        prefab_id = recorded.json()['prefab']['id']
        fetched = client.get(f"/api/v1/production-prefabs/{prefab_id}")
        assert fetched.status_code == 200 and fetched.json()['id'] == prefab_id
        listed = client.get(f"/api/v1/projects/{project['id']}/production-prefabs")
        assert listed.status_code == 200 and len(listed.json()['prefabs']) == 1
        composed = client.post(
            f"/api/v1/projects/{project['id']}/production-prefabs/{prefab_id}/"
            'compositions', json=dict(placement={'start_frame': 48}),
            headers={'Idempotency-Key': 'prefab-http-compose'})
        assert composed.status_code == 201, composed.text
        compositions = client.get(
            f"/api/v1/projects/{project['id']}/production-prefabs/{prefab_id}/"
            'compositions')
        assert compositions.status_code == 200
        assert len(compositions.json()['compositions']) == 2


def test_find_returns_the_prefab_for_a_cache_key(tmp_path):
    prefabs, project = setup(tmp_path)
    recorded = prefabs.record(OWNER, project['id'], prefab_request(),
        'prefab-find-1')
    cache_key = recorded['prefab']['cache_key']
    assert prefabs.find(OWNER, project['id'], cache_key) == recorded['prefab']
    assert prefabs.find(OWNER, project['id'], '0' * 64) is None
