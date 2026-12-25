"""Offline grants and durable admissions use the real execution database.

Synthetic catalog acceptance and MockTransport do not establish native Worker
or upstream readiness. No model/provider or academic network calls are made.
"""
from copy import deepcopy
from dataclasses import replace
import base64
import hashlib
import json
import logging
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import insert, select, update

from agent_service.contracts import ExecutionBindingPins, ServiceError, canonical_bytes, digest
from agent_service.model_proxy import (
    ModelGrantIssuer, ModelProxy, ModelProxySettings, create_model_proxy_app,
    image_evidence_for_job, image_inputs, observations, requests, request_limits,
    usage_evidence_for_job,
)
from agent_service.registry import DeploymentRegistry
from agent_service.store import Store, attempts, jobs, worker_allocations
from registry_fixtures import make_catalog
from scientific_agent.academic_observations import (
    AcademicObservationError, validate_academic_observations,
)


@pytest.fixture
def execution(tmp_path):
    opened = []

    def make(*, engine='pi', profile='workspace-task.v1', allocation=True, task_document=None,
             complete_usage=False, model_limits=None, model=None, business_ref='offline-task',
             recipe=None, **settings):
        configured = make_catalog(engine, True)
        registry = DeploymentRegistry.from_config(**{
            key: value for key, value in configured.items() if key != 'schema_version'})
        policy = registry.profiles().policy('workspace-task.v1', 'v1')
        model_policy = registry.binding('workspace-' + engine, 'binding-v1').model_policy
        if profile != policy.name or model is not None:
            # Only model scope is under test. This explicitly synthetic binding
            # supplies no native profile acceptance or production route.
            identity = policy.execution_binding.model_dump(mode='json', exclude={'sha256', 'schema_version'})
            identity['profile'] = profile
            if model is not None:
                model_policy = model_policy.model_copy(update={'model': model})
                identity['model_policy_sha256'] = digest(model_policy.model_dump(mode='json'))
            policy = replace(policy, name=profile,
                execution_binding=ExecutionBindingPins.create(**identity))
        store = Store('sqlite:///' + str(tmp_path / (str(len(opened)) + '.db')),
                      allow_sqlite=True)
        store.initialize()
        opened.append(store)
        request = dict(api_version='1', profile=profile, profile_revision='v1',
            business_ref=business_ref, task=task_document or {'prompt': 'offline'}, inputs=[], timeout_seconds=600)
        if recipe is not None:
            path = 'animation-manim-recipe-input.json'
            ref = store.put_input('tenant', 'business', path, canonical_bytes(recipe))
            request.update(task=dict(input_sha256=ref['sha256']), inputs=[dict(path=path,
                role='animation_manim_recipe_input', input_id=ref['input_id'], sha256=ref['sha256'])])
        if model_limits is not None:
            request['model_limits'] = model_limits
        store.submit('tenant', 'business', 'one', request, policy.pins())
        claimed = store.claim(lease_seconds=300, provisioning={engine: 'kubernetes_per_attempt'})
        with store.engine.connect() as db:
            row = db.execute(select(jobs).where(jobs.c.id == claimed['id'])).mappings().one()
            envelope = store._worker_envelope(db, row)
        if allocation:
            store.reserve_worker(envelope, 'offline-pool', 'agent-workers',
                'worker-' + envelope.attempt_id, 'a' * 64, agent_uid=2000000, aux_uid=2000001)
            assert store.claim_worker_create(envelope.attempt_id, envelope.request_sha256)
        calls = []

        def upstream(request):
            calls.append(request)
            return httpx.Response(200, json=_supplier_response() if complete_usage else {'object': 'response', 'output': []})

        client = httpx.Client(transport=httpx.MockTransport(upstream))
        opened.append(client)
        proxy = ModelProxy(store, ModelProxySettings(b'g' * 32,
            'https://fixed-upstream.invalid/v1', 'offline-provider-token', **settings), client=client)
        token = proxy.issuer.issue(envelope, model_policy)
        return SimpleNamespace(store=store, envelope=envelope, model_policy=model_policy,
            proxy=proxy, token=token, calls=calls,
            body={'model': model_policy.model, 'input': 'Offline fixture'})

    yield make
    for item in reversed(opened):
        item.close()


def error(code, action, status=None):
    with pytest.raises(ServiceError) as failure:
        action()
    assert failure.value.code == code
    if status is not None:
        assert failure.value.status == status


@pytest.mark.parametrize('engine', ['pi', 'hermes'])
def test_both_engines_use_scoped_responses_and_replay_without_spending_again(execution, engine):
    run = execution(engine=engine)
    assert run.proxy.issuer.issue(run.envelope, run.model_policy) == run.token
    grant = run.proxy.authorize(run.token)
    assert grant['request'] == run.envelope.request_sha256
    assert grant['binding'] == run.envelope.execution_binding.sha256
    expected = run.proxy.respond(run.token, run.body)
    assert expected == run.proxy.respond(run.token, dict(reversed(list(run.body.items()))))
    assert len(run.calls) == 1
    request = run.calls[0]
    assert str(request.url) == 'https://fixed-upstream.invalid/v1/responses'
    sent = json.loads(request.content)
    assert sent['store'] is False and sent['max_output_tokens'] == 32768
    assert sent['model'] == run.model_policy.model
    assert request.headers['authorization'] == 'Bearer offline-provider-token'
    assert 'offline-provider-token' not in run.token


@pytest.mark.parametrize('profile', [
    'video.art-studio.v1', 'video.animation-film-module.v1', 'video.animation-film-module.v2',
    'video.joint-plan-technical.v1', 'video.joint-plan-editorial-review.v1', 'video.resource-plan.v2',
    'video.joint-plan.v3', 'video.animation-production.v3',
])
@pytest.mark.parametrize('model', ['llm-trusted', 'custom-trusted'])
def test_video_pi_ultra_normalizes_before_admission_and_replay(execution, monkeypatch, profile, model):
    monkeypatch.setenv('AGENT_MODEL_PROXY_VIDEO_PI_ULTRA', '1')
    run = execution(profile=profile, model=model, complete_usage=True,
                    model_limits=dict(max_requests=1, max_output_tokens=8192))
    first = run.proxy.respond(run.token, run.body)
    assert run.proxy.respond(run.token, dict(run.body, reasoning={'effort': 'low'})) == first
    assert len(run.calls) == 1
    sent = json.loads(run.calls[0].content)
    assert sent == dict(run.body, store=False, max_output_tokens=8192, reasoning={'effort': 'ultra'})
    assert 'reasoning' not in run.body
    with run.store.engine.connect() as db:
        assert db.execute(select(requests.c.body_sha256)).scalar_one() == digest(sent)


@pytest.mark.parametrize('flag,profile,engine,model', [
    (None, 'video.art-studio.v1', 'pi', 'llm-trusted'),
    ('0', 'video.animation-film-module.v2', 'pi', 'custom-trusted'),
    ('0', 'video.joint-plan-technical.v1', 'pi', 'llm-trusted'),
    ('1', 'video.animation-create.v2', 'pi', 'llm-trusted'),
    ('1', 'video.reference-learning-review.v1', 'pi', 'llm-trusted'),
    ('1', 'video.animation-collaboration.v1', 'pi', 'llm-trusted'),
    ('1', 'video.animation-method-author.v2', 'pi', 'llm-trusted'),
    ('1', 'video.art-studio.v1', 'hermes', 'llm-trusted'),
    ('1', 'video.art-studio.v1', 'pi', 'fixture-model'),
])
def test_video_pi_ultra_is_opt_in_and_scoped_to_authenticated_job(
        execution, monkeypatch, flag, profile, engine, model):
    if flag is None:
        monkeypatch.delenv('AGENT_MODEL_PROXY_VIDEO_PI_ULTRA', raising=False)
    else:
        monkeypatch.setenv('AGENT_MODEL_PROXY_VIDEO_PI_ULTRA', flag)
    run = execution(profile=profile, engine=engine, model=model)
    body = dict(run.body, metadata={'profile': 'video.art-studio.v1'})
    run.proxy.respond(run.token, body)
    production = profile in {'video.art-studio.v1', 'video.animation-film-module.v2', 'video.joint-plan-technical.v1'}
    ceiling = 65_536 if production and engine == 'pi' and model in {'custom-trusted', 'llm-trusted'} else 32_768
    assert json.loads(run.calls[0].content) == dict(body, store=False, max_output_tokens=ceiling)


@pytest.mark.parametrize('step', ['script', 'narration', 'storyboard'])
def test_production_writing_and_direction_use_ultra(execution, monkeypatch, step):
    monkeypatch.setenv('AGENT_MODEL_PROXY_VIDEO_PI_ULTRA', '1')
    run = execution(profile='video.joint-plan-creative.v1', model='llm-trusted',
                    task_document={'step': step}, complete_usage=True)
    token = run.proxy.issuer.issue(run.envelope, run.model_policy, step=step)
    run.proxy.respond(token, dict(run.body, reasoning={'effort': 'medium'}))
    assert json.loads(run.calls[0].content)['reasoning'] == {'effort': 'ultra'}


@pytest.mark.parametrize('profile,ref,expected', [
    ('video.animation-review.v4', 'animation-review-input:film-review-', 'ultra'),
    ('video.animation-review.v4', 'animation-review-input:clip-review-', 'ultra'),
    ('video.animation-review.v4', 'animation-review-input:', 'medium'),
    ('video.picture-learning-author.v1', 'scene-space-world-author:', 'ultra'),
    ('video.picture-learning-review.v1', 'scene-space-world-review:', 'ultra'),
    ('video.picture-learning-review.v2', 'scene-space-classified-review:', 'ultra'),
    ('video.picture-learning-author.v1', 'picture-learning-author:', 'medium'),
    ('video.picture-learning-review.v2', 'picture-review-v2:lab-compare-', 'medium'),
])
def test_shared_video_profiles_use_server_operation(execution, monkeypatch, profile, ref, expected):
    monkeypatch.setenv('AGENT_MODEL_PROXY_VIDEO_PI_ULTRA', '1')
    run = execution(profile=profile, model='llm-trusted', business_ref=ref+'a'*64)
    body = dict(run.body, reasoning={'effort': 'medium'},
                metadata={'business_ref': 'animation-review-input:film-review-'+'a'*64})
    run.proxy.respond(run.token, body)
    sent = json.loads(run.calls[0].content)
    assert sent['reasoning'] == {'effort': expected}
    assert sent['max_output_tokens'] == (65_536 if expected == 'ultra' else 32_768)


