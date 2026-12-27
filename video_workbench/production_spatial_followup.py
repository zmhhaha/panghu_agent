"""One evidence-only follow-up of a completed, unselected original preview."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from agent_service.contracts import digest
from .production_clip_review import ProductionClipReview
from .production_context_review import original_plan, valid_contact_frames
from .production_recording_reuse import _no_orphans, _prefix, _recordings
from .production_review_retry import REVIEW_SECONDS, _freeze_context, _verified_clip
from .production_run_store import require
from .production_shot_previews import _spatial_review
from .staged_preview_evidence import assess_preview, preview_binding


ERROR = 'production_original_spatial_followup_unverified'
HISTORY = 'original_spatial_followups'


def _inspect(runs, db, owner, run_id, expected_revision, idem=None, reference_shot_id=None,
             contact_window=None, contact_frames=None, coverage=None):
    if coverage is not None:
        from .production_coverage_review import validate_request
        require(reference_shot_id is contact_window is contact_frames is None, ERROR, 409)
        validate_request(coverage)
    require(contact_frames is None or (reference_shot_id is None and contact_window is None
            and valid_contact_frames(contact_frames)), ERROR, 409)
    require(contact_window is None or (reference_shot_id and type(contact_window) is list
            and len(contact_window) == 2 and all(type(n) is int for n in contact_window)), ERROR, 409)
    run = runs._read(db, run_id, owner)
    for entry in run.get(HISTORY, []):
        require(entry['run_id'] == run_id and entry['sha256'] == digest(
            {k: v for k, v in entry.items() if k != 'sha256'}), ERROR, 409)
        if entry['request_id'] == idem:
            require(entry['expected_revision'] == expected_revision and entry.get('reference_shot_id') == reference_shot_id
                    and entry.get('contact_window') == contact_window and entry.get('contact_frames') == contact_frames
                    and entry.get('coverage') == coverage,
                    'idempotency_conflict', 409)
            return dict(replay=entry)
    project = runs.store._project(db, owner, run['project_id'])
    runs.store._revision(project, expected_revision)
    require(run['status'] == 'failed' and run['phase'] == 'shot_preview'
        and run['error'] == 'production_shot_spatial_review_required' and run.get('finished_at') is not None
        and not any(run.get(k) for k in ('draining', 'cancel_requested', 'blocked_reason', 'draft_render_id',
            'workflow_checkpoint', 'module_reuse', 'audio_reuse'))
        and runs.shot_previews is not None and runs.shot_previews.available, ERROR, 409)
    require(runs._matches(run, project, db) and digest(run['frozen']) == run['binding_sha256']
        and digest(run['film']) == run['film_sha256'], 'production_run_inputs_changed', 409)
    runs._require_idle_project_children(db, run['project_id'])
    for record in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
            (owner, run['project_id'], run_id)):
        require(not runs._unfinished(json.loads(record[0])), 'production_run_in_progress', 409)
    targets = [(i, t) for i, t in enumerate(run['items'])
        if ((t.get('shot_preview') or {}).get('spatial_review') or {}).get('status') == 'insufficient_evidence']
    require(len(targets) == 1, ERROR, 409)
    index, item = targets[0]
    state = item['shot_preview']
    prior = [r for r in run.get(HISTORY, []) if r.get('preview_id') == state['preview_id']]
    if coverage is not None:
        require(len(prior) == 1 and 'coverage' not in prior[0], ERROR, 409)
    else:
        require(not prior or len(prior) == 1 and contact_window is not None, ERROR, 409)
    scope = run.get('production_scope') or {}
    version = item.get('module_version_id')
    require(index in run['shot_preview_indices'] and not scope.get('paused') and not scope.get('awaiting_decision')
        and (not scope or index in scope['authorized_indices'] and item['scene_id'] not in scope['adopted'])
        and version and item['module_status'] == 'completed' and state.get('original_version_id') == version
        and state.get('status') == 'completed' and state.get('preview_media_ready')
        and not any(state.get(k) for k in ('error', 'selected_version_id', 'correction_operation_id',
            'revised_preview_id', 'revision_issues', 'original_review_retry'))
        and all(not t.get('module_operation_id') and not t.get('module_version_id') for t in run['items'][index+1:]),
        ERROR, 409)
    saved = db.execute('SELECT document,video FROM production_shot_previews WHERE owner=? AND run_id=? AND id=?',
                       (owner, run_id, state['preview_id'])).fetchone()
    require(saved and saved[1], ERROR, 409)
    row = json.loads(saved[0])
    intent, clip, progress = row['review_intent'], row['clip'], row['review_progress']
    ProductionClipReview._check_intent(intent)
    required = run['frozen']['scenes'][index]['spatial_review']
    require(row['id'] == state['preview_id'] and row['run_id'] == run_id and row['owner'] == owner
        and row['project_id'] == run['project_id'] and row['project_revision'] == expected_revision
        and row['index'] == index and row['scene_id'] == item['scene_id'] and row['version_id'] == version
        and row['versions'] == [t['module_version_id'] for t in run['items'][:index+1]]
        and row['original_film_sha256'] == run['film_sha256'] and row.get('stop_proven') is True
        and row['status'] == 'completed' and progress.get('state') == 'completed' and not progress.get('comparison')
        and bool(row.get('context_review')) == bool(row.get('original_spatial_followup')) == bool(prior)
        and not any(row.get(k) for k in ('cancel_requested', 'error', 'baseline_id', 'previous_reference_review',
            'expanded_context_review', 'review_recovery', 'strength_review', 'coverage_review'))
        and intent['owner'] == owner and intent['project_id'] == run['project_id'] and not intent['baseline']
        and intent['operation_id'] in (row['id'], row['id'] + '-retry')
        and intent['clip'] == clip and clip['run_id'] == run_id and clip['version_id'] == row['id']
        and clip['source_sha256'] == row['snapshot_sha256'] and clip['sha256'] == sha256(saved[1]).hexdigest()
        and _verified_clip(intent, progress['clip']) and required == row.get('required_visual_checks')
        and _spatial_review(row, required) == state['spatial_review'], ERROR, 409)
    if scope.get('requires_selection'):
        require(row.get('review_stage') == 'professional' and row.get('independent_report') == state.get('independent_report')
            and (row.get('independent_report') or {}).get('source_sha256') == clip['sha256'], ERROR, 409)
    if binding := preview_binding(run, index):
        assessment, _ = assess_preview(binding, row)
        require(binding == row.get('staged_review_binding') and assessment == state.get('staged_review')
            and assessment['action'] in ('continue', 'observe_remaining_beats'), ERROR, 409)
    if coverage is not None:
        from .production_coverage_review import prepare
        plan = prepare(row, saved[1], coverage)
    elif reference_shot_id is not None:
        from .production_reference_review import prepare
        plan = prepare(db, run, row, saved[1], reference_shot_id, contact_window=contact_window)
    else:
        plan = original_plan(row, contact_frames=contact_frames)
    missing = {c['id'] for c in state['spatial_review']['checks'] if c['status'] == 'insufficient_evidence'}
    require(plan and set(plan['required_frames']) == missing, ERROR, 409)
    _no_orphans(db, run)
    summary = dict(run_id=run_id, index=index, preview_id=row['id'], version_id=version,
        expected_revision=expected_revision, clip_sha256=clip['sha256'], review_sha256=digest(progress),
        previous_review_id=progress['clip']['review_id'], evaluation_skill_sha256=intent['evaluation_skill_binding']['sha256'],
        frame_indices=plan['frame_indices'], checks=sorted(missing), plan_sha256=digest(plan),
        prefix_sha256=digest(_prefix(runs, db, run, index + 1)), recordings_sha256=digest(_recordings(runs, db, run)))
    if contact_frames is not None:
        summary['contact_frames'] = plan['contact_frames']
    if reference_shot_id is not None:
        summary.update(reference_shot_id=reference_shot_id, reference_clip=plan['reference']['clip'],
                       comparison_media_sha256=plan['media_sha256'])
        if contact_window is not None:
            summary.update(contact_window=contact_window)
    if coverage is not None:
        from .production_coverage_review import previous
        summary.update(previous(row, plan, prior[0], summary, state['spatial_review']))
    elif prior:
        from .production_reference_review import story_recovery
        summary.update(story_recovery(row, plan, prior[0], summary, state['spatial_review']))
    return dict(run=run, row=row, state=state, plan=plan, summary=summary)


def preflight(runs, owner, run_id, expected_revision, *, reference_shot_id=None, contact_window=None,
              contact_frames=None, coverage=None):
    path = Path(runs.store.path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        result = _inspect(runs, db, owner, run_id, expected_revision, reference_shot_id=reference_shot_id,
                          contact_window=contact_window, contact_frames=contact_frames, coverage=coverage)
    return dict(result['summary'], eligible=True, submissions=0, new_context_reviews=1,
                new_recordings=0, new_shot_previews=0, new_correction_modules=0)


def resume(runs, owner, run_id, expected_revision, idem, *, reference_shot_id=None, contact_window=None,
           contact_frames=None, coverage=None):
    require(type(idem) is str and 1 <= len(idem) <= 128, ERROR, 409)
    with runs.store.lock, runs.store.transaction() as db:
        result = _inspect(runs, db, owner, run_id, expected_revision, idem, reference_shot_id,
                          contact_window, contact_frames, coverage)
        if 'replay' in result:
            return result['replay']
        row, state, run = result['row'], result['state'], result['run']
        now = time.time()
        if coverage is not None:
            from .production_coverage_review import freeze
            extra = freeze(row, result['plan'], now + REVIEW_SECONDS)
        elif reference_shot_id is not None:
            from .production_reference_review import freeze
            extra = freeze(row, result['plan'], now + REVIEW_SECONDS, story=True)
            if result['summary'].get('previous_context_sha256'):
                row['previous_reference_review'] = row['context_review']
        else:
            extra = _freeze_context(row, result['plan'], now + REVIEW_SECONDS)
        receipt = dict(result['summary'], schema='video.original-spatial-followup.v1', request_id=idem,
            created_at=now, intent_sha256=extra['intent']['sha256'], previous_spatial_review=state['spatial_review'])
        receipt['sha256'] = digest(receipt)
        run.setdefault(HISTORY, []).append(receipt)
        row.update(status='reviewing', stop_proven=False, deadline_at=now + REVIEW_SECONDS)
        if coverage is not None:
            row.update(coverage_review=extra, coverage_receipt_sha256=receipt['sha256'])
        else:
            row.update(context_review=extra, original_spatial_followup=receipt['sha256'])
        runs.shot_previews._save(db, row)
        state.update(status='reviewing')
        run.update(status='queued', error=None, finished_at=None)
        runs._write(db, run)
        return receipt
