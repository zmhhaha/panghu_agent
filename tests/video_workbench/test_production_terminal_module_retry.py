"""Stopped invalid-output retries preserve real local WAV and package custody.

Native metadata is synthetic. No model, network, browser, or media render runs.
"""
from copy import deepcopy
import json
import time
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_film_module_mixed as mixed
from video_workbench.production_terminal_module_retry import SCHEMA, native_evidence
from test_production_film_runs import env, begin, audio_phase, finish_module, children, OWNER, finish_render, current_plan_fixture
from test_production_module_preparation_resume import journal, snapshot
from test_production_runs import seed, wav


def job_for(child, *, profile='video.animation-film-module.v1',
            bundle_name='animation-film-module', bundle_revision='animation-film-module-v4'):
    attempt = dict(attempt_id=str(uuid4()), fence=42)
    proof = dict(stop_proven=True, **attempt, request_sha256='a' * 64, result_sha256='b' * 64,
        resource_ids=['synthetic-stopped-native-worker'], observed_at=time.time())
    revision = child['configuration']['profile_revision']
    binding = dict(profile=profile, profile_revision=revision, bundle_name=bundle_name, bundle_revision=bundle_revision)
    binding['sha256'] = digest(binding)
    usage = dict(authoritative=True, all_attempts=True, job_id=child['job_id'], **attempt,
        state='failed', stop_proven=True, completeness='complete', attempt_count=1, request_count=1,
        input_tokens=10, output_tokens=5, total_tokens=15,
        requests=[dict(usage_complete=True, input_tokens=10, output_tokens=5, total_tokens=15)],
        execution_binding_sha256=binding['sha256'], attempts=[dict(**attempt, state='failed', stop_proven=True,
            execution_request_sha256=proof['request_sha256'], stop_result_sha256=proof['result_sha256'])])
    usage['sha256'] = digest(usage)
    return dict(job_id=child['job_id'], business_ref='video-film-module:' + child['id'], state='failed',
        error_code='worker_output_invalid', publication_authorized=False, not_started=False,
        artifact_manifest_sha256=None, checkpoint_ref=None, stop_proven=True, attempt=attempt,
        stop_proof=proof, pins=dict(profile=profile, profile_revision=revision, execution_binding=binding),
        usage_evidence=usage)


def failed(env, monkeypatch):
    env.project = current_plan_fixture(env.store, env.joint, seed(env.store, env.joint, count=5))
    run = begin(env, 'terminal-retry-five-recordings')
    audio_phase(env, seconds=(1, 1.25, 1.5, 1.75, 2))
    for _ in range(2):
        finish_module(env, children(env, 'film_module_operations')[-1]['id'])
        env.runs.tick()
    child = children(env, 'film_module_operations')[-1]
    child = env.creation.prepare_module(child['id'], env.adapter)
    child.update(status='failed', error='agent_failed', stop_proven=True, submit_attempted=True,
        job_id=str(uuid4()), finished_at=time.time())
    with env.store.transaction() as db:
        env.creation._write(db, child)
    env.runs.tick()
    source = journal(env, run['id'])
    assert source['status'] == 'failed' and source['error'] == 'agent_failed'
    state = dict(job=job_for(child, profile=mixed.PROFILE, bundle_name=mixed.PROFILE.replace('.', '-'),
        bundle_revision=mixed.BUNDLE_REVISION), artifacts={'items': []}, calls=0)

    def evidence(owner, operation_id):
        assert owner == OWNER and operation_id == child['id']
        state['calls'] += 1
        return native_evidence(child, state['job'], state['artifacts'])

    monkeypatch.setattr(env.facade, 'module_retry_failure_evidence', evidence, raising=False)
    return source, child, state


def retry(env, source, key='explicit-terminal-retry'):
    revision = env.store.project(OWNER, source['project_id'])['revision']
    return env.runs.retry_module(OWNER, source['id'], revision, key)