@pytest.mark.parametrize('prefix,expected', [('film-', 'ultra'), ('', 'medium'), ('film-lab-', 'medium')])
def test_manim_effort_uses_frozen_resource_owner(execution, monkeypatch, prefix, expected):
    monkeypatch.setenv('AGENT_MODEL_PROXY_VIDEO_PI_ULTRA', '1')
    recipe = dict(schema='video.animation-manim-recipe-input.v1',
                  effect_id=prefix+'157b73dc-b706-4096-ad20-fb506313e768')
    run = execution(profile='video.animation-manim-recipe.v1', model='llm-trusted', recipe=recipe)
    run.proxy.respond(run.token, dict(run.body, reasoning={'effort': 'medium'}))
    sent = json.loads(run.calls[0].content)
    assert sent['reasoning'] == {'effort': expected}
    assert sent['max_output_tokens'] == (65_536 if expected == 'ultra' else 32_768)


@pytest.mark.parametrize('profile,engine,authorized,native,ceiling,expected', [
    ('video.joint-plan-technical.v1', 'pi', 16384, 8192, 32768, 16384),
    ('video.joint-plan-technical.v1', 'pi', 16384, 4096, 32768, 4096),
    ('video.joint-plan-technical.v1', 'pi', 16384, 8192, 12288, 12288),
    ('video.joint-plan-technical.v1', 'pi', 12288, 8192, 32768, 8192),
    ('video.joint-plan-technical.v1', 'pi', 12288, 16384, 32768, 12288),
    ('video.joint-plan-technical.v1', 'pi', 32768, 8192, 32768, 8192),
    ('video.joint-plan-technical.v1', 'pi', None, 8192, 32768, 8192),
    ('video.joint-plan-technical.v1', 'hermes', 16384, 8192, 32768, 8192),
    ('video.resource-plan.v2', 'pi', 16384, 8192, 32768, 8192),
])
def test_technical_pi_default_respects_explicit_grant_and_durable_limit(
        execution, profile, engine, authorized, native, ceiling, expected):
    limits = dict(max_requests=8, max_output_tokens=authorized) if authorized else None
    run = execution(engine=engine, profile=profile, model_limits=limits, max_output_tokens=ceiling, complete_usage=True)
    reply = run.proxy.respond(run.token, dict(run.body, max_output_tokens=native))
    assert json.loads(run.calls[0].content)['max_output_tokens'] == expected
    assert run.proxy.respond(run.token, dict(run.body, max_output_tokens=expected)) == reply
    assert len(run.calls) == 1
    with run.store.engine.connect() as db:
        measured = db.execute(select(request_limits.c.max_output_tokens)).scalars().all()
    assert measured == ([expected] if authorized else [])


def test_creative_stage_counts_are_independent_and_replay_does_not_consume_budget(execution):
    run = execution(profile='video.joint-plan-creative.v1', complete_usage=True)
    issuer = run.proxy.issuer
    script = issuer.issue(run.envelope, run.model_policy, step='script')
    narration = issuer.issue(run.envelope, run.model_policy, step='narration')
    assert issuer.decode(script)['step'] == 'script'
    assert script != narration and script != run.token
    error('model_grant_scope_mismatch', lambda: run.proxy.respond(run.token, run.body), 401)

    replies = []
    for number in range(8):
        replies.append(run.proxy.respond(script, dict(run.body, input=f'Script turn {number}')))
    assert run.proxy.respond(script, dict(run.body, input='Script turn 0')) == replies[0]
    error('model_step_budget_exhausted',
          lambda: run.proxy.respond(script, dict(run.body, input='Extra script turn')), 429)
    run.proxy.respond(narration, dict(run.body, input='Script turn 0'))
    assert len(run.calls) == 9

    with run.store.engine.connect() as db:
        job = dict(db.execute(select(jobs).where(jobs.c.id == run.envelope.job_id)).mappings().one())
    evidence = usage_evidence_for_job(run.store, job)
    assert evidence['creative_step_requests'] == dict(script=8, narration=1, storyboard=0)


def test_independent_creative_grant_matches_immutable_job_step(execution):
    from agent_service.kubernetes_provider import KubernetesWorkerAdapter
    from agent_service.worker_entry import HostSecrets

    run = execution(profile='video.joint-plan-creative.v1', task_document={'step': 'narration'},
                    complete_usage=True)
    issuer = run.proxy.issuer
    with pytest.raises(ValueError, match='matching step'):
        issuer.issue(run.envelope, run.model_policy, step='script')

    # Simulate a token issued by an older authority that knew the attempt
    # identity but did not constrain the requested stage.
    old_scope = SimpleNamespace(**run.envelope.model_dump(exclude={'task', 'execution_binding'}),
        task={}, execution_binding=run.envelope.execution_binding, request_sha256=run.envelope.request_sha256)
    wrong = issuer.issue(old_scope, run.model_policy, step='script')
    error('model_grant_scope_mismatch', lambda: run.proxy.respond(wrong, run.body), 401)
    error('model_grant_scope_mismatch', lambda: run.proxy.respond(run.token, run.body), 401)
    assert not run.calls

    adapter = object.__new__(KubernetesWorkerAdapter)
    adapter._token_key, adapter._receipt_key = b't' * 32, b'r' * 32
    adapter.model_grant_issuer, adapter.model_policy = issuer, run.model_policy
    secrets = HostSecrets.model_validate(adapter._credentials(run.envelope))
    assert set(secrets.model_proxy_step_tokens) == {'narration'}
    token = secrets.model_proxy_step_tokens['narration'].get_secret_value()
    run.proxy.respond(token, run.body)
    assert len(run.calls) == 1


def test_legacy_job_cannot_receive_a_creative_stage_grant(execution):
    run = execution()
    with pytest.raises(ValueError, match='staged creative attempt'):
        run.proxy.issuer.issue(run.envelope, run.model_policy, step='script')


def test_ephemeral_native_cache_hint_is_not_forwarded_or_a_new_paid_admission(execution):
    run = execution()
    body = dict(run.body, stream=True, max_output_tokens=8192,
        tools=[{'type': 'function', 'name': 'read', 'parameters': {'type': 'object'}}],
        prompt_cache_key='private-native-session-id')
    result = run.proxy.respond(run.token, body)
    sent = json.loads(run.calls[0].content)
    assert sent == {**run.body, 'stream': True, 'max_output_tokens': 8192,
                   'tools': body['tools'], 'store': False}
    assert 'private-native-session-id' not in run.calls[0].content.decode()
    assert run.proxy.respond(run.token, dict(body, prompt_cache_key='another-native-session')) == result
    assert run.proxy.respond(run.token, {key: value for key, value in body.items()
                                        if key != 'prompt_cache_key'}) == result
    assert len(run.calls) == 1


@pytest.mark.parametrize('cache_hint', [False, [], '', 'x' * 257, 'line\nbreak'])
def test_invalid_native_cache_hint_fails_before_admission(execution, cache_hint):
    run = execution()
    error('model_request_scope_invalid', lambda: run.proxy.respond(
        run.token, dict(run.body, prompt_cache_key=cache_hint)), 422)
    assert run.calls == []
    with run.store.engine.connect() as db:
        assert db.execute(select(requests)).all() == []


def test_complete_response_is_replayed_by_new_proxy_after_controller_restart(execution):
    run = execution()
    original = run.proxy.respond(run.token, run.body)
    recovered_store = Store(str(run.store.engine.url), allow_sqlite=True)
    recovered_store.initialize()
    recovered = ModelProxy(recovered_store, run.proxy.settings,
        client=httpx.Client(transport=httpx.MockTransport(
            lambda request: pytest.fail('Completed admission must not call upstream'))))
    try:
        assert recovered.respond(run.token, run.body) == original
    finally:
        recovered.client.close()
        recovered_store.close()


@pytest.mark.parametrize('token', ['', 'not-a-grant', 'a.b', None, 'x' * 2049])
def test_invalid_grants_never_reach_the_upstream(execution, token):
    run = execution()
    error('model_grant_invalid', lambda: run.proxy.respond(token, run.body), 401)
    assert run.calls == []


def test_signature_cannot_be_reused_with_another_attempt_or_signing_key(execution):
    run = execution()
    payload, signature = run.token.split('.')
    error('model_grant_invalid', lambda: run.proxy.authorize(payload[:-1] + 'A.' + signature), 401)
    error('model_grant_invalid', lambda: ModelGrantIssuer(b'z' * 32).decode(run.token), 401)
    expired = run.proxy.issuer.issue(run.envelope.model_copy(
        update={'deadline_at': time.time() - 1}), run.model_policy)
    error('model_grant_invalid', lambda: run.proxy.authorize(expired), 401)


@pytest.mark.parametrize('table,change', [
    (jobs, {'cancel_requested': True}),
    (jobs, {'fence': 999}),
    (jobs, {'state': 'completed'}),
    (jobs, {'lease_expires_at': 1.0}),
    (jobs, {'deadline_at': 1.0}),
    (attempts, {'fence': 999}),
    (worker_allocations, {'retired': True}),
    (worker_allocations, {'create_claimed': False}),
    (worker_allocations, {'request_sha256': '0' * 64}),
])
def test_grants_are_revoked_by_authoritative_job_and_allocation_state(execution, table, change):
    run = execution()
    with run.store.engine.begin() as db:
        db.execute(update(table).values(**change))
    error('model_grant_revoked', lambda: run.proxy.respond(run.token, run.body), 401)
    assert run.calls == []


def test_grant_requires_claimed_allocation_and_pinned_model_policy(execution):
    unallocated = execution(allocation=False)
    error('model_grant_revoked', lambda: unallocated.proxy.authorize(unallocated.token), 401)
    run = execution()
    changed = run.model_policy.model_copy(update={'model': 'a-different-model'})
    token = run.proxy.issuer.issue(run.envelope, changed)
    error('model_grant_scope_mismatch', lambda: run.proxy.authorize(token), 401)


def test_lost_upstream_response_retains_admission_and_never_automatically_retries(execution):
    run = execution()
    calls = []

    def fail(request):
        calls.append(request)
        raise httpx.ReadError('private upstream detail must not escape')

    run.proxy.client.close()
    run.proxy.client = httpx.Client(transport=httpx.MockTransport(fail))
    try:
        error('model_admission_uncertain', lambda: run.proxy.respond(run.token, run.body), 502)
        error('model_admission_uncertain', lambda: run.proxy.respond(run.token, run.body), 409)
        assert len(calls) == 1
        with run.store.engine.connect() as db:
            record = db.execute(select(requests)).mappings().one()
        assert record['state'] == 'admitted' and record['response'] is None
    finally:
        run.proxy.client.close()


