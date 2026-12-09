"""Manual workflow checkpoints use the browser mutation boundary."""

import json

from fastapi.testclient import TestClient

from video_workbench.app import create_app
from video_workbench.production_refinement_service import ProductionRefinementService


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


def test_brief_can_be_edited_before_confirmation_and_old_revision_cannot_be_confirmed(tmp_path):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
                     motion_enabled=True)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token']}
        project = client.post('/api/projects', json={'title': '雨后河流', 'script': '解释地下补给'},
                              headers=headers).json()
        project_id = project['id']
        path = f'/api/v1/projects/{project_id}/workflow'
        brief = {'expected_revision': project['revision'], 'expected_draft_revision': 0,
                 'script': '解释地下补给。参考资料补充实测水位。', 'style': '用剖面图对照', 'apply': True}
        assert client.patch(path + '/brief', json=brief).status_code == 403
        response = client.patch(path + '/brief', json=brief, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()['applied'] is True
        saved = response.json()['project']
        assert saved['id'] == project_id
        assert saved['revision'] > project['revision']
        assert saved['script'] == brief['script'] and saved['style'] == brief['style']
        assert not saved['workflow_brief_confirmed']

        old_confirmation = client.post(path + '/confirm-brief',
                                       json={'expected_revision': project['revision']}, headers=headers)
        assert old_confirmation.status_code == 409
        assert client.get(f'/api/projects/{project_id}').json()['workflow_brief_confirmed'] is False
        confirmed = client.post(path + '/confirm-brief',
                                json={'expected_revision': saved['revision']}, headers=headers)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()['project']['workflow_brief_confirmed'] is True


def test_brief_supplement_waits_for_running_work_and_applies_at_quiescent_checkpoint(tmp_path):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
                     motion_enabled=True, joint_plan_enabled=True, joint_plan_gateway=object())
    store = app.state.store
    owner = 'local-developer'
    project = store.create_project(owner, {'title': '影片', 'script': '解释地下补给', 'style': '剖面图',
                                           'production_mode': 'motion', 'workflow_mode': 'manual',
                                           'workflow_brief_confirmed': True})
    project_id = project['id']
    previous_plan = {'version_id': 'previous-plan', 'summary': '雨后地下水示例'}
    run = {'id': 'run-staged', 'project_id': project_id, 'owner': owner, 'status': 'running',
           'phase': 'module', 'workflow_mode': 'manual',
           'workflow_stages': ['audio', 'shots', 'draft', 'review'], 'workflow_approved': ['audio'],
           'items': [], 'intents': {}}
    with store.transaction() as db:
        project['joint_plan'] = previous_plan
        store._save(db, project)
        db.execute('INSERT INTO production_runs VALUES (?, ?, ?, ?, ?, ?)',
                   (run['id'], owner, project_id, 'staged-run', 'b' * 64, json.dumps(run)))

    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token'],
                   'Idempotency-Key': 'revise-staged-brief'}
        path = f'/api/projects/{project_id}/workflow/brief'
        draft = {'expected_revision': project['revision'], 'expected_draft_revision': 0,
                 'script': '补充降雨后地下水水位的实测数据', 'style': '结合实测曲线', 'apply': False}
        pending = client.patch(path, json=draft, headers=headers)
        assert pending.status_code == 200, pending.text
        assert pending.json()['applied'] is False
        pending_project = pending.json()['project']
        assert pending_project['revision'] == project['revision']
        assert pending_project['script'] == project['script']
        assert pending_project['workflow_brief_confirmed'] is True
        saved_draft = pending_project['workflow_brief_draft']
        assert saved_draft['script'] == draft['script']

        conflict = client.patch(path, json=dict(draft, script='旧标签页的资料'), headers=headers)
        assert conflict.status_code == 409
        apply = dict(draft, apply=True, expected_draft_revision=saved_draft['revision'])
        busy = client.patch(path, json=apply, headers=headers)
        assert busy.status_code == 200, busy.text
        assert busy.json()['applied'] is False
        still_running = busy.json()['project']
        assert still_running['revision'] == project['revision']
        assert still_running['script'] == project['script']
        assert still_running['workflow_brief_draft']['script'] == draft['script']

        run['workflow_checkpoint'] = 'shots'
        with store.transaction() as db:
            db.execute('UPDATE production_runs SET document=? WHERE id=?', (json.dumps(run), run['id']))
        ready = dict(apply, expected_draft_revision=still_running['workflow_brief_draft']['revision'])
        accepted = client.patch(path, json=ready, headers=headers)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()['applied'] is True
        revised = accepted.json()['project']
        assert revised['id'] == project_id
        assert revised['script'] == draft['script'] and revised['style'] == draft['style']
        assert revised['revision'] > project['revision']
        assert revised['workflow_brief_confirmed'] is False
        assert revised['workflow_needs_plan'] is True
        assert revised['joint_plan'] == previous_plan
        assert revised.get('workflow_brief_draft') is None
        with store.transaction() as db:
            old_run = json.loads(db.execute('SELECT document FROM production_runs WHERE id=?', (run['id'],)).fetchone()[0])
        assert old_run['workflow_approved'] == ['audio']
        assert old_run['id'] == run['id']


def test_brief_apply_respects_active_refinement_in_separate_database(tmp_path):
    refinements = ProductionRefinementService(tmp_path / 'refinements.db', object(), object())
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
                     motion_enabled=True, refinement_service=refinements)
    owner = 'local-developer'
    project = app.state.store.create_project(owner, {
        'title': '影片', 'script': '原始参考', 'production_mode': 'motion',
        'workflow_mode': 'manual', 'workflow_brief_confirmed': True,
    })
    project_id = project['id']
    with refinements._db() as db:
        db.execute('INSERT INTO production_refinements VALUES (?, ?, ?, ?, ?, ?, ?)', (
            'refining', owner, project_id, 'refining', 'a' * 64, 1,
            json.dumps({'status': 'running'}),
        ))
    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token']}
        path = f'/api/projects/{project_id}/workflow/brief'
        edit = {'expected_revision': project['revision'], 'expected_draft_revision': 0,
                'script': '补充参考的实测数据', 'style': '', 'apply': True}
        blocked = client.patch(path, json=edit, headers=headers)
        assert blocked.status_code == 200, blocked.text
        assert blocked.json()['applied'] is False
        blocked_project = blocked.json()['project']
        assert blocked_project['script'] == project['script']
        assert blocked_project['workflow_brief_confirmed'] is True
        with refinements._db() as db:
            db.execute('UPDATE production_refinements SET document=? WHERE id=?',
                       (json.dumps({'status': 'completed'}), 'refining'))
        edit['expected_draft_revision'] = blocked_project['workflow_brief_draft']['revision']
        applied = client.patch(path, json=edit, headers=headers)
        assert applied.status_code == 200, applied.text
        assert applied.json()['applied'] is True
        assert applied.json()['project']['script'] == edit['script']
        assert applied.json()['project']['workflow_brief_confirmed'] is False