def test_get_preflight_then_same_run_retry_retains_five_recordings_and_two_modules(env, monkeypatch):
    source, old, state = failed(env, monkeypatch)
    before = snapshot(env)
    preflight = env.runs.module_retry_preflight(OWNER, source['id'])
    assert preflight['eligible'] is True and preflight['prefix_count'] == 2
    assert preflight['new_scene_modules'] == 3 and len(preflight['recordings']) == 5
    assert preflight['recovery_schema'] == SCHEMA and snapshot(env) == before
    result = retry(env, source)
    assert result['id'] == source['id']
    retained = journal(env, source['id'])
    assert retained['items'][:2] == source['items'][:2]
    from video_workbench.production_terminal_module_retry import guard_child, core
    changed = deepcopy(core(old['document'])); changed['scene']['instruction'] += ' different creative task'
    with env.store.transaction() as db:
        with pytest.raises(ServiceError, match='terminal_module_retry_unverified'):
            guard_child(db, OWNER, source['project_id'], old['scene_id'], old['request'],
                retained['module_retries'][-1]['replacement_intent_key'], task=changed)
    for name in ('film', 'film_sha256', 'frozen', 'binding_sha256', 'module_targets', 'library_binding'):
        assert retained.get(name) == source.get(name)
    assert len(children(env, 'film_module_operations')) == 3
    calls = state['calls']
    assert retry(env, source) == result and state['calls'] == calls
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        env.runs.retry_module(OWNER, source['id'], result['module_retries'][-1]['expected_revision'] + 1,
            'explicit-terminal-retry')
    env.runs.tick()
    replacement = children(env, 'film_module_operations')[-1]
    assert replacement['id'] != old['id'] and replacement['request'] == old['request']
    prepared = env.creation.prepare_module(replacement['id'], env.adapter)
    assert core(prepared['document']) == core(old['document'])
    assert prepared['input_sha256'] != old['input_sha256']
    assert prepared['document']['skill_catalog']['consumer_id'] == 'video-film-module:' + replacement['id']
    # Complete this already-prepared child through the existing profile contract.
    from test_creative_film_module_contract import raw_result
    from agent_service.contracts import InlineFile, canonical_bytes
    from agent_service.animation_skills_contract import bundle_files
    from agent_service.engines import StopEvidence
    from agent_service.profiles import video_animation_film_module_mixed as P
    from types import SimpleNamespace
    task = core(prepared['document'])
    delivery = env.adapter.freeze(OWNER, 'video-film-module:' + prepared['id'], task, task['constraints']['allowed_engines'])
    files = [InlineFile.from_bytes(P.INPUT_NAME, canonical_bytes(prepared['document'])),
        *bundle_files(delivery['catalog'], delivery['packages'])]
    workspace = env.path / 'replacement-output'
    for item in files:
        path = workspace / 'inputs' / item.name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item.content())
    (workspace / 'output.json').write_bytes(canonical_bytes(raw_result(prepared['document'])))
    attempt = str(uuid4())
    envelope = SimpleNamespace(profile=P.PROFILE, profile_revision='1', attempt_id=attempt,
        task={'input_sha256': prepared['input_sha256']}, inputs=files, checkpoint_inputs=[], checkpoint_ref=None)
    handler = P.VideoAnimationFilmModuleMixedProfile()
    observed = handler.create_tool_observer(workspace, envelope.task).finish(attempt)
    artifacts = handler.collect_output_with_host_evidence(workspace, envelope,
        StopEvidence(execution_id=attempt, all_writers_stopped=True, resource_ids=('synthetic-retry-writer',)), observed)
    output, tools = [json.loads(item.content()) for item in artifacts]
    env.creation.complete_module(prepared['id'], dict(result=output, evidence=tools, skill_delivery=delivery))
    for _ in range(2):
        env.runs.tick()
        finish_module(env, children(env, 'film_module_operations')[-1]['id'])
    env.runs.tick()
    render = children(env, 'film_render_operations')[0]
    finish_render(env, render['id']); env.runs.tick()
    assert env.runs.get(OWNER, source['id'])['status'] == 'completed'
    after = snapshot(env)
    assert after['audio_operations'] == before['audio_operations'] and after['audio_versions'] == before['audio_versions']
    assert after['film_module_operations'][:3] == before['film_module_operations']
    assert after['film_module_versions'][:2] == before['film_module_versions']
    assert len(children(env, 'film_module_operations')) == 6 and state['calls'] == calls


@pytest.mark.parametrize('bundle_name, eligible', [
    ('video-animation-film-module-v2', True), ('animation-film-module', False),
])
@pytest.mark.parametrize('revision', ['1', '2'])
def test_native_mixed_retry_uses_the_mixed_profile_bundle_identity(bundle_name, eligible, revision):
    from agent_service.profiles import video_animation_film_module_mixed as role

    child = dict(id=str(uuid4()), job_id=str(uuid4()), document={'schema': role.INPUT_SCHEMA},
        configuration={'bundle_manifest_sha256': role.BUNDLE_MANIFEST_SHA256, 'profile_revision': revision})
    job = job_for(child, profile=role.PROFILE, bundle_name=bundle_name, bundle_revision=role.BUNDLE_REVISION)
    if eligible:
        assert native_evidence(child, job, {'items': []})['native_job'] == job
        child['configuration']['profile_revision'] = '1' if revision == '2' else '2'
        with pytest.raises(ServiceError, match='terminal_module_retry_unverified'):
            native_evidence(child, job, {'items': []})
    else:
        with pytest.raises(ServiceError, match='terminal_module_retry_unverified'):
            native_evidence(child, job, {'items': []})


