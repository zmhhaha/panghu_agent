"""Per-shot revision budgets, same-cause accounting and best-version retention."""
import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_revision_budgets import (
    ProductionRevisionBudgetStore, finding_cause_key)
from video_workbench.store import Store


OWNER = 'local-developer'
SHOT = 'shot-1'


def finding(cause='clarity', expected='show the drop', *, severity='major',
            finding_id='f-1', objects=None, layers=None):
    return dict(finding_id=finding_id, cause=cause, severity=severity,
        reason='visible issue',
        frame_range=dict(start_frame=0, end_frame=12),
        objects=list(objects if objects is not None else ['drop']),
        layers=list(layers if layers is not None else ['hand']),
        evidence=['frame-1'], expected=expected)


def setup(tmp_path):
    store = Store(tmp_path / 'revision-budgets.db')
    budgets = ProductionRevisionBudgetStore(store)
    project = store.create_project(OWNER, dict(title='budgets', script='write'))
    budgets.configure(OWNER, project['id'], SHOT, dict(max_rounds=2,
        max_cost_micros=1000))
    return budgets, project['id']


def test_finding_cause_key_ignores_frame_severity_and_order():
    first = finding(expected='Show the drop', objects=['drop', 'hand'],
        layers=['hand'], severity='major', finding_id='f-1')
    second = finding(expected=' show the DROP ', objects=['hand', 'drop', 'hand'],
        layers=['hand', 'hand'], severity='blocker', finding_id='f-2')
    assert finding_cause_key(first) == finding_cause_key(second)
    assert finding_cause_key(finding(expected='Show the ball')) != \
        finding_cause_key(first)
    with pytest.raises(ServiceError, match='production_revision_budget_route_invalid'):
        finding_cause_key(finding(cause='evidence', expected='obtain evidence'))


def test_budget_plan_prioritizes_blockers_and_repeated_causes_share_budget(tmp_path):
    budgets, project_id = setup(tmp_path)
    began = budgets.begin(OWNER, project_id, SHOT, dict(finding=finding(
        severity='blocker', finding_id='f-1'), cost_micros=400),
        'budget-attempt-plan-1')
    assert began['status'] == 'started'
    plan = budgets.plan(OWNER, project_id, SHOT, [
        finding(severity='blocker', finding_id='f-4'),
        finding(cause='composition', severity='major', finding_id='f-2',
            expected='keep the drop visible'),
    ], cost_micros=500)
    assert plan['status'] == 'partial'
    assert [row['cause'] for row in plan['causes']] == ['clarity', 'composition']
    clarity, composition = plan['causes']
    assert clarity['repeated'] is True
    assert clarity['cause_attempts'] == 1
    assert clarity['allowed'] is True
    assert composition['allowed'] is False
    assert composition['reason'] == 'rounds_exhausted'
    assert plan['available'] == dict(rounds=1, cost_micros=600)
    assert plan['remaining'] == dict(rounds=0, cost_micros=100)
    assert plan['exhausted'] is True


def test_budget_begin_blocks_and_keeps_best_version(tmp_path):
    budgets, project_id = setup(tmp_path)
    first = budgets.begin(OWNER, project_id, SHOT, dict(finding=finding(
        finding_id='f-1'), cost_micros=500), 'budget-best-attempt-1')
    budgets.finish(OWNER, first['attempt']['id'], dict(outcome='completed',
        version_id='v1', score=3))
    second = budgets.begin(OWNER, project_id, SHOT, dict(finding=finding(
        finding_id='f-2'), cost_micros=500), 'budget-best-attempt-2')
    budgets.finish(OWNER, second['attempt']['id'], dict(outcome='completed',
        version_id='v2', score=1))
    blocked = budgets.begin(OWNER, project_id, SHOT, dict(finding=finding(
        finding_id='f-3'), cost_micros=1), 'budget-best-attempt-3')
    assert blocked['status'] == 'blocked'
    assert blocked['reason'] == 'rounds_exhausted'
    assert blocked['best_version_id'] == 'v2'
    assert blocked['best_score'] == 1
    budgets.configure(OWNER, project_id, 'shot-cost', dict(max_rounds=5,
        max_cost_micros=600))
    budgets.begin(OWNER, project_id, 'shot-cost', dict(finding=finding(
        finding_id='f-1'), cost_micros=500), 'budget-cost-attempt-1')
    cost_blocked = budgets.begin(OWNER, project_id, 'shot-cost', dict(
        finding=finding(cause='composition', finding_id='f-2',
            expected='keep the drop visible'), cost_micros=200),
        'budget-cost-attempt-2')
    assert cost_blocked['status'] == 'blocked'
    assert cost_blocked['reason'] == 'cost_exhausted'
    assert cost_blocked['remaining_rounds'] == 4
    assert cost_blocked['remaining_cost_micros'] == 100


