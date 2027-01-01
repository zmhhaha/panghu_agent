"""Manual narration has two independent gates: editorial approval and actual spoken input."""
import time

import pytest

from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_result
from test_joint_plan_api import start
from test_recording_first_api import RecordingGateway, recording_run
from test_split_plan_editorial import Reviewer
from video_workbench import candidate_recording, gpu_speech


class Overlong(RecordingGateway):
    characters = 235

    def collect(self, job_id, sha, step_input):
        value = super().collect(job_id, sha, step_input)
        if step_input['step'] == 'narration' and 'feedback' not in step_input:
            narration = value['stage']['result']
            narration['segments'][0].update(narration='甲'*self.characters+'638次', pronunciation={'638次': '六百三十八次'})
            return make_creative_step_result(step_input, narration)
        return value


@pytest.fixture
def gpu(monkeypatch):
    monkeypatch.setattr(gpu_speech, 'configured', lambda: True)
    monkeypatch.setattr(gpu_speech, 'exchange', lambda **kw: pytest.fail('no audio in writing'))
    monkeypatch.setattr('test_recording_first_api.RecordingGateway', Overlong)


@pytest.mark.parametrize('expired', [False, True])
def test_approved_overflow_repair_and_rereview(gpu, tmp_path, expired):
    reviewer = Reviewer(tmp_path)
    with recording_run(tmp_path, editorial_gateway=reviewer, recording_model=gpu_speech.MODEL,
                       instruction='Keep the joke.') as run:
        url = '/api/v1/projects/'+run.project['id']+'/joint-plan'
        def view():
            return run.client.get(url).json()
        def op():
            return run.store.operation(run.operation_id)
        first = op()
        guidance = candidate_recording.writing_guidance(run.recording())
        assert '240' in guidance and '留给画面' not in guidance
        assert all(guidance in doc['creative_input']['planning_input']['instruction']
                   for doc in run.independent.inputs.values())
        assert view()['instruction'] == 'Keep the joke.'
        assert view()['recording_models'][-1] == dict(model=gpu_speech.MODEL,voice='Serena',limit=240,warning_threshold=160)
        run.workflow.tick()
        script, narration = run.staged()['creative_steps']
        assert op()['script_review']['status'] == 'approved'
        assert run.staged()['narration_preflight']['segments'] == [
            dict(segment_id='task', spoken_length=241, error='candidate_gpu_text_too_long', warning=None)]
        assert run.staged()['narration_repair_available']
        endpoint = run.path+'/creative-step/narration'
        decision = dict(expected_output_sha256=narration['output_sha256'])
        refused = run.client.post(endpoint, json=dict(decision, action='confirm'))
        assert refused.status_code == 422 and 'candidate_gpu_text_too_long' in refused.text
        assert run.recording()['units'] == []
        # Reproduce an already spent script revision slot, including an expired review.
        with run.store.store.transaction() as db:
            saved = run.store._op(db, run.operation_id)
            saved['staged']['independent']['jobs'] = 3
            if expired:
                saved['deadline_at'] = time.time()-10
            run.store._write_op(db, saved)
        if expired:
            run.workflow.tick()
            assert op()['status'] == 'timed_out'
            assert view()['operation']['staged']['awaiting_step'] == 'narration'
        edit = dict(decision, action='revise',notes=['Keep the original joke.'])
        bad = run.client.post(endpoint,json=dict(edit,expected_output_sha256='0'*64))
        assert bad.status_code == 409 and not op().get('narration_repairs')
        for _ in range(2):
            response = run.client.post(endpoint,json=edit)
            assert response.status_code == 200, response.text
        changed = op()
        assert changed['status']=='queued' and 'script_review' not in changed
        assert changed['script_review_history'][-1]['status']=='approved'
        assert len(changed['narration_repairs']) == 1 and changed['deadline_at'] > time.time()+3500
        assert changed['document'] == first['document']
        assert changed['staged']['creative_input_sha256'] == first['staged']['creative_input_sha256']
        assert run.store._creative_limit(changed) == 5
        assert changed['staged']['independent']['jobs']==4
        doc = run.store.staged_input(changed)[0]
        assert doc['feedback']['previous_result'] == narration['result']
        assert doc['feedback']['notes'][0] == edit['notes'][0]
        assert doc['feedback']['notes'][1].startswith(candidate_recording.GPU_INPUT_LIMITS)
        assert '241' in doc['feedback']['notes'][1] and '240' in doc['feedback']['notes'][1]
        run.workflow.tick()
        assert 'awaiting_step' not in run.staged()
        assert run.staged()['narration_preflight']['status']=='ready'
        assert run.staged()['creative_steps'][0] == script
        assert run.independent.submits == 3
        run.workflow.tick()
        assert len(reviewer.documents)==2 and op()['script_review']['status']=='approved'
        run.confirm('narration')
        assert run.recording()['status']=='ready' and run.recording()['calls']==0
        assert run.recording()['model']==gpu_speech.MODEL and not run.speech.calls


