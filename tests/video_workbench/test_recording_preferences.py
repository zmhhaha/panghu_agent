"""A new writing operation keeps only the project's batch speech preferences."""
import pytest

from agent_service.contracts import ServiceError
from test_joint_plan_api import start
from test_recording_first_api import RecordingSpeech, recording_run
from video_workbench import candidate_recording as recording, gpu_speech


def test_replan_keeps_gpu_default_without_reusing_takes_or_role_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_speech, 'configured', lambda: True)
    monkeypatch.setattr(gpu_speech, 'exchange', lambda **kw: dict(job_id='a'*32, state='failed', error='gpu_error'))
    with recording_run(tmp_path) as run:
        segment = run.recording()['units'][0]['segment_id']
        response = run.action('start', model=gpu_speech.MODEL, voice='Vivian',
                              segment_voices={segment: 'Dylan'}, segment_instructions={segment: '轻松'})
        assert response.status_code == 200, response.text
        run.workflow.tick()
        previous = run.recording()
        assert previous['calls'] == 1 and previous['units'][0]['voice'] == 'Dylan'
        assert run.client.post(run.path + '/cancel').status_code == 200
        run.workflow.tick()
        project = run.client.get('/api/projects/' + run.project['id']).json()
        policy = dict(mode='target', seconds=270)
        res = start(run.client, project, key='replan-writing', duration_policy=policy)
        assert res.status_code == 202, res.text
        state = res.json()['staged']['recording_first']
        assert (state['model'], state['voice'], state['speed']) == (gpu_speech.MODEL, 'Vivian', 1.0)
        assert state['status'] == 'writing' and state['duration_policy'] == policy
        assert state['units'] == state['samples'] == []
        assert state['calls'] == state['sample_calls'] == state['alignment_calls'] == state['alignment_seconds'] == 0
        assert [p['model'] for p in state['providers']] == [run.speech.settings.model, gpu_speech.MODEL]
        assert run.recording() == previous and not run.speech.calls

        # An unrelated project by the same owner gets the service defaults.
        draft = run.client.post('/api/projects', json=dict(title='Another queue', workflow_mode='manual',
            production_mode='motion', script='Jobs arrive.')).json()
        other = run.client.post('/api/projects/' + draft['id'] + '/workflow/confirm-brief',
                                json=dict(expected_revision=draft['revision'])).json()['project']
        res = start(run.client, other, key='other-project')
        assert res.status_code == 202, res.text
        other_state = res.json()['staged']['recording_first']
        assert other_state['model'] == run.speech.settings.model
        assert other_state['voice'] == run.speech.settings.voice


def test_replan_rechecks_current_providers_before_dispatch(monkeypatch):
    monkeypatch.setattr(gpu_speech, 'configured', lambda: False)
    speech = RecordingSpeech()
    state = recording.initial(speech, None, previous=dict(
        model=gpu_speech.MODEL, voice='Serena', speed=1.0, voices=['outdated']))
    assert state['voices'] == gpu_speech.VOICES
    state['status'] = 'ready'
    op = dict(staged=dict(recording_first=state))
    with pytest.raises(ServiceError, match='candidate_speech_unavailable'):
        recording.request_action(None, op, dict(action='start'))
    assert state['model'] == gpu_speech.MODEL and not state['calls'] and not speech.calls


def test_replan_remembers_base_voice_and_speed_but_refreshes_catalog():
    speech = RecordingSpeech()
    previous = dict(model=speech.settings.model, voice='zf_xiaobei', speed=1.25, voices=['outdated'])
    state = recording.initial(speech, None, previous=previous)
    assert (state['voice'], state['speed']) == ('zf_xiaobei', 1.25)
    assert state['voices'] == [v['id'] for v in speech.voice_catalog]
