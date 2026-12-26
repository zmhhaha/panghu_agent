"""Failed admission after selecting a recording-first trial, using the real stores."""
from copy import deepcopy
import hashlib
import json
import time

import pytest

from agent_service.contracts import ServiceError
from test_recording_adoption import adopt, begin, current, env, children, OWNER
from test_production_film_runs import finish_module
from test_production_module_preparation_resume import journal, snapshot
from video_workbench import production_shot_scope
from video_workbench.recorded_preparation_retry import ERROR, GIT_ERROR, HISTORY


@pytest.fixture
def stopped(env, current, monkeypatch):
    project = adopt(env)
    original = begin(env)
    env.runs.tick()
    first, = children(env, 'film_module_operations')
    finish_module(env, first['id'])
    with monkeypatch.context() as patch:
        def reject(*args, **kwargs):
            raise ServiceError(ERROR, 422)
        patch.setattr(env.facade, 'start_module', reject)
        env.runs.tick()
        env.runs.tick()
    # Construct the selected-trial journal around a real recorded film and
    # stopped first module. All media and child identities remain untouched.
    with env.store.transaction() as db:
        run = env.runs._read(db, original['id'], OWNER)
        assert run['status'] == 'failed' and run['error'] == ERROR
        one, two = run['items']
        run['creative_inheritance'] = True
        scope = run['production_scope'] = production_shot_scope.initial({'mode': 'batch', 'count': 2}, 2)
        run['shot_preview_indices'] = [0, 1]
        one['shot_preview'] = dict(status='completed', original_version_id=one['module_version_id'],
            selected_version_id=one['module_version_id'], preview_media_ready=True)
        scope['adopted'][one['scene_id']] = {k: one[k] for k in (
            'module_version_id', 'module_sha256', 'module_package_sha256')}
        from video_workbench.creative_inheritance import freeze
        from agent_service.contracts import digest
        freeze(db, run, 1)
        request = env.runs._film_module_request(run, 1, project['revision'])
        run['intents']['module:1']['request_sha256'] = digest(request)
        env.runs._write(db, run)
    return run, project['revision']


def test_adopted_trial_reopens_same_intent_once(env, stopped):
    run, revision = stopped
    before = snapshot(env)
    check = env.runs.module_retry_preflight(OWNER, run['id'])
    assert check['eligible'], check
    assert check['prefix_count'] == 1 and len(check['recordings']) == 2
    assert check['new_recordings'] == check['submissions'] == 0
    assert snapshot(env) == before
    args = OWNER, run['id'], revision, 'retry-recorded-trial'
    result = env.runs.retry_module(*args)
    assert result['status'] == 'queued'
    assert env.runs.retry_module(*args) == result
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        env.runs.retry_module(OWNER, run['id'], revision + 1, args[-1])
    updated = journal(env, run['id'])
    receipt, = updated.pop(HISTORY)
    assert receipt['request_sha256'] == run['intents']['module:1']['request_sha256']
    assert updated == dict(run, status='queued', error=None, finished_at=None)
    env.runs.tick()
    first, second = children(env, 'film_module_operations')
    assert first['version_id'] == run['items'][0]['module_version_id']
    assert second['request_key'] == run['intents']['module:1']['key']
    assert second['request_sha256'] == run['intents']['module:1']['request_sha256']
    assert len(children(env, 'audio_operations')) == 2


def test_git_failure_after_contract_recovery_keeps_all_receipts_and_the_same_key(env, stopped, monkeypatch):
    run, revision = stopped
    rid = run['id']
    first = env.runs.retry_module(OWNER, rid, revision, 'retry-original')
    assert first[HISTORY][0]['previous_error'] == ERROR
    for attempt in (1, 2):
        def unavailable(*args, **kwargs):
            raise ServiceError(GIT_ERROR, 503)
        with monkeypatch.context() as patch:
            patch.setattr(env.facade, 'start_module', unavailable)
            env.runs.tick()
            assert not env.runs.module_retry_preflight(OWNER, rid)['eligible']
            env.runs.tick()  # finish draining before reopening this exact intent
        failed = journal(env, rid)
        assert failed['error'] == GIT_ERROR and failed['intents'] == run['intents']
        assert env.runs.module_retry_preflight(OWNER, rid)['eligible']
        assert env.runs.retry_module(OWNER, rid, revision, 'retry-original')['status'] == 'failed'
        key = f'retry-git-{attempt}'
        queued = env.runs.retry_module(OWNER, rid, revision, key)
        assert queued == env.runs.retry_module(OWNER, rid, revision, key)
        assert queued[HISTORY][:-1] == failed[HISTORY]
        assert queued[HISTORY][-1]['previous_error'] == GIT_ERROR
        assert len(queued[HISTORY]) == attempt + 1
    env.runs.tick()
    _, second = children(env, 'film_module_operations')
    assert second['request_sha256'] == run['intents']['module:1']['request_sha256']
    assert second['request_key'] == run['intents']['module:1']['key']
    assert len(children(env, 'audio_operations')) == 2