def test_full_instruction_and_legacy_provider(gpu, tmp_path):
    source='x'*2000
    with recording_run(tmp_path, editorial_gateway=Reviewer(tmp_path), recording_model=gpu_speech.MODEL,
                       instruction=source, use_wikiskill=False) as run:
        op = run.store.operation(run.operation_id)
        assert op['document']['instruction'] == source
        assert candidate_recording.writing_guidance(run.recording()) in op['document']['brief']['goal']
        url = '/api/projects/'+run.project['id']
        assert run.client.get(url+'/joint-plan').json()['brief']['goal'] == ''
        assert run.client.post(run.path+'/cancel').is_success
        run.workflow.tick()
        project=run.client.get(url).json()
        bad = start(run.client, project, key='unknown-model', recording_model='made-up')
        assert bad.status_code == 409 and 'candidate_speech_unavailable' in bad.text
        response = start(run.client, project, key='kokoro-explicit', recording_model='kokoro-rk3588')
        assert response.status_code == 202, response.text
        other=run.store.operation(response.json()['id'])
        assert 'Qwen3-TTS' not in other['document']['instruction']
        assert other['staged']['recording_first']['model']=='kokoro-rk3588'
        assert (other['staged']['binding']['whole_film_direction']
                == op['staged']['binding']['whole_film_direction'])


def test_switch_to_gpu_from_recording_before_any_synthesis(gpu, tmp_path):
    with recording_run(tmp_path) as run:
        assert run.recording()['model']=='kokoro-rk3588'
        assert run.recording()['status']=='ready'
        assert run.recording()['units'][0]['spoken_length'] == 241
        request = dict(notes=['Correct the overlong narration.'], model=gpu_speech.MODEL, voice='Serena')
        refused = run.action('revise_narration', **dict(request, voice='invalid'))
        assert refused.status_code == 422
        assert run.recording()['model']=='kokoro-rk3588'
        response = run.action('revise_narration', **request)
        assert response.status_code == 200, response.text
        doc = run.store.staged_input(run.store.operation(run.operation_id))[0]
        assert '241' in doc['feedback']['notes'][-1]
        assert doc['feedback']['notes'][-1].startswith(candidate_recording.GPU_INPUT_LIMITS)
        assert run.recording()['voice']=='Serena'
        run.workflow.tick()
        assert run.staged()['narration_preflight']['status']=='ready'
        run.confirm('narration')
        state = run.recording()
        assert state['model']==gpu_speech.MODEL and state['calls']==0
        assert state['status']=='ready' and not run.speech.calls


@pytest.mark.parametrize('length, expired', [(161, False), (213, True), (240, True)])
def test_long_text_warns_and_can_be_confirmed_without_rewriting(gpu, tmp_path, monkeypatch, length, expired):
    monkeypatch.setattr(Overlong, 'characters', length-6)
    with recording_run(tmp_path, editorial_gateway=Reviewer(tmp_path), recording_model=gpu_speech.MODEL) as run:
        run.workflow.tick()
        original = run.store.operation(run.operation_id)
        if expired:
            with run.store.store.transaction() as db:
                saved = run.store._op(db, run.operation_id)
                saved['deadline_at'] = time.time()-10
                run.store._write_op(db, saved)
            run.workflow.tick()
        draft = run.staged()
        assert draft['awaiting_step'] == 'narration'
        assert bool(draft.get('narration_resume_available')) == expired
        assert 'narration_repair_available' not in draft
        assert draft['narration_preflight']['status'] == 'ready'
        assert draft['narration_preflight']['segments'][0]['warning'] == 'candidate_gpu_text_long'
        assert run.recording()['providers'][-1]['limit'] == 240
        assert run.recording()['units'] == []
        assert run.client.post(run.path+'/creative-step/narration', json=dict(
            action='confirm', expected_output_sha256='0'*64)).status_code == 409
        run.confirm('narration')
        current = run.store.operation(run.operation_id)
        assert current['status'] == 'running' and current['error'] is None
        assert current['script_review'] == original['script_review'] and 'narration_repairs' not in current
        assert current['staged']['independent']['jobs'] == original['staged']['independent']['jobs']
        assert run.recording()['units'][0]['spoken_length'] == length
        assert run.recording()['status'] == 'ready' and run.recording()['calls'] == 0


