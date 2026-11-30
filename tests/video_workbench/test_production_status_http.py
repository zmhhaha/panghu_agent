"""The status API exposes existing workflow actions without admitting work."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_service.contracts import digest
from video_workbench.production_status_http import register_production_status_routes
from test_joint_plan_api import env
from test_production_film_runs import env as film_environment
from test_production_module_preparation_resume import failed_preparation, snapshot
from test_production_refinement_http import OWNER, SOURCE, setup as refinement_environment
from test_production_runs import reject_second_narration


def actions(view):
    return {row['action']: row for row in view['next_actions']}


def status_client(env, run_workflow):
    app = FastAPI()
    register_production_status_routes(app, store=env.store, joint=env.joint,
        joint_workflow=SimpleNamespace(enabled=False), runs=env.runs, run_workflow=run_workflow,
        sequences=None, refinements=None, refinement_workflow=None, identity=lambda: OWNER,
        narration_configured=True, scene_space_enabled=False)
    return TestClient(app)


def test_owned_project_status_describes_plan_adoption_at_the_current_revision(env):
    client, app, gateway, project = env
    path = f"/api/v1/projects/{project['id']}/production-status"
    first = client.get(path)
    assert first.status_code == 200
    assert 'no-store' in first.headers['Cache-Control']
    data = first.json()
    assert data['schema'] == 'video.production-status.v1'
    assert data['project'] == dict(id=project['id'], revision=project['revision'], adopted_plan_version_id=None)
    assert data['selection'] == dict(project_id=project['id'], revision=0, adopted=None)
    assert 'adopted_video' not in data['links']
    assert 'adopt_production_version' not in actions(data)
    assert gateway.jobs == {}
    plan = actions(data)['plan']
    assert plan['idempotency'] == dict(location='header', name='Idempotency-Key')
    request = client.post(plan['path'], json=plan['body'], headers={'Idempotency-Key': 'status-plan-test'})
    assert request.status_code == 202
    app.state.joint_plan_workflow.tick()
    data = client.get(path).json()
    adoption = actions(data)['adopt_plan']
    assert adoption['requires_human_confirmation']
    assert adoption['body'] == dict(expected_revision=data['project']['revision'],
        expected_head_version_id=None, version_id=data['planning']['candidate_version_id'])
    assert data['confirmations'] == [dict(gate='plan_adoption', version_id=adoption['body']['version_id'],
        action='adopt_plan')]
    assert len(gateway.jobs) == 1
    assert client.get(path, params={'run_id': 'unowned-run'}).status_code == 404
    other = app.state.store.create_project('other-owner', dict(title='Private', script='Test'))
    assert client.get(f"/api/v1/projects/{other['id']}/production-status").status_code == 404


def test_failed_preparation_links_only_locally_verified_recovery(film_environment, monkeypatch):
    env = film_environment
    failed = failed_preparation(env, monkeypatch)
    run_workflow = SimpleNamespace(enabled=True)
    client = status_client(env, run_workflow)
    before = snapshot(env)
    path = f"/api/projects/{failed['project_id']}/production-status"
    response = client.get(path, params={'run_id': failed['id']})
    assert response.status_code == 200
    view = response.json()
    assert view['run']['status'] == 'failed' and view['run']['phase'] == 'module'
    assert len(view['links']['scene_artifacts']) == 5
    approved = actions(view)['retry-module']
    assert approved['body'] == dict(expected_revision=view['project']['revision'])
    assert approved['path'] == f"/api/v1/production-runs/{failed['id']}/retry-module"
    assert 'retry-export' not in actions(view)
    report = next(row for row in view['recovery'] if row['action'] == 'retry-module')
    assert report['eligible'] and report['run_sha256'] == digest(failed)
    assert report['admission_readiness_checked'] is False
    run_workflow.enabled = False
    assert 'retry-module' not in actions(client.get(path).json())
    assert snapshot(env) == before


def test_narration_recovery_reuses_existing_stop_check_without_starting_speech(film_environment):
    env = film_environment
    run, _, project = reject_second_narration(env)
    before = snapshot(env)
    client = status_client(env, SimpleNamespace(enabled=True))
    view = client.get(f"/api/projects/{project['id']}/production-status").json()
    assert view['run']['id'] == run['id'] and view['run']['phase'] == 'audio'
    approved = actions(view)['resume-narration']
    assert approved['path'] == f"/api/v1/production-runs/{run['id']}/resume-narration"
    assert approved['body'] == dict(expected_revision=project['revision'])
    assert approved['required_input'] == {'speed': dict(type='number', minimum=.25, maximum=4)}
    assert snapshot(env) == before


def test_completed_draft_and_review_findings_have_exact_source_and_human_confirmation(refinement_environment):
    env = refinement_environment
    project_id = env.project['id']
    env.app.state.production_run_store.list = lambda owner, project: [completed_run(SOURCE, env.sequence)]
    env.service.rows.append(dict(id='review-1', project_id=project_id, sequence_id=env.sequence['id'],
        status='completed', phase='completed', source=SOURCE,
        review=dict(issues=[dict(id='issue-1', requirement_item={'prompt':'Explain the comparison'},
            evidence=dict(source=SOURCE)), dict(id='unbound-issue', requirement_item={}, evidence={})])))
    path = f'/api/projects/{project_id}/production-status'
    response = env.client.get(path)
    assert response.status_code == 200
    data = response.json()
    assert data['selection'] == dict(project_id=project_id, revision=0, adopted=None)
    assert actions(data)['adopt_production_version'] == dict(action='adopt_production_version',
        method='POST', path=f'/api/v1/projects/{project_id}/production-selection',
        body=dict(expected_selection_revision=0), requires_human_confirmation=True,
        idempotency=dict(location='header', name='Idempotency-Key'),
        required_input={'version_id': dict(type='string', enum=['draft'])})
    assert data['confirmations'] == [dict(gate='whole_film_review', render_id='draft', status='draft_only',
        method='GET', path='/api/v1/renders/draft/video')]
    endpoint = actions(data)['refine_selected_findings']
    assert endpoint['requires_human_confirmation']
    assert endpoint['idempotency'] == dict(location='body', name='request_id')
    assert endpoint['body'] == dict(kind='requirements', source=SOURCE, findings=dict(review_operation_id='review-1'))
    assert endpoint['required_input']['findings.issue_ids']['items']['enum'] == ['issue-1']
    assert env.service.calls == []


def completed_run(source, sequence, *, current=True):
    return dict(id=source['run_id'], status='completed', phase='completed', current=current,
        draft_render_id=source['version_id'],
        sequence_registration=dict(status='registered', sequence_id=sequence['id'], source=source))


def test_adopted_refinement_source_is_project_wide_and_status_stays_read_only(refinement_environment):
    env = refinement_environment
    project_id, sequence_id = env.project['id'], env.sequence['id']
    ledger = env.app.state.production_sequence_store
    historical = dict(run_id='older-run', version_id='older-draft', sha256='b' * 64)
    old_sequence = ledger.create(OWNER, project_id, historical, 'older-sequence')
    env.app.state.production_run_store.list = lambda owner, project: [
        completed_run(SOURCE, env.sequence), completed_run(historical, old_sequence, current=False)]
    refined = dict(SOURCE, version_id='refined', sha256='c' * 64)
    ledger.bind_source(OWNER, project_id, sequence_id, refined, 'register-refined',
        expected_revision=env.sequence['revision'])
    env.service.rows.append(dict(id='refinement', project_id=project_id, sequence_id=sequence_id,
        source=SOURCE, status='completed', phase='completed', result=dict(source=refined)))
    selection = ledger.select_production_version(OWNER, project_id, refined['version_id'], 0, 'adopt-refined')
    sequence_before = ledger.get(OWNER, project_id, sequence_id)
    operations_before = ledger.operations(OWNER, project_id, sequence_id)
    path = f'/api/v1/projects/{project_id}/production-status'
    for display_source, query in ((SOURCE, {}), (historical, {'run_id': historical['run_id']})):
        response = env.client.get(path, params=query)
        assert response.status_code == 200
        data = response.json()
        assert data['run']['id'] == display_source['run_id']
        assert data['selection'] == dict(project_id=project_id, revision=1,
            adopted=dict(refined, sequence_id=sequence_id, video_url='/api/v1/renders/refined/video'))
        assert data['links']['adopted_video'] == '/api/v1/renders/refined/video'
        assert actions(data)['request_refinement']['body'] == dict(kind='user_requested', source=refined)
        assert actions(data)['adopt_production_version']['required_input']['version_id']['enum'] == [
            'older-draft', 'draft']
        assert [row['render_id'] for row in data['confirmations']] == [display_source['version_id']]
    assert ledger.production_selection(OWNER, project_id) == selection
    assert ledger.get(OWNER, project_id, sequence_id) == sequence_before
    assert ledger.operations(OWNER, project_id, sequence_id) == operations_before
    assert len(env.service.rows) == 1 and env.service.calls == []


def test_adopted_git_version_has_playback_without_agent_refinement_actions(refinement_environment):
    env = refinement_environment
    project_id, sequence_id = env.project['id'], env.sequence['id']
    ledger = env.app.state.production_sequence_store
    env.app.state.production_run_store.list = lambda owner, project: [completed_run(SOURCE, env.sequence)]
    git_edit = dict(SOURCE, version_id='git-edit', sha256='d' * 64)
    ledger.bind_next_workspace_source(OWNER, project_id, sequence_id, SOURCE, git_edit, 'register-git-edit',
        expected_revision=env.sequence['revision'])
    ledger.select_production_version(OWNER, project_id, git_edit['version_id'], 0, 'adopt-git-edit')
    response = env.client.get(f'/api/v1/projects/{project_id}/production-status')
    assert response.status_code == 200
    data = response.json()
    assert data['selection']['adopted']['version_id'] == git_edit['version_id']
    assert data['links']['adopted_video'] == '/api/v1/renders/git-edit/video'
    assert 'request_refinement' not in actions(data)
    assert 'refine_selected_findings' not in actions(data)
    assert env.service.calls == []
