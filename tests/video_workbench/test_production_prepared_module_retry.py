"""Retry a prepared film module after the native preflight read failed."""
from hashlib import sha256
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_film_module import PROFILE as HISTORICAL
from video_workbench.film_creation_workflow import FilmCreationWorkflow
from video_workbench.film_module_gateway import FilmModuleAgentGateway
from video_workbench.production_run_store import ProductionRunStore
from test_production_film_runs import (
    OWNER, audio_phase, begin, children, current_plan_fixture, env, finish_module, finish_render,
)
from test_production_module_preparation_resume import journal, retry, snapshot
from test_production_runs import seed


class AgentWithPreflightOutage:
    def __init__(self):
        self.uploads = []
        self.submit_calls = []
        self.outage = True

    def capabilities(self):
        if self.outage and self.uploads:
            raise ServiceError('service_unavailable', 503)
        return {'profiles': [dict(profile=profile, profile_revision='1', configured=True,
            ready=True, supports_inputs=True, max_timeout_seconds=1200,
            required_model_capabilities=['text', 'tool_calls'])
            for profile in (HISTORICAL, FilmModuleAgentGateway.profile)]}

    def upload_input(self, name, raw):
        self.uploads.append(name)
        return dict(input_id=str(uuid4()), name=name, size=len(raw), sha256=sha256(raw).hexdigest())

    def lookup_job(self, key):
        assert key.startswith('film-module-')
        raise ServiceError('job_not_found', 404)

    def submit(self, request, *, idempotency_key):
        self.submit_calls.append((request, idempotency_key))
        pytest.fail('the failed preflight must leave native submission unattempted')


@pytest.fixture
def failed_prepared_module(env):
    env.project = current_plan_fixture(env.store, env.joint, seed(env.store, env.joint, count=5))
    client = AgentWithPreflightOutage()
    gateway = FilmModuleAgentGateway(client, env.adapter)
    workflow = FilmCreationWorkflow(env.creation, gateway, env.adapter, object(),
        enabled=True, render_readiness=lambda: True)
    env.runs.film_creation = workflow
    run = begin(env, 'prepared-module-retry-five-recordings')
    audio_phase(env, seconds=(1, 1.25, 1.5, 1.75, 2))
    for index in range(4):
        finish_module(env, children(env, 'film_module_operations')[index]['id'])
        env.runs.tick()

    fifth = children(env, 'film_module_operations')[-1]
    assert fifth['request']['current_scene_index'] == 4
    workflow.tick()
    client.outage = False
    old = env.creation.operation('module', fifth['id'])
    env.runs.tick()
    source = journal(env, run['id'])
    assert source['status'] == 'failed' and source['error'] == 'skill_production_preflight_unavailable'
    assert old['status'] == 'failed' and old['stop_proven'] is True and old['submit_attempted'] is False
    assert old['job_id'] is None and old['version_id'] is None and not client.submit_calls
    assert old['input_ref']['input_sha256'] == old['input_sha256']
    gateway.validate_input_receipt(old['document'], old['input_ref'])
    return source, old, client


def test_same_run_retry_preserves_four_modules_and_five_recordings(env, failed_prepared_module):
    source, old, client = failed_prepared_module
    before = snapshot(env)
    preflight = env.runs.module_retry_preflight(OWNER, source['id'])
    assert preflight['eligible'] is True and preflight['prefix_count'] == 4
    assert len(preflight['recordings']) == 5 and preflight['new_scene_modules'] == 1
    assert preflight['source_configuration_sha256'] == preflight['target_configuration_sha256']
    assert snapshot(env) == before

    result = retry(env, source)
    assert result['id'] == source['id'] and result['status'] == 'queued'
    receipt = result['module_retries'][-1]
    assert receipt['source_run_sha256'] == digest(source)
    assert receipt['previous_operation_id'] == old['id'] and receipt['previous_job_id'] is None
    assert receipt['previous_operation_sha256'] == digest(old)
    assert receipt['failed_before_local_admission'] is False and receipt['stop_proof_claimed'] is True
    assert receipt['work_budget'] == dict(new_recordings=0, reused_recordings=5, reused_scene_modules=4,
        new_scene_modules=1, whole_film_renders=1)
    assert retry(env, source) == result
    retained = journal(env, source['id'])
    for name in ('film', 'film_sha256', 'frozen', 'binding_sha256', 'module_targets', 'library_binding'):
        assert retained.get(name) == source.get(name)
    assert retained['items'][:4] == source['items'][:4]
    assert [item['audio_version_id'] for item in retained['items']] == [item['audio_version_id'] for item in source['items']]

    # Resume with a new coordinator and the same underlying persisted stores.
    env.runs = ProductionRunStore(env.store, env.joint, env.motion, env.production,
        film_creation=env.runs.film_creation)
    env.runs.tick()
    replacement = children(env, 'film_module_operations')[-1]
    assert replacement['id'] != old['id']
    assert replacement['request_key'] == receipt['replacement_intent_key']
    assert replacement['request'] == old['request']
    finish_module(env, replacement['id'])
    prepared = env.creation.operation('module', replacement['id'])
    assert prepared['document']['skill_catalog']['consumer_id'] == 'video-film-module:' + replacement['id']
    assert prepared['input_sha256'] != old['input_sha256']
    env.runs.tick()
    render, = children(env, 'film_render_operations')
    finish_render(env, render['id'])
    env.runs.tick()
    final = journal(env, source['id'])
    assert final['status'] == 'completed' and final['items'][4]['module_version_id'] == prepared['version_id']
    after = snapshot(env)
    assert after['audio_operations'] == before['audio_operations'] and after['audio_versions'] == before['audio_versions']
    assert len(after['film_module_operations']) == 6 and after['film_module_operations'][:5] == before['film_module_operations']
    assert after['film_module_versions'][:4] == before['film_module_versions']
    assert not client.submit_calls


@pytest.mark.parametrize('change', ['submit_attempted', 'job_id', 'stop_proven', 'input_ref', 'request'])
def test_requires_untouched_unsubmitted_child_before_retry(env, failed_prepared_module, change):
    source, old, client = failed_prepared_module
    if change == 'submit_attempted':
        old['submit_attempted'] = True
    elif change == 'job_id':
        old['job_id'] = str(uuid4())
    elif change == 'stop_proven':
        old['stop_proven'] = False
    elif change == 'input_ref':
        old['input_ref']['inputs'][0]['sha256'] = '0' * 64
        old['input_ref']['sha256'] = digest({k: v for k, v in old['input_ref'].items() if k != 'sha256'})
    else:
        old['request']['instruction'] += ' changed after preflight'
    with env.store.transaction() as db:
        env.creation._write(db, old)
    before = snapshot(env)
    assert env.runs.module_retry_preflight(OWNER, source['id'])['eligible'] is False
    with pytest.raises(ServiceError):
        retry(env, source)
    assert snapshot(env) == before and not client.submit_calls
