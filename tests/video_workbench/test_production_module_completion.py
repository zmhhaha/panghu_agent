"""Late collection accepts only the original, on-time native module."""
from copy import deepcopy
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_film_module as historical
from agent_service.profiles import video_animation_film_module_mixed as mixed
from video_workbench.film_creation_workflow import FilmCreationWorkflow, module_completion_evidence
from video_workbench.production_module_completion import SCHEMA
from test_production_film_runs import (
    env, audio_phase, begin, children, current_plan_fixture, finish_module, finish_render, OWNER,
)
from test_production_module_preparation_resume import journal, snapshot
from test_production_runs import seed


def prepared_after_deadline(env, monkeypatch):
    env.project = current_plan_fixture(env.store, env.joint, seed(env.store, env.joint, count=3))
    run = begin(env)
    audio_phase(env, seconds=(1, 1.25, 1.5))
    finish_module(env, children(env, 'film_module_operations')[0]['id'])
    env.runs.tick()

    operation_id = children(env, 'film_module_operations')[1]['id']
    with monkeypatch.context() as patch:
        patch.setattr(env.creation, 'complete_module', lambda _, delivered: delivered)
        delivered = finish_module(env, operation_id)
    child = env.creation.operation('module', operation_id)
    deadline = time.time() - 2
    child.update(created_at=deadline - 600, deadline_at=deadline, stop_proven=True,
        submit_attempted=True, input_ref={'frozen': 'synthetic input refs'}, job_id=str(uuid4()))
    with env.store.transaction() as db:
        env.creation._write(db, child)
    role = mixed if child['document']['schema'] == 'video.animation-film-module-input.v2' else historical
    revision = next(key for key, (_, sha) in role.HISTORICAL_BUNDLES.items()
        if sha == child['configuration']['bundle_manifest_sha256'])
    binding = dict(profile=role.PROFILE, profile_revision='1', bundle_name='animation-film-module',
        bundle_revision=revision)
    if role is mixed:
        binding['bundle_name'] = 'video-animation-film-module-v2'
    binding['sha256'] = digest(binding)
    attempt = dict(attempt_id=delivered['evidence']['attempt_id'], fence=1)
    native = dict(job_id=child['job_id'], business_ref='video-film-module:' + operation_id,
        state='completed', error_code=None, checkpoint_ref=None, not_started=False,
        publication_authorized=False, artifact_manifest_sha256='f' * 64,
        attempt=attempt, event_cursor=4, stop_proven=True, created_at=deadline - 500, deadline_at=deadline,
        stop_proof=dict(stop_proven=True, **attempt, request_sha256='a' * 64, result_sha256='b' * 64,
            resource_ids=['synthetic-stopped-author'], observed_at=deadline - 1),
        pins=dict(profile=role.PROFILE, profile_revision='1', execution_binding=binding))
    event = dict(seq=4, type='job.completed', payload={}, created_at=deadline - .5)
    return run, child, delivered, native, event


