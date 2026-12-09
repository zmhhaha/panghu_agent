"""Manual workflow checkpoints use the browser mutation boundary."""

import json

from fastapi.testclient import TestClient

from video_workbench.app import create_app


def test_new_motion_project_confirms_brief_before_joint_plan(tmp_path, monkeypatch):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
                     motion_enabled=True, joint_plan_enabled=True, joint_plan_gateway=object())
    started = []
    monkeypatch.setattr(app.state.joint_plan_store, 'start',
                        lambda _owner, _project, body, _key, **_options: started.append(body) or {})
    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token'],
                   'Idempotency-Key': 'new-staged-plan'}
        project = client.post('/api/projects', json={'title': '雨后河流', 'script': '解释地下补给'},
                              headers=headers).json()
        assert project['workflow_mode'] == 'manual'
        assert project['workflow_brief_confirmed'] is False
        base = f"/api/projects/{project['id']}"
        blocked = client.post(base + '/joint-plan', json={'expected_revision': project['revision']}, headers=headers)
        assert blocked.status_code == 409
        assert blocked.json()['detail']['code'] == 'production_workflow_brief_unconfirmed'
        assert not started
        confirmation = base + '/workflow/confirm-brief'
        assert client.post(confirmation).status_code == 403
        confirmed = client.post(confirmation, headers=headers).json()['project']
        assert confirmed['workflow_brief_confirmed'] is True
        assert client.post(confirmation, headers=headers).json()['project']['revision'] == confirmed['revision']
        assert client.get(base).json()['workflow_brief_confirmed'] is True
        assert client.post(base + '/joint-plan', json={'expected_revision': confirmed['revision']},
                           headers=headers).status_code == 202
        assert len(started) == 1


def test_formal_selection_requires_review_of_its_own_run(tmp_path):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False)
    store = app.state.store
    owner = 'local-developer'
    project = store.create_project(owner, {'title': '影片', 'script': '解释地下补给', 'workflow_mode': 'manual'})
    project_id = project['id']
    source = {'run_id': 'run-staged', 'version_id': 'verified-render', 'sha256': 'a' * 64}
    ledger = app.state.production_sequence_store
    sequence = ledger.create(owner, project_id, source, 'register-staged')
    run = {'id': source['run_id'], 'sequence_registration': {'sequence_id': sequence['id']},
           'workflow_approved': ['audio', 'shots', 'draft']}
    with store.transaction() as db:
        db.execute('INSERT INTO production_runs VALUES (?, ?, ?, ?, ?, ?)',
                   (run['id'], owner, project_id, 'staged-run', 'b' * 64, json.dumps(run)))
    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token'],
                   'Idempotency-Key': 'adopt-staged-film'}
        endpoint = f'/api/projects/{project_id}/production-selection'
        request = {'version_id': source['version_id'], 'expected_selection_revision': 0}
        blocked = client.post(endpoint, json=request, headers=headers)
        assert blocked.status_code == 409
        assert blocked.json()['detail']['code'] == 'production_workflow_review_unconfirmed'
        run['workflow_approved'].append('review')
        with store.transaction() as db:
            db.execute('UPDATE production_runs SET document=? WHERE id=?', (json.dumps(run), run['id']))
        delivered = client.post(endpoint, json=request, headers=headers)
        assert delivered.status_code == 200
        assert delivered.json()['adopted']['version_id'] == source['version_id']
