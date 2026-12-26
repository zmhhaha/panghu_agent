"""Retry an unadmitted inherited shot of a recording-first, selected film.

The failed intent is already durable. Reopen it only after checking the original
request, the adopted media and the selected predecessor against their owners.
"""
from copy import deepcopy
import hashlib
import json
import time

from agent_service.contracts import ServiceError, digest
from .production_recording_reuse import (
    _no_orphans, _prefix, _recording_plan, _verify_same_configuration_recording_ledger,
)
from .recording_adoption import attach_adopted_recordings, verify_adopted_items


ERROR = 'animation_production_contract_invalid'
GIT_ERROR = 'production_workspace_git_failed'
ASSET_ERROR = 'film_appearance_reference_assets_changed'
MEDIA_ERROR = 'media_render_cancelled'
PREVIEW_ERRORS = frozenset({ASSET_ERROR, MEDIA_ERROR})
ERRORS = frozenset({ERROR, GIT_ERROR}) | PREVIEW_ERRORS
PREVIEW_HISTORY = 'cancelled_preview_retries'
SCHEMA = 'video.recorded-preparation-retry.v1'
HISTORY = 'recorded_preparation_retries'


def require(value, code='production_run_recorded_preparation_unavailable'):
    if not value:
        raise ServiceError(code, 409)


def _history(run):
    seen = set()
    for receipt in run.get(HISTORY, []):
        require(receipt.get('schema') == SCHEMA and receipt.get('run_id') == run['id']
                and receipt.get('previous_error') in ERRORS and receipt.get('failed_before_local_admission') is True
                and receipt.get('request_id') not in seen
                and receipt.get('sha256') == digest({k: v for k, v in receipt.items() if k != 'sha256'}))
        seen.add(receipt['request_id'])
    return run.get(HISTORY, [])


def replay(runs, db, run, expected_revision, idem):
    for receipt in [*_history(run), *_preview_history(run)]:
        if receipt['request_id'] == idem:
            require(receipt['expected_revision'] == expected_revision, 'idempotency_conflict')
            project = runs.store._project(db, run['owner'], run['project_id'])
            return runs.public(run, current=runs._matches(run, project, db))
    return None


def _preview_history(run):
    for entry in run.get(PREVIEW_HISTORY, []):
        require(entry['run_id'] == run['id'] and entry['previous_error'] in PREVIEW_ERRORS
                and entry['sha256'] == digest({k: v for k, v in entry.items() if k != 'sha256'}))
        yield entry


