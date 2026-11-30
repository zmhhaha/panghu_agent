"""Exact film-v4 cold candidates: real private limits, mocked provider only."""
import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from agent_service.contracts import ServiceError
from agent_service.deploy import acceptance_probe as probe
from agent_service.deploy.animation_production_catalog import measure_animation_production_bundle, prepare_animation_production_catalog
from agent_service.model_proxy import ModelProxy, profile_model_call_limit
from agent_service.profiles import video_animation_film_module as film
from agent_service.store import Store, jobs
from agent_service.worker_entry import HostConfig, host_policy
from test_animation_review_catalog import IMAGE, public_config
from test_candidate_scenario import write_scenario


def film_config():
    manifests, _ = measure_animation_production_bundle(modules=True)
    _, hosts, _ = prepare_animation_production_catalog(public_config(), worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool', modules=True,
        model_policy=dict(revision='synthetic-route', api_mode='openai-responses', provider='task-model',
            model='llm-trusted', capabilities=['text', 'tool_calls']))
    return HostConfig.model_validate(hosts[film.PROFILE])


def authority(tmp_path, config):
    from agent_service.deploy.candidate_scenario import load_scenario
    # Reuse a real structurally valid synthetic film/Skill input; only lifecycle
    # and provider execution are doubled, with no native worker or OS UID.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'video_workbench'))
    from test_creative_film_module_contract import core
    from test_film_author_context_v3_review import stage_task
    staged = stage_task(tmp_path/'input', core())
    task = staged[3].task
    files = {item.name:item.content() for item in staged[3].inputs}
    path, source, _ = write_scenario(tmp_path/'scenario', film.PROFILE, task, files)
    scenario = load_scenario(path, source, None, host_policy(config))
    return probe.ProbeAuthority(config, tmp_path/'private-ledger', 'synthetic-upstream', 'synthetic-bootstrap',
        'synthetic-worker', 'agent-workers', 2100000000, scenario=scenario)


def activate(value):
    # Only persisted lifecycle rows: no OS UID, Pod or provider is allocated.
    value.register(str(uuid4()))
    value.store.mark_running(value.envelope.job_id, value.envelope.attempt_id, value.envelope.fence)


def test_selector_requires_exact_new_bundle_role_revision_and_valid_task():
    options = dict(profile_revision='1', bundle_revision='animation-film-module-v4')
    assert probe._bounded_review_candidate(film.PROFILE, {'input_sha256': 'a'*64}, **options)
    assert not probe._bounded_review_candidate(film.PROFILE, {'input_sha256': 'a'*64}, profile_revision='1', bundle_revision='animation-film-module-v3')
    assert not probe._bounded_review_candidate(film.PROFILE, {'input_sha256': 'a'*64}, profile_revision='2', bundle_revision='animation-film-module-v4')
    assert not probe._bounded_review_candidate(film.PROFILE, {'input_sha256': 'a'*64}, profile_revision='1')
    with pytest.raises(ServiceError):
        probe._bounded_review_candidate(film.PROFILE, {}, **options)
    assert profile_model_call_limit(film.PROFILE, 128) == 16


def test_new_film_candidate_persists_one_job_and_eight_by_8192_before_provider(tmp_path):
    value = authority(tmp_path, film_config())
    try:
        with value.store.engine.connect() as db:
            rows = db.execute(select(jobs.c.request)).scalars().all()
        assert len(rows) == 1
        assert rows[0]['model_limits'] == {'max_requests': 8, 'max_output_tokens': 8192}
        assert rows[0]['timeout_seconds'] == 600
        assert value.proxy.settings.max_calls_per_attempt == 8
        assert value.proxy.settings.max_output_tokens == 8192
        assert value.calls() == []
    finally:
        value.proxy.client.close(); value.store.close()


def test_old_film_candidate_keeps_its_original_unmarked_budget(tmp_path, monkeypatch):
    revision = 'animation-film-module-v3'
    original = film.verified_bundle
    monkeypatch.setattr(film, 'BUNDLE_REVISION', revision)
    monkeypatch.setattr(film, 'BUNDLE_ROOT', film.BUNDLE_ROOT.parent/revision)
    monkeypatch.setattr(film, 'BUNDLE_MANIFEST_SHA256', film.HISTORICAL_BUNDLES[revision][1])
    monkeypatch.setattr(film, 'verified_bundle', lambda: original(revision))
    value = authority(tmp_path, film_config())
    try:
        with value.store.engine.connect() as db:
            request = db.execute(select(jobs.c.request)).scalar_one()
        assert 'model_limits' not in request
        assert value.proxy.settings.max_calls_per_attempt == 40
        assert value.proxy.settings.max_output_tokens == 32768
    finally:
        value.proxy.client.close(); value.store.close()


@pytest.mark.parametrize('missing_usage', [False, True])
def test_new_film_proxy_enforces_restrictions_and_unknown_usage(tmp_path, missing_usage):
    value = authority(tmp_path, film_config()); calls = []
    try:
        activate(value); value.proxy.client.close()
        def provider(request):
            calls.append(json.loads(request.content))
            response = dict(id='synthetic-response', object='response', status='completed', model='gpt-6.2-sol', output=[])
            if not missing_usage:response['usage'] = dict(input_tokens=10, output_tokens=1, total_tokens=11)
            return httpx.Response(200, json=response)
        value.proxy.client = httpx.Client(transport=httpx.MockTransport(provider))
        with pytest.raises(ServiceError, match='model_output_bound_invalid'):
            value.proxy.respond(value.grant, dict(model='llm-trusted', input='too large', max_output_tokens=32768))
        assert not calls
        count = 1 if missing_usage else 8
        for index in range(count):
            value.proxy.respond(value.grant, dict(model='llm-trusted', input='synthetic turn '+str(index)))
        with pytest.raises(ServiceError) as caught:
            value.proxy.respond(value.grant, dict(model='llm-trusted', input='distinct extra turn'))
        assert caught.value.code == ('model_admission_uncertain' if missing_usage else 'model_budget_exhausted')
        assert len(calls) == count and all(call['max_output_tokens'] == 8192 for call in calls)
        if not missing_usage:
            evidence = value.model_budget_evidence()
            assert evidence['request_count'] == 8 and evidence['usage_completeness'] == 'complete'
            assert evidence['model_limits'] == {'max_requests': 8, 'max_output_tokens': 8192}
            reopened = Store(str(value.store.engine.url), allow_sqlite=True)
            try:
                proxy = ModelProxy(reopened, value.proxy.settings, client=value.proxy.client)
                with pytest.raises(ServiceError, match='model_(job_)?budget_exhausted'):
                    proxy.respond(value.grant, dict(model='llm-trusted', input='distinct turn after reopening ledger'))
                assert len(calls) == 8
            finally:reopened.close()
    finally:
        value.proxy.client.close(); value.store.close()
