"""M4 regressions for parallel file isolation, retry scope and prefab reuse."""
import pytest

from agent_service.contracts import ServiceError
from test_production_task_execution import (complete_request, fail_request,
    setup as execution_setup)
from test_production_tasks import OWNER, request as envelope_request
from test_production_prefabs import node, prefab_request, setup as prefab_setup
from test_production_engine_comparisons import (no_benefit_request,
    request as engine_request, setup as engine_setup)


def test_parallel_tasks_cannot_claim_a_shared_writable_file(tmp_path):
    tasks, executions, project = execution_setup(tmp_path, max_parallel=2)
    tasks.create(OWNER, project['id'], envelope_request(task_id='task-d',
        role='text', writable_files=['a.js']), 'm4-file-create-d')
    executions.claim(OWNER, project['id'], 'run-1', 'task-a', 'm4-file-claim-a')
    with pytest.raises(ServiceError) as raised:
        executions.claim(OWNER, project['id'], 'run-1', 'task-d', 'm4-file-claim-d')
    assert raised.value.code == 'production_task_file_conflict'
    assert raised.value.details['task_ids'] == ['task-a']
    executions.complete(OWNER, project['id'], 'run-1', 'task-a',
        complete_request(), 'm4-file-complete-a')
    claimed = executions.claim(OWNER, project['id'], 'run-1', 'task-d',
        'm4-file-claim-d')
    assert claimed['task']['derived_status'] == 'running'


def test_failed_task_retry_only_retries_that_node(tmp_path):
    tasks, executions, project = execution_setup(tmp_path, max_parallel=2)
    executions.claim(OWNER, project['id'], 'run-1', 'task-a', 'm4-retry-claim-a')
    executions.claim(OWNER, project['id'], 'run-1', 'task-c', 'm4-retry-claim-c')
    executions.fail(OWNER, project['id'], 'run-1', 'task-a',
        fail_request(error='broken animation'), 'm4-retry-fail-a')
    status = executions.run_status(OWNER, project['id'], 'run-1')
    task_c = next(row for row in status['tasks'] if row['task_id'] == 'task-c')
    assert task_c['attempts'] == 1 and task_c['derived_status'] == 'running'
    executions.retry(OWNER, project['id'], 'run-1', 'task-a', 'm4-retry-retry-a')
    status = executions.run_status(OWNER, project['id'], 'run-1')
    task_a = next(row for row in status['tasks'] if row['task_id'] == 'task-a')
    task_c = next(row for row in status['tasks'] if row['task_id'] == 'task-c')
    assert task_a['derived_status'] == 'ready' and task_a['attempts'] == 1
    assert task_c['derived_status'] == 'running' and task_c['attempts'] == 1
    assert 'task-b' in status['waiting']


def test_copy_change_reuses_3d_prefab_and_camera_change_only_recomposes(tmp_path):
    prefabs, project = prefab_setup(tmp_path)
    camera = {'position': [0, 0, 5], 'target': [0, 0, 0]}
    three = node(key='three-object', placement={'scene_id': 'scene-3',
        'start_frame': 0, 'camera': camera})
    recorded = prefabs.record(OWNER, project['id'], prefab_request(three),
        'm4-prefab-three')
    prefab_id, cache_key = recorded['prefab']['id'], recorded['prefab']['cache_key']
    assert recorded['composition']['placement']['camera'] == camera
    prefabs.record(OWNER, project['id'], prefab_request(node(key='copy',
        inputs={'instruction': 'copy A'}, placement={'scene_id': 'scene-3',
            'start_frame': 0})), 'm4-prefab-text-a')
    prefabs.record(OWNER, project['id'], prefab_request(node(key='copy',
        inputs={'instruction': 'copy B'}, placement={'scene_id': 'scene-3',
            'start_frame': 0})), 'm4-prefab-text-b')
    assert prefabs.get(OWNER, prefab_id)['cache_key'] == cache_key
    assert len([row for row in prefabs.list(OWNER, project['id'])
        if row['content_definition']['id'] == 'three-object']) == 1
    new_camera = {'position': [1, 0, 5], 'target': [0, 0, 0]}
    composed = prefabs.compose(OWNER, project['id'], prefab_id,
        dict(placement={'scene_id': 'scene-3', 'start_frame': 0,
            'camera': new_camera}), 'm4-prefab-compose')
    assert composed['prefab_id'] == prefab_id
    assert composed['cache_key'] == cache_key
    assert composed['placement']['camera'] == new_camera
    assert len(prefabs.compositions(OWNER, project['id'], prefab_id)) == 2
    assert len(prefabs.list(OWNER, project['id'])) == 3


def test_no_benefit_combination_is_not_promoted(tmp_path):
    comparisons, project = engine_setup(tmp_path)
    with pytest.raises(ServiceError, match='production_engine_comparison_no_benefit'):
        comparisons.create(OWNER, project['id'], no_benefit_request('prefer_combined'),
            'm4-no-benefit-combination')
    kept = comparisons.create(OWNER, project['id'], no_benefit_request(),
        'm4-keep-single')
    assert kept['decision'] == 'keep_single' and kept['benefit'] is False
    preferred = comparisons.create(OWNER, project['id'],
        engine_request('prefer_combined'), 'm4-benefit-combination')
    assert preferred['decision'] == 'prefer_combined' and preferred['benefit'] is True