@pytest.mark.parametrize('change', ['job_id', 'business_ref', 'profile', 'state', 'error', 'stop', 'fence',
    'request', 'result', 'usage', 'artifact', 'manifest', 'checkpoint', 'publication', 'bundle', 'binding', 'unknown_usage'])
def test_native_proof_rejects_without_any_store_or_mutation(change):
    from agent_service.profiles.video_animation_film_module import BUNDLE_MANIFEST_SHA256
    old = dict(id=str(uuid4()), job_id=str(uuid4()), document={'schema': 'video.animation-film-module-input.v1'},
        configuration={'bundle_manifest_sha256': BUNDLE_MANIFEST_SHA256, 'profile_revision': '1'})
    state = dict(job=job_for(old), artifacts={'items': []})
    job = state['job']
    if change == 'job_id': job['job_id'] = str(uuid4())
    elif change == 'business_ref': job['business_ref'] = 'video-film-module:' + str(uuid4())
    elif change == 'profile': job['pins']['profile'] = 'different'
    elif change == 'state': job['state'] = 'quarantined'
    elif change == 'error': job['error_code'] = 'unrelated_error'
    elif change == 'stop': job['stop_proven'] = False
    elif change == 'fence': job['stop_proof']['fence'] += 1
    elif change == 'request': job['stop_proof']['request_sha256'] = 'd' * 64
    elif change == 'result': job['stop_proof']['result_sha256'] = 'd' * 64
    elif change == 'usage': job['usage_evidence']['all_attempts'] = False
    elif change == 'artifact': state['artifacts'] = {'items': [{'artifact_id': str(uuid4())}]}
    elif change == 'manifest': job['artifact_manifest_sha256'] = 'd' * 64
    elif change == 'checkpoint': job['checkpoint_ref'] = 'some-checkpoint'
    elif change == 'publication': job['publication_authorized'] = True
    elif change == 'bundle':
        job['pins']['execution_binding']['bundle_revision'] = 'animation-film-module-v1'
        binding = job['pins']['execution_binding']; binding['sha256'] = digest({k:v for k,v in binding.items() if k != 'sha256'})
    elif change == 'binding': job['pins']['execution_binding']['profile_revision'] = '2'
    else:
        job['usage_evidence']['completeness'] = 'unknown'
        job['usage_evidence']['sha256'] = digest({k:v for k,v in job['usage_evidence'].items() if k != 'sha256'})
    frozen = deepcopy(old)
    with pytest.raises(ServiceError): native_evidence(old, job, state['artifacts'])
    assert old == frozen


@pytest.mark.parametrize('change', ['wav', 'prefix_source', 'runtime', 'revision', 'request', 'version', 'active', 'orphan', 'resource_graph'])
def test_local_custody_changes_reject_before_native_get(env, monkeypatch, change):
    source, old, state = failed(env, monkeypatch)
    with env.store.transaction() as db:
        run = env.runs._read(db, source['id'])
        if change == 'wav': db.execute('UPDATE audio_versions SET data=? WHERE id=?', (wav(1.1), run['items'][0]['audio_version_id']))
        elif change == 'prefix_source':
            row = db.execute('SELECT package FROM film_module_versions WHERE id=?', (run['items'][0]['module_version_id'],)).fetchone()
            package = json.loads(row[0]); module = package['result']['module']; module['files'][module['entry']] += '// mutation'
            db.execute('UPDATE film_module_versions SET package=? WHERE id=?', (json.dumps(package), run['items'][0]['module_version_id']))
        elif change == 'runtime': env.creation.configuration['image'] = 'different'
        elif change == 'revision':
            project = env.store._project(db, OWNER, source['project_id']); project['scenes'][0]['narration'] = 'changed'
            env.store._save(db, project)
        elif change in {'request', 'version', 'active', 'orphan'}:
            child = deepcopy(old)
            if change == 'request': child['request']['instruction'] += ' changed'; child['request_sha256'] = digest(child['request'])
            elif change == 'version': child['version_id'] = 'candidate-version'
            elif change == 'active': child.update(status='running', stop_proven=False)
            else:
                child.update(id=str(uuid4()), request_key='production-run:' + source['id'] + ':module:4')
                db.execute('INSERT INTO film_module_operations VALUES(?,?,?,?,?,?,?)',
                    (child['id'], OWNER, child['project_id'], child['scene_id'], child['request_key'], 'a' * 64, json.dumps(child)))
            if change != 'orphan': env.creation._write(db, child)
        else:
            run['resource_plan']['nodes'][0]['producer'] = 'different'; env.runs._write(db, run)
    before = snapshot(env)
    assert env.runs.module_retry_preflight(OWNER, source['id'])['eligible'] is False
    with pytest.raises(ServiceError): retry(env, source)
    assert snapshot(env) == before and state['calls'] == 0


