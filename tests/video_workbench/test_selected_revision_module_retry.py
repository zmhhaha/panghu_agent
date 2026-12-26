"""Retain an approved correction when retrying a later recording-first shot."""
from copy import deepcopy
from hashlib import sha256
import json
import time
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.film_revision_evidence import freeze_revision_evidence
from agent_service.profiles import video_animation_film_module_mixed as mixed
from video_workbench import production_correction_retry
from video_workbench.production_creative_revision import POLICY_REVISION
from video_workbench.production_preview_choice import compare
from video_workbench.production_recording_reuse import _prefix
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.production_terminal_module_retry import native_evidence
from test_production_film_runs import begin, children, current_plan_fixture, env, finish_module, OWNER
from test_production_module_preparation_resume import journal, snapshot
from test_production_runs import seed
from test_production_terminal_module_retry import job_for, retry
from test_recording_adoption import adopt, current


def _select_fourth(env, run_id, monkeypatch):
    # Record the first pass before the next module is admitted.
    with monkeypatch.context() as patch:
        patch.setattr(env.runs, '_step_film', lambda run, project, admit: env.runs._save(run))
        env.runs.tick()
    run = journal(env, run_id)
    item = run['items'][3]
    child = env.creation.operation('module', item['module_operation_id'], OWNER)
    base = child['version_id']
    assert base and item['module_version_id'] == base
    previews = ProductionShotPreviews(env.store, env.facade, None)
    request = dict(child['request'], base_module_version_id=base, instruction='Improve the clarity of the drop.')
    original = dict(id='first-preview', owner=OWNER, project_id=run['project_id'], run_id=run_id,
        scene_id=item['scene_id'], index=3, version_id=base, baseline_id=None, original_film_sha256=run['film_sha256'],
        project_revision=request['expected_revision'], status='completed', stop_proven=True,
        creative_revision_policy=POLICY_REVISION, snapshot_sha256=digest('first'),
        snapshot_manifest=dict(frame_window=dict(start_frame=0, end_frame=24)),
        clip=dict(run_id=run_id, version_id='first-preview', sha256=sha256(b'first').hexdigest()),
        review_progress=dict(state='completed', clip=dict(sampling_manifest_sha256=digest('sampling'))))
    raw = bytes.fromhex('89504e470d0a1a0a')
    evidence = freeze_revision_evidence(source=previews._correction_source(run, item, original),
        frames=[dict(frame_id='f1', time_seconds=.5, raw=raw, sha256=sha256(raw).hexdigest())])
    original_key = 'shot-preview:first-preview:correction'
    stopped = env.creation.start_module(OWNER, run['project_id'], item['scene_id'], request, original_key,
                                       revision_evidence=evidence)
    failed = env.creation.prepare_module(stopped['id'], env.adapter)
    failed.update(status='failed', error='agent_failed', stop_proven=True, submit_attempted=True,
                  job_id=str(uuid4()), finished_at=time.time())
    with env.store.transaction() as db:
        env.creation._write(db, failed)
    key = original_key + ':retry:' + stopped['id']
    receipt = dict(schema=production_correction_retry.SCHEMA, run_id=run_id, request_id='retry-four',
                   expected_revision=request['expected_revision'], previous_operation_id=failed['id'], index=3,
                   previous_operation_sha256=digest(failed), previous_key=original_key, new_key=key)
    receipt['sha256'] = digest(receipt)
    run[production_correction_retry.HISTORY] = [receipt]
    operation = env.creation.start_module(OWNER, run['project_id'], item['scene_id'], request, key,
                                          revision_evidence=evidence)
    complete = env.creation.complete_module
    with monkeypatch.context() as patch:
        patch.setattr(env.creation, 'complete_module', lambda op, result: complete(op, result,
            revision_delivery=dict(frame_ids=['f1'], evidence_scope='completed_upstream_transport')))
        finish_module(env, operation['id'])
    correction = env.creation.operation('module', operation['id'], OWNER)
    selected = correction['version_id']
    issue = dict(kind='clarity', severity='minor', frame_ids=['f1'])
    original['review_progress']['clip']['issues'] = [issue]
    revised = dict(original, id='second-preview', version_id=selected, baseline_id=original['id'],
        review_progress=dict(state='completed', clip=dict(issues=[]), comparison=dict(
            baseline=original['review_progress']['clip'], aligned_frames=[dict(time_seconds=.5)])),
        clip=dict(run_id=run_id, version_id='second-preview', sha256=sha256(b'second').hexdigest()))
    package = env.creation.module_package(OWNER, selected)
    env.runs._bind_module_result(run, 3, correction, package, env.runs._film_predecessor(run, 3))
    item['module_operation_id'] = operation['id']
    item['shot_preview'] = dict(status='completed', preview_id=original['id'], original_version_id=base,
        revised_preview_id=revised['id'], selected_version_id=selected, correction_operation_id=operation['id'],
        correction_revision=request['expected_revision'], correction_retry_key=key, preview_media_ready=True,
        revised_media_ready=True, creative_revision_policy=POLICY_REVISION,
        quality_comparison=compare(revised, original, mandatory=True),
        correction_retry_source_id=failed['id'], correction_retry_request_sha256=digest(request),
        correction_retry_evidence_sha256=digest(evidence['manifest']),
        revision_evidence=dict(frame_ids=['f1']))
    with env.store.transaction() as db:
        for preview, data in ((original, b'first'), (revised, b'second')):
            db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
                       (preview['id'], OWNER, run_id, json.dumps(preview), data))
        env.runs._write(db, run)