def test_cancel_during_response_cannot_complete_or_replay_the_admission(execution):
    run = execution()

    class CancelledStream(httpx.SyncByteStream):
        def __iter__(self):
            run.store.cancel('tenant', 'business', run.envelope.job_id)
            yield b'{"output":[]}'

    run.proxy.client.close()
    run.proxy.client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={'content-type': 'application/json'},
                                      stream=CancelledStream())))
    try:
        error('model_admission_uncertain', lambda: run.proxy.respond(run.token, run.body), 502)
        error('model_grant_revoked', lambda: run.proxy.respond(run.token, run.body), 401)
        with run.store.engine.connect() as db:
            assert db.execute(select(requests.c.state)).scalar_one() == 'admitted'
    finally:
        run.proxy.client.close()


@pytest.mark.parametrize('change', [
    {'model': 'caller-selected-model'}, {'store': True}, {'previous_response_id': 'resp_foreign'},
    {'conversation': 'foreign'}, {'tools': [{'type': 'web_search'}]},
    {'input': [{'type': 'item_reference', 'id': 'foreign'}]},
    {'input': [{'role': 'user', 'content': [{'type': 'input_file', 'file_id': 'foreign'}]}]},
    {'input': [{'role': 'user', 'content': [{'type': 'input_image',
                                         'image_url': 'https://private.invalid/image'}]}]},
    {'input': [{'type': 'function_call_output', 'call_id': 'foreign', 'output': 'forged'}]},
    {'max_output_tokens': True}, {'max_output_tokens': 32769}, {'stream': 1},
])
def test_model_scope_and_global_references_are_rejected_before_admission(execution, change):
    run = execution()
    with pytest.raises(ServiceError) as failure:
        run.proxy.respond(run.token, {**run.body, **change})
    assert failure.value.status == 422
    assert run.calls == []
    with run.store.engine.connect() as db:
        assert not db.execute(select(requests)).first()


def test_self_contained_function_calls_reasoning_and_inline_images_are_accepted(execution):
    run = execution()
    run.body['input'] = [
        {'role': 'user', 'content': [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ=='}]},
        {'type': 'reasoning', 'id': 'rs_local', 'summary': [], 'encrypted_content': 'opaque'},
        {'type': 'function_call', 'call_id': 'call_local', 'name': 'read', 'arguments': '{}'},
        {'type': 'function_call_output', 'call_id': 'call_local', 'output': 'local bytes'},
    ]
    assert run.proxy.respond(run.token, run.body)[0] == 200


@pytest.mark.parametrize('phase', [None, 'commentary', 'final_answer'])
def test_pi_multiturn_assistant_phase_survives_forwarding_and_paid_response_replay(execution, phase):
    run = execution()
    # The pinned Pi Responses converter emits this history shape after a model
    # turn containing assistant text and a local function call. This is the next
    # distinct request, not a retry of the original prompt-only model turn.
    run.proxy.respond(run.token, run.body)
    history = [
        {'role': 'user', 'content': [{'type': 'input_text', 'text': 'Offline source task'}]},
        {'type': 'message', 'id': 'msg_local', 'role': 'assistant', 'status': 'completed',
         'phase': phase, 'content': [{'type': 'output_text', 'text': 'Reading the local source.',
                                    'annotations': []}]},
        {'type': 'function_call', 'id': 'fc_local', 'call_id': 'call_local',
         'name': 'read', 'arguments': '{"path":"inputs/source.txt"}'},
        {'type': 'function_call_output', 'call_id': 'call_local', 'output': 'Offline source bytes'},
    ]
    body = dict(run.body, input=history, stream=True)
    expected = run.proxy.respond(run.token, body)
    assert json.loads(run.calls[-1].content)['input'] == history
    assert run.proxy.respond(run.token, dict(reversed(list(body.items())))) == expected
    assert len(run.calls) == 2
    with run.store.engine.connect() as db:
        records = db.execute(select(requests)).mappings().all()
    assert len(records) == 2 and all(record['state'] == 'complete' for record in records)


def test_assistant_phase_is_part_of_distinct_request_admission_identity(execution):
    run = execution()
    body = dict(run.body, input=[{'type': 'message', 'role': 'assistant',
        'content': 'Offline prior model turn', 'phase': 'commentary'}])
    run.proxy.respond(run.token, body)
    changed = deepcopy(body)
    changed['input'][0]['phase'] = 'final_answer'
    run.proxy.respond(run.token, changed)
    run.proxy.respond(run.token, body)
    assert len(run.calls) == 2
    assert [json.loads(call.content)['input'][0]['phase'] for call in run.calls] == ['commentary', 'final_answer']
    with run.store.engine.connect() as db:
        identities = db.execute(select(requests.c.body_sha256)).scalars().all()
    assert len(set(identities)) == 2


@pytest.mark.parametrize('phase', ['', 'analysis', 'commentary\n', True, False, 0, 1, [], {}, ['commentary']])
def test_unknown_or_wrongly_typed_phase_is_rejected_before_admission(execution, phase):
    run = execution()
    body = dict(run.body, input=[{'type': 'message', 'role': 'assistant',
        'content': 'Offline history', 'phase': phase}])
    error('model_input_reference_not_authorized', lambda: run.proxy.respond(run.token, body), 422)
    assert run.calls == []
    with run.store.engine.connect() as db:
        assert db.execute(select(requests)).first() is None


@pytest.mark.parametrize('item', [
    {'type': 'message', 'role': 'assistant', 'content': 'Offline history',
     'phase': 'commentary', 'previous_response_id': 'foreign'},
    {'type': 'function_call', 'call_id': 'call_local', 'name': 'read',
     'arguments': '{}', 'phase': 'commentary'},
    {'type': 'item_reference', 'id': 'foreign', 'phase': 'final_answer'},
])
def test_phase_support_does_not_allow_extra_fields_or_other_input_types(execution, item):
    run = execution()
    error('model_input_reference_not_authorized', lambda: run.proxy.respond(
        run.token, dict(run.body, input=[item])), 422)
    assert run.calls == []
    with run.store.engine.connect() as db:
        assert db.execute(select(requests)).first() is None


@pytest.mark.parametrize('content', [
    [{'type': 'input_text', 'text': 'Offline tool result'}],
    [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ=='}],
    [{'type': 'input_text', 'text': 'Offline preview'},
     {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,YQ==', 'detail': 'high'},
     {'type': 'input_image', 'image_url': 'data:image/webp;base64,Yg==', 'detail': 'auto'}],
])
def test_pi_image_tool_result_preserves_content_role_call_identity_and_durable_replay(execution, content):
    run = execution()
    history = [
        {'role': 'user', 'content': 'Inspect the offline preview'},
        {'type': 'function_call', 'id': 'fc_preview', 'call_id': 'call_preview',
         'name': 'read', 'arguments': '{"path":"preview.png"}'},
        {'type': 'function_call_output', 'call_id': 'call_preview', 'output': deepcopy(content)},
    ]
    original = deepcopy(history)
    body = dict(run.body, input=history, stream=True)
    result = run.proxy.respond(run.token, body)
    assert json.loads(run.calls[0].content)['input'] == original
    assert history == original
    # Recover through another proxy instance to exercise persisted response
    # replay, not an in-memory cache. No extra paid model request is allowed.
    recovered = ModelProxy(run.store, run.proxy.settings, client=httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail('Do not repay for image tool history'))))
    try:
        assert recovered.respond(run.token, body) == result
    finally:
        recovered.client.close()
    assert len(run.calls) == 1
    with run.store.engine.connect() as db:
        assert db.execute(select(requests.c.state)).scalar_one() == 'complete'


def _image_history(raw):
    return [
        {'role': 'user', 'content': 'Inspect the supplied frame.'},
        {'type': 'function_call', 'call_id': 'read_frame', 'name': 'read',
         'arguments': '{"path":"inputs/frame.png"}'},
        {'type': 'function_call_output', 'call_id': 'read_frame', 'output': [
            {'type': 'input_text', 'text': 'Read image file [image/png]'},
            {'type': 'input_image', 'image_url': 'data:image/png;base64,'
             + base64.b64encode(raw).decode('ascii')}]},
    ]


def test_image_evidence_is_measured_from_completed_upstream_bytes_and_bound_to_envelope(execution):
    run = execution()
    raw = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9YLXnG0AAAAASUVORK5CYII=')
    body = dict(run.body, input=_image_history(raw))
    run.proxy.respond(run.token, body)
    job = run.store.get_job('tenant', 'business', run.envelope.job_id)
    proof = image_evidence_for_job(run.store, job)
    assert proof['schema'] == 'agent-model-image-evidence.v1'
    assert proof['evidence_scope'] == 'completed_upstream_transport'
    assert proof['job_id'] == run.envelope.job_id
    assert proof['attempt_id'] == run.envelope.attempt_id
    assert proof['request_sha256'] == run.envelope.request_sha256
    assert proof['images'] == [dict(sha256=hashlib.sha256(raw).hexdigest(),
        media_type='image/png', byte_length=len(raw), input_item_index=2, part_index=1,
        model_request_sha256=digest(run.proxy._body(body, run.proxy.issuer.decode(run.token))),
        model_request_completed=True)]
    forwarded = json.loads(run.calls[0].content)
    assert base64.b64decode(forwarded['input'][2]['output'][1]['image_url'].split(',')[1]) == raw
    # The independent metadata carries no prompt, filename, inline bytes or key.
    serialized = json.dumps(proof)
    assert all(value not in serialized for value in ('inputs/frame.png', 'Read image',
        base64.b64encode(raw).decode('ascii'), 'offline-provider-token', run.token))
    run.proxy.respond(run.token, body)
    assert len(run.calls) == 1
    assert image_evidence_for_job(run.store, job) == proof
    # Evidence remains available after grant revocation and writer shutdown.
    run.store.cancel('tenant', 'business', run.envelope.job_id)
    assert image_evidence_for_job(run.store, run.store.get_job('tenant', 'business',
        run.envelope.job_id)) == proof


def test_uncertain_model_transport_cannot_prove_frame_delivery(execution):
    run = execution()
    run.proxy.client.close()
    run.proxy.client = httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(503, content=b'upstream unavailable')))
    body = dict(run.body, input=_image_history(b'frame bytes'))
    error('model_admission_uncertain', lambda: run.proxy.respond(run.token, body), 502)
    job = run.store.get_job('tenant', 'business', run.envelope.job_id)
    assert image_evidence_for_job(run.store, job)['images'] == []
    with run.store.engine.connect() as db:
        assert db.execute(select(image_inputs.c.sha256)).scalar_one() == hashlib.sha256(b'frame bytes').hexdigest()
    assert image_evidence_for_job(run.store, dict(job, attempt_id='unrelated-attempt'))['images'] == []
    assert image_evidence_for_job(run.store, dict(job, fence=job['fence'] + 1))['images'] == []


