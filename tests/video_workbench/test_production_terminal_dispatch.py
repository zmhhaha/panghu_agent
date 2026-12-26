"""Recovery of a pending local guard rejection must never create a second author job."""
from copy import deepcopy
import time

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import production_terminal_module_retry as terminal
from video_workbench.production_terminal_dispatch import HISTORY, inspect
from test_production_film_runs import OWNER, children, env
from test_production_module_preparation_resume import journal, snapshot
from test_production_terminal_module_retry import failed, retry


def blocked(env, monkeypatch):
    source, original, _ = failed(env, monkeypatch)
    retry(env, source)
    env.runs.tick()
    child = children(env, 'film_module_operations')[-1]
    assert child['id'] != original['id'] and not child['submit_attempted']
    # A failure from the final guard rolls back the prepared input.
    with monkeypatch.context() as patch:
        def deny(*args, **kwargs):
            assert kwargs['document'] and kwargs['operation_id'] == child['id']
            raise ServiceError(terminal.ERROR, 409)
        patch.setattr(terminal, 'guard_child', deny)
        with pytest.raises(ServiceError, match=terminal.ERROR):
            env.creation.prepare_module(child['id'], env.adapter)
    child.update(status='failed', error=terminal.ERROR, stop_proven=True, finished_at=time.time())
    with env.store.transaction() as db:
        env.creation._write(db, child)
    env.runs.tick()
    run = journal(env, source['id'])
    assert run['error'] == terminal.ERROR and run['status'] == 'failed'
    return run, child


def test_dispatch_recovery_keeps_one_grant_and_runs_final_guard(env, monkeypatch):
    source, child = blocked(env, monkeypatch)
    before = snapshot(env)
    plan = env.runs.module_retry_preflight(OWNER, source['id'])
    assert plan['eligible'], plan.get('reason')
    assert plan['submissions'] == plan['new_scene_modules'] == 0
    assert plan['resumed_operation_id'] == child['id'] and plan['prefix_count'] == 2
    assert snapshot(env) == before
    result = retry(env, source, 'restore-dispatch')
    assert retry(env, source, 'restore-dispatch') == result
    fresh = journal(env, source['id'])
    assert fresh['module_retries'] == source['module_retries']
    assert fresh['items'][:2] == source['items'][:2]
    assert fresh[HISTORY][0]['previous_operation_sha256'] == digest(child)
    assert len(children(env, 'film_module_operations')) == 4
    op = env.creation.operation('module', child['id'], OWNER)
    assert op['status'] == 'queued' and not op['stop_proven']
    assert op['document'] == child['document'] and op['request_key'] == child['request_key']
    assert op['deadline_at'] - fresh[HISTORY][0]['resumed_at'] == pytest.approx(
        child['deadline_at'] - child['finished_at'], abs=1e-5)
    with env.store.transaction() as db:
        terminal.verify(env.runs, db, fresh)
    env.runs.tick()
    assert len(children(env, 'film_module_operations')) == 4
    prepared = env.creation.prepare_module(child['id'], env.adapter)
    assert prepared['input_sha256'] and terminal.core(prepared['document']) == child['document']['core_task']
    assert journal(env, source['id'])['status'] == 'running'
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        env.runs.retry_module(OWNER, source['id'], fresh[HISTORY][0]['expected_revision'] + 1, 'restore-dispatch')


def test_dispatch_recovery_rejects_changed_or_already_submitted_operations(env, monkeypatch):
    source, child = blocked(env, monkeypatch)
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, source['project_id'])
        for changed in (dict(job_id='unconfirmed'), dict(input_ref={}), dict(input_sha256='a'*64),
                        dict(submit_attempted=True), dict(stop_proven=False), dict(cancel_requested=True),
                        dict(version_id='published'), dict(resource_submit_attempted=True),
                        dict(error='other'), dict(deadline_at=child['deadline_at'] + 300)):
            env.creation._write(db, dict(child, **changed))
            with pytest.raises(ServiceError):
                inspect(env.runs, db, source, project)
        modified = deepcopy(child)
        modified['document']['core_task']['scene']['instruction'] += ' changed'
        env.creation._write(db, modified)
        with pytest.raises(ServiceError):
            inspect(env.runs, db, source, project)
        env.creation._write(db, child)
    retry(env, source, 'restore-once')
    replay = env.creation.operation('module', child['id'], OWNER)
    replay.update(status='failed', error=terminal.ERROR, stop_proven=True, finished_at=time.time())
    with env.store.transaction() as db:
        env.creation._write(db, replay)
    env.runs.tick()
    assert not env.runs.module_retry_preflight(OWNER, source['id'])['eligible']
    with pytest.raises(ServiceError):
        retry(env, source, 'restore-twice')
