"""Only re-dispatch technical planning against the same confirmed recording and board."""
import time

import pytest

from agent_service.contracts import ExecutionBindingPins, ServiceError, digest
from agent_service.profiles.video_joint_plan_staged import VideoJointPlanTechnicalProfile
from agent_service.skill_tools import JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME, skill_tools_environment_revision
from test_joint_plan_api import start
from test_recording_first_api import recording_run
from test_staged_joint_plan_api import StagedGateway
from video_workbench.joint_plan_gateway import StagedJointPlanTechnicalGateway, require_technical_retry_route


def _current(run):
    response = run.client.get(f'/api/projects/{run.project["id"]}/joint-plan')
    assert response.status_code == 200, response.text
    return response.json()['operation']


def _retry(run, token):
    return run.client.post(f'/api/joint-plan-operations/{run.operation_id}/retry-technical',
                           json={'technical_retry_token': token})


def _technical_route(image, **changes):
    base = dict(profile='video.joint-plan-technical.v1', profile_revision='1', engine='pi',
                runtime_revision='runtime-v1', image_digest='sha256:' + image * 64)
    env = dict(name=JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME, tools=sorted(VideoJointPlanTechnicalProfile.required_tools),
               capabilities=[VideoJointPlanTechnicalProfile.output_schema],
               runtime_revision=base['runtime_revision'], image_digest=base['image_digest'])
    env['revision'] = skill_tools_environment_revision(env)
    pins = dict(**base, binding_id='technical', binding_revision='v1', contract_sha256='1'*64,
                bundle_name='technical', bundle_revision='v1', bundle_sha256='2'*64,
                tool_environment_name=env['name'], tool_environment_revision=env['revision'],
                tool_environment_sha256=digest(env), adapter_revision='v1', model_policy_revision='v1',
                model_policy_sha256='3'*64, acceptance_sha256='4'*64)
    pins.update(changes)
    pins['binding_revision'] = 'binding-' + ExecutionBindingPins.create(**pins).combination_sha256[:20]
    return dict(base, execution_binding=ExecutionBindingPins.create(**pins).model_dump())


@pytest.mark.parametrize('change', [
    dict(tool_environment_sha256='a'*64), dict(tool_environment_revision='other'),
    dict(model_policy_sha256='b'*64), dict(contract_sha256='c'*64), dict(adapter_revision='other'),
    dict(bundle_sha256='d'*64), dict(runtime_revision='other'), dict(binding_id='other'),
])
def test_technical_worker_replacement_rejects_changed_capabilities(change):
    with pytest.raises(ServiceError, match='joint_plan_staged_route_changed'):
        require_technical_retry_route(_technical_route('1'), _technical_route('2', **change))


@pytest.mark.parametrize('stale_result', [False, True])
def test_only_explicit_technical_retry_can_pin_new_worker(tmp_path, monkeypatch, stale_result):
    first, second = _technical_route('1'), _technical_route('2')
    route = first
    original = StagedGateway.binding
    monkeypatch.setattr(StagedGateway, 'binding',
        lambda self, deadline: route if self.step == 'technical' else original(self, deadline))
    with recording_run(tmp_path) as run:
        failed = _first_failure(run, monkeypatch)
        token = _current(run)['technical_retry_token']
        route = _technical_route('2', model_policy_sha256='e'*64)
        assert _retry(run, token).status_code == 409
        assert run.store.operation(run.operation_id) == failed
        route = second
        assert _retry(run, token).status_code == 202
        queued = run.store.operation(run.operation_id)
        dispatch = queued['staged']['technical_dispatch_id']
        attempt = queued['technical_retry_history'][-1]
        assert (attempt['route'], attempt['next_route'], attempt['next_dispatch_id']) == (first, second, dispatch)
        assert queued['staged']['binding'] == failed['staged']['binding']
        assert queued['staged']['recording_first'] == failed['staged']['recording_first']
        monkeypatch.setattr(run.technical, 'poll',
            lambda job_id: dict(job_id=job_id, state='completed', pins=first if stale_result else second))
        monkeypatch.setattr(run.technical, 'verify_binding',
            StagedJointPlanTechnicalGateway.verify_binding.__get__(run.technical), raising=False)
        monkeypatch.setattr(run.technical, '_pin_fields', StagedJointPlanTechnicalGateway._pin_fields, raising=False)
        run.workflow.tick()
        done = run.store.operation(run.operation_id)
        if stale_result:
            assert done['status'] == 'failed' and done['error'] == 'joint_plan_staged_route_changed'
            assert done['version_id'] is None
        else:
            assert done['status'] == 'completed'
        assert run.technical.inputs[dispatch] == run.technical.inputs[run.operation_id]
        assert run.independent.submits == 3 and run.technical.submits == 2 and len(run.speech.calls) == 1


def test_no_automatic_rebinding_after_preflight(tmp_path, monkeypatch):
    route = _technical_route('1')
    original = StagedGateway.binding
    monkeypatch.setattr(StagedGateway, 'binding',
        lambda self, deadline: route if self.step == 'technical' else original(self, deadline))
    with recording_run(tmp_path) as run:
        _confirmed_storyboard(run)
        route = _technical_route('2')
        run.workflow.tick()
        assert _current(run)['error'] == 'joint_plan_staged_route_changed'
        assert _retry(run, _current(run)['technical_retry_token']).status_code == 202
        route = _technical_route('3')
        run.workflow.tick()
        assert _current(run)['error'] == 'joint_plan_staged_route_changed'
        assert run.technical.submits == 0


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