def test_text_only_requests_and_legacy_records_have_no_image_evidence(execution):
    run = execution()
    run.proxy.respond(run.token, run.body)
    job = run.store.get_job('tenant', 'business', run.envelope.job_id)
    assert image_evidence_for_job(run.store, job)['images'] == []


def test_image_evidence_control_api_and_client_enforce_tenant_caller_and_profile(execution):
    from agent_service.api import ApiSettings, create_app
    from agent_service.client import AgentClient
    from agent_service.contracts import Principal
    run = execution()
    run.proxy.respond(run.token, dict(run.body, input=_image_history(b'actual frame')))
    registry = DeploymentRegistry.from_config(**{key: value for key, value in
        make_catalog('pi', True).items() if key != 'schema_version'}).profiles()
    configured = ApiSettings({'a' * 40: Principal('tenant', 'business', frozenset({'workspace-task.v1'})),
        'b' * 40: Principal('other', 'business', frozenset({'workspace-task.v1'})),
        'c' * 40: Principal('tenant', 'other', frozenset({'workspace-task.v1'})),
        'd' * 40: Principal('tenant', 'business', frozenset())})
    with TestClient(create_app(configured, run.store, registry)) as control:
        path = '/v1/jobs/' + run.envelope.job_id + '/model-image-evidence'
        assert control.get(path).status_code == 401
        for token in ('b' * 40, 'c' * 40, 'd' * 40):
            assert control.get(path, headers={'Authorization': 'Bearer ' + token}).status_code == 404
        def forward(request):
            result = control.request(request.method, request.url.path, headers=request.headers)
            return httpx.Response(result.status_code, json=result.json())
        with AgentClient('http://control.invalid', 'a' * 40,
                transport=httpx.MockTransport(forward)) as client:
            proof = client.model_image_evidence(run.envelope.job_id)
            assert proof['images'][0]['sha256'] == hashlib.sha256(b'actual frame').hexdigest()
            assert proof['request_sha256'] == run.envelope.request_sha256
            with pytest.raises(ValueError):
                client.model_image_evidence('../foreign-job')


def test_malformed_base64_is_rejected_before_admission_or_evidence(execution):
    run = execution()
    body = dict(run.body, input=_image_history(b'valid'))
    body['input'][-1]['output'][-1]['image_url'] = 'data:image/png;base64,Y==='
    error('model_input_reference_not_authorized', lambda: run.proxy.respond(run.token, body), 422)
    assert run.calls == []
    with run.store.engine.connect() as db:
        assert db.execute(select(requests)).first() is None
        assert db.execute(select(image_inputs)).first() is None


