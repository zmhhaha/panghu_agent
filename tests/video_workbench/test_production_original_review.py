"""Real local workflow journals and worker ticks, synthetic model and media receipts."""
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.production_clip_review import ProductionClipReview, SCHEMA
from video_workbench.production_creative_revision import POLICY_REVISION
from video_workbench.production_original_review import BLOCKED, ERROR, resume, recovery_preflight
from video_workbench.production_shot_previews import ProductionShotPreviews
from test_production_film_runs import env, OWNER, children
from test_production_module_preparation_resume import journal
from test_production_terminal_module_retry import failed, retry

RAW = b'preserved-preview'
SKILLS = dict(sha256='a' * 64, aesthetics=dict(sha256='b' * 64))


class Review:
    def __init__(self):
        self.calls = []
        self.issues = []
        self.timeout = False

    def freeze(self, owner, project_id, operation_id, clip, **options):
        intent = dict(schema=SCHEMA, owner=owner, project_id=project_id, operation_id=operation_id, clip=clip,
            evaluation_skill_binding=SKILLS, **options)
        intent['sha256'] = digest(intent)
        return intent

    def advance(self, intent, raw, *, submit, baseline_media=None):
        ProductionClipReview._check_intent(intent)
        assert raw == RAW and submit and baseline_media is None
        assert intent['frame_indices'] == [0, 10, 23]
        self.calls.append(intent)
        if self.timeout:
            return dict(state='timed_out', stop_proven=True)
        key = ProductionClipReview._identity(intent, 'clip')
        return dict(state='completed', clip=dict(state='completed', stop_proven=True, summary='A short action.',
            source={k: intent['clip'][k] for k in ('run_id', 'version_id', 'sha256')},
            review_id='clip-review-' + key, sampling_id='clip-sample-' + key,
            frames=[dict(frame_id=str(i), time_seconds=i / 24) for i in intent['frame_indices']],
            model_frame_receipt_sha256='c' * 64, sampling_manifest_sha256='d' * 64,
            evaluation_skill_sha256='a' * 64, aesthetics_skill_sha256='b' * 64,
            issues=self.issues if len(self.calls) == 2 else []))


@pytest.fixture
def original(env, monkeypatch):
    run, child, _ = failed(env, monkeypatch)
    worker = env.runs.shot_previews = ProductionShotPreviews(env.store, SimpleNamespace(git_preview_available=True), Review())
    item = run['items'][1]
    version = item['module_version_id']
    run.update(production_scope=dict(requires_selection=True, authorized_indices=[0, 1, 2], adopted={}),
               shot_preview_indices=[1])
    item['shot_preview'] = dict(status='timed_out', original_version_id=version, selected_version_id=version,
        preview_media_ready=True, preview_id='preview')
    clip = dict(run_id=run['id'], version_id='preview', source_sha256='f' * 64,
        sha256=sha256(RAW).hexdigest(), duration_seconds=1, offset_seconds=0)
    intent = worker.review.freeze(OWNER, run['project_id'], 'preview-first', clip, baseline=None, deadline_at=1,
        frame_indices=[0, 10, 23], narration='', visual_relation='What is visible?')
    row = dict(id='preview', owner=OWNER, project_id=run['project_id'], run_id=run['id'], index=1,
        scene_id=item['scene_id'], original_film_sha256=run['film_sha256'], version_id=version, baseline_id=None,
        versions=[s['module_version_id'] for s in run['items'][:2]], status='timed_out', stop_proven=True,
        review_stage='independent', review_intent=intent, review_sampling=dict(frame_indices=[0, 10, 23], concerns=[]),
        clip=clip, snapshot_sha256=clip['source_sha256'], deadline_at=2, creative_revision_policy=POLICY_REVISION,
        actor_motion_review='Observe the movement.', narration='Now!', visual_relation='Look at the rain.')
    with env.store.transaction() as db:
        env.runs._write(db, run)
        db.execute('INSERT INTO production_shot_previews VALUES (?,?,?,?,?)',
            ('preview', OWNER, run['id'], json.dumps(row), RAW))
    revision = env.store.project(OWNER, run['project_id'])['revision']
    return run, worker, row, (env.runs, OWNER, run['id'], revision, 'explicit-review-1')