@pytest.mark.parametrize('cause', ['stale', 'tamper', 'drift', 'contract_again'])
def test_retry_requires_new_failure_and_original_receipt(env, stopped, cause):
    run, revision = stopped
    env.runs.retry_module(OWNER, run['id'], revision, 'retry-original')
    with env.store.transaction() as db:
        failed = env.runs._read(db, run['id'], OWNER)
        failed.update(status='failed', error=GIT_ERROR, finished_at=time.time())
        receipt = failed[HISTORY][0]
        if cause == 'stale':
            failed['finished_at'] = receipt['previous_finished_at']
        elif cause == 'contract_again':
            failed['error'] = ERROR
        else:
            receipt['request_sha256'] = 'a' * 64
            if cause == 'drift':
                from agent_service.contracts import digest
                receipt['sha256'] = digest({k: v for k, v in receipt.items() if k != 'sha256'})
        env.runs._write(db, failed)
    assert not env.runs.module_retry_preflight(OWNER, run['id'])['eligible']
    with pytest.raises(ServiceError):
        env.runs.retry_module(OWNER, run['id'], revision, 'retry-git-2')
    assert journal(env, run['id']) == failed


@pytest.mark.parametrize('issue', ['valid', 'other_batch', 'media', 'assessment'])
def test_same_open_batch_requires_verified_review_without_claiming_adoption(env, stopped, monkeypatch, issue):
    run, revision = stopped
    run['error'] = GIT_ERROR
    scope = run['production_scope']
    scope['adopted'] = {}
    if issue == 'other_batch':
        scope['batches'] = [dict(indices=[0], state='continued'), dict(indices=[1], state='serving')]
    item = run['items'][0]
    assessment = dict(status='passed', action='continue')
    item['shot_preview'].update(staged_review=assessment, preview_id='checked')
    binding = dict(module_version_id=item['module_version_id'])
    monkeypatch.setattr('video_workbench.staged_preview_evidence.preview_binding', lambda *a: binding)
    monkeypatch.setattr('video_workbench.staged_preview_evidence.assess_preview',
        lambda *a: (dict(assessment, status='failed') if issue == 'assessment' else assessment, {'frames': [1]}))
    video = b'checked media'
    doc = dict(id='checked', index=0, status='completed', stop_proven=True, scene_id=item['scene_id'],
               version_id=item['module_version_id'], staged_review_binding=binding,
               clip=dict(sha256=hashlib.sha256(video).hexdigest()))
    with env.store.transaction() as db:
        db.execute('CREATE TABLE IF NOT EXISTS production_shot_previews '
                   '(id TEXT PRIMARY KEY, owner TEXT, run_id TEXT, document TEXT, video BLOB)')
        db.execute('INSERT INTO production_shot_previews VALUES (?,?,?,?,?)',
                   ('checked', OWNER, run['id'], json.dumps(doc), b'replaced' if issue == 'media' else video))
        env.runs._write(db, run)
    assert env.runs.module_retry_preflight(OWNER, run['id'])['eligible'] is (issue == 'valid')
    if issue == 'valid':
        env.runs.retry_module(OWNER, run['id'], revision, 'retry-open-batch')
        assert journal(env, run['id'])['production_scope'] == scope


@pytest.mark.parametrize('cause', ['intent', 'adoption', 'operation', 'audio', 'alignment',
                                   'unapproved', 'active', 'configuration', 'other_intent'])
def test_preparation_retry_rejects_drift_without_any_writes(env, stopped, cause):
    original, revision = stopped
    run = deepcopy(original)
    with env.store.transaction() as db:
        if cause == 'intent':
            run['intents']['module:1']['request_sha256'] = '0' * 64
        elif cause == 'adoption':
            run['production_scope']['adopted'] = {}
        elif cause == 'operation':
            run['items'][1]['module_operation_id'] = 'existing'
        elif cause == 'audio':
            db.execute("UPDATE audio_versions SET data=x'010203'")
        elif cause == 'alignment':
            db.execute('DELETE FROM audio_word_alignments')
        elif cause == 'unapproved':
            run['production_scope']['authorized_indices'] = [0]
        elif cause == 'active':
            run['intents']['module:1']['active'] = True
        elif cause == 'configuration':
            run['film_creation_configuration']['configuration_sha256'] = 'f' * 64
        else:
            run['intents']['module:2'] = dict(run['intents']['module:1'], index=2)
        env.runs._write(db, run)
    before = snapshot(env)
    assert not env.runs.module_retry_preflight(OWNER, run['id'])['eligible']
    with pytest.raises(ServiceError):
        env.runs.retry_module(OWNER, run['id'], revision, 'do-not-retry-invalid')
    assert snapshot(env) == before