def test_changed_tool_image_bytes_create_distinct_request_identity(execution):
    run = execution()
    body = dict(run.body, input=[
        {'type': 'function_call', 'call_id': 'call_preview', 'name': 'read', 'arguments': '{}'},
        {'type': 'function_call_output', 'call_id': 'call_preview',
         'output': [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ=='}]},
    ])
    run.proxy.respond(run.token, body)
    changed = deepcopy(body)
    changed['input'][-1]['output'][0]['image_url'] = 'data:image/png;base64,Yg=='
    run.proxy.respond(run.token, changed)
    run.proxy.respond(run.token, body)
    assert len(run.calls) == 2
    with run.store.engine.connect() as db:
        assert len(set(db.execute(select(requests.c.body_sha256)).scalars())) == 2


@pytest.mark.parametrize('output', [
    [], [{'type': 'input_text', 'text': ''}] * 2001, None, {}, False,
    [None], ['text'], [{'type': 'input_text', 'text': 42}],
    [{'type': 'input_text', 'text': 'x', 'file_id': 'foreign'}],
    [{'type': 'output_text', 'text': 'x'}],
    [{'type': 'input_file', 'file_id': 'foreign'}],
    [{'type': 'item_reference', 'id': 'foreign'}],
    [{'type': 'input_image', 'file_id': 'foreign'}],
    [{'type': 'input_image', 'image_url': 'https://remote.invalid/private.png'}],
    [{'type': 'input_image', 'image_url': 'file:///private.png'}],
    [{'type': 'input_image', 'image_url': 'data:image/svg+xml;base64,YQ=='}],
    [{'type': 'input_image', 'image_url': 'data:image/png;base64,'}],
    [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ==\n'}],
    [{'type': 'input_image', 'image_url': {'url': 'data:image/png;base64,YQ=='}}],
    [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ==', 'file_id': 'foreign'}],
    [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ==', 'detail': []}],
    [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ==', 'detail': 'unknown'}],
])
def test_tool_output_array_scope_is_checked_before_admission(execution, output):
    run = execution()
    body = dict(run.body, input=[
        {'type': 'function_call', 'call_id': 'call_preview', 'name': 'read', 'arguments': '{}'},
        {'type': 'function_call_output', 'call_id': 'call_preview', 'output': output},
    ])
    error('model_input_reference_not_authorized', lambda: run.proxy.respond(run.token, body), 422)
    assert run.calls == []
    with run.store.engine.connect() as db:
        assert db.execute(select(requests)).first() is None


def test_inline_tool_image_cannot_reference_a_call_outside_its_history(execution):
    run = execution()
    body = dict(run.body, input=[{'type': 'function_call_output', 'call_id': 'foreign',
        'output': [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ=='}]}])
    error('model_input_reference_not_authorized', lambda: run.proxy.respond(run.token, body), 422)
    assert run.calls == []
    with run.store.engine.connect() as db:
        assert db.execute(select(requests)).first() is None


def test_tool_result_content_part_limit_includes_the_last_allowed_part():
    history = [
        {'type': 'function_call', 'call_id': 'local', 'name': 'read', 'arguments': '{}'},
        {'type': 'function_call_output', 'call_id': 'local',
         'output': [{'type': 'input_text', 'text': 'Offline tool result'}] * 2000},
    ]
    ModelProxy._input(history)
    history[-1]['output'].append({'type': 'input_text', 'text': 'Offline excess part'})
    error('model_input_reference_not_authorized', lambda: ModelProxy._input(history), 422)


def test_sse_response_bytes_and_media_type_survive_durable_replay(execution):
    run = execution()
    payload = b'event: response.completed\ndata: {"output":[]}\n\n'
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, headers={'content-type': 'text/event-stream; charset=utf-8'},
                              content=payload)

    run.proxy.client.close()
    run.proxy.client = httpx.Client(transport=httpx.MockTransport(upstream))
    try:
        body = {**run.body, 'stream': True}
        assert run.proxy.respond(run.token, body) == (200, 'text/event-stream', payload)
        assert run.proxy.respond(run.token, body) == (200, 'text/event-stream', payload)
        assert len(calls) == 1
    finally:
        run.proxy.client.close()


@pytest.mark.parametrize('reasoning', [
    {'type': 'reasoning', 'id': 'rs_offline', 'encrypted_content': 'opaque-offline-ciphertext',
     'summary': [], 'content': []},  # Exact observed r7 shape; no real cipher or text.
    {'type': 'reasoning', 'id': 'rs_offline', 'status': 'completed', 'encrypted_content': None,
     'summary': [{'type': 'summary_text', 'text': 'Offline summary fixture'}],
     'content': [{'type': 'reasoning_text', 'text': 'Offline content fixture'}]},
])
def test_pi_native_reasoning_history_is_preserved_and_replayed_without_new_reasoning_parameters(execution, reasoning):
    run = execution()
    body = dict(run.body, input=[{'role': 'user', 'content': 'Offline task'}, reasoning,
        {'type': 'function_call', 'call_id': 'call_local', 'name': 'read', 'arguments': '{}'},
        {'type': 'function_call_output', 'call_id': 'call_local', 'output': 'Offline tool result'}])
    expected = run.proxy.respond(run.token, body)
    sent = json.loads(run.calls[0].content)
    assert sent['input'] == body['input']
    assert 'reasoning' not in sent and 'include' not in sent
    assert run.proxy.respond(run.token, body) == expected
    assert len(run.calls) == 1
    changed = deepcopy(body)
    changed['input'][1]['encrypted_content'] = 'changed-offline-ciphertext'
    run.proxy.respond(run.token, changed)
    assert len(run.calls) == 2
    with run.store.engine.connect() as db:
        assert len(set(db.execute(select(requests.c.body_sha256)).scalars())) == 2


@pytest.mark.parametrize('change', [
    {'id': None}, {'id': ''}, {'id': []}, {'encrypted_content': {}}, {'status': []}, {'status': 'unknown'},
    {'summary': None}, {'content': None}, {'content': {}}, {'content': [None]},
    {'content': [{'type': 'summary_text', 'text': 'wrong content kind'}]},
    {'summary': [{'type': 'reasoning_text', 'text': 'wrong summary kind'}]},
    {'content': [{'type': 'reasoning_text', 'text': 42}]},
    {'content': [{'type': 'reasoning_text', 'text': 'offline', 'url': 'https://remote.invalid'}]},
    {'content': [{'type': 'item_reference', 'id': 'foreign'}]},
    {'content': [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ=='}]},
    {'previous_response_id': 'foreign'},
    {'content': [{'type': 'reasoning_text', 'text': 'offline'}] * 2001},
])
def test_native_reasoning_unknown_fields_types_or_references_fail_before_admission(execution, change):
    run = execution()
    item = dict(type='reasoning', id='rs_offline', encrypted_content='opaque-offline', summary=[], content=[])
    item.update(change)
    error('model_input_reference_not_authorized', lambda: run.proxy.respond(
        run.token, dict(run.body, input=[item])), 422)
    assert run.calls == []
    with run.store.engine.connect() as db:
        assert db.execute(select(requests)).first() is None


def test_completed_replay_does_not_consume_the_distinct_request_budget(execution):
    run = execution(max_calls_per_attempt=1)
    run.proxy.respond(run.token, run.body)
    run.proxy.respond(run.token, run.body)
    error('model_budget_exhausted', lambda: run.proxy.respond(
        run.token, {**run.body, 'input': 'Different request'}), 429)
    assert len(run.calls) == 1


def test_film_module_allows_sixteen_calls_then_rejects_without_changing_history(execution):
    run = execution(profile='video.animation-film-module.v1', max_calls_per_attempt=40)
    bodies = [dict(run.body, input='Offline module turn ' + str(index)) for index in range(15)]
    write_history = [
        {'role': 'user', 'content': 'Offline module task'},
        {'type': 'function_call', 'call_id': 'call_write', 'name': 'write',
         'arguments': '{"path":"output.json","content":"offline module"}'},
        {'type': 'function_call_output', 'call_id': 'call_write', 'output': 'Wrote output.json'},
    ]
    bodies.append(dict(run.body, input=write_history))
    original_bodies = deepcopy(bodies)

    def recorded_state():
        with run.store.engine.connect() as db:
            return {table.name: [dict(row) for row in db.execute(select(table)).mappings()]
                    for table in (jobs, attempts, worker_allocations, requests, image_inputs)}

    control_before = recorded_state()
    with TestClient(create_model_proxy_app(run.proxy)) as client:
        headers = {'Authorization': 'Bearer ' + run.token}
        for body in bodies:
            response = client.post('/v1/responses', headers=headers, json=body)
            assert response.status_code == 200
        assert len(run.calls) == 16
        assert json.loads(run.calls[-1].content)['input'] == write_history
        before_replay = recorded_state()
        records = before_replay[requests.name]
        assert len(records) == 16 and all(row['state'] == 'complete' for row in records)

        # Paid responses remain replayable at the cap, including the request
        # after a write result. A new body must fail before durable admission.
        for body in (bodies[0], bodies[-1]):
            assert client.post('/v1/responses', headers=headers, json=body).status_code == 200
        rejected = client.post('/v1/responses', headers=headers,
            json=dict(run.body, input='Offline seventeenth module turn'))
        assert rejected.status_code == 429
        assert rejected.json() == {'error': {'code': 'model_budget_exhausted'}}

    assert len(run.calls) == 16
    assert bodies == original_bodies
    assert recorded_state() == before_replay
    for table in (jobs, attempts, worker_allocations):
        assert before_replay[table.name] == control_before[table.name]


@pytest.mark.parametrize('job_limit, operator_limit, allowed, rejection', [
    (16, 40, 16, 'model_budget_exhausted'),
    (8, 40, 8, 'model_job_budget_exhausted'),
    (16, 5, 5, 'model_budget_exhausted'),
])
def test_technical_planning_turns_respect_frozen_job_and_operator_limits(
        execution, job_limit, operator_limit, allowed, rejection):
    run = execution(profile='video.joint-plan-technical.v1', model='llm-trusted',
        max_calls_per_attempt=operator_limit, complete_usage=True,
        model_limits=dict(max_requests=job_limit, max_output_tokens=65_536))

    def turn(number):
        return run.proxy.respond(run.token, dict(run.body, input=f'Technical turn {number}'))

    for number in range(1, allowed + 1):
        assert turn(number)[0] == 200
    error(rejection, lambda: turn(allowed + 1), 429)
    # At the new limit both the first extra turn and the final turn remain replayable.
    for number in ((9, 16) if allowed == 16 else (allowed,)):
        assert turn(number)[0] == 200
    assert len(run.calls) == allowed
    with run.store.engine.connect() as db:
        assert db.execute(select(requests.c.state)).scalars().all() == ['complete'] * allowed
        limits = db.execute(select(request_limits.c.max_requests, request_limits.c.max_output_tokens)).all()
        assert limits == [(job_limit, 65_536)] * allowed


@pytest.mark.parametrize('profile, allowed', [
    ('video.art-studio.v1', 8),
    ('video.joint-plan-editorial-review.v1', 6),
    ('video.resource-plan.v2', 8),
])
def test_technical_planning_limit_does_not_expand_other_production_roles(execution, profile, allowed):
    run = execution(profile=profile, max_calls_per_attempt=40)
    for number in range(allowed):
        assert run.proxy.respond(run.token, dict(run.body, input=str(number)))[0] == 200
    error('model_budget_exhausted', lambda: run.proxy.respond(
        run.token, dict(run.body, input=str(allowed))), 429)
    assert len(run.calls) == allowed


def test_technical_planning_sixteen_turns_keep_existing_output_pool(execution):
    run = execution(profile='video.joint-plan-technical.v1', model='llm-trusted',
        model_limits=dict(max_requests=16, max_output_tokens=65_536))
    with httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=_supplier_response(output_tokens=65_536)))) as source:
        run.proxy.client = source
        for number in (1, 2):
            assert run.proxy.respond(run.token, dict(run.body, input=str(number)))[0] == 200
        error('model_job_output_limit_exceeded', lambda: run.proxy.respond(
            run.token, dict(run.body, input='3')), 429)


@pytest.mark.parametrize('configured', range(1, 9))
def test_film_module_honors_stricter_operator_caps_and_free_replay(execution, configured):
    run = execution(profile='video.animation-film-module.v1', max_calls_per_attempt=configured)
    for index in range(configured):
        run.proxy.respond(run.token, dict(run.body, input='Request ' + str(index)))
    replay = dict(run.body, input='Request 0')
    assert run.proxy.respond(run.token, replay)[0] == 200
    error('model_budget_exhausted', lambda: run.proxy.respond(
        run.token, dict(run.body, input='Request ' + str(configured))), 429)
    assert len(run.calls) == configured
    with run.store.engine.connect() as db:
        assert len(db.execute(select(requests)).all()) == configured


@pytest.mark.parametrize('profile', ['video.animation-method-author.v1', 'video.animation-method-review.v1',
                                   'video.picture-learning-author.v1', 'video.picture-learning-review.v1',
                                   'video.reference-learning-author.v1', 'video.reference-learning-review.v1',
                                   'video.animation-method-author.v2', 'video.animation-method-review.v2',
                                   'video.animation-production.v1', 'video.animation-production.v2',
                                   'video.animation-production.v3'])
def test_method_roles_have_an_eight_request_hard_cap_and_free_completed_replay(execution, profile):
    run = execution(profile=profile, max_calls_per_attempt=40)
    for index in range(8):
        run.proxy.respond(run.token, dict(run.body, input='Request ' + str(index)))
    run.proxy.respond(run.token, dict(run.body, input='Request 0'))
    error('model_budget_exhausted', lambda: run.proxy.respond(
        run.token, dict(run.body, input='Request 8')), 429)
    assert len(run.calls) == 8
    with run.store.engine.connect() as db:
        assert len(db.execute(select(requests)).all()) == 8


@pytest.mark.parametrize('profile', ['video.animation-method-author.v1', 'video.animation-method-review.v1',
                                   'video.picture-learning-author.v1', 'video.picture-learning-review.v1',
                                   'video.reference-learning-author.v1', 'video.reference-learning-review.v1',
                                   'video.animation-method-author.v2', 'video.animation-method-review.v2',
                                   'video.animation-production.v1', 'video.animation-production.v2',
                                   'video.animation-production.v3'])
def test_operator_can_tighten_method_limit_further(execution, profile):
    run = execution(profile=profile, max_calls_per_attempt=1)
    run.proxy.respond(run.token, run.body)
    error('model_budget_exhausted', lambda: run.proxy.respond(
        run.token, dict(run.body, input='Another request')), 429)
    assert len(run.calls) == 1


@pytest.mark.parametrize('profile', ['workspace-task.v1', 'video.animation-create.v2',
    'video.animation-review.v4', 'video.animation-method-author.v99', 'other.animation-method-author.v1'])
def test_existing_and_similarly_named_roles_keep_their_configured_limit(execution, profile):
    run = execution(profile=profile, max_calls_per_attempt=10)
    for index in range(10):
        run.proxy.respond(run.token, dict(run.body, input='Request ' + str(index)))
    error('model_budget_exhausted', lambda: run.proxy.respond(
        run.token, dict(run.body, input='Request 10')), 429)
    assert len(run.calls) == 10


@pytest.mark.parametrize('status,headers,raw', [
    (302, {'location': 'https://other.invalid', 'content-type': 'application/json'}, b'{}'),
    (429, {'content-type': 'application/json'}, b'{"private":"provider response"}'),
    (200, {'content-type': 'text/html'}, b'private page'),
    (200, {'content-type': 'application/json'}, b''),
    (200, {'content-type': 'application/json'}, b'0123456789'),
])
def test_bad_or_oversized_upstream_responses_remain_uncertain(execution, status, headers, raw):
    run = execution(max_response_bytes=8)
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(status, headers=headers, content=raw)

    run.proxy.client.close()
    run.proxy.client = httpx.Client(transport=httpx.MockTransport(upstream))
    try:
        error('model_admission_uncertain', lambda: run.proxy.respond(run.token, run.body), 502)
        error('model_admission_uncertain', lambda: run.proxy.respond(run.token, run.body), 409)
        assert len(calls) == 1
    finally:
        run.proxy.client.close()


@pytest.mark.parametrize('failure_kind,stage,category,code,status,media', [
    ('rejected', 'validate_upstream', 'service_error', 'model_upstream_rejected', 503, 'json'),
    ('private_media', 'validate_upstream', 'service_error', 'model_upstream_protocol_invalid', 200, 'other'),
    ('connect_timeout', 'open_upstream', 'http_connect_timeout', 'unclassified_error', None, 'unknown'),
    ('read_error', 'receive_upstream', 'http_read_error', 'unclassified_error', 200, 'event_stream'),
    ('revoked', 'authorize_upstream', 'service_error', 'model_grant_revoked', None, 'unknown'),
    ('persistence', 'persist_response', 'unexpected_error', 'unclassified_error', 200, 'json'),
])
def test_upstream_failure_diagnostics_are_bounded_and_preserve_uncertain_admission(
        execution, caplog, monkeypatch, failure_kind, stage, category, code, status, media):
    run = execution()
    private = 'PRIVATE_BODY_HEADER_EXCEPTION_AND_REQUEST_DATA'
    run.body['input'] = private
    calls = []

    class BrokenStream(httpx.SyncByteStream):
        def __init__(self, request):
            self.request = request

        def __iter__(self):
            raise httpx.ReadError(private, request=self.request)
            yield b''  # Explicit stream generator; no model bytes are delivered.

    def upstream(request):
        calls.append(request)
        if failure_kind == 'connect_timeout':
            raise httpx.ConnectTimeout(private, request=request)
        if failure_kind == 'read_error':
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  stream=BrokenStream(request))
        if failure_kind == 'rejected':
            return httpx.Response(503, headers={'content-type': 'application/json',
                'x-private-header': private}, json={'error': {'message': private}})
        if failure_kind == 'private_media':
            return httpx.Response(200, headers={'content-type': 'application/' + private},
                                  content=private.encode())
        return httpx.Response(200, json={'output': [private]})

    if failure_kind == 'revoked':
        original_authorize, authorizations = run.proxy.authorize, []

        def revoke_after_admission(token):
            authorizations.append(True)
            if len(authorizations) == 2:
                raise ServiceError('model_grant_revoked', 401)
            return original_authorize(token)

        monkeypatch.setattr(run.proxy, 'authorize', revoke_after_admission)
    if failure_kind == 'persistence':
        original_begin, transactions = run.store.engine.begin, []

        def fail_response_persistence():
            transactions.append(True)
            if len(transactions) == 2:
                raise RuntimeError(private)
            return original_begin()

        monkeypatch.setattr(run.store.engine, 'begin', fail_response_persistence)
    run.proxy.client.close()
    run.proxy.client = httpx.Client(transport=httpx.MockTransport(upstream))
    try:
        with caplog.at_level(logging.WARNING, logger='agent_service.diagnostics'):
            error('model_admission_uncertain', lambda: run.proxy.respond(run.token, run.body), 502)
            # An uncertain admission never calls the upstream a second time.
            error('model_admission_uncertain', lambda: run.proxy.respond(run.token, run.body), 409)
        assert len(calls) == (0 if failure_kind == 'revoked' else 1)
        records = [record for record in caplog.records if record.name == 'agent_service.diagnostics']
        assert len(records) == 1
        assert json.loads(records[0].getMessage()) == dict(event='execution_failure',
            component='model_proxy', stage=stage, category=category, code=code, errno=None,
            upstream_status=status, upstream_media=media)
        assert records[0].exc_info is None and not records[0].stack_info
        for sensitive in (private, run.token, run.proxy.settings.upstream_token,
                          run.proxy.settings.upstream_base_url, run.envelope.attempt_id):
            assert sensitive not in records[0].getMessage()
        with run.store.engine.connect() as db:
            record = db.execute(select(requests)).mappings().one()
        assert record['state'] == 'admitted'
        if failure_kind == 'rejected':
            assert record['status'] == 503 and record['media_type'] == 'application/json'
            assert json.loads(record['response']) == {'error': {'message': private}}
        else:
            assert record['status'] is None and record['response'] is None
    finally:
        run.proxy.client.close()


def test_successful_model_response_and_replay_emit_no_failure_warning(execution, caplog):
    run = execution()
    with caplog.at_level(logging.WARNING, logger='agent_service.diagnostics'):
        first = run.proxy.respond(run.token, run.body)
        assert run.proxy.respond(run.token, run.body) == first
    assert len(run.calls) == 1
    assert not [record for record in caplog.records if record.name == 'agent_service.diagnostics']


def observed_search():
    search = dict(source='crossref', query='controlled fixture', searched_at='2026-10-26T00:00:00Z',
        status='success', result_count=0, error=None)
    request = dict(tool='academic_search',
                   payload={'query': search['query'], 'providers': ['crossref'], 'limit': 1})
    response = dict(schema_version='1', searches=[search], papers=[], database_total=None, notes=[])
    return request, response


def test_real_tool_admission_is_replayed_and_bound_to_observed_search_bytes(execution, monkeypatch):
    run = execution(profile='research.generate.v1')
    request, result = observed_search()
    calls = []

    def actual_bridge(tool, payload, task):
        calls.append((tool, payload, task))
        return result

    monkeypatch.setattr('agent_service.profiles.research.academic_tool', actual_bridge)
    assert run.proxy.academic(run.token, request) == result
    assert run.proxy.academic(run.token, request) == result
    assert len(calls) == 1
    observed = run.proxy.academic_observations(run.token)
    assert observed['observations'][0]['call_sha256'] == digest(request)
    arguments = dict(attempt_id=run.envelope.attempt_id,
        request_sha256=run.envelope.request_sha256,
        source_policy={'providers': ['crossref'], 'max_results': 1})
    searches = canonical_bytes(result['searches'][0]) + b'\n'
    checked = validate_academic_observations(canonical_bytes(observed), searches, b'', **arguments)
    assert checked['search_calls'] == 1 and checked['scientific_accuracy_verified'] is False
    forged = deepcopy(result['searches'][0])
    forged['result_count'] = 123
    with pytest.raises(AcademicObservationError):
        validate_academic_observations(canonical_bytes(observed), canonical_bytes(forged) + b'\n', b'', **arguments)
    with pytest.raises(AcademicObservationError):
        validate_academic_observations(canonical_bytes(observed), searches, b'',
            **{**arguments, 'attempt_id': '00000000-0000-0000-0000-000000000001'})


def test_interrupted_tool_call_is_retained_and_forged_complete_ledger_is_rejected(execution, monkeypatch):
    run = execution(profile='research.generate.v1')
    request, result = observed_search()
    calls = []

    def fail(*args):
        calls.append(args)
        raise RuntimeError('Interrupted actual bridge')

    monkeypatch.setattr('agent_service.profiles.research.academic_tool', fail)
    with pytest.raises(RuntimeError):
        run.proxy.academic(run.token, request)
    error('tool_observation_uncertain', lambda: run.proxy.academic(run.token, request), 409)
    assert len(calls) == 1
    observed = run.proxy.academic_observations(run.token)
    assert observed['observations'][0]['state'] == 'admitted'
    with pytest.raises(AcademicObservationError):
        validate_academic_observations(canonical_bytes(observed),
            canonical_bytes(result['searches'][0]) + b'\n', b'',
            attempt_id=run.envelope.attempt_id, request_sha256=run.envelope.request_sha256,
            source_policy={'providers': ['crossref'], 'max_results': 1})


def test_tool_bridge_rejects_non_research_profile_without_calling_it(execution, monkeypatch):
    run = execution()
    monkeypatch.setattr('agent_service.profiles.research.academic_tool',
        lambda *args: pytest.fail('Workspace profile cannot access the research bridge'))
    error('research_tool_not_authorized', lambda: run.proxy.academic(run.token, observed_search()[0]), 403)
    with run.store.engine.connect() as db:
        assert not db.execute(select(observations)).first()


def test_staged_retrieval_budget_counts_admission_but_replays_without_spending_again(execution, monkeypatch):
    run = execution(profile='research.retrieve.v1',
        task_document={'source_policy': {'max_search_calls': 1}})
    request, result = observed_search()
    calls = []
    monkeypatch.setattr('agent_service.profiles.research.academic_tool',
        lambda *args: calls.append(args) or result)
    assert run.proxy.academic(run.token, request) == result
    assert run.proxy.academic(run.token, request) == result
    changed = deepcopy(request)
    changed['payload']['query'] = 'A second bounded query'
    error('research_tool_budget_exhausted', lambda: run.proxy.academic(run.token, changed), 429)
    assert len(calls) == 1


def test_uncertain_staged_search_consumes_budget_and_no_new_request_is_admitted(execution, monkeypatch):
    run = execution(profile='research.retrieve.v1',
        task_document={'source_policy': {'max_search_calls': 1}})
    request, _ = observed_search()
    def interrupted(*args):
        raise RuntimeError('offline interruption')
    monkeypatch.setattr('agent_service.profiles.research.academic_tool', interrupted)
    with pytest.raises(RuntimeError):
        run.proxy.academic(run.token, request)
    changed = deepcopy(request)
    changed['payload']['query'] = 'Another attempted query'
    error('research_tool_budget_exhausted', lambda: run.proxy.academic(run.token, changed), 429)
    error('tool_observation_uncertain', lambda: run.proxy.academic(run.token, request), 409)


@pytest.mark.parametrize('profile', ['research.plan.v1', 'research.outline.v1', 'research.draft.v1'])
def test_readonly_stages_cannot_use_academic_tools(execution, monkeypatch, profile):
    run = execution(profile=profile)
    monkeypatch.setattr('agent_service.profiles.research.academic_tool',
        lambda *args: pytest.fail('Read-only stage cannot call an academic source'))
    error('research_tool_not_authorized', lambda: run.proxy.academic(run.token, observed_search()[0]), 403)
    with run.store.engine.connect() as db:
        assert not db.execute(select(observations)).first()


@pytest.mark.parametrize('raw', [
    b'{"model":"fixture-model","input":"ok","temperature":NaN}',
    b'{"model":"fixture-model","input":[{"type":"reasoning","summary":null}]}',
    b'{"model":"fixture-model","input":[{"role":[],"content":"bad role"}]}',
    b'{"model":"fixture-model","input":[{"type":"function_call_output","call_id":[],"output":"x"}]}',
    b'{"model":"fixture-model","input":[{"role":"user","content":[{"type":"input_image",'
        b'"image_url":"data:image/png;base64,YQ==","detail":[]}]}]}',
    b'{"model":"fixture-model","input":[{"role":"user","content":[{"type":[]}]}]}',
    b'{"model":"fixture-model","input":"ok","temperature":1e9999}',
    b'{"model":"fixture-model","input":' + b'[' * 2000 + b'0' + b']' * 2000 + b'}',
])
def test_malformed_client_json_is_rejected_without_internal_errors_or_admission(execution, raw):
    run = execution()
    with TestClient(create_model_proxy_app(run.proxy), raise_server_exceptions=False) as client:
        response = client.post('/v1/responses', content=raw,
            headers={'authorization': 'Bearer ' + run.token, 'content-type': 'application/json'})
    assert response.status_code == 422
    assert set(response.json()) == {'error'}
    assert run.calls == []
    with run.store.engine.connect() as db:
        assert not db.execute(select(requests)).first()


@pytest.mark.parametrize('raw', [
    b'{"tool":[],"payload":{}}',
    b'{"tool":"academic_search","payload":{"query":NaN}}',
    b'{"tool":"academic_search","payload":{"query":1e9999}}',
])
def test_malformed_academic_request_cannot_crash_or_create_an_admission(execution, raw):
    run = execution(profile='research.generate.v1')
    with TestClient(create_model_proxy_app(run.proxy), raise_server_exceptions=False) as client:
        response = client.post('/v1/tools/academic', content=raw,
            headers={'authorization': 'Bearer ' + run.token, 'content-type': 'application/json'})
    assert response.status_code in {403, 422}
    assert set(response.json()) == {'error'}
    with run.store.engine.connect() as db:
        assert not db.execute(select(observations)).first()


def test_http_boundary_lists_only_granted_model_and_enforces_request_size(execution):
    run = execution(max_request_bytes=32)
    with TestClient(create_model_proxy_app(run.proxy)) as client:
        assert client.get('/v1/models').status_code == 401
        headers = {'authorization': 'Bearer ' + run.token}
        assert client.get('/v1/models', headers=headers).json()['data'] == [
            {'id': 'fixture-model', 'object': 'model'}]
        assert client.post('/v1/responses', headers=headers, content=b'{' * 33).status_code == 413
        assert client.post('/v1/responses', headers=headers, content=b'{invalid').status_code == 422
    assert run.calls == []


def _supplier_response(input_tokens=10, output_tokens=3, cached_tokens=2):
    return dict(object='response', id='resp_offline', status='completed', model='fixture-model',
        output=[dict(type='message', content='private source must never leave the ledger')],
        usage=dict(input_tokens=input_tokens, output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            input_tokens_details=dict(cached_tokens=cached_tokens, cache_write_tokens=0)))


def _usage_ledger(run, value=None, *, state='complete', status=200, sse=True, suffix='one', attempt_id=None):
    value = _supplier_response() if value is None else value
    raw = (b'data: ' + canonical_bytes(dict(type='response.completed', response=value)) + b'\n\ndata: [DONE]\n\n'
           if sse else canonical_bytes(value))
    with run.store.engine.begin() as db:
        db.execute(insert(requests).values(attempt_id=attempt_id or run.envelope.attempt_id,
            body_sha256=hashlib.sha256(suffix.encode()).hexdigest(), state=state, created_at=time.time(),
            status=status, media_type='text/event-stream' if sse else 'application/json', response=raw))
    return raw


def _usage_stopped(run, *, forged_usage=None):
    """Synthetic control custody; this fixture does not establish native admission."""
    envelope = run.envelope
    observed = time.time()
    receipt = dict(job_id=envelope.job_id, attempt_id=envelope.attempt_id, fence=envelope.fence,
        engine=envelope.engine, request_sha256=envelope.request_sha256, result_sha256='b' * 64,
        resource_ids=['k8s:agent-workers:offline-pod-uid'], observed_at=observed, signature='c' * 64)
    native_receipt = dict(receipt, resource_ids=['process:offline-worker'],
                          observed_at=observed - 0.1, signature='d' * 64)
    outcome = dict(state='completed', error_code=None, usage=forged_usage,
                   stop_receipt=receipt, _service_stop_proven=True)
    with run.store.engine.begin() as db:
        db.execute(update(jobs).where(jobs.c.id == envelope.job_id).values(state='completed', outcome=outcome))
        db.execute(update(attempts).where(attempts.c.id == envelope.attempt_id).values(state='completed', outcome=outcome))
        db.execute(update(worker_allocations).where(worker_allocations.c.attempt_id == envelope.attempt_id)
                   .values(candidate_result=dict(state='completed', usage=forged_usage, stop_receipt=native_receipt),
                           retired=True, pod_uid='offline-pod-uid', stop_observed_at=observed))
    return run.store.get_job('tenant', 'business', envelope.job_id)


def test_stopped_usage_comes_from_all_supplier_requests_without_rewriting_outcome(execution):
    run = execution()
    for index, (input_count, output_count, cache_count) in enumerate(
            [(7985, 39, 0), (20236, 10638, 2048), (30898, 9931, 14080), (40846, 95, 24832)]):
        _usage_ledger(run, _supplier_response(input_count, output_count, cache_count), suffix=str(index))
    job = _usage_stopped(run, forged_usage={'input_tokens': 1, 'output_tokens': 1})
    before = deepcopy(job)
    proof = usage_evidence_for_job(run.store, job)
    assert proof['authoritative'] is proof['stop_proven'] is True
    assert proof['all_attempts'] is True and proof['completeness'] == 'complete'
    assert (proof['request_count'], proof['input_tokens'], proof['output_tokens'], proof['total_tokens']) == (4, 99965, 20703, 120668)
    assert proof['cache_read_tokens'] == 40960  # Already included in input_tokens.
    assert proof['reported_cost'] is None and proof['cost_status'] == 'unknown'
    assert proof['execution_binding_sha256'] == job['pins']['execution_binding']['sha256']
    assert proof['attempts'][0]['native_stop_receipt_sha256'] != proof['attempts'][0]['control_stop_receipt_sha256']
    assert proof['sha256'] == digest({k: v for k, v in proof.items() if k != 'sha256'})
    assert 'private source' not in json.dumps(proof)
    assert usage_evidence_for_job(run.store, job) == proof
    assert run.store.get_job('tenant', 'business', run.envelope.job_id) == before
    assert run.calls == []


@pytest.mark.parametrize('state,status', [('admitted', None), ('uncertain', None), ('complete', 500)])
def test_uncertain_or_failed_supplier_request_keeps_job_usage_partial(execution, state, status):
    run = execution(); _usage_ledger(run); _usage_ledger(run, state=state, status=status, suffix='unsettled')
    proof = usage_evidence_for_job(run.store, _usage_stopped(run))
    assert proof['request_count'] == 2 and proof['completeness'] == 'partial'
    assert proof['input_tokens'] is proof['output_tokens'] is proof['total_tokens'] is None


@pytest.mark.parametrize('mutate', [
    lambda value: value.pop('usage'),
    lambda value: value['usage'].update(input_tokens=True),
    lambda value: value['usage'].update(output_tokens=-1),
    lambda value: value['usage'].update(total_tokens=999),
    lambda value: value['usage'].update(output_tokens=2**64),
    lambda value: value['usage']['input_tokens_details'].update(cached_tokens=100),
    lambda value: value.update(status='in_progress'),
])
def test_missing_invalid_or_nonterminal_supplier_counters_are_never_invented(execution, mutate):
    run = execution(); value = _supplier_response(); mutate(value); _usage_ledger(run, value)
    proof = usage_evidence_for_job(run.store, _usage_stopped(run))
    assert proof['completeness'] == 'partial' and proof['total_tokens'] is None


def test_empty_ledger_and_changed_job_identity_do_not_trust_worker_usage(execution):
    run = execution(); job = _usage_stopped(run, forged_usage={'request_count': 1, 'completeness': 'complete',
                                                             'input_tokens': 1, 'output_tokens': 1})
    assert usage_evidence_for_job(run.store, job) is None
    _usage_ledger(run)
    assert usage_evidence_for_job(run.store, dict(job, fence=job['fence'] + 1)) is None
    assert usage_evidence_for_job(run.store, dict(job, attempt_id='foreign')) is None


def test_live_or_unproven_attempt_never_claims_complete_usage(execution):
    run = execution(); _usage_ledger(run)
    active = run.store.get_job('tenant', 'business', run.envelope.job_id)
    proof = usage_evidence_for_job(run.store, active)
    assert proof['completeness'] == 'partial' and proof['stop_proven'] is proof['authoritative'] is False
    job = _usage_stopped(run)
    with run.store.engine.begin() as db:
        db.execute(update(worker_allocations).where(worker_allocations.c.attempt_id == run.envelope.attempt_id)
                   .values(request_sha256='d' * 64))
    assert usage_evidence_for_job(run.store, job)['completeness'] == 'partial'


@pytest.mark.parametrize('bad', ['native_result', 'pod', 'observed', 'retired', 'native_signature', 'control_signature'])
def test_two_level_custody_requires_same_execution_and_real_outer_pod_stop(execution,bad):
    run=execution();_usage_ledger(run);job=_usage_stopped(run)
    with run.store.engine.begin() as db:
        if bad in {'native_result','native_signature'}:
            candidate=deepcopy(db.execute(select(worker_allocations.c.candidate_result)
                .where(worker_allocations.c.attempt_id==run.envelope.attempt_id)).scalar_one())
            candidate['stop_receipt']['result_sha256' if bad=='native_result' else 'signature']='e'*64 if bad=='native_result' else 'invalid'
            db.execute(update(worker_allocations).where(worker_allocations.c.attempt_id==run.envelope.attempt_id).values(candidate_result=candidate))
        elif bad=='control_signature':
            outcome=deepcopy(job['outcome']);outcome['stop_receipt']['signature']='invalid'
            db.execute(update(jobs).where(jobs.c.id==run.envelope.job_id).values(outcome=outcome))
            db.execute(update(attempts).where(attempts.c.id==run.envelope.attempt_id).values(outcome=outcome))
        else:
            changed=({'pod_uid':'replacement-pod'} if bad=='pod' else {'stop_observed_at':1} if bad=='observed' else {'retired':False})
            db.execute(update(worker_allocations).where(worker_allocations.c.attempt_id==run.envelope.attempt_id).values(**changed))
    proof=usage_evidence_for_job(run.store,job)
    assert proof['completeness']=='partial' and proof['authoritative'] is proof['stop_proven'] is False


def test_expired_historical_grants_and_leases_do_not_hide_stopped_supplier_usage(execution):
    run = execution(); _usage_ledger(run); _usage_stopped(run)
    with run.store.engine.begin() as db:
        db.execute(update(jobs).where(jobs.c.id == run.envelope.job_id).values(deadline_at=1, lease_expires_at=1))
        db.execute(update(attempts).where(attempts.c.id == run.envelope.attempt_id)
                   .values(deadline_at=1, lease_expires_at=1))
    job = run.store.get_job('tenant', 'business', run.envelope.job_id)
    proof = usage_evidence_for_job(run.store, job)
    assert proof['completeness'] == 'complete' and proof['stop_proven'] is True
    assert proof['total_tokens'] == 13


def test_fresh_reader_reflects_complete_ledger_without_backfilling_worker_outcome(execution):
    run = execution(); _usage_ledger(run, state='admitted', status=None); job = _usage_stopped(run)
    first = usage_evidence_for_job(run.store, job)
    with run.store.engine.begin() as db:
        db.execute(update(requests).where(requests.c.attempt_id == run.envelope.attempt_id)
                   .values(state='complete', status=200))
    second = usage_evidence_for_job(run.store, job)
    assert first['completeness'] == 'partial' and second['completeness'] == 'complete'
    assert first['sha256'] != second['sha256']
    assert run.store.get_job('tenant', 'business', run.envelope.job_id)['outcome']['usage'] is None


def test_terminal_json_sse_duplicates_and_missing_cache_counters(execution):
    run = execution(); value = _supplier_response(); value['usage'].pop('input_tokens_details')
    _usage_ledger(run, value, sse=False)
    duplicate = b'data: ' + canonical_bytes(dict(type='response.completed', response=_supplier_response())) + b'\n\n'
    _usage_ledger(run, suffix='duplicate')
    with run.store.engine.begin() as db:
        db.execute(update(requests).where(requests.c.body_sha256 == hashlib.sha256(b'duplicate').hexdigest())
                   .values(response=duplicate + duplicate))
    proof = usage_evidence_for_job(run.store, _usage_stopped(run))
    assert proof['completeness'] == 'complete' and proof['request_count'] == 2
    assert proof['total_tokens'] == 26 and proof['cache_read_tokens'] is None


def test_conflicting_or_malformed_sse_terminal_events_are_partial(execution):
    run = execution(); _usage_ledger(run)
    raw = b'\n\n'.join(b'data: ' + canonical_bytes(dict(type='response.completed', response=value))
                      for value in (_supplier_response(), _supplier_response(20, 5)))
    with run.store.engine.begin() as db:
        db.execute(update(requests).where(requests.c.attempt_id == run.envelope.attempt_id).values(response=raw))
    job = _usage_stopped(run)
    assert usage_evidence_for_job(run.store, job)['completeness'] == 'partial'
    with run.store.engine.begin() as db:
        db.execute(update(requests).where(requests.c.attempt_id == run.envelope.attempt_id).values(response=b'data: {broken\n\n'))
    assert usage_evidence_for_job(run.store, job)['completeness'] == 'partial'


def test_aggregate_overflow_and_excessive_request_inventory_stay_partial(execution, monkeypatch):
    from sqlalchemy import event
    run = execution()
    for index in range(3):
        _usage_ledger(run, _supplier_response(2**62, 0, 0), suffix=str(index))
    proof = usage_evidence_for_job(run.store, _usage_stopped(run))
    assert proof['completeness'] == 'partial' and proof['input_tokens'] is proof['total_tokens'] is None
    other = execution(); raw = canonical_bytes(_supplier_response())
    with other.store.engine.begin() as db:
        db.execute(insert(requests), [dict(attempt_id=other.envelope.attempt_id,
            body_sha256=hashlib.sha256(str(index).encode()).hexdigest(), state='complete', created_at=1,
            status=200, media_type='application/json', response=raw) for index in range(1025)])
    selected=[]
    def record_sql(_connection,_cursor,statement,_parameters,_context,_many):
        if statement.lstrip().upper().startswith('SELECT'):selected.append(statement)
    event.listen(other.store.engine,'before_cursor_execute',record_sql)
    with monkeypatch.context() as bounded:
        bounded.setattr('agent_service.model_proxy._response_usage',lambda *_:pytest.fail('Over-limit body must not be parsed'))
        proof = usage_evidence_for_job(other.store, _usage_stopped(other))
    event.remove(other.store.engine,'before_cursor_execute',record_sql)
    assert proof['completeness'] == 'partial' and proof['authoritative'] is False
    assert proof['request_count'] == 1025 and len(proof['requests']) == 1024
    assert not any('agent_model_requests.response' in sql for sql in selected)
    assert all(row['response_sha256'] is None for row in proof['requests'])


def test_in_budget_usage_reader_streams_supplier_bodies_one_at_a_time(execution):
    from sqlalchemy import event
    run=execution();_usage_ledger(run);job=_usage_stopped(run);options=[]
    def record_sql(_connection,_cursor,statement,_parameters,context,_many):
        if statement.lstrip().upper().startswith('SELECT') and 'agent_model_requests.response' in statement:
            options.append(dict(context.execution_options))
    event.listen(run.store.engine,'before_cursor_execute',record_sql)
    try:proof=usage_evidence_for_job(run.store,job)
    finally:event.remove(run.store.engine,'before_cursor_execute',record_sql)
    assert proof['completeness']=='complete'
    assert len(options)==1 and options[0]['stream_results'] is True and options[0]['yield_per']==1


@pytest.mark.parametrize('supplier_complete',[False,True])
def test_partial_ledger_does_not_erase_existing_native_usage(execution,supplier_complete):
    from agent_service.api import public_job
    run=execution();_usage_ledger(run,state='complete' if supplier_complete else 'admitted')
    native=dict(input_tokens=100,output_tokens=20,request_count=2,completeness='complete')
    job=_usage_stopped(run,forged_usage=native)
    evidence=usage_evidence_for_job(run.store,job);view=public_job(job,usage_evidence=evidence)
    assert view['usage_evidence']==evidence
    if supplier_complete:
        assert view['usage']['input_tokens']==10 and view['usage']['request_count']==1
    else:
        assert all(view['usage'][key]==value for key,value in native.items())
        assert view['usage_evidence']['completeness']=='partial'
    assert run.store.get_job('tenant','business',run.envelope.job_id)['outcome']['usage']==native


def test_all_attempts_are_accounted_and_missing_old_stop_custody_blocks_completeness(execution):
    from uuid import uuid4
    run = execution(); _usage_ledger(run); old_job = _usage_stopped(run)
    prior_id = str(uuid4()); prior_request = 'd' * 64
    observed=time.time()
    receipt = dict(job_id=run.envelope.job_id, attempt_id=prior_id, fence=0, engine='pi',
        request_sha256=prior_request, result_sha256='e' * 64,observed_at=observed,
        resource_ids=['k8s:agent-workers:prior-pod-uid'],signature='a'*64)
    native_receipt=dict(receipt,resource_ids=['process:prior-worker'],observed_at=observed-.1,signature='b'*64)
    outcome = dict(state='failed', _service_stop_proven=True, stop_receipt=receipt)
    with run.store.engine.begin() as db:
        db.execute(insert(attempts).values(id=prior_id, job_id=run.envelope.job_id, fence=0, state='failed',
            created_at=time.time()-10, lease_expires_at=time.time(), deadline_at=time.time(), dispatch_intent={}, outcome=outcome))
        db.execute(insert(worker_allocations).values(attempt_id=prior_id, job_id=run.envelope.job_id, fence=0,
            engine='pi', request_sha256=prior_request, pool_id='old-pool', namespace='agent-workers',
            pod_name='prior-stopped',pod_uid='prior-pod-uid', intent_sha256='f'*64,
            candidate_result=dict(stop_receipt=native_receipt),stop_observed_at=observed,
            retired=True, created_at=time.time()-10))
    _usage_ledger(run, _supplier_response(100, 20, 0), attempt_id=prior_id, suffix='prior')
    proof = usage_evidence_for_job(run.store, old_job)
    assert proof['completeness'] == 'complete' and proof['attempt_count'] == 2
    assert proof['request_count'] == 2 and proof['total_tokens'] == 133
    with run.store.engine.begin() as db:
        db.execute(update(attempts).where(attempts.c.id == prior_id).values(outcome={}))
    proof = usage_evidence_for_job(run.store, old_job)
    assert proof['completeness'] == 'partial' and proof['authoritative'] is False
    assert proof['total_tokens'] == 133  # Known subtotal is retained, never a complete claim.


def test_authorized_get_and_lookup_supply_fresh_evidence_and_client_preserves_extra_fields(execution):
    from agent_service.api import ApiSettings, create_app
    from agent_service.client import AgentClient
    from agent_service.contracts import Principal
    run = execution(); _usage_ledger(run); _usage_stopped(run)
    registry = DeploymentRegistry.from_config(**{k:v for k,v in make_catalog('pi',True).items() if k!='schema_version'}).profiles()
    configured = ApiSettings({'a'*40:Principal('tenant','business',frozenset({'workspace-task.v1'})),
        'b'*40:Principal('other','business',frozenset({'workspace-task.v1'})),
        'c'*40:Principal('tenant','other',frozenset({'workspace-task.v1'})),
        'd'*40:Principal('tenant','business',frozenset())})
    with TestClient(create_app(configured,run.store,registry)) as control:
        path='/v1/jobs/'+run.envelope.job_id
        assert control.get(path).status_code==401
        for token in ('b'*40,'c'*40,'d'*40):
            assert control.get(path,headers={'Authorization':'Bearer '+token}).status_code==404
            assert control.get('/v1/jobs/by-idempotency/one',headers={'Authorization':'Bearer '+token}).status_code==404
        def forward(request):
            assert request.method=='GET'
            response=control.get(request.url.path,headers=request.headers)
            return httpx.Response(response.status_code,json=response.json())
        with AgentClient('http://control.invalid','a'*40,transport=httpx.MockTransport(forward)) as client:
            value=client.get_job(run.envelope.job_id)
            assert value==client.lookup_job('one')
            assert value['usage']['completeness']=='complete' and value['usage']['request_count']==1
            assert value['usage']['input_tokens']==10 and value['usage']['output_tokens']==3
            assert value['usage_evidence']['sha256']==digest({k:v for k,v in value['usage_evidence'].items() if k!='sha256'})
            assert 'private source' not in json.dumps(value)
    assert run.store.get_job('tenant','business',run.envelope.job_id)['outcome']['usage'] is None


@pytest.mark.parametrize('step,allowance', [
    ('storyboard', 98_304), ('script', 65_536), ('narration', 65_536),
])
def test_formal_creative_pool_counts_actual_outputs_and_does_not_charge_replay(execution, step, allowance):
    run = execution(profile='video.joint-plan-creative.v1', model='llm-trusted',
        task_document={'step': step}, model_limits=dict(max_requests=8, max_output_tokens=65_536))
    token = run.proxy.issuer.issue(run.envelope, run.model_policy, step=step)
    replies = iter((56, 32_231, min(65_536, allowance - 32_287), 481))
    def upstream(request):
        run.calls.append(json.loads(request.content))
        return httpx.Response(200, json=_supplier_response(output_tokens=next(replies)))
    with httpx.Client(transport=httpx.MockTransport(upstream)) as source:
        run.proxy.client = source
        call = lambda i: run.proxy.respond(token, dict(run.body, input=str(i), max_output_tokens=65_536))
        call(1)
        call(2)
        original = call(3)
        assert [x['max_output_tokens'] for x in run.calls] == [
            65_536, min(65_536, allowance - 56), min(65_536, allowance - 32_287)]
        if step == 'storyboard':
            call(4)
            assert run.calls[-1]['max_output_tokens'] == 481
        error('model_job_output_limit_exceeded', lambda: call(5), 429)
        assert call(3) == original
        assert len(run.calls) == (4 if step == 'storyboard' else 3)
    with run.store.engine.connect() as db:
        assert sorted(db.execute(select(request_limits.c.max_output_tokens)).scalars()) == sorted(
            x['max_output_tokens'] for x in run.calls)


@pytest.mark.parametrize('profile,ref,native,cap,expected', [
    ('video.art-studio.v1', 'studio', 65_536, 65_536, 65_536),
    ('video.animation-film-module.v2', 'scene', 8192, 65_536, 65_536),
    ('video.animation-film-module.v2', 'scene', 4096, 65_536, 4096),
    ('video.joint-plan-technical.v1', 'technical', 16_384, 65_536, 65_536),
    ('video.animation-film-module.v2', 'scene', 65_536, 32_768, 32_768),
    ('video.animation-review.v4', 'animation-review-input:clip-review-x', 8192, 65_536, 65_536),
    ('video.animation-review.v4', 'animation-review-input:clip-review-x', 4096, 65_536, 4096),
    ('video.animation-review.v4', 'animation-review-input:lab', 8192, 65_536, 8192),
    ('video.picture-learning-author.v1', 'scene-space-world-author:x', 32_768, 65_536, 65_536),
    ('video.picture-learning-author.v1', 'picture-learning-author:x', 32_768, 65_536, 32_768),
])
def test_formal_and_lab_native_outputs_are_scoped(execution, profile, ref, native, cap, expected):
    run = execution(profile=profile, model='llm-trusted', business_ref=ref, max_output_tokens=cap)
    run.proxy.respond(run.token, dict(run.body, max_output_tokens=native))
    assert json.loads(run.calls[0].content)['max_output_tokens'] == expected
