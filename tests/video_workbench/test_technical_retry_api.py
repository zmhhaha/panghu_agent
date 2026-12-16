"""Only re-dispatch technical planning against the same confirmed recording and board."""
import time

import pytest

from agent_service.contracts import digest
from test_joint_plan_api import start
from test_recording_first_api import recording_run


def _current(run):
    response = run.client.get(f'/api/projects/{run.project["id"]}/joint-plan')
    assert response.status_code == 200, response.text
    return response.json()['operation']


def _retry(run, token):
    return run.client.post(f'/api/joint-plan-operations/{run.operation_id}/retry-technical',
                           json={'technical_retry_token': token})


def _fail_attempt(run, monkeypatch, status):
    with monkeypatch.context() as patch:
        patch.setattr(run.technical, 'poll', lambda job_id: dict(job_id=job_id, state=status))
        run.workflow.tick()
    op = run.store.operation(run.operation_id)
    assert op['status'] == status and op['staged']['phase'] == 'technical'
    assert op['job_id'] and op['version_id'] is None
    return op


def _confirmed_storyboard(run):
    assert run.action('start').status_code == 200
    run.workflow.tick()
    run.workflow.tick()
    assert run.action('confirm_timeline').status_code == 200
    run.workflow.tick()
    run.confirm('storyboard')
    assert not _current(run).get('technical_retry_token')


def _first_failure(run, monkeypatch, status='failed'):
    _confirmed_storyboard(run)
    failed = _fail_attempt(run, monkeypatch, status)
    assert 'technical_dispatch_id' not in failed['staged']
    assert list(run.technical.inputs) == [run.operation_id]
    assert run.independent.submits == 3 and len(run.speech.calls) == 1
    return failed


def test_deadline_elapsed_before_initial_technical_dispatch(tmp_path):
    with recording_run(tmp_path) as run:
        _confirmed_storyboard(run)
        with run.store.store.transaction() as db:
            queued = run.store._op(db, run.operation_id)
            queued['deadline_at'] = time.time() - 1
            run.store._write_op(db, queued)
        run.workflow.tick()
        expired = _current(run)
        assert expired['status'] == 'timed_out' and run.technical.submits == 0
        response = _retry(run, expired['technical_retry_token'])
        assert response.status_code == 202, response.text
        retry = run.store.operation(run.operation_id)
        assert retry['deadline_at'] - retry['retry_started_at'] == 3600
        run.workflow.tick()
        assert run.store.operation(run.operation_id)['status'] == 'completed'
        assert run.technical.submits == 1 and run.independent.submits == 3
        assert len(run.speech.calls) == 1


def test_changed_candidate_audio_invalidates_previously_offered_retry(tmp_path, monkeypatch):
    with recording_run(tmp_path) as run:
        failed = _first_failure(run, monkeypatch)
        token = _current(run)['technical_retry_token']
        with run.store.store.transaction() as db:
            db.execute("UPDATE candidate_recordings SET wav=? WHERE operation_id=? AND kind='official'",
                       (b'changed', run.operation_id))
        assert _retry(run, token).status_code == 409
        assert run.store.operation(run.operation_id) == failed
        assert run.technical.submits == 1


@pytest.mark.parametrize('terminal', ['failed', 'timed_out'])
def test_retry_technical_dispatched_once_preserves_all_confirmed_inputs(tmp_path, monkeypatch, terminal):
    with recording_run(tmp_path) as run:
        before = _first_failure(run, monkeypatch, terminal)
        first = _current(run)
        assert first['id'] == run.operation_id and first['status'] == terminal
        token = first['technical_retry_token']
        assert token and _current(run)['technical_retry_token'] == token
        assert _retry(run, '0' * 64).status_code == 409
        lower = time.time()
        response = run.client.post(f'/api/v1/joint-plan-operations/{run.operation_id}/retry-technical',
                                   json={'technical_retry_token': token})
        assert response.status_code == 202, response.text
        accepted = response.json()
        assert accepted['id'] == run.operation_id and accepted['status'] == 'queued'
        assert lower - 1 <= accepted['retry_started_at'] <= time.time()
        assert not accepted.get('technical_retry_token')
        assert _retry(run, token).status_code == 409
        queued = run.store.operation(run.operation_id)
        assert queued['job_id'] is None and not queued['submit_attempted'] and queued['error'] is None
        dispatch = queued['staged']['technical_dispatch_id']
        assert dispatch and dispatch != run.operation_id
        assert queued['technical_retry_history'][-1]['job_id'] == before['job_id']
        # A late callback from the original technical job cannot overwrite this attempt.
        assert run.store.update_operation(run.operation_id, expected_stage='technical',
            expected_dispatch_id=run.operation_id, status='failed', error='agent_failed') == queued
        assert run.store.claim_submission(run.operation_id, expected_stage='technical',
            expected_dispatch_id=run.operation_id) is None
        assert queued['staged']['phase'] == 'technical'
        assert queued['staged']['independent']['steps'] == before['staged']['independent']['steps']
        for key in ('creative_input_sha256', 'creative_result_sha256', 'creative_result',
                    'recording_first', 'recording_timeline', 'technical_input_sha256'):
            assert queued['staged'][key] == before['staged'][key]
        assert _current(run)['retry_started_at'] == accepted['retry_started_at']
        run.workflow.tick()
        done = run.store.operation(run.operation_id)
        assert done['status'] == 'completed' and done['version_id'], done['error']
        assert run.technical.submits == 2 and list(run.technical.inputs) == [run.operation_id, dispatch]
        assert run.technical.inputs[dispatch] == run.technical.inputs[run.operation_id]
        assert digest(run.technical.inputs[dispatch]) == before['staged']['technical_input_sha256']
        assert run.independent.submits == 3 and len(run.speech.calls) == 1
        assert run.recording()['alignment_calls'] == 1
        assert not _current(run).get('technical_retry_token')


def test_old_retry_token_cannot_restart_a_later_failure(tmp_path, monkeypatch):
    with recording_run(tmp_path) as run:
        _first_failure(run, monkeypatch)
        first = _current(run)['technical_retry_token']
        assert _retry(run, first).status_code == 202
        second_failure = _fail_attempt(run, monkeypatch, 'failed')
        second = _current(run)['technical_retry_token']
        assert second and second != first
        assert _retry(run, first).status_code == 409
        assert run.store.operation(run.operation_id) == second_failure
        assert run.technical.submits == 2


@pytest.mark.parametrize('change', ['edited_brief', 'newer_operation'])
def test_technical_retry_rechecks_project_and_latest_operation(tmp_path, monkeypatch, change):
    with recording_run(tmp_path) as run:
        _first_failure(run, monkeypatch)
        token = _current(run)['technical_retry_token']
        path = f'/api/projects/{run.project["id"]}'
        current = run.client.get(path).json()
        if change == 'edited_brief':
            edited = run.client.patch(path + '/workflow/brief', json=dict(
                expected_revision=current['revision'], script=current['script'] + ' Another task arrives.',
                style=current.get('style', '')))
            assert edited.status_code == 200, edited.text
        else:
            new = start(run.client, current, key='another-planning-request')
            assert new.status_code == 202 and new.json()['id'] != run.operation_id, new.text
        assert not _current(run).get('technical_retry_token')
        assert _retry(run, token).status_code == 409
        assert run.store.operation(run.operation_id)['status'] == 'failed'
        assert run.technical.submits == 1
