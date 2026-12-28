"""Recovery of the workbench's two durable Agent dispatchers."""
import sqlite3
import threading
import time
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from video_workbench.app import create_app
from video_workbench.joint_plan_workflow import JointPlanWorkflow
from video_workbench.service import Workflow


def make_loop(kind, store, gateway):
    loop = (JointPlanWorkflow(store, gateway, enabled=True) if kind == 'joint'
            else Workflow(store, gateway))
    loop.poll_seconds = .01
    return loop


@pytest.mark.parametrize('kind', ['joint', 'ordinary'])
@pytest.mark.parametrize('failure', ['scan', 'writeback'])
def test_temporary_database_error_does_not_strand_expired_job(kind, failure, caplog):
    done = threading.Event()
    store, gateway = Mock(), Mock()
    op = dict(id='op', status='queued', cancel_requested=False, job_id=None,
              submit_attempted=False, deadline_at=time.time() - 1, input_ref=None)
    store.operation.return_value = op
    locked = sqlite3.OperationalError('database is locked PRIVATE_USER_INPUT')
    if failure == 'scan':
        store.active_operations.side_effect = [locked, [op]]
    else:
        store.active_operations.return_value = [op]

    def write(operation_id, **fields):
        if failure == 'writeback' and store.update_operation.call_count <= 2:
            raise locked  # Both the first update and the error handler's update fail.
        if fields.get('status') == 'timed_out':
            done.set()

    store.update_operation.side_effect = write
    loop = make_loop(kind, store, gateway)
    loop.start()
    try:
        assert done.wait(3)
        assert loop.healthy()
        assert f'loop={loop.name} scope=tick error=OperationalError' in caplog.text
        assert 'PRIVATE_USER_INPUT' not in caplog.text
        gateway.submit.assert_not_called()
    finally:
        loop.stop()
    assert not loop.thread.is_alive()


@pytest.mark.parametrize('kind', ['joint', 'ordinary'])
def test_agent_queue_keeps_original_job_without_duplicate_submit(kind):
    store, gateway = Mock(), Mock()
    op = dict(id='op', status='submitting', cancel_requested=False, job_id='paid-job',
              submit_attempted=True, deadline_at=time.time() + 60)
    store.operation.return_value = op
    gateway.poll.side_effect = [{'state': 'queued'}, {'state': 'starting'}, {'state': 'running'}]
    loop = make_loop(kind, store, gateway)
    for expected in ('queued', 'submitting', 'running'):
        loop._step(op)
        op['status'] = store.update_operation.call_args.kwargs['status']
        assert op['status'] == expected
    assert gateway.poll.call_count == 3
    store.claim_submission.assert_not_called()
    gateway.submit.assert_not_called()


@pytest.mark.parametrize('kind', ['joint', 'ordinary'])
def test_live_work_is_not_stale_or_duplicated(kind):
    entered = threading.Event()
    release = threading.Event()
    loop = make_loop(kind, Mock(), Mock())

    def slow_tick():
        entered.set()
        release.wait(5)

    loop.tick = slow_tick
    loop.start()
    try:
        assert entered.wait(3)
        original = loop.thread
        loop.start()
        assert loop.thread is original and loop.healthy(readiness=True)
    finally:
        release.set()
        loop.stop()
    assert not loop.healthy()


def test_probes_detect_lost_loops_and_recover_after_restart(tmp_path):
    app = create_app(db_path=tmp_path / 'video.db', gateway=object(), joint_plan_gateway=object(),
                     joint_plan_enabled=False, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver') as client:
        for loop in (app.state.workflow, app.state.joint_plan_workflow):
            # Even when admission is disabled the joint dispatcher must drain old work.
            assert client.get('/readyz').json() == {'status': 'ready'}
            loop.stop()
            loop.stopping.clear()  # Unexpected death with a stale thread handle.
            assert client.get('/healthz').status_code == 503
            assert client.get('/readyz').status_code == 503
            loop.start()
            assert client.get('/healthz').json() == {'status': 'ok'}
            assert client.get('/readyz').status_code == 200


def test_stalled_queue_scan_recovers_readiness_without_restart(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / 'video.db', gateway=object(), trusted_hosts={'testserver'})
    loop = app.state.workflow
    loop.poll_seconds = .01
    blocked, recovered = threading.Event(), threading.Event()

    def scan():
        if loop.failures >= loop.failure_threshold:
            blocked.set()
        if not recovered.is_set():
            raise sqlite3.OperationalError('database is locked')
        return []

    monkeypatch.setattr(loop.store, 'active_operations', scan)
    with TestClient(app, base_url='https://testserver') as client:
        assert blocked.wait(3)
        original = loop.thread
        assert client.get('/readyz').status_code == 503
        assert client.get('/healthz').status_code == 200
        recovered.set()
        deadline = time.monotonic() + 3
        while loop.failures and time.monotonic() < deadline:
            time.sleep(.01)
        assert client.get('/readyz').status_code == 200
        assert loop.thread is original


@pytest.mark.parametrize('background,configured', [(False, True), (True, False)])
def test_probe_skips_intentionally_absent_dispatchers(tmp_path, background, configured):
    app = create_app(db_path=tmp_path / 'video.db', background=background, gateway=object(),
                     joint_plan_gateway=object() if configured else None, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver') as client:
        assert app.state.joint_plan_workflow.thread is None
        assert client.get('/healthz').status_code == client.get('/readyz').status_code == 200
