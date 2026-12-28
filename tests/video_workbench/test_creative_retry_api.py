"""Timed-out creative edits are retried as one explicit, fenced dispatch."""
from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import digest
from agent_service.profiles.video_joint_plan_staged_contract import make_creative_partial_result
from test_joint_plan_api import Gateway, start
from test_recording_first_api import RecordingSpeech, RecordingGateway, align
from test_staged_joint_plan_api import StagedGateway
from video_workbench.app import create_app


class RetryGateway(RecordingGateway):
    timeout = False

    def poll(self, job_id):
        if self.timeout:
            return dict(job_id=job_id, state='needs_input', error_code='creative_step_timed_out')
        return super().poll(job_id)

    def verify_binding(self, job, frozen):
        assert self.binding(None) == frozen

    def collect_partial(self, job, checksum, document):
        assert checksum == digest(document)
        prior = {s['step']: s['result'] for s in document['prior']}
        result = make_creative_partial_result(document['creative_input'], prior, document['step'], job['error_code'])
        return result, dict(job_id=job['job_id'], attempt_id=str(uuid4()),
                            manifest_sha256='a'*64, artifact_sha256=digest(result))


@pytest.fixture
def env(tmp_path):
    independent, speech = RetryGateway('creative'), RecordingSpeech()
    app = create_app(db_path=tmp_path/'retry.db', local_mode=True, background=False, motion_enabled=True,
        joint_plan_enabled=True, joint_plan_gateway=Gateway(), staged_joint_plan_enabled=True,
        staged_creative_gateway=StagedGateway('creative'), staged_technical_gateway=StagedGateway('technical'),
        staged_independent_enabled=True, staged_independent_gateway=independent, trusted_hosts={'testserver'},
        recording_first_enabled=True, recording_aligner=align, speech_client=speech)
    flow = app.state.joint_plan_workflow
    with TestClient(app, base_url='https://testserver', headers={'Origin':'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        initial = client.post('/api/projects', json=dict(title='Task queue', workflow_mode='manual',
            production_mode='motion', script='A task enters the queue. A worker accepts it.')).json()
        pid = initial['id']
        project = client.post(f'/api/projects/{pid}/workflow/confirm-brief',
                              json=dict(expected_revision=initial['revision'])).json()['project']
        oid = start(client, project).json()['id']
        base = '/api/v1/joint-plan-operations/' + oid
        flow.tick()
        original = flow.store.public_operation('local-developer', oid)['staged']['creative_steps'][0]
        body = dict(action='revise', expected_output_sha256=original['output_sha256'], notes=['Start with a story.'])
        assert client.post(base+'/creative-step/script', json=body).status_code == 200
        independent.timeout = True
        flow.tick()
        failed = flow.store.operation(oid)
        assert failed['status'] == 'needs_input' and failed['error'] == 'creative_step_timed_out'
        independent.timeout = False
        yield client, flow, independent, pid, oid, base, failed
        assert not speech.calls


@pytest.mark.parametrize('replacement', [False, True])
def test_retry_exact_edit_once(env, replacement):
    client, flow, gw, pid, oid, base, failed = env
    view = f'/api/v1/projects/{pid}/joint-plan'
    token = client.get(view).json()['operation']['creative_retry_token']
    before = flow.store.staged_input(failed)
    if replacement:
        draft = start(client, client.get('/api/projects/'+pid).json(), key='fallback').json()
        flow.tick()
        saved = flow.store.operation(draft['id'])['staged']
        assert saved['independent']['awaiting_step'] == 'script'
        assert client.post(base+'/retry-creative', json=dict(creative_retry_token=token)).status_code == 409
    request = client.get(base+'/creative-retry').json()
    if replacement:
        assert request['shelve_script_sha256'] == saved['independent']['steps']['script']['stage']['output_sha256']
        assert client.post(base+'/retry-creative', json=dict(request,shelve_script_sha256='b'*64)).status_code == 409
    calls = gw.submits
    response = client.post(base+'/retry-creative', json=request)
    assert response.status_code == 202, response.text
    queued = flow.store.operation(oid)
    assert queued['status'] == 'queued' and not queued['job_id'] and not queued['input_ref']
    assert queued['creative_retry_history'][0]['job_id'] == failed['job_id']
    assert queued['creative_retry_history'][0]['input_sha256'] == before[1]
    assert queued['staged']['independent']['jobs'] == failed['staged']['independent']['jobs']
    assert queued['staged']['recording_first'] == failed['staged']['recording_first']
    assert queued['staged']['independent']['dispatch_id'] != failed['staged']['independent']['dispatch_id']
    assert flow.store.staged_input(queued) == before
    assert client.post(base+'/retry-creative', json=request).status_code == 409
    assert client.get(view).json()['operation']['id'] == oid
    if replacement:
        archived = flow.store.operation(draft['id'])
        assert archived['staged'] == saved and archived['superseded_by'] == oid
    gw.lose_response = True
    flow.tick()
    gw.lose_response = False
    flow.tick()
    flow.tick()
    op = client.get(view).json()['operation']
    assert gw.submits == calls+1
    assert op['job_id'] != failed['job_id'] and op['staged']['awaiting_step'] == 'script'
    assert 'creative_retry_token' not in op and 'creative_partial' not in op['staged']