def _cancelled_preview(db, run, index, project):
    from .staged_preview_evidence import preview_binding
    item = run['items'][index]
    state = item.get('shot_preview') or {}
    version = item['module_version_id']
    legacy = run['error'] == ASSET_ERROR
    require(index in run['shot_preview_indices'] and item.get('module_status') == 'completed'
            and state.get('error') == MEDIA_ERROR and not state.get('preview_media_ready')
            and state.get('original_version_id') == version and not state.get('revised_preview_id')
            and not state.get('correction_operation_id') and not state.get('revision_attempt_id')
            and state.get('status') == ('failed' if legacy else 'needs_input')
            and state.get('selected_version_id') == (version if legacy else None)
            and state.get('preview_id') and not any(r['preview_id'] == state['preview_id']
                for r in _preview_history(run)))
    row = db.execute('SELECT document,video FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                     (state['preview_id'], run['owner'], run['id'])).fetchone()
    require(row and row[1] is None)
    preview = json.loads(row[0])
    require(preview.get('id') == state['preview_id'] and preview.get('status') == 'failed'
            and preview.get('error') == MEDIA_ERROR and preview.get('stop_proven') is True
            and not any(preview.get(k) for k in ('clip', 'review_intent', 'review_progress', 'baseline_id',
                                                  'cancel_requested', 'independent_report'))
            and preview.get('review_stage') == 'independent' and preview.get('index') == index
            and preview.get('owner') == run['owner'] and preview.get('project_id') == project['id']
            and preview.get('run_id') == run['id'] and preview.get('scene_id') == item['scene_id']
            and preview.get('project_revision') == project['revision']
            and preview.get('original_film_sha256') == run['film_sha256']
            and preview.get('version_id') == version
            and preview.get('versions') == [i['module_version_id'] for i in run['items'][:index+1]]
            and preview.get('staged_review_binding') == preview_binding(run, index))
    return preview


def _resume_preview(runs, db, run, material, expected_revision, idem):
    preview = material['failed_preview']
    index = preview['index']
    item = run['items'][index]
    # Neither operation nor version exists for the following shot. Retire its
    # unsubmitted intent before allowing a new selection to change its predecessor.
    if material['intent'] is not None:
        run['intents'].pop(f'module:{index+1}')
        run['items'][index+1].pop('creative_inheritance_context', None)
    item['preview_generation'] = item.get('preview_generation', 0) + 1
    receipt = dict(schema='video.cancelled-preview-retry.v1', request_id=idem, expected_revision=expected_revision,
        run_id=run['id'], index=index, scene_id=item['scene_id'], preview_id=preview['id'],
        version_id=preview['version_id'], preview_sha256=digest(preview), generation=item['preview_generation'],
        previous_state=item.pop('shot_preview'), retired_intent=material['intent'],
        previous_error=run['error'], previous_finished_at=run['finished_at'], resumed_at=time.time(),
        prefix_sha256=digest(material['prefix']), recordings_sha256=digest(material['recordings']))
    receipt['sha256'] = digest(receipt)
    run.setdefault(PREVIEW_HISTORY, []).append(receipt)
    run.update(status='queued', phase='shot_preview', error=None, finished_at=None)
    runs._write(db, run)
    return runs.public(run, current=True)


def verify_replacement(db, run, index, request):
    """Do not admit a downstream request until a fresh, selected preview exists."""
    retries = [r for r in _preview_history(run) if r['index'] == index-1]
    if not retries:
        return
    latest = retries[-1]
    item = run['items'][index-1]
    state = item.get('shot_preview') or {}
    version = item['module_version_id']
    revised = version != latest['version_id']
    preview_id = state.get('revised_preview_id' if revised else 'preview_id')
    require(preview_id and state.get('preview_id') not in {r['preview_id'] for r in retries}
            and item.get('preview_generation') == latest['generation']
            and state.get('status') == 'completed' and not state.get('error')
            and state.get('original_version_id') == latest['version_id']
            and request.get('predecessor_version_id') == state.get('selected_version_id') == version
            and (not revised or (state.get('quality_comparison') or {}).get('improved') is True),
            'production_run_replacement_preview_required')
    row = db.execute('SELECT document,video FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                     (preview_id, run['owner'], run['id'])).fetchone()
    require(row and row[1])
    preview = json.loads(row[0])
    require(preview.get('id') == preview_id and preview.get('version_id') == version
            and preview.get('index') == index-1 and preview.get('scene_id') == item['scene_id']
            and preview.get('original_film_sha256') == run['film_sha256']
            and preview.get('status') == 'completed' and preview.get('stop_proven') is True
            and preview.get('independent_report') and preview.get('review_stage') == 'professional'
            and (preview.get('review_progress') or {}).get('state') == 'completed'
            and (preview.get('clip') or {}).get('sha256') == hashlib.sha256(row[1]).hexdigest(),
            'production_run_replacement_preview_required')


def _reviewed_in_batch(db, run, previous, current, *, allow_observed=False):
    """A reviewed predecessor in the current open batch is not an adoption."""
    from .staged_preview_evidence import assess_preview, preview_binding
    scope = run['production_scope']
    batches = scope.get('batches') or []
    require(batches and batches[-1].get('state') == 'serving'
            and previous in batches[-1]['indices'] and current in batches[-1]['indices']
            and [i for b in batches for i in b['indices']] == scope['authorized_indices'])
    item = run['items'][previous]
    state = item['shot_preview']
    binding = preview_binding(run, previous)
    preview_id = (state.get('revised_preview_id') if state.get('original_version_id', item['module_version_id']) != item['module_version_id']
                  else state.get('preview_id'))
    require(binding and preview_id)
    row = db.execute('SELECT document,video FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                     (preview_id, run['owner'], run['id'])).fetchone()
    require(row and row[1])
    preview = json.loads(row[0])
    require(preview.get('id') == preview_id and preview.get('status') == 'completed'
            and preview.get('stop_proven') is True and preview.get('index') == previous
            and preview.get('scene_id') == item['scene_id'] and preview.get('version_id') == item['module_version_id']
            and preview.get('staged_review_binding') == binding
            and (preview.get('clip') or {}).get('sha256') == hashlib.sha256(row[1]).hexdigest())
    assessment, evidence = assess_preview(binding, preview)
    require(assessment == state.get('staged_review'))
    if allow_observed and assessment.get('action') == 'observe_remaining_beats':
        # Preserve an incomplete staged assessment as-is. Its completed
        # professional review and selected media remain required.
        require(assessment.get('status') == 'insufficient_evidence' and preview.get('independent_report')
                and (preview.get('review_progress') or {}).get('state') == 'completed')
    else:
        require(evidence and assessment.get('status') == 'passed' and assessment.get('action') == 'continue')


def _recordings(runs, db, run, project):
    verify_adopted_items(run)
    # Rebinding a copy verifies the original WAV, alignment, operation and active
    # timeline without replacing any approved clock or recording in the journal.
    check = deepcopy(run)
    attach_adopted_recordings(db, project, check)
    check.update(film=None, film_sha256=None)
    runs._freeze_film(check)
    require(all(check.get(name) == run.get(name) for name in (
        'items', 'film', 'film_sha256', 'production_timeline', 'production_timeline_sha256',
        'staged_narration')), 'production_run_recorded_clock_changed')
    receipt = run['frozen']['joint_plan']['recording_adoption']
    return [{k: row[k] for k in ('scene_id', 'audio_version_id', 'audio_sha256', 'audio_seconds',
                                 'alignment_sha256', 'operation_sha256')} for row in receipt['recordings']]


def inspect(runs, db, run, project):
    rerender = run.get('error') in PREVIEW_ERRORS
    stopped_before_intent = run.get('error') == MEDIA_ERROR
    require(run.get('status') == 'failed' and run.get('phase') == ('shot_preview' if stopped_before_intent else 'module')
            and run.get('error') in ERRORS and run.get('finished_at') is not None
            and runs._uses_film(run) and run.get('creative_inheritance') is True
            and (run['frozen'].get('joint_plan') or {}).get('recording_adoption')
            and not any(run.get(k) for k in ('draining', 'blocked_reason', 'cancel_requested',
                'draft_render_id', 'workflow_checkpoint', 'module_reuse', 'audio_reuse')))
    require(runs._matches(run, project, db) and digest(run['frozen']) == run['binding_sha256']
            and digest(run['film']) == run['film_sha256'], 'production_run_inputs_changed')
    items = run['items']
    index = next((i for i, item in enumerate(items) if not item.get('module_version_id')), len(items))
    scope = run.get('production_scope') or {}
    allowed = scope.get('authorized_indices') or []
    require(index and scope.get('requires_selection') is True and not scope.get('paused')
            and not scope.get('awaiting_decision') and not scope.get('blockers')
            and (index < len(allowed) or stopped_before_intent and index == len(allowed))
            and len(allowed) <= len(items) and allowed == list(range(len(allowed)))
            and run['module_targets'] == runs._module_targets(run['id'], len(items)))
    prior = [row for row in _history(run) if row['index'] == index]
    if prior:
        # Each recovery must follow a distinct failed dispatch of the same intent.
        require(run['error'] == GIT_ERROR and run['finished_at'] >= prior[-1]['resumed_at'],
                'production_run_module_retry_exhausted')
    require(set(run['intents']) == {f'module:{i}' for i in range(index + int(not stopped_before_intent))}
            and all(i.get('active') is False for i in run['intents'].values()))
    intent = run['intents'].get(f'module:{index}')
    if intent is not None:
        require(intent.get('phase') == 'module' and intent.get('index') == index
                and intent.get('key') == f"production-run:{run['id']}:module:{index}"
                and intent.get('request') == {'expected_revision': project['revision']}
                and items[index].get('creative_inheritance_context'))
    require(all(item.get('module_status') == 'queued' and not item.get('module_operation_id')
                    and not item.get('module_version_id') and not item.get('shot_preview')
                    for item in items[index:]))
    owner, pid = run['owner'], run['project_id']
    for (raw,) in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
                             (owner, pid, run['id'])):
        require(not runs._unfinished(json.loads(raw)), 'production_run_in_progress')
    runs._require_idle_project_children(db, pid)
    require(intent is None or db.execute('SELECT 1 FROM film_module_operations WHERE owner=? AND idem=?',
                       (owner, intent['key'])).fetchone() is None,
            'production_run_module_preparation_admission_exists')
    _no_orphans(db, run)
    if intent is not None:
        request = runs._film_module_request(run, index, project['revision'])
        require(digest(request) == intent.get('request_sha256'), 'production_run_film_request_changed')
    adopted = scope.get('adopted') or {}
    reviewed = index - int(rerender)
    require(not runs._scope_preview_blockers(run, range(reviewed))
            and set(adopted) <= {item['scene_id'] for item in items[:reviewed]})
    for previous, item in enumerate(items[:reviewed]):
        require(item.get('module_status') == 'completed')
        if item['scene_id'] not in adopted:
            _reviewed_in_batch(db, run, previous, reviewed, allow_observed=rerender)
        else:
            chosen = adopted[item['scene_id']]
            require(all(chosen.get(key) == item[key] for key in
                    ('module_version_id', 'module_sha256', 'module_package_sha256')))
    config = runs._film_service().configuration
    require(config['sha256'] == run['film_creation_configuration']['configuration_sha256']
            == digest({k: v for k, v in config.items() if k != 'sha256'}),
            'production_run_module_preparation_configuration_changed')
    recordings = _recordings(runs, db, run, project)
    _verify_same_configuration_recording_ledger(runs, run, _recording_plan(run), config, config)
    prefix = _prefix(runs, db, run, index, config)
    for row in prior:
        require(row['original_key'] == intent['key'] and row['request_sha256'] == intent['request_sha256']
                and row['scene_id'] == items[index]['scene_id'] and row['expected_revision'] == project['revision']
                and row['configuration_sha256'] == config['sha256'] and row['prefix_sha256'] == digest(prefix)
                and row['recordings_sha256'] == digest(recordings))
    material = dict(index=index, recordings=recordings, prefix=prefix, source_configuration=config,
                    target_configuration=config, failed_child=None, intent=intent)
    if rerender:
        material['failed_preview'] = _cancelled_preview(db, run, reviewed, project)
    return material


def resume(runs, db, run, project, expected_revision, idem):
    material = inspect(runs, db, run, project)
    index, intent = material['index'], material['intent']
    if material.get('failed_preview'):
        return _resume_preview(runs, db, run, material, expected_revision, idem)
    receipt = dict(schema=SCHEMA, request_id=idem, expected_revision=expected_revision,
                   run_id=run['id'], index=index, scene_id=run['items'][index]['scene_id'],
                   original_key=intent['key'], request_sha256=intent['request_sha256'],
                   prefix_sha256=digest(material['prefix']), recordings_sha256=digest(material['recordings']),
                   configuration_sha256=material['target_configuration']['sha256'],
                   previous_error=run['error'], previous_finished_at=run['finished_at'],
                   failed_before_local_admission=True, resumed_at=time.time())
    receipt['sha256'] = digest(receipt)
    run.setdefault(HISTORY, []).append(receipt)
    run.update(status='queued', error=None, finished_at=None)
    runs._write(db, run)
    return runs.public(run, current=True)
