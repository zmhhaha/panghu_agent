"""Explicit recovery of a stopped, undelivered correction of a recorded shot."""
import hashlib
import json
import time

from agent_service.contracts import ServiceError, digest
from agent_service.film_revision_evidence import validate_revision_evidence
from .recorded_preparation_retry import _recordings
from .production_creative_revision import POLICY_REVISION

ERROR = 'creative_revision_required_unresolved'
HISTORY = 'failed_correction_retries'
SCHEMA = 'video.failed-correction-retry.v1'


def require(condition, code='production_run_correction_retry_unavailable'):
    if not condition:
        raise ServiceError(code, 409)


def correction_key(state, preview_id):
    if state.get('directed_redraw_sha256'):
        return state['directed_redraw_key']
    return state.get('correction_retry_key') or 'shot-preview:' + preview_id + ':correction'


def _history(run):
    records = run.get(HISTORY, [])
    for row in records:
        require(row['schema'] == SCHEMA and row['run_id'] == run['id']
                and row['sha256'] == digest({k: v for k, v in row.items() if k != 'sha256'}))
    return records


def replay(runs, db, run, expected_revision, idem):
    from .production_review_retry import history
    for row in [*_history(run), *history(run)]:
        if row['request_id'] == idem:
            require(row['expected_revision'] == expected_revision, 'idempotency_conflict')
            project = runs.store._project(db, run['owner'], run['project_id'])
            return runs.public(run, current=runs._matches(run, project, db))
    return None


def _evidence(db, run, index, state, child, *, base_version_id=None):
    item = run['items'][index]
    row = db.execute('SELECT document,video FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                     (state['preview_id'], run['owner'], run['id'])).fetchone()
    require(row and row[1])
    preview = json.loads(row[0])
    require(preview['id'] == state['preview_id'] and preview.get('status') == 'completed'
            and preview.get('creative_revision_policy') == POLICY_REVISION
            and preview['index'] == index and preview['scene_id'] == item['scene_id']
            and preview['project_id'] == run['project_id'] and preview['run_id'] == run['id']
            and preview['original_film_sha256'] == run['film_sha256']
            and preview['version_id'] == state['original_version_id']
            and preview['version_id'] == (item['module_version_id'] if base_version_id is None else base_version_id)
            and hashlib.sha256(row[1]).hexdigest() == preview['clip']['sha256'])
    manifest = child.get('revision_evidence')
    require(manifest and manifest.get('source') == dict(
        run_id=run['id'], scene_id=item['scene_id'], module_version_id=preview['version_id'],
        film_sha256=run['film_sha256'], preview_id=preview['id'], preview_sha256=preview['clip']['sha256'],
        preview_snapshot_sha256=preview['snapshot_sha256'],
        sampling_manifest_sha256=preview['review_progress']['clip']['sampling_manifest_sha256'],
        frame_window=preview['snapshot_manifest']['frame_window']))
    require([f['frame_id'] for f in manifest['frames']] == state['revision_evidence']['frame_ids'])
    files = {name: bytes(raw) for name, raw in db.execute(
        'SELECT file_name,data FROM film_module_revision_frames WHERE owner=? AND operation_id=?',
        (run['owner'], child['id']))}
    validate_revision_evidence(dict(manifest=manifest, files=files))


def inspect(runs, db, run, project, *, for_redraw=False, for_selection=False):
    require(run.get('status') == 'failed' and run.get('phase') == 'shot_preview'
            and run.get('error') == ERROR and run.get('finished_at') is not None
            and (run['frozen'].get('joint_plan') or {}).get('recording_adoption')
            and not any(run.get(k) for k in ('draining', 'blocked_reason', 'cancel_requested',
                'draft_render_id', 'workflow_checkpoint', 'module_reuse', 'audio_reuse')))
    require(runs._matches(run, project, db) and digest(run['frozen']) == run['binding_sha256']
            and digest(run['film']) == run['film_sha256'], 'production_run_inputs_changed')
    scope = run.get('production_scope') or {}
    allowed = scope.get('authorized_indices') or []
    failed = [(i, t) for i, t in enumerate(run['items'])
              if (t.get('shot_preview') or {}).get('status') == 'needs_input']
    require(len(failed) == 1 and not scope.get('paused') and not scope.get('awaiting_decision'))
    index, item = failed[0]
    state = item['shot_preview']
    review_only = bool(state.get('revised_preview_id'))
    require(index in allowed and item['scene_id'] not in scope.get('adopted', {})
            and index in run['shot_preview_indices'] and 'cut_placement' not in item
            and not item.get('overlay') and state.get('creative_revision_policy') == POLICY_REVISION
            and item['module_status'] == 'completed' and state.get('error') == ERROR
            and state.get('selected_version_id') is None and state.get('correction_operation_id')
            and state.get('revision_issues') and state.get('revision_evidence')
            and state.get('correction_revision') == project['revision']
            and not any(state.get(k) for k in ('revision_stop',
                'revision_history', 'repair', 'overlay', 'revised_environment_failure_preview_id')))
    owner, pid = run['owner'], run['project_id']
    runs._require_idle_project_children(db, pid)
    for (raw,) in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
                             (owner, pid, run['id'])):
        require(not runs._unfinished(json.loads(raw)), 'production_run_in_progress')
    key = correction_key(state, state['preview_id'])
    row = db.execute('SELECT document FROM film_module_operations WHERE id=? AND owner=? AND project_id=? AND idem=?',
                     (state['correction_operation_id'], owner, pid, key)).fetchone()
    require(row)
    child = json.loads(row[0])
    require(child['id'] == state['correction_operation_id'] and child['owner'] == owner
            and child['project_id'] == pid and child['scene_id'] == item['scene_id']
            and child['kind'] == 'module' and child['request_key'] == key
            and ((review_only and child.get('version_id') and child['status'] == 'completed')
                 or (not review_only and not child.get('version_id') and child['status'] == 'failed'
                     and child.get('error') == 'agent_failed'))
            and child.get('job_id') and child.get('submit_attempted') is True
            and child.get('stop_proven') is True and child.get('finished_at') is not None
            and not child.get('cancel_requested')
            and child['input_sha256'] == digest(child['document'])
            and not any(r['previous_operation_id'] == child['id'] for r in _history(run)))
    request = child['request']
    base = item['module_version_id']
    package = item['module_package_sha256']
    source_state = state
    if state.get('directed_redraw_sha256'):
        from .production_directed_redraw import receipt_for
        receipt = receipt_for(run, index, state)
        require(review_only and child['request_sha256'] == receipt['request_sha256']
                and (not for_redraw or 'paired_parent' not in receipt))
        base = receipt['prior_version_id']
        package = receipt['prior_package_sha256']
        source_state = dict(state, preview_id=receipt['prior_preview_id'], original_version_id=base)
    config = runs._film_service().configuration
    require(child['configuration'] == config and child['configuration_sha256'] ==
            request['configuration_sha256'] == run['film_creation_configuration']['configuration_sha256']
            == config['sha256'] == digest({k: v for k, v in config.items() if k != 'sha256'}))
    require(child['request_sha256'] == digest(request) and request['film'] == run['film']
            and request['current_scene_index'] == index and request['target'] == run['module_targets'][index]
            and request['expected_revision'] == project['revision']
            and request['film_sha256'] == run['film_sha256'] == child['film_sha256']
            and request.get('production_timeline_sha256') == run.get('production_timeline_sha256')
            and request['base_module_version_id'] == child['base_module_reference']['version_id'] == base
            and child['base_module_reference']['package_sha256'] == package)
    if source_state is state:
        _evidence(db, run, index, state, child)
    else:
        _evidence(db, run, index, source_state, child, base_version_id=base)
    recordings = _recordings(runs, db, run, project)
    prefix = [dict(scene_id=t['scene_id'], module_version_id=t['module_version_id'],
                   module_package_sha256=t['module_package_sha256']) for t in run['items'][:index+1]]
    material = dict(index=index, prefix=prefix, recordings=recordings, source_configuration=config,
                    target_configuration=config, intent=dict(key=key))
    if for_redraw or for_selection:
        require(review_only and not state.get('correction_retry_key'))
        if for_selection:
            require(state.get('directed_redraw_sha256'))
        return index, child, recordings
    if review_only:
        from .production_review_retry import inspect_review
        preview, plan, selection = inspect_review(db, run, index, child, recordings=recordings, prefix=prefix)
        context = plan if plan and 'required_frames' in plan else None
        material.update(review=preview, strength_plan=None if context else plan, context_plan=context,
                        selection=selection, failed_child=None)
    else:
        material['failed_child'] = child
    return material