def test_expired_edit_retry_after_pending_script_confirmation_is_refused(env):
    client, flow, gw, pid, oid, base, failed = env
    draft = start(client, client.get('/api/projects/'+pid).json(), key='fallback').json()
    flow.tick()
    request = client.get(base+'/creative-retry').json()
    path = '/api/v1/joint-plan-operations/'+draft['id']+'/creative-step/script'
    assert client.post(path,json=dict(action='confirm',expected_output_sha256=request['shelve_script_sha256'])).is_success
    assert client.post(base+'/retry-creative',json=request).status_code == 409
    assert flow.store.operation(oid) == failed


def test_retry_rechecks_route_and_frozen_feedback(env,monkeypatch):
    client, flow, gw, pid, oid, base, failed = env
    request = client.get(base+'/creative-retry').json()
    with monkeypatch.context() as patch:
        patch.setattr(gw, 'binding', lambda _: {'different':True})
        assert client.post(base+'/retry-creative',json=request).status_code == 409
    changed = deepcopy(failed)
    changed['staged']['independent']['feedback']['notes'] = ['Different edit']
    with flow.store.store.transaction() as db:
        flow.store._write_op(db, changed)
    assert client.post(base+'/retry-creative',json=request).status_code == 409
    assert client.post(base+'/retry-creative',json=client.get(base+'/creative-retry').json()).status_code == 409
    assert gw.submits == 2


def test_failed_retry_keeps_both_records_on_capacity_error(env,monkeypatch):
    client, flow, gw, pid, oid, base, failed = env
    draft = start(client, client.get('/api/projects/'+pid).json(),key='fallback').json()
    flow.tick()
    before = flow.store.operation(draft['id'])
    request = client.get(base+'/creative-retry').json()
    monkeypatch.setattr('video_workbench.joint_plan_store.MAX_PROJECT_JSON_BYTES', 1)
    assert client.post(base+'/retry-creative',json=request).status_code == 413
    assert flow.store.operation(oid) == failed
    assert flow.store.operation(draft['id']) == before


def test_later_steps_resume_with_the_confirmed_script_and_audio(tmp_path, monkeypatch):
    from test_recording_first_api import recording_run
    # Use real application handoffs and the fixture's local synthesized WAV.
    monkeypatch.setattr('test_recording_first_api.RecordingGateway', RetryGateway)
    with recording_run(tmp_path) as run:
        def retry(step):
            run.independent.timeout = True
            run.workflow.tick()
            previous = run.store.operation(run.operation_id)
            assert previous['error'] == 'creative_step_timed_out'
            frozen = run.store.staged_input(previous)
            run.independent.timeout = False
            request = run.client.get(run.path + '/creative-retry').json()
            response = run.client.post(run.path + '/retry-creative', json=request)
            assert response.status_code == 202, response.text
            assert run.store.staged_input(run.store.operation(run.operation_id)) == frozen
            run.workflow.tick()
            assert run.staged()['awaiting_step'] == step

        assert run.action('revise_narration', notes=['Clarify the first sentence.']).is_success
        retry('narration')
        run.confirm('narration')
        assert run.action('start').is_success
        run.workflow.tick()
        run.workflow.tick()
        assert run.action('confirm_timeline').is_success
        before = run.recording()
        retry('storyboard')
        assert before == run.recording()
        assert len(run.speech.calls) == 1