def test_same_media_review_and_retry_only_the_failed_successor(env, original):
    run, worker, row, args = original
    before = children(env, 'film_module_operations')
    receipt = resume(*args)
    assert receipt == resume(*args)
    assert env.runs.module_retry_preflight(OWNER, run['id'])['reason'] == BLOCKED
    with pytest.raises(ServiceError, match=BLOCKED):
        retry(env, run)
    worker.tick()
    saved = worker.get(OWNER, run['id'], row['id'])
    assert saved['review_stage'] == 'recall_saved'
    assert saved['original_review_retry']['previous_intent'] == row['review_intent']
    assert saved['original_review_retry']['stop_proven'] and saved['original_review_retry']['status'] == 'timed_out'
    worker.tick()
    worker.tick()
    first, professional = worker.review.calls
    assert first['operation_id'] == 'preview-first-retry' and first['narration'] == ''
    assert professional['narration'] == row['narration'] and 'A short action.' in professional['visual_relation']
    result = journal(env, run['id'])
    state = result['items'][1]['shot_preview']
    assert state['status'] == 'completed' and state['independent_report']['summary'] == 'A short action.'
    assert result['status'] == 'failed' and result['items'][2:] == run['items'][2:]
    assert result['intents'] == run['intents'] and not result['production_scope']['adopted']
    assert children(env, 'film_module_operations') == before
    assert receipt == resume(*args)
    retry(env, run)
    assert journal(env, run['id'])['items'][1]['module_version_id'] == row['version_id']


@pytest.mark.parametrize('case', ['major', 'second_timeout', 'skill_changed'])
def test_does_not_release_successor_after_mandatory_issue_or_timeout(env, original, case):
    run, worker, row, args = original
    resume(*args)
    worker.review.issues = [dict(severity='major', problem='A visible defect', frame_ids=['0'])]
    worker.review.timeout = case == 'second_timeout'
    if case == 'skill_changed':
        freeze = worker.review.freeze
        worker.review.freeze = lambda *a, **kw: dict(freeze(*a, **kw), evaluation_skill_binding={})
    for _ in range(3):
        worker.tick()
    state = journal(env, run['id'])['items'][1]['shot_preview']
    assert state['selected_version_id'] == row['version_id'] and state['status'] == 'needs_input'
    if case == 'major':
        assert state['revision_issues'][0]['problem'] == 'A visible defect'
    if case == 'skill_changed':
        assert len(worker.review.calls) == 1 and state['error'] == ERROR
    with pytest.raises(ServiceError, match=BLOCKED):
        retry(env, run)
    with pytest.raises(ServiceError):
        resume(*args[:-1], 'another-attempt')


def test_rejects_changed_media_unproven_stop_adoption_and_sampling(env, original):
    run, worker, row, args = original
    for change, media, adopted in [
        ({}, b'wrong', {}), (dict(stop_proven=False), RAW, {}), ({}, RAW, {row['scene_id']: {}}),
        (dict(review_sampling=dict(frame_indices=[0])), RAW, {}),
    ]:
        run['production_scope']['adopted'] = adopted
        with env.store.transaction() as db:
            db.execute('UPDATE production_shot_previews SET document=?,video=?', (json.dumps(dict(row, **change)), media))
            env.runs._write(db, run)
        with pytest.raises(ServiceError, match=ERROR):
            resume(*args)
        assert worker.get(OWNER, run['id'], 'preview')['status'] == 'timed_out'
    assert not worker.review.calls