def test_native_get_race_rechecked_and_outage_is_closed(env, monkeypatch):
    source, old, state = failed(env, monkeypatch)
    original = env.facade.module_retry_failure_evidence
    def racing(owner, opid):
        evidence = original(owner, opid)
        with env.store.transaction() as db:
            run = env.runs._read(db, source['id']); run['finished_at'] += 1; env.runs._write(db, run)
        return evidence
    monkeypatch.setattr(env.facade, 'module_retry_failure_evidence', racing)
    with pytest.raises(ServiceError, match='terminal_module_retry_changed'): retry(env, source)
    assert len(children(env, 'film_module_operations')) == 3 and not journal(env, source['id']).get('module_retries')
    def unavailable(*args): raise ServiceError('service_unavailable', 503)
    monkeypatch.setattr(env.facade, 'module_retry_failure_evidence', unavailable)
    before = snapshot(env)
    assert env.runs.module_retry_preflight(OWNER, source['id'])['eligible'] is False
    with pytest.raises(ServiceError, match='service_unavailable'): retry(env, source)
    assert snapshot(env) == before


def test_workflow_evidence_reads_only_original_native_identity_and_artifacts():
    from types import SimpleNamespace
    from agent_service.profiles.video_animation_film_module import BUNDLE_MANIFEST_SHA256
    from video_workbench.film_creation_workflow import FilmCreationWorkflow
    child = dict(id=str(uuid4()), job_id=str(uuid4()), owner=OWNER, status='failed', error='agent_failed',
        stop_proven=True, document={'exact': 'saved document'}, input_ref={'exact': 'saved input refs'},
        configuration={'bundle_manifest_sha256': BUNDLE_MANIFEST_SHA256, 'profile_revision': '1'})
    calls = []
    def operation(kind, identity):
        assert (kind, identity) == ('module', child['id'])
        return deepcopy(child)
    def lookup(identity):
        calls.append(('lookup', identity)); return job_for(child)
    def refs(document, receipt):
        assert document == child['document'] and receipt == child['input_ref']
        calls.append(('verify_saved_refs', child['id']))
    def artifacts(identity):
        calls.append(('artifacts_get', identity)); return {'items': []}
    gateway = SimpleNamespace(lookup=lookup, _refs=refs, client=SimpleNamespace(artifacts=artifacts),
        _remote=lambda method, *args: method(*args))
    workflow = FilmCreationWorkflow(SimpleNamespace(operation=operation), gateway, None, None)
    evidence = workflow.module_retry_failure_evidence(OWNER, child['id'])
    assert evidence['operation_sha256'] == digest(child)
    assert calls == [('lookup', child['id']), ('verify_saved_refs', child['id']), ('artifacts_get', child['job_id'])]
    with pytest.raises(ServiceError): workflow.module_retry_failure_evidence('wrong-owner', child['id'])
    assert len(calls) == 3


def _failed_replacement(env, monkeypatch):
    env.runs.tick()
    replacement = children(env, 'film_module_operations')[-1]
    replacement = env.creation.prepare_module(replacement['id'], env.adapter)
    replacement.update(status='failed', error='agent_failed', stop_proven=True, submit_attempted=True,
        job_id=str(uuid4()), finished_at=time.time())
    with env.store.transaction() as db:
        env.creation._write(db, replacement)
    env.runs.tick()
    job = job_for(replacement, profile=mixed.PROFILE, bundle_name=mixed.PROFILE.replace('.', '-'),
                  bundle_revision=mixed.BUNDLE_REVISION)

    def evidence(owner, identity):
        assert owner == OWNER and identity == replacement['id']
        return native_evidence(replacement, job, {'items': []})

    monkeypatch.setattr(env.facade, 'module_retry_failure_evidence', evidence)
    return replacement, job


