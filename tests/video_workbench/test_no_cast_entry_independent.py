"""Offline regression across the real project and planning HTTP boundaries."""
import pytest
from fastapi.testclient import TestClient

from video_workbench.app import create_app
from test_joint_plan_api import Gateway


@pytest.mark.parametrize('workflow', ['manual', 'automatic'])
@pytest.mark.parametrize('audio', ['narration', 'silent'])
@pytest.mark.parametrize('cast', [None, 'auto', 'none'])
def test_project_to_frozen_planning_input(tmp_path, workflow, audio, cast):
    gateway = Gateway()
    app = create_app(db_path=tmp_path / 'entry.db', local_mode=True, background=False,
                     motion_enabled=True, joint_plan_enabled=True, joint_plan_gateway=gateway,
                     production_runs_enabled=True, staged_joint_plan_enabled=True, staged_independent_enabled=True,
                     staged_creative_gateway=object(), staged_technical_gateway=object(),
                     staged_independent_gateway=object(), staged_silent_enabled=True)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token'],
                   'Idempotency-Key': 'entry-planning'}
        fields = dict(title='解说', script='旁白解释河流。', production_mode='motion',
                      workflow_mode=workflow, audio_mode=audio)
        if cast is not None:
            fields['visual_cast'] = cast
        response = client.post('/api/projects', json=fields, headers=headers)
        assert response.status_code == 200, response.text
        project = response.json()
        assert project.get('workflow_brief_visual_cast') == cast
        assert project.get('workflow_brief_audio_mode', 'narration') == audio
        base = '/api/projects/' + project['id']
        if workflow == 'manual':
            response = client.post(base + '/workflow/confirm-brief', headers=headers)
            assert response.status_code == 200, response.text
            project = response.json()['project']
        response = client.post(base + '/joint-plan', headers=headers,
                               json={'expected_revision': project['revision']})
        if workflow == 'automatic':
            assert response.status_code == 409, response.text
            assert response.json()['detail']['code'] == 'production_workflow_automatic_running'
            assert gateway.submits == 0
            return
        if audio == 'silent':
            assert response.status_code == 503, response.text
            assert response.json()['detail']['code'] == 'joint_plan_silent_rendering_unavailable'
            assert gateway.submits == 0
            return
        assert response.status_code == 202, response.text
        document = app.state.joint_plan_store.operation(response.json()['id'])['document']
        assert document['visual_cast'] == (cast or 'auto')
        assert document['visual_cast_guidance']
        assert gateway.submits == 0


def test_no_cast_rejects_automatic_cast_consent_before_any_job(tmp_path):
    gateway = Gateway()
    app = create_app(db_path=tmp_path / 'reject.db', local_mode=True, background=False,
                     motion_enabled=True, joint_plan_enabled=True, joint_plan_gateway=gateway)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token']}
        response = client.post('/api/projects', headers=headers, json=dict(
            title='讲座', script='解释水循环。', workflow_mode='automatic',
            visual_cast='none', auto_publish_cast=True))
        assert response.status_code == 422
        assert gateway.submits == gateway.uploads == 0
