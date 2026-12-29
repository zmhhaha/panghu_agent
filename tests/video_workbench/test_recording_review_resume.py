"""A manual recording review may outlast the planning window."""
import time

import pytest

from test_recording_first_api import recording_run
from test_split_plan_editorial import Reviewer


def expire(run, *, consumed=False):
    with run.store.store.transaction() as db:
        op = run.store._op(db, run.operation_id)
        if consumed:
            op['staged']['independent']['jobs'] = 4
            op['narration_revision'] = dict(extra_job=True)
        op['deadline_at'] = time.time() - 2
        run.store._write_op(db, op)
    run.workflow.tick()
    assert run.store.operation(run.operation_id)['status'] == 'timed_out'


def test_recording_resume_start_then_confirm_does_not_resynthesize(tmp_path):
    with recording_run(tmp_path) as run:
        expire(run)
        assert run.staged()['recording_resume_available']
        assert run.action('start', expected_sha256='0'*64).status_code == 409
        assert run.action('sample', voices=['zm_yunjian', 'zf_xiaobei']).status_code == 409
        assert run.store.operation(run.operation_id)['status'] == 'timed_out'
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        expire(run)
        before = run.recording()
        assert run.action('confirm_timeline', await_visuals=True).status_code == 200
        assert run.staged()['awaiting_step'] == 'visual_planning'
        assert run.recording()['units'][0]['audio_sha256'] == before['units'][0]['audio_sha256']
        assert len(run.speech.calls) == 1


def test_one_targeted_post_recording_edit_preserves_board_and_rechecks_writing(tmp_path):
    reviewer = Reviewer(tmp_path)
    with recording_run(tmp_path, editorial_gateway=reviewer) as run:
        run.workflow.tick()
        run.confirm('narration')
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        expire(run, consumed=True)
        state = run.recording()
        assert run.staged()['recorded_revision_available']
        notes = ['Edit this line after listening.']
        assert run.action('revise_narration', notes=notes, segment_id='missing').status_code == 409
        assert run.action('revise_narration', notes=notes).status_code == 409
        assert run.store.operation(run.operation_id)['status'] == 'timed_out'
        segment = state['units'][0]['segment_id']
        for _ in range(2):
            response = run.action('revise_narration', notes=notes, segment_id=segment,
                                  expected_sha256=state['sha256'])
            assert response.status_code == 200, response.text
        current = run.store.operation(run.operation_id)
        assert current['status'] == 'queued' and current['deadline_at'] > time.time()
        assert current['staged']['independent']['jobs'] == 5
        assert run.store._creative_limit(current) == 6
        assert run.store.staged_input(current)[0]['feedback']['segment_id'] == segment
        assert 'script_review' not in current and current['recorded_revision']['extra_job']
        run.workflow.tick()
        run.workflow.tick()
        assert len(reviewer.documents) == 2
        run.confirm('narration')
        assert run.action('start').status_code == 200
        run.workflow.tick()
        assert run.action('revise_narration', notes=notes, segment_id=segment).status_code == 409
        assert run.action('confirm_timeline').status_code == 200
        run.workflow.tick()
        assert run.staged()['awaiting_step'] == 'storyboard'


@pytest.mark.parametrize('change', ['cancel', 'error', 'unconfirmed', 'replaced', 'disabled'])
def test_expired_recording_requires_latest_approved_manual_project(tmp_path, monkeypatch, change):
    with recording_run(tmp_path) as run:
        expire(run)
        with run.store.store.transaction() as db:
            op = run.store._op(db, run.operation_id)
            if change == 'cancel':
                op['cancel_requested'] = True
            elif change == 'error':
                op['error'] = 'joint_plan_result_after_deadline'
            elif change == 'unconfirmed':
                db.execute("""UPDATE projects SET document=json_set(document, '$.workflow_brief_confirmed',
                    json('false')) WHERE id=?""", (run.project['id'],))
            elif change == 'replaced':
                monkeypatch.setattr(run.store, '_latest_operation', lambda *_: {'id': 'newer'})
            else:
                monkeypatch.setattr(run.store, 'recording_first_enabled', False)
            run.store._write_op(db, op)
        assert 'recording_resume_available' not in run.staged()
        assert run.action('start').status_code == 409
        assert run.store.operation(run.operation_id) == op
        assert not run.speech.calls