def test_budget_begin_is_idempotent_and_finish_is_closed(tmp_path):
    budgets, project_id = setup(tmp_path)
    request = dict(finding=finding(finding_id='f-1'), cost_micros=400)
    first = budgets.begin(OWNER, project_id, SHOT, request, 'budget-idem-0001')
    again = budgets.begin(OWNER, project_id, SHOT, request, 'budget-idem-0001')
    assert first['status'] == 'started'
    assert again['status'] == 'existing'
    assert again['attempt']['id'] == first['attempt']['id']
    assert again['budget']['used']['rounds'] == 1
    finished = budgets.finish(OWNER, first['attempt']['id'], dict(
        outcome='completed', version_id='v1', score=2))
    assert finished['status'] == 'recorded'
    repeated = budgets.finish(OWNER, first['attempt']['id'], dict(
        outcome='completed', version_id='v1', score=2))
    assert repeated['status'] == 'existing'
    with pytest.raises(ServiceError, match='production_revision_budget_attempt_closed'):
        budgets.finish(OWNER, first['attempt']['id'], dict(
            outcome='completed', version_id='v1', score=1))
    with pytest.raises(ServiceError,
            match='production_revision_budget_idempotency_conflict'):
        budgets.begin(OWNER, project_id, SHOT, dict(finding=finding(
            finding_id='f-2'), cost_micros=400), 'budget-idem-0001')


def test_budget_configure_and_get_preserve_usage_and_causes(tmp_path):
    budgets, project_id = setup(tmp_path)
    first = budgets.begin(OWNER, project_id, SHOT, dict(finding=finding(
        finding_id='f-1'), cost_micros=400), 'budget-view-attempt-1')
    budgets.finish(OWNER, first['attempt']['id'], dict(outcome='completed',
        version_id='v1', score=4))
    view = budgets.get(OWNER, project_id, SHOT)
    assert view['used'] == dict(rounds=1, cost_micros=400)
    assert view['best_version_id'] == 'v1'
    assert view['best_score'] == 4
    assert view['attempts'][0]['status'] == 'completed'
    assert view['causes'][0]['attempts'] == 1
    assert view['causes'][0]['cost_micros'] == 400
    budgets.configure(OWNER, project_id, SHOT, dict(max_rounds=2,
        max_cost_micros=600))
    assert budgets.get(OWNER, project_id, SHOT)['used']['rounds'] == 1
    with pytest.raises(ServiceError, match='production_revision_budget_below_usage'):
        budgets.configure(OWNER, project_id, SHOT, dict(max_rounds=1,
            max_cost_micros=300))
    with pytest.raises(ServiceError, match='production_revision_budget_not_found'):
        budgets.get(OWNER, project_id, 'missing-shot')


def test_budget_http_routes_configure_plan_begin_and_finish(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='budgets',
            script='write')).json()
        path = f"/api/v1/projects/{project['id']}/production-revision-budgets/{SHOT}"
        configured = client.post(path, json=dict(max_rounds=2,
            max_cost_micros=1000))
        assert configured.status_code == 201, configured.text
        plan = client.post(path + '/plan', json=dict(findings=[finding()],
            cost_micros=400))
        assert plan.status_code == 200, plan.text
        assert plan.json()['status'] == 'available'
        begun = client.post(path + '/attempts', json=dict(finding=finding(),
            cost_micros=400), headers={'Idempotency-Key': 'budget-http-attempt-1'})
        assert begun.status_code == 201, begun.text
        attempt_id = begun.json()['attempt']['id']
        finished = client.post(
            f'/api/v1/production-revision-attempts/{attempt_id}/finish',
            json=dict(outcome='completed', version_id='v1', score=2))
        assert finished.status_code == 200, finished.text
        view = client.get(path)
        assert view.status_code == 200, view.text
        assert view.json()['best_version_id'] == 'v1'
        assert view.json()['used']['rounds'] == 1


def test_budget_separates_evidence_from_rework_and_honors_zero_limit(tmp_path):
    budgets, project = setup(tmp_path)
    plan = budgets.plan(OWNER, project, SHOT, [finding(), finding('evidence', finding_id='ev')],
        cost_micros=20)
    assert plan['pending_evidence'] == ['ev']
    assert len(plan['causes']) == 1 and plan['causes'][0]['allowed']
    budgets.configure(OWNER, project, SHOT, dict(max_rounds=2, max_cost_micros=0))
    assert budgets.plan(OWNER, project, SHOT, [finding()], cost_micros=0)['status'] == 'blocked'
    assert budgets.begin(OWNER, project, SHOT, dict(finding=finding(), cost_micros=0),
        'zero-budget-attempt')['status'] == 'blocked'


def test_preview_dispatch_reserves_once_and_stops_when_exhausted(tmp_path):
    from video_workbench.production_shot_previews import ProductionShotPreviews
    budgets, project = setup(tmp_path)
    budgets.configure(OWNER, project, SHOT, dict(max_rounds=2, max_cost_micros=900, reservation_micros=500))
    worker = ProductionShotPreviews(budgets.store, None, None)
    worker.budgets = budgets
    run = dict(owner=OWNER, project_id=project)
    item = dict(scene_id=SHOT, shot_preview={})
    for _ in range(2):
        assert worker._reserve_revision(run, item, dict(id='first'), [{}], 'trial-revision-1')
    worker._settle_revision(run, item['shot_preview'], 'new-version', [])
    assert not worker._reserve_revision(run, item, dict(id='second'), [{}], 'trial-revision-2')
    assert item['shot_preview']['error'] == 'cost_exhausted'
    budget = budgets.get(OWNER, project, SHOT)
    assert budget['used']['rounds'] == 1 and budget['best_version_id'] == 'new-version'
