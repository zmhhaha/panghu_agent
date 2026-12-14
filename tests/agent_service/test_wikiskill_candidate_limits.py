"""Candidate-only route gates and durable budgets; providers are mock transports."""
from copy import deepcopy
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from agent_service import animation_wikiskill_contract as C
from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.deploy import acceptance_probe as probe
from agent_service.deploy.model_checked_candidate import prepare_checked_candidate, create_checked_candidate
from agent_service.deploy.wikiskill_catalog import measure_wikiskill_bundle, prepare_wikiskill_catalog
from agent_service.model_route_readiness import (CONTRACT, WIKISKILL_CONTRACT, WIKISKILL_PROFILE,
    candidate_model_route)
from agent_service.store import jobs
from agent_service.worker_entry import HostConfig, host_policy
from test_animation_review_catalog import IMAGE, public_config
from test_candidate_scenario import write_scenario, synthetic_source_root_owner
from test_model_checked_candidate import reader, ready, REVISION


@pytest.fixture
def compiler(tmp_path):
    model = dict(revision='bounded-wikiskill-sol', api_mode='openai-responses', provider='task-model',
                 model='llm-trusted', capabilities=['text', 'tool_calls'])
    manifests, _ = measure_wikiskill_bundle(WIKISKILL_PROFILE, '4')
    _, hosts, _ = prepare_wikiskill_catalog(public_config(), profile=WIKISKILL_PROFILE, profile_revision='4',
        worker_image=IMAGE, source_pool_id='existing-pool', model_policy=model, resource_manifests=manifests)
    config = HostConfig.model_validate(hosts[WIKISKILL_PROFILE])
    snapshot = C.make_snapshot('synthetic-candidate', [dict(record_id='test', kind='brief',
        content={'fact': 'Bounded synthetic input only.'})], captured_at=1000., compilation_revision='4')
    document = C.build_input(snapshot, compilation_revision='4')
    files = C.input_files(snapshot, document, compilation_revision='4')
    path, source, _ = write_scenario(tmp_path / 'scenario', config.profile.name, dict(input_sha256=digest(document)), files)
    value = json.loads(path.read_bytes()); value['timeout_seconds'] = 3600; path.write_bytes(canonical_bytes(value))
    options = dict(name='bounded-wikiskill', worker_image=IMAGE, node='offline-node',
        bootstrap_secret='unused-bootstrap', upstream_secret='unused-upstream', scenario=path, source_dir=source)
    reservation = dict(name=options['name'], profile=config.profile.name, node=options['node'],
        uid_count=3, reusable=False, uid_start=2100000000)
    return config, options, reservation


@pytest.mark.parametrize('body', [ready(model=''), ready(revision='changed'), ready(upstream='other'),
    dict(status='ready', routes={'fixture-model': ready()['routes']['llm-trusted']})])
def test_compiler_alias_target_or_revision_error_precedes_uid_reservation(compiler, body):
    config, options, _ = compiler; calls = []
    with pytest.raises(ServiceError):
        prepare_checked_candidate(config, route_revision=REVISION, reader=reader(body),
            reserve_uid=lambda: calls.append('must-not-reserve'), **options)
    assert calls == []


def test_compiler_uses_a_distinct_contract_at_every_checked_entrypoint(compiler):
    config, options, reservation = compiler
    prepared = prepare_checked_candidate(config, route_revision=REVISION, reader=reader(),
        reserve_uid=lambda: reservation, **options)
    assert prepared['before_uid_preflight']['contract'] == WIKISKILL_CONTRACT
    assert prepared['before_uid_preflight']['configured_model'] == 'fixture-model'
    events = []
    result = create_checked_candidate(config, prepared['manifest'], route_revision=REVISION, reader=reader(),
        create_once=lambda value: events.append('simulated-create'))
    assert events == ['simulated-create']
    assert result['before_pod_preflight']['contract'] == WIKISKILL_CONTRACT
    with pytest.raises(ServiceError, match='contract_mismatch'):
        candidate_model_route(config, CONTRACT, REVISION, reader=reader())
    assert probe._bounded_review_candidate(WIKISKILL_PROFILE, dict(input_sha256='a' * 64), profile_revision='4')
    assert not probe._bounded_review_candidate(WIKISKILL_PROFILE, dict(input_sha256='a' * 64), profile_revision='3')


