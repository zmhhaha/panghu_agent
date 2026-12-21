"""Manual workflow checkpoints use the browser mutation boundary."""

import json

from fastapi.testclient import TestClient

from agent_service.contracts import digest
from video_workbench.app import create_app
from video_workbench.production_refinement_service import ProductionRefinementService


def test_visual_cast_is_optional_independent_and_preserved_on_brief_edits(tmp_path):
    app = create_app(db_path=tmp_path / 'cast.db', local_mode=True, background=False, motion_enabled=True)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token']}
        fields = dict(title='Test', script='A landscape.', production_mode='motion')
        old = client.post('/api/projects', headers=headers, json=fields).json()
        assert 'workflow_brief_visual_cast' not in old
        no_op = client.patch(f"/api/projects/{old['id']}/workflow/brief", headers=headers,
            json=dict(expected_revision=old['revision'], script=old['script'], style='', visual_cast='auto'))
        assert no_op.status_code == 200, no_op.text
        assert no_op.json()['restarted'] is False
        assert 'workflow_brief_visual_cast' not in no_op.json()['project']
        response = client.post('/api/projects', headers=headers, json=dict(fields, visual_cast='none'))
        assert response.status_code == 200, response.text
        project = response.json()
        assert project['workflow_brief_visual_cast'] == 'none'
        assert 'workflow_brief_audio_mode' not in project
        conflict = client.post('/api/projects', headers=headers,
            json=dict(fields, visual_cast='none', workflow_mode='automatic', auto_publish_cast=True))
        assert conflict.status_code == 422
        assert conflict.json()['detail']['code'] == 'direction_visual_cast_conflict'
        path = f"/api/projects/{project['id']}/workflow/brief"
        response = client.patch(path, headers=headers, json=dict(expected_revision=project['revision'],
            script='Updated landscape.', style=''))
        assert response.status_code == 200, response.text
        project = response.json()['project']
        assert project['workflow_brief_visual_cast'] == 'none'
        response = client.patch(path, headers=headers, json=dict(expected_revision=project['revision'],
            script=project['script'], style='', visual_cast='auto'))
        assert response.status_code == 200, response.text
        assert response.json()['project']['workflow_brief_visual_cast'] == 'auto'
        for invalid in ('silent', '', False):
            assert client.post('/api/projects', headers=headers,
                               json=dict(fields, visual_cast=invalid)).status_code == 422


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


def test_silent_brief_mode_is_versioned_and_can_return_to_narration(tmp_path):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
        motion_enabled=True, joint_plan_enabled=True, joint_plan_gateway=object(),
        staged_joint_plan_enabled=True, staged_creative_gateway=object(), staged_technical_gateway=object(),
        staged_independent_enabled=True, staged_independent_gateway=object(), staged_silent_enabled=True)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        session = client.get('/api/session').json()
        assert session['staged_silent_joint_plan_enabled'] is True
        headers = {'Origin': 'http://127.0.0.1', 'X-CSRF-Token': session['csrf_token']}
        created = client.post('/api/projects', headers=headers, json={
            'title': '纸桥', 'script': '纸桥对照', 'audio_mode': 'silent',
        })
        assert created.status_code == 200, created.text
        project = created.json()
        assert project['workflow_brief_audio_mode'] == 'silent'
        base = f"/api/projects/{project['id']}/workflow"
        confirmed = client.post(base + '/confirm-brief', headers=headers,
            json={'expected_revision': project['revision']}).json()['project']
        assert confirmed['workflow_brief_confirmed']
        revision = dict(expected_revision=confirmed['revision'], script=confirmed['script'], style=confirmed['style'])
        same = client.patch(base + '/brief', headers=headers, json=revision).json()
        assert same['restarted'] is False
        assert same['project']['workflow_brief_audio_mode'] == 'silent'
        changed = client.patch(base + '/brief', headers=headers, json=dict(revision, audio_mode='narration'))
        assert changed.status_code == 200, changed.text
        assert changed.json()['restarted'] is True
        assert changed.json()['project']['workflow_brief_audio_mode'] == 'narration'
        assert changed.json()['project']['workflow_brief_confirmed'] is False
        assert client.patch(base + '/brief', headers=headers, json=dict(revision, audio_mode='silent')).status_code == 409


