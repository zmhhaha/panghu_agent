"""Multi-agent task envelopes, dependency graphs and writable-file conflicts."""
import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_tasks import ProductionTaskStore
from video_workbench.store import Store


OWNER = 'local-developer'


def request(task_id='task-1', role='performance', dependencies=None, writable_files=None,
            **changes):
    value = dict(task_id=task_id, run_id='run-1', scene_id='scene-1', shot_id='shot-1',
        role=role, input_sha256='a' * 64, output_sha256='b' * 64,
        timeline_sha256='c' * 64,
        art_lock=dict(series_id='series-1', manifest_sha256='d' * 64),
        coordinate_system=dict(name='screen', viewport=dict(width=960, height=540)),
        camera=dict(mode='static', projection='flat', description='fixed camera',
            sha256='e' * 64),
        anchors=[dict(id='anchor-1', space='screen', point=[10, 20])],
        palette=['#FFFFFF', '#000000'],
        occlusion_rules=[dict(front='text', behind='background')],
        writable_files=writable_files if writable_files is not None else ['text/scene.html'],
        dependencies=dependencies if dependencies is not None else [],
        budget=dict(max_attempts=3, max_model_calls=10, max_wall_seconds=600,
            max_cost_micros=1000000))
    value.update(changes)
    return value


def setup(tmp_path):
    store = Store(tmp_path / 'tasks.db')
    tasks = ProductionTaskStore(store)
    project = store.create_project(OWNER, dict(title='tasks', script='write'))
    return tasks, project


def test_task_envelope_persists_and_replays_by_stable_task_id(tmp_path):
    tasks, project = setup(tmp_path)
    created = tasks.create(OWNER, project['id'], request(), 'task-create-1')
    assert created['task_id'] == 'task-1'
    assert created['role'] == 'performance'
    assert created['art_lock_sha256'] == 'd' * 64
    assert created['timeline_sha256'] == 'c' * 64
    assert created['sha256']
    assert tasks.create(OWNER, project['id'], request(), 'task-create-1') == created
    assert tasks.create(OWNER, project['id'], request(), 'task-create-2') == created
    with pytest.raises(ServiceError, match='production_task_changed'):
        tasks.create(OWNER, project['id'], request(role='composition'), 'task-create-3')
    with pytest.raises(ServiceError, match='production_task_idempotency_conflict'):
        tasks.create(OWNER, project['id'], request(task_id='task-2'), 'task-create-1')
    assert tasks.list(OWNER, project['id'], 'run-1') == [created]
    assert tasks.get(OWNER, created['id']) == created


def test_task_dependencies_topological_order_and_file_conflicts(tmp_path):
    tasks, project = setup(tmp_path)
    tasks.create(OWNER, project['id'], request(task_id='task-performance',
        role='performance', writable_files=['performance/actor.svg']), 'task-create-a')
    tasks.create(OWNER, project['id'], request(task_id='task-props',
        role='scene_props', writable_files=['props/scene.svg']), 'task-create-b')
    with pytest.raises(ServiceError, match='production_task_dependency_missing'):
        tasks.create(OWNER, project['id'], request(task_id='task-composition',
            role='composition', dependencies=['task-performance', 'task-missing'],
            writable_files=['composition/shot.html']), 'task-c-missing')
    with pytest.raises(ServiceError, match='production_task_dependency_cycle'):
        tasks.create(OWNER, project['id'], request(task_id='task-self',
            dependencies=['task-self']), 'task-self')
    tasks.create(OWNER, project['id'], request(task_id='task-composition',
        role='composition', dependencies=['task-performance', 'task-props'],
        writable_files=['composition/shot.html']), 'task-create-c')
    graph = tasks.graph(OWNER, project['id'], 'run-1')
    assert graph['topological_order'] == ['task-performance', 'task-props',
        'task-composition']
    assert dict(task='task-composition', depends_on='task-performance') in graph['edges']
    assert graph['file_conflicts'] == []
    tasks.create(OWNER, project['id'], request(task_id='task-text', role='text',
        writable_files=['performance/actor.svg']), 'task-create-d')
    graph = tasks.graph(OWNER, project['id'], 'run-1')
    assert graph['file_conflicts'] == [dict(path='performance/actor.svg',
        task_ids=['task-performance', 'task-text'])]


def test_task_envelope_validates_files_budget_occlusion_and_viewport(tmp_path):
    tasks, project = setup(tmp_path)
    with pytest.raises(ServiceError, match='production_task_invalid'):
        tasks.create(OWNER, project['id'],
            request(writable_files=['../escape.html']), 'task-bad-file')
    with pytest.raises(ServiceError, match='production_task_budget_empty'):
        tasks.create(OWNER, project['id'], request(budget=dict(max_attempts=1,
            max_model_calls=0, max_wall_seconds=0, max_cost_micros=0)), 'task-bad-budget')
    with pytest.raises(ServiceError, match='production_task_occlusion_cycle'):
        tasks.create(OWNER, project['id'], request(occlusion_rules=[
            dict(front='a', behind='b'), dict(front='b', behind='a')]), 'task-bad-occlusion')
    with pytest.raises(ServiceError, match='production_layer_viewport_invalid'):
        tasks.create(OWNER, project['id'], request(coordinate_system=dict(name='screen',
            viewport=dict(width=0, height=540))), 'task-bad-viewport')


def test_task_http_routes_create_list_graph_and_read(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='tasks', script='write')).json()
        created = client.post(
            f"/api/v1/projects/{project['id']}/production-tasks", json=request(),
            headers={'Idempotency-Key': 'task-http-create-1'})
        assert created.status_code == 201, created.text
        task = created.json()
        read = client.get(f"/api/v1/production-tasks/{task['id']}")
        assert read.status_code == 200 and read.json() == task
        listed = client.get(f"/api/v1/projects/{project['id']}/production-tasks",
            params=dict(run_id='run-1'))
        assert listed.status_code == 200 and listed.json()['tasks'] == [task]
        graph = client.get(f"/api/v1/projects/{project['id']}/production-tasks/graph",
            params=dict(run_id='run-1'))
        assert graph.status_code == 200
        assert graph.json()['topological_order'] == ['task-1']
