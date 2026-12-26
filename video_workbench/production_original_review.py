"""Resume one stopped first viewing while its immediate successor is still failed."""
from hashlib import sha256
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


def resume(runs, owner, run_id, expected_revision, idem):
    """Reserve review work only. The normal worker owns both passes and their evidence."""
    with runs.store.lock, runs.store.transaction() as db:
        run = runs._read(db, run_id, owner)
        project = runs.store._project(db, owner, run['project_id'])
        for item in run['items']:
            previous = item.get('shot_preview', {}).get('original_review_retry')
            if previous and previous['request_id'] == idem:
                require(previous['expected_revision'] == expected_revision, 'idempotency_conflict', 409)
                return previous
        runs.store._revision(project, expected_revision)
        material = inspect(runs, db, run, project)
        index = material['index'] - 1
        scope = run.get('production_scope') or {}
        require(index >= 0 and scope.get('requires_selection') and not scope.get('paused')
            and index in run.get('shot_preview_indices', []) and index + 1 in scope['authorized_indices']
            and runs.shot_previews is not None and runs.shot_previews.available, ERROR, 409)
        item = run['items'][index]
        state = item.get('shot_preview') or {}
        version = item.get('module_version_id')
        require(item['scene_id'] not in scope['adopted'] and index in scope['authorized_indices']
            and version and version == state.get('selected_version_id') == state.get('original_version_id')
            and state.get('status') == 'timed_out' and state.get('preview_media_ready')
            and not any(state.get(k) for k in ('original_review_retry', 'revised_preview_id',
                'correction_operation_id', 'independent_report'))
            and material['child']['request']['predecessor_version_id'] == version, ERROR, 409)
        saved = db.execute('SELECT document,video FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
            (state['preview_id'], owner, run_id)).fetchone()
        require(saved and saved[1], ERROR, 409)
        row = json.loads(saved[0])
        old = row.get('review_intent')
        ProductionClipReview._check_intent(old)
        clip = row.get('clip') or {}
        require(row['owner'] == owner and row['run_id'] == run_id and row['project_id'] == run['project_id']
            and row['id'] == state['preview_id'] and row['scene_id'] == item['scene_id'] and row['index'] == index
            and row['version_id'] == version and row['original_film_sha256'] == run['film_sha256']
            and row['versions'] == [s['module_version_id'] for s in run['items'][:index + 1]]
            and row.get('staged_review_binding') == preview_binding(run, index)
            and row.get('creative_revision_policy') == POLICY_REVISION
            and row.get('status') == 'timed_out' and row.get('stop_proven') is True
            and row.get('review_stage') == 'independent' and not any(row.get(k) for k in (
                'cancel_requested', 'baseline_id', 'independent_report', 'review_progress', 'original_review_retry'))
            and old['operation_id'] == row['id'] + '-first' and old['owner'] == owner
            and old['project_id'] == run['project_id'] and not old['baseline'] and not old['narration']
            and old['clip'] == clip and clip.get('run_id') == run_id and clip.get('version_id') == row['id']
            and clip.get('sha256') == sha256(saved[1]).hexdigest() and clip['source_sha256'] == row['snapshot_sha256']
            and old.get('frame_indices') and old['frame_indices'] == row['review_sampling']['frame_indices'], ERROR, 409)
        now = time.time()
        receipt = dict(schema='video.original-review-retry.v1', request_id=idem, expected_revision=expected_revision,
            preview_id=row['id'], version_id=version, clip_sha256=clip['sha256'], index=index,
            next_operation_id=material['child']['id'], created_at=now, previous_intent_sha256=old['sha256'])
        receipt['sha256'] = digest(receipt)
        intent = dict(old, operation_id=old['operation_id'] + '-retry', deadline_at=now + REVIEW_SECONDS)
        intent.pop('sha256')
        intent['sha256'] = digest(intent)
        row['original_review_retry'] = dict(receipt=receipt, previous_intent=old, status=row['status'],
            stop_proven=row['stop_proven'], error=row.get('error'), deadline_at=row['deadline_at'])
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