def test_silent_brief_selection_requires_the_enabled_planning_route(tmp_path):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
        motion_enabled=True, joint_plan_enabled=True, joint_plan_gateway=object())
    with TestClient(app, base_url='http://127.0.0.1') as client:
        session = client.get('/api/session').json()
        assert session['staged_silent_joint_plan_enabled'] is False
        headers = {'Origin': 'http://127.0.0.1', 'X-CSRF-Token': session['csrf_token']}
        fields = {'title': '纸桥', 'script': '纸桥对照'}
        disabled = client.post('/api/projects', headers=headers, json=dict(fields, audio_mode='silent'))
        assert disabled.status_code == 503
        assert disabled.json()['detail']['code'] == 'joint_plan_silent_unavailable'
        project = client.post('/api/projects', headers=headers, json=fields).json()
        assert 'workflow_brief_audio_mode' not in project
        changed = client.patch(f"/api/projects/{project['id']}/workflow/brief", headers=headers, json={
            'expected_revision': project['revision'], 'script': project['script'],
            'style': project['style'], 'audio_mode': 'silent',
        })
        assert changed.status_code == 503


def test_delivery_entry_rejects_an_approved_staged_draft_without_current_beat_frames(tmp_path):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False)
    store = app.state.store
    owner = 'local-developer'
    project = store.create_project(owner, {'title': '影片', 'script': '解释地下补给', 'workflow_mode': 'manual'})
    project_id = project['id']
    source = dict(run_id='run', version_id='draft', sha256='a' * 64)
    sequence = app.state.production_sequence_store.create(owner, project_id, source, 'register')
    beat = dict(beat_id='beat', shot_id='shot')
    run = dict(id='run', owner=owner, project_id=project_id, joint_plan_version_id='plan',
        status='completed', draft_render_id='draft', items=[], sequence_registration=dict(sequence_id=sequence['id']),
        workflow_approved=['audio', 'shots', 'draft', 'review'],
        staged_review=dict(candidate_version_id='plan', beats=dict(scene=[beat])))
    with store.transaction() as db:
        project['joint_plan'] = dict(version_id='plan')
        store._save(db, project)
        db.execute('INSERT INTO production_runs VALUES (?, ?, ?, ?, ?, ?)',
                   ('run', owner, project_id, 'staged-run', 'b' * 64, json.dumps(run)))
    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token'],
                   'Idempotency-Key': 'attempt-staged-delivery'}
        endpoint = f'/api/projects/{project_id}/production-selection'
        version = client.get(endpoint).json()['versions'][0]
        assert version['staged_delivery']['eligible'] is False
        assert version['staged_delivery']['outstanding'] == [dict(beat, scene_id='scene', status='insufficient_evidence')]
        failed = client.post(endpoint, json=dict(version_id='draft', expected_selection_revision=0), headers=headers)
        assert failed.status_code == 409
        assert failed.json()['detail']['code'] == 'production_staged_beat_evidence_pending'
        assert client.get(endpoint).json()['adopted'] is None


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
        brief = {'expected_revision': project['revision'],
                 'script': '解释地下补给。参考资料补充实测水位。', 'style': '用剖面图对照'}
        assert client.patch(path + '/brief', json=brief).status_code == 403
        response = client.patch(path + '/brief', json=brief, headers=headers)
        assert response.status_code == 200, response.text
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


