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
    env.app.state.production_run_store.list = lambda owner, project: [dict(id=SOURCE['run_id'],
        status='completed', phase='completed', current=True, draft_render_id=SOURCE['version_id'],
        sequence_registration=dict(status='registered', sequence_id=env.sequence['id'], source=SOURCE))]
    env.service.rows.append(dict(id='review-1', project_id=project_id, sequence_id=env.sequence['id'],
        status='completed', phase='completed', source=SOURCE,
        review=dict(issues=[dict(id='issue-1', requirement_item={'prompt':'Explain the comparison'},
            evidence=dict(source=SOURCE)), dict(id='unbound-issue', requirement_item={}, evidence={})])))
    path = f'/api/projects/{project_id}/production-status'
    response = env.client.get(path)
    assert response.status_code == 200
    data = response.json()
    assert data['confirmations'] == [dict(gate='whole_film_review', render_id='draft', status='draft_only',
        method='GET', path='/api/v1/renders/draft/video')]
    endpoint = actions(data)['refine_selected_findings']
    assert endpoint['requires_human_confirmation']
    assert endpoint['idempotency'] == dict(location='body', name='request_id')
    assert endpoint['body'] == dict(kind='requirements', source=SOURCE, findings=dict(review_operation_id='review-1'))
    assert endpoint['required_input']['findings.issue_ids']['items']['enum'] == ['issue-1']
    assert env.service.calls == []
