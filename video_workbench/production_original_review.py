"""Resume a stopped first viewing while its immediate successor is still failed."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
import json
import time

from agent_service.contracts import digest
from .production_clip_review import ProductionClipReview
from .production_creative_revision import POLICY_REVISION, partition_findings, positive_evidence
from .production_review_retry import REVIEW_SECONDS, _verified_clip
from .production_revision_evidence import revision_issues
from .production_run_store import ProductionRunStore, require
from .production_terminal_module_retry import inspect
from .staged_preview_evidence import preview_binding


ERROR = 'production_original_review_unverified'
BLOCKED = 'production_original_review_required'


def _inspect(runs, db, owner, run_id, expected_revision, idem):
    run = runs._read(db, run_id, owner)
    project = runs.store._project(db, owner, run['project_id'])
    for item in run['items']:
        for key in ('original_review_retry', 'previous_original_review_retry'):
            previous = (item.get('shot_preview') or {}).get(key)
            if previous and previous['request_id'] == idem:
                require(previous['expected_revision'] == expected_revision, 'idempotency_conflict', 409)
                return dict(replay=previous)
    runs.store._revision(project, expected_revision)
    material = inspect(runs, db, run, project, original_review=True)
    index = material['index'] - 1
    scope = run.get('production_scope') or {}
    require(index >= 0 and scope.get('requires_selection') and not scope.get('paused')
        and index in run.get('shot_preview_indices', []) and index + 1 in scope['authorized_indices']
        and runs.shot_previews is not None and runs.shot_previews.available, ERROR, 409)
    item = run['items'][index]
    state = item.get('shot_preview') or {}
    version = item.get('module_version_id')
    prior = state.get('original_review_retry')
    require(item['scene_id'] not in scope['adopted'] and index in scope['authorized_indices']
        and version and version == state.get('selected_version_id') == state.get('original_version_id')
        and state.get('status') == ('needs_input' if prior else 'timed_out') and state.get('preview_media_ready')
        and not any(state.get(k) for k in ('previous_original_review_retry', 'revised_preview_id',
            'correction_operation_id', 'independent_report'))
        and material['child']['request']['predecessor_version_id'] == version, ERROR, 409)
    saved = db.execute('SELECT document,video FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
        (state['preview_id'], owner, run_id)).fetchone()
    require(saved and saved[1], ERROR, 409)
    row = json.loads(saved[0])
    old = row.get('review_intent')
    ProductionClipReview._check_intent(old)
    clip = row.get('clip') or {}
    attempt = row.get('original_review_retry')
    require(bool(prior) == bool(attempt), ERROR, 409)
    require(row['owner'] == owner and row['run_id'] == run_id and row['project_id'] == run['project_id']
        and row['id'] == state['preview_id'] and row['scene_id'] == item['scene_id'] and row['index'] == index
        and row['version_id'] == version and row['original_film_sha256'] == run['film_sha256']
        and row['versions'] == [s['module_version_id'] for s in run['items'][:index + 1]]
        and row.get('staged_review_binding') == preview_binding(run, index)
        and row.get('creative_revision_policy') == POLICY_REVISION
        and row.get('status') == 'timed_out' and row.get('stop_proven') is True
        and row.get('review_stage') == 'independent' and not any(row.get(k) for k in (
            'cancel_requested', 'baseline_id', 'independent_report', 'review_progress', 'previous_original_review_retry'))
        and old['operation_id'] == row['id'] + ('-first-retry' if prior else '-first') and old['owner'] == owner
        and old['project_id'] == run['project_id'] and not old['baseline'] and not old['narration']
        and old['clip'] == clip and clip.get('run_id') == run_id and clip.get('version_id') == row['id']
        and clip.get('sha256') == sha256(saved[1]).hexdigest() and clip['source_sha256'] == row['snapshot_sha256']
        and old.get('frame_indices') and old['frame_indices'] == row['review_sampling']['frame_indices'], ERROR, 409)
    if prior:
        first = attempt.get('previous_intent')
        ProductionClipReview._check_intent(first)
        require(attempt.get('receipt') == prior and attempt.get('status') == 'timed_out'
            and attempt.get('stop_proven') is True and state.get('error') == BLOCKED
            and prior.get('sha256') == digest({k: v for k, v in prior.items() if k != 'sha256'})
            and prior.get('schema') == 'video.original-review-retry.v1' and 'parent_sha256' not in prior
            and prior.get('preview_id') == row['id'] and prior.get('version_id') == version
            and prior.get('clip_sha256') == clip['sha256'] and prior.get('index') == index
            and prior.get('expected_revision') == expected_revision
            and prior.get('next_operation_id') == material['child']['id']
            and prior.get('previous_intent_sha256') == first['sha256']
            and first['operation_id'] == row['id'] + '-first'
            and old == dict(first, operation_id=first['operation_id'] + '-retry',
                deadline_at=prior['created_at'] + 1199, sha256=old['sha256'])
            and row['deadline_at'] == prior['created_at'] + 2420, ERROR, 409)
    return dict(run=run, state=state, row=row, next_operation_id=material['child']['id'])


def _snapshot(runs, *args):
    path = Path(runs.store.path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        return _inspect(runs, db, *args)


def _stop_evidence(runs, row):
    # Status is an observation-only facade request. Lookup could admit queued work.
    review = runs.shot_previews.review
    intent = row['review_intent']
    require(time.time() >= intent['deadline_at'], ERROR, 409)
    identity = 'clip-review-' + ProductionClipReview._identity(intent, 'clip')
    status = review._bound_review(intent, row['clip']).status(identity)
    proof = status.get('stop_proof') or {}
    require(status.get('job_id') == identity and status.get('state') == 'timed_out'
        and status.get('stop_proven') is True and status.get('cancel_requested') is False
        and proof.get('stop_proven') is True and proof.get('attempt_id') and proof.get('resource_ids')
        and proof.get('observed_at', 0) >= intent['deadline_at']
        and proof.get('request_sha256') and proof.get('result_sha256'), ERROR, 409)
    return status


def recovery_preflight(runs, owner, run_id, expected_revision):
    args = owner, run_id, expected_revision, None
    current = _snapshot(runs, *args)
    row = current['row']
    require(row.get('original_review_retry'), ERROR, 409)
    proof = _stop_evidence(runs, row)
    require(current == _snapshot(runs, *args), ERROR, 409)
    return dict(eligible=True, submissions=0, run_id=run_id, preview_id=row['id'], index=row['index'],
        version_id=row['version_id'], clip_sha256=row['clip']['sha256'], stop_evidence_sha256=digest(proof),
        next_operation_id=current['next_operation_id'], parent_sha256=row['original_review_retry']['receipt']['sha256'])


def resume(runs, owner, run_id, expected_revision, idem):
    """Reserve review work only. The normal worker owns both passes and their evidence."""
    require(isinstance(idem, str) and 1 <= len(idem) <= 128, ERROR, 409)
    args = owner, run_id, expected_revision, idem
    current = _snapshot(runs, *args)
    if 'replay' in current:
        return current['replay']
    proof = _stop_evidence(runs, current['row']) if current['row'].get('original_review_retry') else None
    with runs.store.lock, runs.store.transaction() as db:
        verified = _inspect(runs, db, *args)
        if 'replay' in verified:
            return verified['replay']
        require(current == verified, ERROR, 409)
        run, state, row = verified['run'], verified['state'], verified['row']
        old, clip, index, version = row['review_intent'], row['clip'], row['index'], row['version_id']
        now = time.time()
        receipt = dict(schema='video.original-review-retry.v1', request_id=idem, expected_revision=expected_revision,
            preview_id=row['id'], version_id=version, clip_sha256=clip['sha256'], index=index,
            next_operation_id=verified['next_operation_id'], created_at=now, previous_intent_sha256=old['sha256'])
        if proof:
            row['previous_original_review_retry'] = row['original_review_retry']
            state['previous_original_review_retry'] = state['original_review_retry']
            receipt.update(parent_sha256=state['original_review_retry']['sha256'], stop_evidence_sha256=digest(proof))
        receipt['sha256'] = digest(receipt)
        operation = old['operation_id'] + ('-2' if proof else '-retry')
        intent = dict(old, operation_id=operation, deadline_at=now + REVIEW_SECONDS)
        intent.pop('sha256')
        intent['sha256'] = digest(intent)
        row['original_review_retry'] = dict(receipt=receipt, previous_intent=old, status=row['status'],
            stop_proven=row['stop_proven'], error=row.get('error'), deadline_at=row['deadline_at'])
        if proof:
            row['original_review_retry']['stop_evidence'] = proof
        row.update(status='reviewing', stop_proven=False, error=None, review_intent=intent,
            deadline_at=now + 2 * REVIEW_SECONDS + 22)
        row.pop('staged_review_assessment', None)
        row.pop('staged_review_evidence', None)
        state.update(status='reviewing', error=None, original_review_retry=receipt)
        runs.shot_previews._save(db, row)
        runs._write(db, run)
        return receipt


def settle(db, row):
    """Write the result in the preview transaction without invoking creative revision or dispatch."""
    from .production_shot_previews import ProductionShotPreviews, _retain_aesthetics, _spatial_review
    run = ProductionRunStore._read(db, row['run_id'], row['owner'])
    index = row['index']
    item = run['items'][index]
    state = item.get('shot_preview') or {}
    attempt = row['original_review_retry']
    receipt = attempt['receipt']
    if (run['status'] != 'failed' or run['phase'] != 'module' or run['error'] != 'agent_failed'
            or item['scene_id'] in run['production_scope']['adopted'] or state.get('status') != 'reviewing'
            or state.get('original_review_retry') != receipt or state.get('preview_id') != row['id']
            or state.get('selected_version_id') != item.get('module_version_id')
            or item['module_version_id'] != receipt['version_id']
            or run['items'][index + 1].get('module_operation_id') != receipt['next_operation_id']):
        return
    state.update(status='needs_input', error=row.get('error') or BLOCKED)
    if report := row.get('independent_report'):
        state['independent_report'] = report
    ProductionShotPreviews._update_staged_assessment(run, index, state, row)
    ProductionShotPreviews._update_staged_summary(run)
    if (row['status'] == 'completed' and report and row.get('review_stage') == 'professional'
            and report['source_sha256'] == row['clip']['sha256'] == receipt['clip_sha256']
            and report['frame_indices'] == row['review_intent']['frame_indices']
            and row['review_intent']['evaluation_skill_binding'] == attempt['previous_intent']['evaluation_skill_binding']
            and _verified_clip(row['review_intent'], row['review_progress']['clip'])):
        clip = row['review_progress']['clip']
        ordinary, state['advisory_issues'] = partition_findings(clip['issues'])
        state['protected_strengths'] = positive_evidence(clip)
        _retain_aesthetics(state, row, 'initial_aesthetics')
        required = run['frozen']['scenes'][index].get('spatial_review')
        if required:
            state['spatial_review'] = _spatial_review(row, required)
        spatial = state.get('spatial_review') or {}
        staged = state.get('staged_review') or {}
        issues = revision_issues(ordinary, spatial.get('checks', ()), staged.get('beats', ()))
        if issues:
            state.update(revision_issues=issues, error='production_original_review_revision_required')
        elif spatial.get('status', 'passed') == 'passed' and staged.get('action') in (
                None, 'continue', 'observe_remaining_beats'):
            state.update(status='completed', error=None)
    ProductionRunStore._write(db, run)