def test_second_retry_for_same_invalid_output_is_exhausted(env, monkeypatch):
    source, old, state = failed(env, monkeypatch)
    retry(env, source)
    _failed_replacement(env, monkeypatch)
    before = snapshot(env)
    with pytest.raises(ServiceError, match='module_retry_exhausted'):
        retry(env, source, 'another-terminal-retry')
    assert snapshot(env) == before and state['calls'] == 1


def _partial_model_error(job, *, previous=True):
    job['error_code'] = 'model_error'
    usage = job['usage_evidence']
    row = dict(job['attempt'], execution_request_sha256=job['stop_proof']['request_sha256'],
               state='complete', status=200, body_sha256='3' * 64, response_sha256='4' * 64, usage_complete=False)
    prefix = [dict(row, **usage['requests'][0])] if previous else []
    if prefix:
        prefix[0].update(body_sha256='1' * 64, response_sha256='2' * 64)
    usage.update(completeness='partial', requests=prefix + [row], request_count=len(prefix) + 1,
                 input_tokens=None, output_tokens=None, total_tokens=None, reported_cost=None, cost_status='unknown')
    usage['sha256'] = digest({k: v for k, v in usage.items() if k != 'sha256'})


def test_first_model_error_without_usage_can_be_manually_retried(env, monkeypatch):
    source, _, state = failed(env, monkeypatch)
    _partial_model_error(state['job'], previous=False)
    assert env.runs.module_retry_preflight(OWNER, source['id'])['eligible']
    receipt, = retry(env, source)['module_retries']
    assert receipt['native_failure']['native_job'] == state['job']
    assert 'parent_retry_sha256' not in receipt


def test_second_model_error_keeps_same_input_and_stops_at_two_retries(env, monkeypatch):
    source, original, _ = failed(env, monkeypatch)
    retry(env, source)
    first, job = _failed_replacement(env, monkeypatch)
    _partial_model_error(job)
    before = snapshot(env)
    result = env.runs.module_retry_preflight(OWNER, source['id'])
    assert result['eligible'] and result['native_failure']['native_job'] == job
    assert snapshot(env) == before
    queued = retry(env, source, 'manual-model-retry')
    assert retry(env, source, 'manual-model-retry') == queued
    assert len(children(env, 'film_module_operations')) == 4
    parent, receipt = queued['module_retries']
    assert receipt['parent_retry_sha256'] == parent['sha256']
    assert receipt['previous_job_id'] == first['job_id'] and receipt['native_failure']['native_job'] == job
    assert receipt['previous_intent_key'] == parent['replacement_intent_key']
    second, next_job = _failed_replacement(env, monkeypatch)
    assert second['request'] == first['request'] == original['request']
    assert len({second['id'], first['id'], original['id']}) == 3
    _partial_model_error(next_job)
    before = snapshot(env)
    with pytest.raises(ServiceError, match='module_retry_exhausted'):
        retry(env, source, 'no-third-retry')
    assert before == snapshot(env)


@pytest.mark.parametrize('change', ['not_model_error', 'counter', 'missing_response', 'earlier_gap',
                                    'unknown_cost', 'wrong_attempt', 'wrong_binding', 'not_complete'])
def test_partial_usage_cannot_hide_unverified_failures(change):
    child = dict(id=str(uuid4()), job_id=str(uuid4()), document={'schema': mixed.INPUT_SCHEMA},
        configuration={'bundle_manifest_sha256': mixed.BUNDLE_MANIFEST_SHA256, 'profile_revision': '1'})
    job = job_for(child, profile=mixed.PROFILE, bundle_name=mixed.PROFILE.replace('.', '-'),
                  bundle_revision=mixed.BUNDLE_REVISION)
    _partial_model_error(job)
    usage = job['usage_evidence']
    row = usage['requests'][-1]
    if change == 'not_model_error': job['error_code'] = 'worker_output_invalid'
    if change == 'counter': usage['total_tokens'] = 0
    if change == 'missing_response': row['response_sha256'] = None
    if change == 'earlier_gap': usage['requests'][0]['usage_complete'] = False
    if change == 'unknown_cost': usage['reported_cost'] = 0
    if change == 'wrong_attempt': row['attempt_id'] = str(uuid4())
    if change == 'wrong_binding': row['execution_request_sha256'] = '3' * 64
    if change == 'not_complete': row['state'] = 'running'
    usage['sha256'] = digest({k: v for k, v in usage.items() if k != 'sha256'})
    with pytest.raises(ServiceError):
        native_evidence(child, job, {'items': []})
