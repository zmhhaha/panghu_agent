"""Task retries, dependency isolation, parallel limits and cost statistics."""
import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_task_execution import ProductionTaskExecutionStore
from video_workbench.production_tasks import ProductionTaskStore
from video_workbench.store import Store
from test_production_tasks import request as envelope_request


OWNER = 'local-developer'


def setup(tmp_path, max_parallel=2):
    store = Store(tmp_path / 'execution.db')
    tasks = ProductionTaskStore(store)
    executions = ProductionTaskExecutionStore(store)
    project = store.create_project(OWNER, dict(title='execution', script='write'))
    tasks.create(OWNER, project['id'], envelope_request(task_id='task-a',
        role='performance', writable_files=['a.js']), 'exec-create-a')
    tasks.create(OWNER, project['id'], envelope_request(task_id='task-c',
        role='text', writable_files=['c.js']), 'exec-create-c')
    tasks.create(OWNER, project['id'], envelope_request(task_id='task-b',
        role='composition', dependencies=['task-a'],
        writable_files=['module.html']), 'exec-create-b')
    executions.configure_run(OWNER, project['id'], 'run-1',
        dict(max_parallel=max_parallel))
    return tasks, executions, project


def complete_request(cost=10, wait=1.0, repairs=0, output='f' * 64):
    return dict(output_sha256=output, cost_micros=cost, wait_seconds=wait,
        manual_repairs=repairs)


def fail_request(cost=1, wait=0.0, repairs=0, error='failed'):
    return dict(error=error, cost_micros=cost, wait_seconds=wait,
        manual_repairs=repairs)


def test_claim_respects_dependencies_and_parallel_limit(tmp_path):
    tasks, executions, project = setup(tmp_path, max_parallel=1)
    claimed = executions.claim(OWNER, project['id'], 'run-1', 'task-a',
        'exec-claim-a-1')
    assert claimed['task']['derived_status'] == 'running'
    assert claimed['attempt'] == 1
    with pytest.raises(ServiceError, match='production_task_not_ready'):
        executions.claim(OWNER, project['id'], 'run-1', 'task-b',
            'exec-claim-b-1')
    with pytest.raises(ServiceError, match='production_task_parallel_limit'):
        executions.claim(OWNER, project['id'], 'run-1', 'task-c',
            'exec-claim-c-1')
    executions.complete(OWNER, project['id'], 'run-1', 'task-a',
        complete_request(), 'exec-complete-a-1')
    claimed = executions.claim(OWNER, project['id'], 'run-1', 'task-c',
        'exec-claim-c-2')
    assert claimed['task']['derived_status'] == 'running'
    status = executions.run_status(OWNER, project['id'], 'run-1')
    assert 'task-a' in status['completed']
    assert 'task-b' in status['ready']


def test_failure_only_blocks_dependents_and_retry_unblocks(tmp_path):
    tasks, executions, project = setup(tmp_path, max_parallel=2)
    executions.claim(OWNER, project['id'], 'run-1', 'task-a', 'exec-claim-a-2')
    executions.claim(OWNER, project['id'], 'run-1', 'task-c', 'exec-claim-c-2')
    executions.fail(OWNER, project['id'], 'run-1', 'task-a',
        fail_request(error='broken animation'), 'exec-fail-a-1')
    status = executions.run_status(OWNER, project['id'], 'run-1')
    assert 'task-a' in status['failed']
    assert 'task-b' in status['blocked']
    assert 'task-c' in status['running']
    with pytest.raises(ServiceError, match='production_task_blocked'):
        executions.claim(OWNER, project['id'], 'run-1', 'task-b',
            'exec-claim-b-2')
    executions.complete(OWNER, project['id'], 'run-1', 'task-c',
        complete_request(), 'exec-complete-c-1')
    status = executions.run_status(OWNER, project['id'], 'run-1')
    assert 'task-b' in status['blocked']
    executions.retry(OWNER, project['id'], 'run-1', 'task-a', 'exec-retry-a-1')
    status = executions.run_status(OWNER, project['id'], 'run-1')
    assert 'task-a' in status['ready']
    assert 'task-b' in status['waiting']
    retried = executions.claim(OWNER, project['id'], 'run-1', 'task-a', 'exec-claim-a-3')
    executions.complete(OWNER, project['id'], 'run-1', 'task-a',
        dict(complete_request(), attempt_id=retried['attempt_id']), 'exec-complete-a-2')
    status = executions.run_status(OWNER, project['id'], 'run-1')
    assert 'task-b' in status['ready']