def test_brief_edit_restarts_at_a_paused_checkpoint_and_invalidates_earlier_approval(tmp_path):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
                     motion_enabled=True, joint_plan_enabled=True, joint_plan_gateway=object(),
                     production_runs_enabled=True)
    store = app.state.store
    runs = app.state.production_run_store
    plans = app.state.joint_plan_store
    owner = 'local-developer'
    project = store.create_project(owner, {'title': '影片', 'script': '解释地下补给', 'style': '剖面图',
                                           'production_mode': 'motion', 'workflow_mode': 'manual',
                                           'workflow_brief_confirmed': True})
    project_id = project['id']
    previous_plan = {'version_id': 'previous-plan', 'summary': '雨后地下水示例'}
    run = {'id': 'run-staged', 'project_id': project_id, 'owner': owner, 'status': 'running',
           'phase': 'module', 'workflow_mode': 'manual', 'joint_plan_version_id': previous_plan['version_id'],
           'workflow_stages': ['audio', 'shots', 'draft', 'review'], 'workflow_approved': ['audio'],
           'items': [], 'intents': {}}
    with store.transaction() as db:
        project['joint_plan'] = previous_plan
        store._save(db, project)
        previous_binding = plans._binding(project)
        run['binding_sha256'] = digest(runs._freeze(project))
        db.execute('INSERT INTO joint_plan_heads VALUES (?, ?, ?, ?)',
                   (owner, project_id, previous_plan['version_id'], previous_binding))
        db.execute('INSERT INTO production_runs VALUES (?, ?, ?, ?, ?, ?)',
                   (run['id'], owner, project_id, 'staged-run', 'b' * 64, json.dumps(run)))
    assert runs.get(owner, run['id'])['current'] is True

    with TestClient(app, base_url='http://127.0.0.1') as client:
        headers = {'Origin': 'http://127.0.0.1',
                   'X-CSRF-Token': client.get('/api/session').json()['csrf_token'],
                   'Idempotency-Key': 'revise-staged-brief'}
        base = f'/api/v1/projects/{project_id}'
        path = base + '/workflow/brief'
        edit = {'expected_revision': project['revision'], 'script': '补充降雨后地下水水位的实测数据',
                'style': '结合实测曲线'}
        busy = client.patch(path, json=edit, headers=headers)
        assert busy.status_code == 409, busy.text
        assert busy.json()['detail']['code'] == 'production_workflow_brief_busy'
        still_running = client.get(base).json()
        assert still_running['revision'] == project['revision']
        assert still_running['script'] == project['script']
        assert still_running['workflow_brief_confirmed'] is True
        assert still_running.get('workflow_brief_draft') is None

        run['workflow_checkpoint'] = 'shots'
        with store.transaction() as db:
            db.execute('UPDATE production_runs SET document=? WHERE id=?', (json.dumps(run), run['id']))
        accepted = client.patch(path, json=edit, headers=headers)
        assert accepted.status_code == 200, accepted.text
        revised = accepted.json()['project']
        assert revised['id'] == project_id
        assert revised['script'] == edit['script'] and revised['style'] == edit['style']
        assert revised['revision'] > project['revision']
        assert revised['workflow_brief_revision'] == 2
        assert revised['workflow_brief_confirmed'] is False
        assert revised['workflow_needs_plan'] is True
        assert revised['joint_plan'] == previous_plan
        assert revised.get('workflow_brief_draft') is None

        checkpoint = client.post(f"/api/v1/production-runs/{run['id']}/workflow/confirm",
                                 json={'checkpoint': 'shots'}, headers=headers)
        assert checkpoint.status_code == 409, checkpoint.text
        assert checkpoint.json()['detail']['code'] == 'production_run_inputs_changed'
        with store.transaction() as db:
            old_run = json.loads(db.execute('SELECT document FROM production_runs WHERE id=?', (run['id'],)).fetchone()[0])
        assert old_run['workflow_approved'] == ['audio']
        assert old_run['id'] == run['id']

        reverted = client.patch(path, json={'expected_revision': revised['revision'],
                                'script': project['script'], 'style': project['style']}, headers=headers)
        assert reverted.status_code == 200, reverted.text
        restored_text = reverted.json()['project']
        assert restored_text['workflow_brief_revision'] == 3
        assert plans._binding(restored_text) != previous_binding
        assert runs.get(owner, run['id'])['current'] is False

        confirmed = client.post(base + '/workflow/confirm-brief',
                                json={'expected_revision': restored_text['revision']}, headers=headers)
        assert confirmed.status_code == 200, confirmed.text
        start = client.post(base + '/production-runs',
                            json={'expected_revision': confirmed.json()['project']['revision'],
                                  'joint_plan_version_id': previous_plan['version_id']}, headers=headers)
        assert start.status_code == 409, start.text
        assert start.json()['detail']['code'] == 'production_workflow_replan_required'


def test_brief_edit_respects_active_refinement_in_separate_database(tmp_path):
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
        base = f'/api/v1/projects/{project_id}'
        path = base + '/workflow/brief'
        edit = {'expected_revision': project['revision'], 'script': '补充参考的实测数据', 'style': ''}
        blocked = client.patch(path, json=edit, headers=headers)
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()['detail']['code'] == 'production_workflow_brief_busy'
        blocked_project = client.get(base).json()
        assert blocked_project['script'] == project['script']
        assert blocked_project['workflow_brief_confirmed'] is True
        assert blocked_project.get('workflow_brief_draft') is None
        with refinements._db() as db:
            db.execute('UPDATE production_refinements SET document=? WHERE id=?',
                       (json.dumps({'status': 'completed'}), 'refining'))
        applied = client.patch(path, json=edit, headers=headers)
        assert applied.status_code == 200, applied.text
        assert applied.json()['project']['script'] == edit['script']
        assert applied.json()['project']['workflow_brief_confirmed'] is False
