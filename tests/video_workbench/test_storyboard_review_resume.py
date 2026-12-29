"""Only an explicit fresh receipt can resume an expired storyboard on its verified clock."""
import time

import pytest

from test_recording_first_api import recording_run


def _expire(run):
    assert run.action('start').status_code == 200
    run.workflow.tick()
    run.workflow.tick()
    assert run.action('confirm_timeline').status_code == 200
    run.workflow.tick()
    with run.store.store.transaction() as db:
        op = run.store._op(db, run.operation_id)
        op['deadline_at'] = time.time() - 2
        run.store._write_op(db, op)
    run.workflow.tick()
    assert run.store.operation(run.operation_id)['status'] == 'timed_out'
    return op['staged']['independent']['steps']['storyboard']['stage']['output_sha256']


def _current(run):
    return run.client.get(f'/api/projects/{run.project["id"]}/joint-plan').json()['operation']


def _review(run, sha, **extra):
    return run.client.post(run.path + '/creative-step/storyboard',
        json=dict({'action': 'confirm', 'expected_output_sha256': sha}, **extra))


def test_expired_board_requires_explicit_exact_confirmation_and_only_advances_once(tmp_path):
    with recording_run(tmp_path) as run:
        sha = _expire(run)
        current = _current(run)
        assert current['staged']['storyboard_resume_available']
        assert current['staged']['awaiting_step'] == 'storyboard'
        assert not run.technical.inputs
        assert _review(run, 'f' * 64).status_code == 409
        assert _review(run, sha, action='revise', notes=['change the ending']).status_code == 409
        assert _current(run)['status'] == 'timed_out'
        accepted = _review(run, sha)
        assert accepted.status_code == 200, accepted.text
        first = run.store.operation(run.operation_id)
        assert first['staged']['phase'] == 'technical' and first['deadline_at'] > time.time()
        assert first['storyboard_review_resumed']['output_sha256'] == sha
        assert _review(run, sha).status_code == 200
        assert run.store.operation(run.operation_id) == first
        run.workflow.tick()
        assert list(run.technical.inputs) == [run.operation_id]
        assert run.independent.submits == 3 and len(run.speech.calls) == 1


@pytest.mark.parametrize('change', ['cancel', 'version', 'audio', 'board', 'binding', 'latest', 'wrong-error'])
def test_expired_board_rechecks_source_even_after_exposing_button(tmp_path, change):
    with recording_run(tmp_path) as run:
        sha = _expire(run)
        assert _current(run)['staged']['storyboard_resume_available']
        with run.store.store.transaction() as db:
            op = run.store._op(db, run.operation_id)
            if change == 'cancel':
                op['cancel_requested'] = True
            elif change == 'version':
                op['version_id'] = 'another'
            elif change == 'audio':
                op['staged']['recording_first']['timeline_sha256'] = 'b' * 64
            elif change == 'board':
                op['staged']['independent']['steps']['storyboard']['stage']['result']['shots'].pop()
            elif change == 'binding':
                op['input_binding_sha256'] = 'b' * 64
            elif change == 'latest':
                db.execute("""INSERT INTO joint_plan_operations
                    SELECT 'newer',owner,project_id,'newer',request_hash,json_set(document, '$.id', 'newer')
                    FROM joint_plan_operations WHERE id=?""", (run.operation_id,))
            else:
                op['error'] = 'submission_unconfirmed'
            run.store._write_op(db, op)
        assert _review(run, sha).status_code == 409
        assert not run.technical.inputs