@pytest.mark.parametrize('length, flag', [(213, 'narration_resume_available'), (241, 'narration_repair_available')])
@pytest.mark.parametrize('change', ['new_brief', 'unconfirmed', 'disabled'])
def test_expired_review_actions_require_current_project(gpu, tmp_path, monkeypatch, length, flag, change):
    monkeypatch.setattr(Overlong, 'characters', length-6)
    with recording_run(tmp_path, editorial_gateway=Reviewer(tmp_path), recording_model=gpu_speech.MODEL) as run:
        run.workflow.tick()
        with run.store.store.transaction() as db:
            saved = run.store._op(db, run.operation_id)
            saved['deadline_at'] = time.time()-10
            run.store._write_op(db, saved)
        run.workflow.tick()
        url = '/api/v1/projects/'+run.project['id']+'/joint-plan'
        original = run.client.get(url).json()['operation']['staged']
        assert original[flag] and run.staged()[flag]
        if change == 'disabled':
            monkeypatch.setattr(run.store, 'recording_first_enabled', False)
        else:
            with run.store.store.transaction() as db:
                if change == 'new_brief':
                    db.execute("""UPDATE projects SET document=json_set(document, '$.workflow_brief_generation',
                        coalesce(json_extract(document, '$.workflow_brief_generation'), 0)+1) WHERE id=?""",
                        (run.project['id'],))
                else:
                    db.execute("""UPDATE projects SET document=json_set(document, '$.workflow_brief_confirmed',
                        json('false')) WHERE id=?""", (run.project['id'],))
        for snapshot in (run.client.get(url).json()['operation']['staged'], run.staged()):
            assert 'awaiting_step' not in snapshot and flag not in snapshot
            assert 'narration_revision_available' not in snapshot
            assert snapshot['creative_steps'] == original['creative_steps']
        assert run.recording()['units'] == [] and not run.speech.calls


@pytest.mark.parametrize('jobs, expired', [(2, True), (3, True), (3, False)])
def test_explicit_narration_revision_keeps_storyboard_and_requires_new_review(
        gpu, tmp_path, monkeypatch, jobs, expired):
    monkeypatch.setattr(Overlong, 'characters', 207)
    reviewer = Reviewer(tmp_path)
    with recording_run(tmp_path, editorial_gateway=reviewer, recording_model=gpu_speech.MODEL) as run:
        run.workflow.tick()
        with run.store.store.transaction() as db:
            saved = run.store._op(db, run.operation_id)
            saved['staged']['independent']['jobs'] = jobs
            if expired:
                saved['deadline_at'] = time.time()-10
            run.store._write_op(db, saved)
        if expired:
            run.workflow.tick()
        original = run.store.operation(run.operation_id)
        assert run.staged()['narration_revision_available']
        script, narration = run.staged()['creative_steps']
        path = run.path+'/creative-step/narration'
        request = dict(action='revise', expected_output_sha256=narration['output_sha256'],
                       notes=['Keep all the jokes and shorten the dates.'])
        assert run.client.post(path, json=dict(request, expected_output_sha256='0'*64)).status_code == 409
        assert run.client.post(path, json=dict(request, segment_id='missing')).status_code >= 400
        assert run.store.operation(run.operation_id) == original
        for _ in range(2):
            result = run.client.post(path, json=request)
            assert result.status_code == 200, result.text
        current = run.store.operation(run.operation_id)
        assert current['status'] == 'queued' and current['error'] is None
        assert current['deadline_at'] > time.time()
        if not expired:
            assert original['deadline_at'] == current['deadline_at']
        assert current['narration_revision']['stage']['result'] == narration['result']
        assert current['narration_revision']['extra_job'] == (jobs == 3)
        assert current['script_review_history'][-1] == original['script_review']
        assert 'script_review' not in current and 'narration_repairs' not in current
        assert current['staged']['independent']['jobs'] == jobs+1
        assert run.store._creative_limit(current) == jobs+2
        step_input = run.store.staged_input(current)[0]
        assert step_input['feedback']['previous_result'] == narration['result']
        assert step_input['feedback']['notes'][0] == request['notes'][0]
        assert step_input['feedback']['notes'] == request['notes']
        run.workflow.tick()
        assert 'awaiting_step' not in run.staged()
        run.workflow.tick()
        new = run.staged()
        assert new['creative_steps'][0] == script and new['awaiting_step'] == 'narration'
        assert len(reviewer.documents) == 2 and not new['narration_revision_available']
        assert not run.recording()['units'] and not run.speech.calls
        second = dict(request, expected_output_sha256=new['creative_steps'][1]['output_sha256'], notes=['Another.'])
        assert run.client.post(path, json=second).status_code == 409
        run.confirm('narration')
        assert run.recording()['status'] == 'ready' and not run.speech.calls