def test_cost_wait_manual_stats_and_idempotent_replay(tmp_path):
    tasks, executions, project = setup(tmp_path, max_parallel=2)
    claim = executions.claim(OWNER, project['id'], 'run-1', 'task-a',
        'exec-claim-a-4')
    assert executions.claim(OWNER, project['id'], 'run-1', 'task-a',
        'exec-claim-a-4') == claim
    executions.complete(OWNER, project['id'], 'run-1', 'task-a',
        complete_request(cost=100, wait=2.5, repairs=1), 'exec-complete-a-3')
    first = executions.claim(OWNER, project['id'], 'run-1', 'task-c', 'exec-claim-c-4')
    executions.fail(OWNER, project['id'], 'run-1', 'task-c',
        fail_request(cost=50, wait=1.0, error='bad text'), 'exec-fail-c-1')
    executions.retry(OWNER, project['id'], 'run-1', 'task-c', 'exec-retry-c-1')
    second = executions.claim(OWNER, project['id'], 'run-1', 'task-c', 'exec-claim-c-5')
    for method, body in [(executions.complete, complete_request()), (executions.fail, fail_request())]:
        with pytest.raises(ServiceError, match='production_task_stale_attempt'):
            method(OWNER, project['id'], 'run-1', 'task-c',
                dict(body, attempt_id=first['attempt_id']), 'expired-' + method.__name__)
    executions.complete(OWNER, project['id'], 'run-1', 'task-c',
        dict(complete_request(cost=25, wait=0.5, repairs=2), attempt_id=second['attempt_id']), 'exec-complete-c-2')
    status = executions.run_status(OWNER, project['id'], 'run-1')
    assert status['stats']['cost_micros'] == 175
    assert status['stats']['wait_seconds'] == pytest.approx(4.0)
    assert status['stats']['manual_repairs'] == 3
    assert status['stats']['failures'] == 1
    assert status['stats']['attempts'] == 3
    assert status['completed'] == ['task-a', 'task-c']
    with pytest.raises(ServiceError, match='production_task_idempotency_conflict'):
        executions.claim(OWNER, project['id'], 'run-1', 'task-b',
            'exec-claim-a-4')


def test_attempt_limit_and_invalid_cost(tmp_path):
    tasks, executions, project = setup(tmp_path, max_parallel=1)
    for attempt in range(3):
        claim = executions.claim(OWNER, project['id'], 'run-1', 'task-a',
            f'exec-claim-a-limit-{attempt}')
        executions.fail(OWNER, project['id'], 'run-1', 'task-a',
            dict(fail_request(), attempt_id=claim['attempt_id']), f'exec-fail-a-limit-{attempt}')
        if attempt < 2:
            executions.retry(OWNER, project['id'], 'run-1', 'task-a',
                f'exec-retry-a-limit-{attempt}')
    with pytest.raises(ServiceError, match='production_task_attempts_exhausted'):
        executions.retry(OWNER, project['id'], 'run-1', 'task-a',
            'exec-retry-a-limit-final')
    with pytest.raises(ServiceError, match='production_task_cost_invalid'):
        executions.complete(OWNER, project['id'], 'run-1', 'task-c',
            dict(complete_request(), cost_micros=-1), 'exec-complete-c-invalid')


def test_execution_http_routes(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='execution', script='write')).json()
        tasks = app.state.production_task_store
        tasks.create(OWNER, project['id'], envelope_request(task_id='task-a',
            role='performance', writable_files=['a.js']), 'exec-http-create-a')
        tasks.create(OWNER, project['id'], envelope_request(task_id='task-c',
            role='text', writable_files=['c.js']), 'exec-http-create-c')
        tasks.create(OWNER, project['id'], envelope_request(task_id='task-b',
            role='composition', dependencies=['task-a'],
            writable_files=['module.html']), 'exec-http-create-b')
        configured = client.put(
            f"/api/v1/projects/{project['id']}/production-task-runs/run-1",
            json=dict(max_parallel=2))
        assert configured.status_code == 200, configured.text
        claim = client.post(
            f"/api/v1/projects/{project['id']}/production-task-runs/run-1/tasks/"
            'task-a/claim', headers={'Idempotency-Key': 'exec-http-claim-a'})
        assert claim.status_code == 200, claim.text
        complete = client.post(
            f"/api/v1/projects/{project['id']}/production-task-runs/run-1/tasks/"
            'task-a/complete', json=complete_request(),
            headers={'Idempotency-Key': 'exec-http-complete-a'})
        assert complete.status_code == 200, complete.text
        status = client.get(
            f"/api/v1/projects/{project['id']}/production-task-runs/run-1")
        assert status.status_code == 200, status.text
        assert 'task-a' in status.json()['completed']