def resume(runs, db, run, project, expected_revision, idem):
    material = inspect(runs, db, run, project)
    if 'review' in material:
        from .production_review_retry import resume_review
        return resume_review(runs, db, run, material, expected_revision, idem)
    index, child = material['index'], material['failed_child']
    state = run['items'][index]['shot_preview']
    new_key = 'shot-preview:' + state['preview_id'] + ':correction:retry:' + child['id']
    require(not db.execute('SELECT 1 FROM film_module_operations WHERE owner=? AND idem=?',
                           (run['owner'], new_key)).fetchone())
    receipt = dict(schema=SCHEMA, run_id=run['id'], index=index, request_id=idem, expected_revision=expected_revision,
                   previous_operation_id=child['id'], previous_job_id=child['job_id'], previous_key=child['request_key'],
                   previous_attempt_id=state.get('revision_attempt_id'), previous_input_sha256=child['input_sha256'],
                   previous_finished_at=run['finished_at'], new_key=new_key, resumed_at=time.time(),
                   previous_operation_sha256=digest(child), recordings_sha256=digest(material['recordings']),
                   prefix_sha256=digest(material['prefix']))
    receipt['sha256'] = digest(receipt)
    run.setdefault(HISTORY, []).append(receipt)
    if state.get('revision_attempt_id'):
        state['correction_retry_requires_budget'] = True
    for k in ('correction_operation_id', 'error', 'revision_attempt_id', 'revision_remaining', 'revision_stop'):
        state.pop(k, None)
    state.update(correction_retry_key=new_key, correction_retry_source_id=child['id'],
                 correction_retry_request_sha256=child['request_sha256'],
                 correction_retry_evidence_sha256=digest(child['revision_evidence']),
                 status='correction_queued', selected_version_id=None)
    run.update(status='queued', error=None, finished_at=None)
    runs._write(db, run)
    return runs.public(run, current=True)