def test_recover_original_operation_and_resume_only_suffix(env, monkeypatch):
    run, child, delivered, native, event = prepared_after_deadline(env, monkeypatch)
    assert env.creation.complete_module(child['id'], delivered)['status'] == 'timed_out'
    env.runs.tick()
    source = journal(env, run['id'])
    assert source['error'] == 'film_module_after_deadline'
    calls = []

    def lookup(operation_id):
        assert operation_id == child['id']
        calls.append('lookup')
        return deepcopy(native)

    def events(job_id, *, after, limit):
        assert (job_id, after, limit) == (child['job_id'], 3, 1)
        calls.append('events')
        return dict(items=[deepcopy(event)], next_cursor=4, has_more=False)

    def refs(document, input_ref):
        assert (document, input_ref) == (child['document'], child['input_ref'])
        calls.append('refs')

    def collect(job_id, input_sha256, document, *, expected_manifest_sha256):
        assert (job_id, input_sha256, document) == (child['job_id'], child['input_sha256'], child['document'])
        assert expected_manifest_sha256 == native['artifact_manifest_sha256']
        calls.append('collect')
        return delivered

    gateway = SimpleNamespace(lookup=lookup, client=SimpleNamespace(events=events), validate_input_receipt=refs,
        _remote=lambda method, *args, **kwargs: method(*args, **kwargs), collect=collect)
    workflow = FilmCreationWorkflow(env.creation, gateway, env.adapter, None)
    monkeypatch.setattr(env.facade, 'recover_module_completion', workflow.recover_module_completion, raising=False)
    before = snapshot(env)
    preflight = env.runs.module_retry_preflight(OWNER, run['id'])
    assert preflight['eligible'] and preflight['recovery_schema'] == SCHEMA and preflight['new_scene_modules'] == 1
    assert preflight['new_recordings'] == 0 and snapshot(env) == before
    assert len(preflight['recordings']) == 3 and len(preflight['modules']) == 1

    event['created_at'] = native['deadline_at']
    preflight = env.runs.module_retry_preflight(OWNER, run['id'])
    assert not preflight['eligible'] and snapshot(env) == before
    revision = preflight['expected_revision']
    with pytest.raises(ServiceError, match='production_run_module_completion_unverified'):
        env.runs.retry_module(OWNER, run['id'], revision, 'module-completion-recovery')
    assert snapshot(env) == before

    event['created_at'] -= .5
    result = env.runs.retry_module(OWNER, run['id'], revision, 'module-completion-recovery')
    assert result['id'] == run['id'] and result['status'] == 'queued'
    receipt = result['module_completion_recoveries'][0]
    assert receipt['operation_id'] == child['id'] and receipt['completion_event'] == event
    assert receipt['previous_error'] == 'film_module_after_deadline'
    assert result['items'][1]['module_version_id'] == receipt['version_id']
    assert len(children(env, 'film_module_operations')) == 2
    assert calls[-4:] == ['lookup', 'events', 'refs', 'collect']
    count = len(calls)
    assert env.runs.retry_module(OWNER, run['id'], revision, 'module-completion-recovery') == result
    assert len(calls) == count

    env.runs.tick()
    suffix = children(env, 'film_module_operations')[-1]
    assert suffix['predecessor_version_id'] == receipt['version_id']
    finish_module(env, suffix['id'])
    env.runs.tick()
    finish_render(env, children(env, 'film_render_operations')[0]['id'])
    env.runs.tick()
    final = journal(env, run['id'])
    assert final['status'] == 'completed' and final['items'][0] == source['items'][0]
    after = snapshot(env)
    assert after['audio_operations'] == before['audio_operations'] and after['audio_versions'] == before['audio_versions']
    assert len(children(env, 'film_module_operations')) == 3


@pytest.mark.parametrize('cancel_requested', [False, True])
def test_fresh_collector_accepts_on_time_native_result_and_preserves_cancellation(env, monkeypatch, cancel_requested):
    _, child, delivered, native, event = prepared_after_deadline(env, monkeypatch)
    evidence = module_completion_evidence(child, native)
    assert evidence is not None
    native['deadline_at'] += 1
    assert module_completion_evidence(child, native) is None
    if cancel_requested:
        child['cancel_requested'] = True
        with env.store.transaction() as db:
            env.creation._write(db, child)

    def read_completion():
        assert not cancel_requested
        assert env.creation.operation('module', child['id'])['deadline_at'] == child['deadline_at']
        return dict(native=evidence, event=event)

    result = env.creation.complete_module(child['id'], delivered, read_completion=read_completion)
    assert result['status'] == 'completed' and bool(result['version_id']) is not cancel_requested


@pytest.mark.parametrize(('role', 'document_version', 'bundle_name'), [
    (historical, 'v1', 'animation-film-module'),
    (mixed, 'v2', 'video-animation-film-module-v2'),
])
def test_completion_evidence_requires_role_specific_bundle_name(env, monkeypatch, role, document_version, bundle_name):
    _, child, _, native, _ = prepared_after_deadline(env, monkeypatch)
    child['document']['schema'] = 'video.animation-film-module-input.' + document_version
    child['configuration']['bundle_manifest_sha256'] = role.BUNDLE_MANIFEST_SHA256
    binding = dict(profile=role.PROFILE, profile_revision='1', bundle_name=bundle_name,
        bundle_revision=role.BUNDLE_REVISION)
    native['pins'] = dict(profile=role.PROFILE, profile_revision='1', execution_binding=dict(binding, sha256=digest(binding)))
    assert module_completion_evidence(child, native) is not None
    binding['bundle_name'] = 'animation-film-module' if role is mixed else 'video-animation-film-module-v2'
    native['pins']['execution_binding'] = dict(binding, sha256=digest(binding))
    assert module_completion_evidence(child, native) is None
