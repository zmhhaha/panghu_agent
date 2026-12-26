"""Resume a stopped local terminal retry that failed its final input guard.

No second retry grant is issued. The operation remains bound to the original
receipt and must still pass the ordinary final guard before any submission.
"""
import json
import time

from agent_service.contracts import digest
from .film_creation_store import FilmCreationStore, PENDING_SCHEMA
from .film_production_config import FILM_AUTHOR_TIMEOUTS
from .production_recording_reuse import _bound_module_child, verify_before_admission
from .production_terminal_module_retry import ERROR, SCHEMA as TERMINAL, guard_child, require, verify

SCHEMA = 'video.terminal-dispatch-recovery.v1'
HISTORY = 'terminal_dispatch_recoveries'


def _history(run):
    records = run.get(HISTORY, [])
    for entry in records:
        require(entry.get('schema') == SCHEMA and entry.get('run_id') == run['id']
                and entry.get('sha256') == digest({k: v for k, v in entry.items() if k != 'sha256'}))
    return records


def replay(runs, db, run, expected_revision, idem):
    for entry in _history(run):
        if entry['request_id'] == idem:
            require(entry['expected_revision'] == expected_revision, 'idempotency_conflict')
            project = runs.store._project(db, run['owner'], run['project_id'])
            return runs.public(run, current=runs._matches(run, project, db))
    return None


def inspect(runs, db, run, project):
    require(run.get('status') == 'failed' and run.get('phase') == 'module'
            and run.get('error') == ERROR and run.get('finished_at') is not None
            and runs._uses_film(run) and not any(run.get(k) for k in (
                'draining', 'blocked_reason', 'cancel_requested', 'draft_render_id', 'workflow_checkpoint'))
            and all(not intent.get('active') for intent in run['intents'].values()))
    require(runs._matches(run, project, db) and digest(run['frozen']) == run['binding_sha256']
            and digest(run['film']) == run['film_sha256'], 'production_run_inputs_changed')
    for (raw,) in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
                             (run['owner'], run['project_id'], run['id'])):
        require(not runs._unfinished(json.loads(raw)), 'production_run_in_progress')
    runs._require_idle_project_children(db, run['project_id'])
    index = next((i for i, t in enumerate(run['items']) if not t.get('module_version_id')), None)
    require(index is not None)
    item = run['items'][index]
    scope = run.get('production_scope')
    if scope:
        require(index in scope['authorized_indices'] and not scope.get('paused')
                and not scope.get('awaiting_decision') and item['scene_id'] not in scope.get('adopted', {}))
    intent = run['intents'].get('module:' + str(index))
    require(intent and intent['phase'] == 'module' and intent['index'] == index and intent.get('active') is False
            and intent.get('request') == dict(expected_revision=project['revision'])
            and item.get('module_status') == item.get('status') == 'failed' and item.get('error') == ERROR
            and not item.get('shot_preview') and not item.get('module_input_sha256')
            and all(not t.get('module_operation_id') and not t.get('module_version_id')
                    for t in run['items'][index + 1:]))
    receipts = [r for r in run.get('module_retries', []) if r.get('schema') == TERMINAL
                and r.get('replacement_intent_key') == intent['key']]
    require(len(receipts) == 1)
    receipt = receipts[0]
    require(receipt['prefix_count'] == index and receipt['scene_id'] == item['scene_id']
            and receipt['expected_revision'] == project['revision']
            and intent['key'].startswith(f"production-run:{run['id']}:module:{index}:terminal-retry:")
            and not any(e['retry_sha256'] == receipt['sha256'] for e in _history(run)),
            'production_run_module_retry_exhausted')
    config = runs._film_service().configuration
    child = _bound_module_child(db, run, intent, config['sha256'])
    request = child['request']
    pending = child['document']
    require(child['id'] == item['module_operation_id'] and child.get('status') == 'failed'
            and child.get('error') == ERROR and child.get('submit_attempted') is False
            and child.get('stop_proven') is True and child.get('cancel_attempts') == 0
            and all(child.get(k) is None for k in ('input_ref', 'input_sha256', 'version_id', 'job_id', 'result'))
            and not child.get('resource_submit_attempted') and not child.get('resource_authoring')
            and child['configuration'] == config and child.get('library_binding') == run.get('library_binding')
            and type(pending) is dict and set(pending) == {'schema', 'core_task'} and pending['schema'] == PENDING_SCHEMA
            and type(pending['core_task']) is dict and child.get('finished_at') is not None
            and child['created_at'] <= child['finished_at'] <= run['finished_at']
            and child['finished_at'] < child['deadline_at'] <= child['created_at'] + FILM_AUTHOR_TIMEOUTS[config['profile_revision']]
            and not db.execute('SELECT 1 FROM film_module_versions WHERE operation_id=?', (child['id'],)).fetchone())
    require(request == runs._film_module_request(run, index, project['revision'])
            and intent.get('previous_content_sha256') == digest({k: v for k, v in request.items() if k != 'expected_revision'})
            and child['predecessor_version_id'] == request['predecessor_version_id'])
    verify_before_admission(runs, db, run)
    verify(runs, db, run)
    guard_child(db, run['owner'], run['project_id'], item['scene_id'], request, intent['key'],
                task=pending['core_task'])
    return dict(index=index, failed_child=child, receipt=receipt, prefix=receipt['prefix'],
                recordings=receipt['recordings'], source_configuration=config, target_configuration=config)


def resume(runs, db, run, project, expected_revision, idem):
    checked = inspect(runs, db, run, project)
    index, child = checked['index'], checked['failed_child']
    now = time.time()
    require(now >= run['finished_at'])
    # Preserve the unused part of this same attempt's authoring allowance.
    deadline = now + (child['deadline_at'] - child['finished_at'])
    receipt = dict(schema=SCHEMA, run_id=run['id'], request_id=idem, expected_revision=expected_revision,
                   index=index, operation_id=child['id'], retry_sha256=checked['receipt']['sha256'],
                   previous_operation_sha256=digest(child), previous_error=child['error'],
                   previous_deadline_at=child['deadline_at'], previous_finished_at=child['finished_at'],
                   previous_run_finished_at=run['finished_at'], resumed_at=now, deadline_at=deadline)
    receipt['sha256'] = digest(receipt)
    run.setdefault(HISTORY, []).append(receipt)
    child.update(status='queued', error=None, finished_at=None, stop_proven=False, deadline_at=deadline)
    FilmCreationStore._write(db, child)
    run['intents']['module:' + str(index)]['active'] = True
    run['items'][index].update(status='running', module_status='queued', error=None)
    run.update(status='running', error=None, finished_at=None)
    runs._write(db, run)
    return runs.public(run, current=True)