@pytest.fixture
def expired(original, monkeypatch):
    run, worker, row, args = original
    receipt = resume(*args)
    worker.review.timeout = True
    worker.tick()
    latest = worker.get(OWNER, run['id'], row['id'])
    deadline = latest['review_intent']['deadline_at']
    monkeypatch.setattr('video_workbench.production_original_review.time', SimpleNamespace(time=lambda: deadline + 2))
    identity = 'clip-review-' + ProductionClipReview._identity(latest['review_intent'], 'clip')
    proof = dict(job_id=identity, state='timed_out', stop_proven=True, cancel_requested=False,
        stop_proof=dict(attempt_id='attempt-1', fence=1, stop_proven=True, observed_at=deadline + 1,
            resource_ids=['worker-1'], request_sha256='1' * 64, result_sha256='2' * 64))
    def status(job_id):
        assert job_id == identity
        return proof
    worker.review._bound_review = lambda intent, clip: SimpleNamespace(status=status)
    return receipt, latest, proof


def test_second_recovery_retains_both_receipts_clips_and_stopped_attempt(env, original, expired):
    run, worker, row, args = original
    receipt, latest, proof = expired
    before = journal(env, run['id'])
    check = recovery_preflight(*args[:-1])
    assert check['eligible'] and check['submissions'] == 0 and check['parent_sha256'] == receipt['sha256']
    assert before == journal(env, run['id']) and worker.get(OWNER, run['id'], 'preview') == latest
    second = resume(*args[:-1], 'final-retry')
    assert second == resume(*args[:-1], 'final-retry') and receipt == resume(*args)
    assert second['parent_sha256'] == receipt['sha256'] and second['stop_evidence_sha256'] == digest(proof)
    saved = worker.get(OWNER, run['id'], 'preview')
    assert saved['previous_original_review_retry'] == latest['original_review_retry']
    assert saved['original_review_retry']['previous_intent'] == latest['review_intent']
    assert saved['original_review_retry']['stop_evidence'] == proof
    assert saved['review_intent']['operation_id'] == 'preview-first-retry-2'
    assert saved['review_intent']['clip'] == row['clip']
    assert saved['review_intent']['frame_indices'] == row['review_intent']['frame_indices']
    assert saved['review_intent']['visual_relation'] == row['review_intent']['visual_relation']
    assert env.runs.module_retry_preflight(OWNER, run['id'])['reason'] == BLOCKED
    worker.review.timeout = False
    for _ in range(3):
        worker.tick()
    result = journal(env, run['id'])
    assert result['items'][1]['shot_preview']['status'] == 'completed'
    assert result['items'][2:] == run['items'][2:] and result['film'] == run['film']
    retry(env, run)


def test_second_recovery_rejects_stale_proof_reports_and_third_retry(env, original, expired):
    run, worker, row, args = original
    receipt, latest, proof = expired
    for change in [dict(stop_proven=False), dict(state='completed'), dict(stop_proof={}), dict(cancel_requested=True)]:
        worker.review._bound_review = lambda *a: SimpleNamespace(status=lambda job: dict(proof, **change))
        with pytest.raises(ServiceError, match=ERROR):
            resume(*args[:-1], 'final-retry')
    worker.review._bound_review = lambda *a: SimpleNamespace(status=lambda job: proof)
    for change in [dict(independent_report={'summary': 'Saved'}), dict(review_progress={'state': 'completed'}),
                    dict(review_stage='professional'), dict(stop_proven=False),
                    dict(original_review_retry=dict(latest['original_review_retry'], receipt=dict(receipt, index=0)))]:
        with env.store.transaction() as db:
            db.execute('UPDATE production_shot_previews SET document=?', (json.dumps(dict(latest, **change)),))
        with pytest.raises(ServiceError, match=ERROR):
            resume(*args[:-1], 'final-retry')
    with env.store.transaction() as db:
        db.execute('UPDATE production_shot_previews SET document=?', (json.dumps(latest),))
    resume(*args[:-1], 'final-retry')
    worker.tick()
    with pytest.raises(ServiceError, match=ERROR):
        resume(*args[:-1], 'retry-3')
    with pytest.raises(ServiceError, match=BLOCKED):
        retry(env, run)