def test_collapse_cancels_unfinished_non_running_tasks_and_keeps_history(tmp_path):
    tasks, executions, project = setup(tmp_path, max_parallel=2)
    executions.claim(OWNER, project['id'], 'run-1', 'task-a', 'exec-collapse-claim-a')
    executions.complete(OWNER, project['id'], 'run-1', 'task-a',
        complete_request(), 'exec-collapse-complete-a')
    executions.claim(OWNER, project['id'], 'run-1', 'task-c', 'exec-collapse-claim-c')
    executions.fail(OWNER, project['id'], 'run-1', 'task-c',
        fail_request(error='not useful'), 'exec-collapse-fail-c')
    executions.claim(OWNER, project['id'], 'run-1', 'task-b', 'exec-collapse-claim-b')
    decision = executions.collapse(OWNER, project['id'], 'run-1',
        dict(reason='split has no benefit'), 'exec-collapse-1')
    assert decision['run']['mode'] == 'single_agent'
    assert decision['decision']['cancelled_task_ids'] == ['task-c']
    assert decision['decision']['running_task_ids'] == ['task-b']
    assert decision['decision']['completed_task_ids'] == ['task-a']
    assert decision['run']['cancelled'] == ['task-c']
    task_c = next(row for row in decision['run']['tasks'] if row['task_id'] == 'task-c')
    assert task_c['attempts'] == 1 and task_c['base_status'] == 'cancelled'
    with pytest.raises(ServiceError, match='production_task_single_agent_mode'):
        executions.claim(OWNER, project['id'], 'run-1', 'task-c',
            'exec-collapse-claim-c-2')
    with pytest.raises(ServiceError, match='production_task_single_agent_mode'):
        executions.retry(OWNER, project['id'], 'run-1', 'task-c',
            'exec-collapse-retry-c')
    finished = executions.complete(OWNER, project['id'], 'run-1', 'task-b',
        complete_request(), 'exec-collapse-complete-b')
    assert 'task-b' in finished['run']['completed']
    assert finished['run']['mode'] == 'single_agent'


def test_collapse_is_idempotent_and_rejects_repeat_or_invalid_request(tmp_path):
    tasks, executions, project = setup(tmp_path, max_parallel=2)
    first = executions.collapse(OWNER, project['id'], 'run-1',
        dict(reason='no measurable benefit'), 'exec-collapse-idem')
    replay = executions.collapse(OWNER, project['id'], 'run-1',
        dict(reason='no measurable benefit'), 'exec-collapse-idem')
    assert replay['decision'] == first['decision']
    with pytest.raises(ServiceError, match='production_task_already_single_agent'):
        executions.collapse(OWNER, project['id'], 'run-1',
            dict(reason='again'), 'exec-collapse-repeat')
    with pytest.raises(ServiceError, match='production_task_collapse_request_invalid'):
        executions.collapse(OWNER, project['id'], 'run-1',
            dict(reason='bad', extra=True), 'exec-collapse-invalid')


def test_collapse_http_route(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='collapse', script='write')).json()
        tasks = app.state.production_task_store
        tasks.create(OWNER, project['id'], envelope_request(task_id='task-a',
            role='performance', writable_files=['a.js']), 'exec-http-collapse-create-a')
        tasks.create(OWNER, project['id'], envelope_request(task_id='task-c',
            role='text', writable_files=['c.js']), 'exec-http-collapse-create-c')
        tasks.create(OWNER, project['id'], envelope_request(task_id='task-b',
            role='composition', dependencies=['task-a'],
            writable_files=['module.html']), 'exec-http-collapse-create-b')
        executions = app.state.production_task_execution_store
        executions.configure_run(OWNER, project['id'], 'run-1', dict(max_parallel=2))
        executions.claim(OWNER, project['id'], 'run-1', 'task-a', 'exec-http-collapse-claim-a')
        executions.complete(OWNER, project['id'], 'run-1', 'task-a',
            complete_request(), 'exec-http-collapse-complete-a')
        executions.claim(OWNER, project['id'], 'run-1', 'task-c', 'exec-http-collapse-claim-c')
        executions.fail(OWNER, project['id'], 'run-1', 'task-c',
            fail_request(), 'exec-http-collapse-fail-c')
        response = client.post(
            f"/api/v1/projects/{project['id']}/production-task-runs/run-1/collapse",
            json=dict(reason='split has no benefit'),
            headers={'Idempotency-Key': 'exec-http-collapse-1'})
        assert response.status_code == 200, response.text
        assert response.json()['run']['mode'] == 'single_agent'
        status = client.get(
            f"/api/v1/projects/{project['id']}/production-task-runs/run-1")
        assert status.status_code == 200
        assert status.json()['decision']['reason'] == 'split has no benefit'