def _failed_seventh(env, monkeypatch, *, corrected):
    env.project = current_plan_fixture(env.store, env.joint, seed(env.store, env.joint, count=7))
    adopt(env)
    started = begin(env, 'selected-prefix-retry')
    env.runs.tick()
    for n in range(1, 7):
        current_child = children(env, 'film_module_operations')[-1]
        assert current_child['request']['current_scene_index'] == n-1
        finish_module(env, current_child['id'])
        if n == 4 and corrected:
            _select_fourth(env, started['id'], monkeypatch)
        env.runs.tick()
    child = children(env, 'film_module_operations')[-1]
    assert child['request']['current_scene_index'] == 6
    child = env.creation.prepare_module(child['id'], env.adapter)
    child.update(status='failed', error='agent_failed', stop_proven=True, submit_attempted=True,
                 job_id=str(uuid4()), finished_at=time.time())
    with env.store.transaction() as db:
        env.creation._write(db, child)
    env.runs.tick()
    source = journal(env, started['id'])
    assert source['status'] == 'failed' and source['error'] == 'agent_failed'
    job = job_for(child, profile=mixed.PROFILE, bundle_name=mixed.PROFILE.replace('.', '-'),
                  bundle_revision=mixed.BUNDLE_REVISION)

    def evidence(owner, operation_id):
        assert owner == OWNER and operation_id == child['id']
        return native_evidence(child, job, {'items': []})

    monkeypatch.setattr(env.facade, 'module_retry_failure_evidence', evidence, raising=False)
    return source, child


@pytest.mark.parametrize('corrected', (True, False))
def test_retry_preserves_first_six_and_all_adopted_recordings(env, current, monkeypatch, corrected):
    source, child = _failed_seventh(env, monkeypatch, corrected=corrected)
    before = snapshot(env)
    plan = env.runs.module_retry_preflight(OWNER, source['id'])
    assert plan['eligible'], plan.get('reason')
    assert plan['new_scene_modules'] == 1 and plan['prefix_count'] == 6
    assert plan['new_recordings'] == 0 and len(plan['recordings']) == 7
    fourth = source['items'][3]
    assert plan['modules'][3]['version_id'] == fourth['module_version_id']
    assert plan['modules'][3]['operation_id'] == fourth['module_operation_id']
    assert before == snapshot(env)
    result = retry(env, source)
    assert result == retry(env, source)
    assert journal(env, source['id'])['items'][:6] == source['items'][:6]
    env.runs.tick()
    replacement = children(env, 'film_module_operations')[-1]
    assert replacement['id'] != child['id'] and replacement['request'] == child['request']
    after = snapshot(env)
    for name in ('audio_operations', 'audio_versions', 'film_module_versions'):
        assert after[name] == before[name]


def test_revision_requires_the_original_delivery_comparison_and_selected_media(env, current, monkeypatch):
    source, _ = _failed_seventh(env, monkeypatch, corrected=True)
    before = snapshot(env)
    with env.store.transaction() as db:
        assert len(_prefix(env.runs, db, source, 6)) == 6
        for field, value in (
            ('original_version_id', 'other-version'), ('selected_version_id', 'unapproved'),
            ('correction_operation_id', 'unrelated'), ('revised_preview_id', 'first-preview'),
            ('quality_comparison', dict(improved=False)), ('correction_retry_key', 'other-key'),
            ('correction_retry_evidence_sha256', 'f' * 64),
        ):
            changed = deepcopy(source)
            changed['items'][3]['shot_preview'][field] = value
            with pytest.raises(ServiceError):
                _prefix(env.runs, db, changed, 6)
        for target in ('first-preview', 'second-preview'):
            db.execute('SAVEPOINT changed_clip')
            db.execute('UPDATE production_shot_previews SET video=? WHERE id=?', (b'changed', target))
            with pytest.raises(ServiceError):
                _prefix(env.runs, db, source, 6)
            db.execute('ROLLBACK TO changed_clip')
            db.execute('RELEASE changed_clip')
    assert snapshot(env) == before
    # A changed recording must also prevent a new authoring attempt through the public API.
    with env.store.transaction() as db:
        db.execute('UPDATE audio_versions SET data=? WHERE id=?', (b'changed', source['items'][3]['audio_version_id']))
    changed = snapshot(env)
    assert not env.runs.module_retry_preflight(OWNER, source['id'])['eligible']
    with pytest.raises(ServiceError):
        retry(env, source)
    assert snapshot(env) == changed
