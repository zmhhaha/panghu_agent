"""Single-engine versus engine-combination comparisons under one budget."""
import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_engine_comparisons import ProductionEngineComparisonStore
from video_workbench.store import Store


OWNER = 'local-developer'


def cost(wall=1.0, micros=100):
    return dict(wall_seconds=wall, cost_micros=micros)


def arm(engines, comprehension, readability, *, cost_value=None, failures=None,
        output='a' * 64):
    return dict(engines=list(engines), output_sha256=output,
        comprehension=dict(passed=comprehension[0], total=comprehension[1]),
        readability=dict(passed=readability[0], total=readability[1]),
        cost=cost_value or cost(), failures=list(failures or []))


def request(decision='keep_single', **changes):
    value = dict(content_sha256='a' * 64, audio_sha256='b' * 64,
        duration_seconds=12.5, art_sha256='c' * 64, budget_sha256='d' * 64,
        single=arm(['html-svg'], (3, 5), (3, 5), output='e' * 64),
        combined=arm(['html-svg', 'canvas'], (4, 5), (4, 5), output='f' * 64),
        decision=decision, decision_reason='measured in the same review')
    value.update(changes)
    return value


def no_benefit_request(decision='keep_single'):
    return request(decision, combined=arm(['html-svg', 'canvas'], (3, 5), (3, 5),
        output='f' * 64))


def setup(tmp_path):
    store = Store(tmp_path / 'engine.db')
    comparisons = ProductionEngineComparisonStore(store)
    project = store.create_project(OWNER, dict(title='engine comparison', script='write'))
    return comparisons, project


def test_engine_comparison_requires_single_and_combined_arms_with_shared_inputs(tmp_path):
    comparisons, project = setup(tmp_path)
    with pytest.raises(ServiceError, match='production_engine_comparison_engines_invalid'):
        comparisons.create(OWNER, project['id'], request(
            single=arm(['html-svg', 'canvas'], (3, 5), (3, 5))), 'engine-invalid-single')
    with pytest.raises(ServiceError, match='production_engine_comparison_engines_invalid'):
        comparisons.create(OWNER, project['id'], request(
            combined=arm(['canvas'], (4, 5), (4, 5))), 'engine-invalid-combined')
    with pytest.raises(ServiceError, match='production_engine_comparison_engines_invalid'):
        comparisons.create(OWNER, project['id'], request(
            combined=arm(['html-svg', 'unknown'], (4, 5), (4, 5))),
            'engine-invalid-name')
    with pytest.raises(ServiceError, match='production_engine_comparison_duration_invalid'):
        comparisons.create(OWNER, project['id'], request(duration_seconds=0),
            'engine-invalid-duration')
    with pytest.raises(ServiceError, match='production_engine_comparison_rate_invalid'):
        comparisons.create(OWNER, project['id'], request(
            combined=arm(['html-svg', 'canvas'], (6, 5), (4, 5))),
            'engine-invalid-rate')
    with pytest.raises(ServiceError, match='production_engine_comparison_text_invalid'):
        comparisons.create(OWNER, project['id'], request(decision_reason=''),
            'engine-invalid-reason')


def test_engine_comparison_records_metrics_and_derives_learning_benefit(tmp_path):
    comparisons, project = setup(tmp_path)
    preferred = comparisons.create(OWNER, project['id'],
        request('prefer_combined'), 'engine-benefit-1')
    assert preferred['decision'] == 'prefer_combined'
    assert preferred['benefit'] is True
    assert preferred['benefit_axes'] == ['comprehension', 'readability']
    assert preferred['recommendation'] == 'prefer_combined'
    assert preferred['single']['engines'] == ['html-svg']
    assert preferred['combined']['engines'] == ['html-svg', 'canvas']
    assert preferred['content_sha256'] == 'a' * 64
    assert preferred['duration_seconds'] == 12.5
    assert comparisons.create(OWNER, project['id'], request('prefer_combined'),
        'engine-benefit-1') == preferred
    kept = comparisons.create(OWNER, project['id'], no_benefit_request(),
        'engine-no-benefit')
    assert kept['benefit'] is False and kept['recommendation'] == 'keep_single'
    assert [row['id'] for row in comparisons.list(OWNER, project['id'])] == [
        preferred['id'], kept['id']]
    assert comparisons.get(OWNER, preferred['id']) == preferred


def test_prefer_combined_requires_learning_benefit_and_records_cost_or_failure_regression(tmp_path):
    comparisons, project = setup(tmp_path)
    with pytest.raises(ServiceError, match='production_engine_comparison_no_benefit'):
        comparisons.create(OWNER, project['id'], no_benefit_request('prefer_combined'),
            'engine-no-benefit-prefer')
    with pytest.raises(ServiceError, match='production_engine_comparison_no_benefit'):
        comparisons.create(OWNER, project['id'], request('prefer_combined',
            combined=arm(['html-svg', 'canvas'], (4, 5), (4, 5),
                failures=['render_failed'])), 'engine-failure-regression')
    costlier = comparisons.create(OWNER, project['id'], request('prefer_combined',
        combined=arm(['html-svg', 'canvas'], (4, 5), (4, 5),
            cost_value=cost(2.0, 200))), 'engine-cost-regression')
    assert costlier['benefit'] is True
    assert costlier['cost_regression'] is True
    assert costlier['recommendation'] == 'review'
    assert costlier['decision'] == 'prefer_combined'
    with pytest.raises(ServiceError, match='production_engine_comparison_idempotency_conflict'):
        comparisons.create(OWNER, project['id'], request('keep_single'),
            'engine-cost-regression')


def test_engine_comparison_http_routes(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='engine comparison',
            script='write')).json()
        created = client.post(
            f"/api/v1/projects/{project['id']}/production-engine-comparisons",
            json=request('prefer_combined'),
            headers={'Idempotency-Key': 'engine-http-create'})
        assert created.status_code == 201, created.text
        comparison = created.json()
        fetched = client.get(
            f"/api/v1/production-engine-comparisons/{comparison['id']}")
        assert fetched.status_code == 200 and fetched.json() == comparison
        listed = client.get(
            f"/api/v1/projects/{project['id']}/production-engine-comparisons")
        assert listed.status_code == 200
        assert listed.json()['comparisons'] == [comparison]
