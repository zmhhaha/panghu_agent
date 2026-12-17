"""Complexity-based shot splitting and single-agent fallback."""
import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_tasks import ProductionTaskStore
from video_workbench.store import Store
from test_production_tasks import request as envelope_request


OWNER = 'local-developer'


def subject(identifier):
    return dict(id=identifier, description=f'{identifier} acts')


def roles(performance=1, scene_props=True, effects=False, text=False):
    value = {}
    if performance:
        value['performance'] = dict(description='perform',
            subjects=[subject(f'subject-{index}') for index in range(1, performance + 1)])
    if scene_props:
        value['scene_props'] = dict(description='props')
    if effects:
        value['effects'] = dict(description='effects')
    if text:
        value['text'] = dict(description='text')
    return value


def split_request(role_requirements, complexity='simple', **changes):
    base = envelope_request()
    value = {key: base[key] for key in ('run_id', 'scene_id', 'shot_id', 'input_sha256',
        'timeline_sha256', 'art_lock', 'coordinate_system', 'camera', 'anchors',
        'palette', 'occlusion_rules', 'budget')}
    value.update(task_prefix='run-1.scene-1.shot-1',
        workspace_prefix='run-1/scene-1/shot-1', complexity=complexity,
        roles=role_requirements)
    value.update(changes)
    return value


def setup(tmp_path):
    store = Store(tmp_path / 'split.db')
    tasks = ProductionTaskStore(store)
    project = store.create_project(OWNER, dict(title='split', script='write'))
    return tasks, project


def test_simple_shot_stays_on_one_composition_agent(tmp_path):
    tasks, project = setup(tmp_path)
    plan = tasks.plan_split(OWNER, project['id'], split_request(
        roles(performance=1, scene_props=True, text=True), 'simple'))
    assert plan['single_agent'] is True
    assert plan['complexity'] == 'simple' and plan['complexity_source'] == 'declared'
    assert plan['role_units'] == 3
    assert len(plan['task_requests']) == 1
    assert plan['task_requests'][0]['role'] == 'composition'
    assert plan['task_requests'][0]['dependencies'] == []
    assert plan['composition_task_id'] == plan['task_ids'][0]
    assert plan['contributor_task_ids'] == []
    files = plan['task_requests'][0]['writable_files']
    assert 'run-1/scene-1/shot-1/performance/subject-1.js' in files
    assert 'run-1/scene-1/shot-1/module.html' in files
    assert tasks.create(OWNER, project['id'], plan['task_requests'][0],
        'split-simple-create')['task_id'] == plan['task_ids'][0]


def test_complex_shot_splits_roles_and_adds_a_composition_lead(tmp_path):
    tasks, project = setup(tmp_path)
    plan = tasks.plan_split(OWNER, project['id'], split_request(
        roles(performance=2, scene_props=True, effects=True, text=True), 'complex'))
    assert plan['single_agent'] is False
    assert plan['complexity'] == 'complex'
    assert plan['role_units'] == 5
    assert len(plan['task_requests']) == 6
    assert plan['contributor_task_ids'] == [row['task_id']
        for row in plan['task_requests'][:-1]]
    composition = plan['task_requests'][-1]
    assert composition['task_id'] == plan['composition_task_id']
    assert composition['role'] == 'composition'
    assert composition['dependencies'] == plan['contributor_task_ids']
    assert all(row['dependencies'] == [] for row in plan['task_requests'][:-1])
    for index, request in enumerate(plan['task_requests']):
        tasks.create(OWNER, project['id'], request, f'split-complex-{index}')
    graph = tasks.graph(OWNER, project['id'], 'run-1')
    assert graph['topological_order'][-1] == plan['composition_task_id']
    assert graph['file_conflicts'] == []


def test_auto_complexity_uses_role_units(tmp_path):
    tasks, project = setup(tmp_path)
    complex_plan = tasks.plan_split(OWNER, project['id'], split_request(
        roles(performance=1, scene_props=True, effects=True, text=False), 'auto'))
    assert complex_plan['complexity'] == 'complex'
    assert complex_plan['complexity_source'] == 'auto'
    simple_plan = tasks.plan_split(OWNER, project['id'], split_request(
        roles(performance=1, scene_props=False, effects=False, text=True), 'auto'))
    assert simple_plan['complexity'] == 'simple'
    assert simple_plan['complexity_source'] == 'auto'


def test_split_validates_subjects_prefixes_and_complexity(tmp_path):
    tasks, project = setup(tmp_path)
    with pytest.raises(ServiceError, match='production_task_split_subject_duplicate'):
        tasks.plan_split(OWNER, project['id'], split_request(dict(
            performance=dict(subjects=[subject('a'), subject('a')])), 'complex'))
    with pytest.raises(ServiceError, match='production_task_invalid'):
        tasks.plan_split(OWNER, project['id'], split_request(
            roles(performance=1, scene_props=True, text=False), 'complex',
            workspace_prefix='../escape'))
    with pytest.raises(ServiceError, match='production_task_split_prefix_invalid'):
        tasks.plan_split(OWNER, project['id'], split_request(
            roles(performance=1, scene_props=True, text=False), 'complex',
            task_prefix='bad prefix'))
    with pytest.raises(ServiceError, match='production_task_split_complexity_invalid'):
        tasks.plan_split(OWNER, project['id'], split_request(
            roles(performance=1, scene_props=True, text=False), 'unknown'))


def test_task_plan_route_returns_a_plan_and_the_task_route_accepts_it(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='split', script='write')).json()
        response = client.post(f"/api/v1/projects/{project['id']}/production-task-plans",
            json=split_request(roles(performance=1, scene_props=True, text=True), 'simple'))
        assert response.status_code == 200, response.text
        plan = response.json()
        assert plan['single_agent'] is True
        created = client.post(f"/api/v1/projects/{project['id']}/production-tasks",
            json=plan['task_requests'][0],
            headers={'Idempotency-Key': 'split-http-create-1'})
        assert created.status_code == 201, created.text
