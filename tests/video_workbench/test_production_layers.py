"""Layer metadata keeps stable identities, geometry and dependency order."""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_layers import ProductionLayerStore
from video_workbench.store import Store


OWNER = 'local-developer'


def layer(layer_id='role', order=1, dependencies=None):
    return dict(layer_id=layer_id,
        frame_range=dict(start_frame=0, end_frame=48, clock='shot'),
        coordinate_system=dict(name='screen', viewport=dict(width=1080, height=1920)),
        anchors=[dict(id='eye', space='screen', point=[100.0, 200.0])],
        occlusion_order=order, masks=['mask-1'],
        dependencies=dependencies or [])


def request(layer_id='role', order=1, *, shot_id='shot-1', version_id='v1',
            dependencies=None):
    return dict(shot=dict(run_id='run-1', scene_id='scene-1', shot_id=shot_id,
        version_id=version_id, input_sha256='a' * 64),
        layer=layer(layer_id, order, dependencies), shot_frame_count=96)


def setup(tmp_path):
    store = Store(tmp_path / 'layers.db')
    layers = ProductionLayerStore(store)
    project = store.create_project(OWNER, dict(title='layers', script='write'))
    return layers, project


def test_layer_records_stable_id_geometry_and_anchor(tmp_path):
    layers, project = setup(tmp_path)
    created = layers.create(OWNER, project['id'], request(), 'layer-create-1')
    assert created['layer']['layer_id'] == 'role'
    assert created['layer']['coordinate_system']['name'] == 'screen'
    assert created['layer']['anchors'][0]['id'] == 'eye'
    assert created['shot']['input_sha256'] == 'a' * 64
    assert layers.create(OWNER, project['id'], request(), 'layer-create-1') == created
    assert layers.get(OWNER, created['id']) == created
    assert layers.list(OWNER, project['id']) == [created]


def test_same_layer_id_can_evolve_but_duplicates_and_orders_conflict(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(version_id='v1'), 'layer-v1')
    evolved = layers.create(OWNER, project['id'], request(version_id='v2', order=2),
        'layer-v2')
    assert evolved['layer']['layer_id'] == 'role'
    with pytest.raises(ServiceError, match='production_layer_id_duplicate'):
        layers.create(OWNER, project['id'], request(version_id='v1', order=3),
            'layer-duplicate-id')
    with pytest.raises(ServiceError, match='production_layer_order_duplicate'):
        layers.create(OWNER, project['id'], request(layer_id='other', version_id='v1',
            order=1), 'layer-duplicate-order')


def test_layer_ranges_geometry_anchors_masks_and_dependencies_are_validated(tmp_path):
    layers, project = setup(tmp_path)
    invalid = request()
    invalid['layer']['frame_range']['end_frame'] = 97
    with pytest.raises(ServiceError, match='production_layer_frame_range_invalid'):
        layers.create(OWNER, project['id'], invalid, 'layer-range')
    invalid = request()
    invalid['layer']['coordinate_system']['name'] = 'camera'
    with pytest.raises(ServiceError, match='production_layer_coordinate_invalid'):
        layers.create(OWNER, project['id'], invalid, 'layer-coordinate')
    invalid = request()
    invalid['layer']['anchors'][0]['point'] = [1.0, float('nan')]
    with pytest.raises(ServiceError, match='production_layer_number_invalid'):
        layers.create(OWNER, project['id'], invalid, 'layer-anchor-number')
    invalid = request()
    invalid['layer']['masks'] = ['mask-1', 'mask-1']
    with pytest.raises(ServiceError, match='production_layer_masks_invalid'):
        layers.create(OWNER, project['id'], invalid, 'layer-masks')
    invalid = request()
    invalid['layer']['dependencies'] = [dict(kind='layer', id='role')]
    with pytest.raises(ServiceError, match='production_layer_dependency_cycle'):
        layers.create(OWNER, project['id'], invalid, 'layer-self-dependency')


def test_layer_dependency_cycle_is_rejected_after_forward_reference(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(layer_id='a',
        dependencies=[dict(kind='layer', id='b')]), 'layer-a-1')
    with pytest.raises(ServiceError, match='production_layer_dependency_cycle'):
        layers.create(OWNER, project['id'], request(layer_id='b', order=2,
            dependencies=[dict(kind='layer', id='a')]), 'layer-b-1')


def test_layer_graph_lists_edges_resources_and_missing_layers(tmp_path):
    layers, project = setup(tmp_path)
    layers.create(OWNER, project['id'], request(layer_id='a',
        dependencies=[dict(kind='layer', id='b'),
            dict(kind='resource', id='resource-1')]), 'layer-graph-a')
    layers.create(OWNER, project['id'], request(layer_id='b', order=2,
        dependencies=[dict(kind='layer', id='missing')]), 'layer-graph-b')
    graph = layers.graph(OWNER, project['id'], 'run-1', 'scene-1', 'shot-1', 'v1')
    assert graph['layer_edges'] == [dict(layer='a', dependency='b')]
    assert graph['resource_dependencies'] == [dict(layer='a', resource='resource-1')]
    assert graph['missing_layer_dependencies'] == [
        dict(layer='b', dependency='missing')]
    assert {row['layer_id'] for row in graph['layers']} == {'a', 'b'}


def test_layer_routes_create_list_read_and_graph(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='layers', script='write')).json()
        created = client.post(f"/api/v1/projects/{project['id']}/production-layers",
            json=request(), headers={'Idempotency-Key': 'layer-http-create'})
        assert created.status_code == 201, created.text
        record = created.json()
        listed = client.get(f"/api/v1/projects/{project['id']}/production-layers")
        assert listed.status_code == 200 and listed.json()['layers'] == [record]
        read = client.get(f"/api/v1/production-layers/{record['id']}")
        assert read.status_code == 200 and read.json() == record
        graph = client.get(f"/api/v1/projects/{project['id']}/production-layers/graph",
            params=dict(run_id='run-1', scene_id='scene-1', shot_id='shot-1', version_id='v1'))
        assert graph.status_code == 200 and graph.json()['layers'][0]['layer_id'] == 'role'