def authority(compiler, destination):
    config, options, reservation = compiler
    from agent_service.deploy.candidate_scenario import load_scenario
    scenario = load_scenario(options['scenario'], options['source_dir'], None, host_policy(config))
    value = probe.ProbeAuthority(config, destination, 'synthetic-upstream', 'synthetic-bootstrap',
        'synthetic-worker', 'agent-workers', reservation['uid_start'], scenario=scenario,
        model_route_contract=WIKISKILL_CONTRACT, model_route_revision=REVISION, model_route_reader=reader())
    return value


def test_compiler_gate_and_durable_single_job_limits_exist_before_provider_calls(compiler, tmp_path):
    config, _, reservation = compiler
    missing = tmp_path / 'must-not-exist'
    with pytest.raises(ServiceError, match='contract_required'):
        probe.ProbeAuthority(config, missing, 'unused', 'unused', 'worker', 'agent-workers', reservation['uid_start'])
    assert not missing.exists()
    value = authority(compiler, tmp_path / 'private-ledger')
    try:
        with value.store.engine.connect() as db:
            request = db.execute(select(jobs.c.request)).scalar_one()
            assert len(db.execute(select(jobs.c.id)).all()) == 1
        assert request['timeout_seconds'] == 3600
        assert request['model_limits'] == {'max_requests': 8, 'max_output_tokens': 8192}
        assert value.proxy.settings.max_calls_per_attempt == 8
        assert value.proxy.settings.max_output_tokens == 8192
        assert value.calls() == []
    finally:
        value.proxy.client.close(); value.store.close()


def activate_synthetic_allocation(value):
    """Unit-only lifecycle double; no operating-system UID or Pod exists."""
    value.register(str(uuid4()))
    job = value.store.get_job('candidate-probe', 'administrator', value.envelope.job_id)
    if job['state'] != 'running':
        assert value.store.claim_worker_start(value.envelope.attempt_id, value.envelope.request_sha256)
        assert value.store.mark_running(value.envelope.job_id, value.envelope.attempt_id, value.envelope.fence)


@pytest.mark.parametrize('missing_usage', [False, True])
def test_proxy_enforces_eighth_request_and_stops_after_missing_usage(compiler, tmp_path, missing_usage):
    value = authority(compiler, tmp_path / 'ledger'); observed = []
    try:
        activate_synthetic_allocation(value)
        value.proxy.client.close()
        def provider(request):
            observed.append(json.loads(request.content))
            result = dict(id='synthetic-response', object='response', status='completed', model='fixture-model',
                output=[], usage=dict(input_tokens=10, output_tokens=1, total_tokens=11))
            if missing_usage:
                result.pop('usage')
            return httpx.Response(200, json=result)
        value.proxy.client = httpx.Client(transport=httpx.MockTransport(provider))
        count = 1 if missing_usage else 8
        for index in range(count):
            result = value.proxy.respond(value.grant, dict(model='llm-trusted', store=False,
                max_output_tokens=8192, input=[dict(role='user', content=f'Synthetic request {index}')]))
            assert result[0] == 200
        with pytest.raises(ServiceError) as caught:
            value.proxy.respond(value.grant, dict(model='llm-trusted', store=False, max_output_tokens=8192,
                input=[dict(role='user', content='One distinct request beyond the allowed work')]))
        assert caught.value.code == ('model_admission_uncertain' if missing_usage else 'model_budget_exhausted')
        assert len(observed) == count and all(body['max_output_tokens'] <= 8192 for body in observed)
    finally:
        value.proxy.client.close(); value.store.close()
