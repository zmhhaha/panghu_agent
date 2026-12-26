"""Bounded manual retries for stopped invalid output or native model failures.

The failed child stays failed. Recordings, completed packages and creative
inputs are retained; a new child receives its own truthful consumer identity.
"""
from copy import deepcopy
import hashlib
import json
import re
import time
from uuid import uuid4

from agent_service.contracts import digest

SCHEMA = 'video.production-terminal-module-retry.v1'
ERROR = 'production_run_terminal_module_retry_unverified'
EXHAUSTED = 'production_run_module_retry_exhausted'
RENDERER_FONT = 'assets/NotoSansCJK-Regular.ttc'


def require(value, code=ERROR):
    from .production_run_store import require as checked
    checked(value, code, 409)


def core(document):
    from .creative_film_module_contract import validate_module_input
    validate_module_input(document)
    return {k: v for k, v in document.items() if k not in {'schema', 'skill_catalog'}}


def _check_usage(job, usage, requests):
    counters = ('input_tokens', 'output_tokens', 'total_tokens')
    if usage.get('completeness') == 'complete':
        require(all(r.get('usage_complete') is True for r in requests)
            and all(type(usage.get(k)) is int and usage[k] >= 0
                and all(type(r.get(k)) is int and r[k] >= 0 for r in requests)
                and usage[k] == sum(r[k] for r in requests) for k in counters)
            and usage['total_tokens'] == usage['input_tokens'] + usage['output_tokens'])
        return
    # An upstream stream can end in error before the final usage event. Keep
    # all supplied rows and null totals, never treat the missing call as free.
    require(job['error_code'] == 'model_error' and usage.get('completeness') == 'partial'
        and all(k in usage and usage[k] is None for k in counters)
        and usage.get('reported_cost') is None and usage.get('cost_status') == 'unknown'
        and len(usage['attempts']) == 1 and requests[-1].get('usage_complete') is False
        and all(requests[-1].get(k) is None for k in counters)
        and all(r.get('usage_complete') is True
            and all(type(r.get(k)) is int and r[k] >= 0 for k in counters)
            and r['total_tokens'] == r['input_tokens'] + r['output_tokens'] for r in requests[:-1])
        and all(r.get('state') == 'complete' and r.get('status') == 200
            and r.get('attempt_id') == job['attempt']['attempt_id'] and r.get('fence') == job['attempt']['fence']
            and r.get('execution_request_sha256') == job['stop_proof']['request_sha256']
            and all(type(r.get(k)) is str and re.fullmatch('[0-9a-f]{64}', r[k])
                    for k in ('body_sha256', 'response_sha256')) for r in requests))


def native_evidence(child, job, artifacts):
    from .film_creation_workflow import stopped_module_job
    from agent_service.profiles import video_animation_film_module as historical_role
    from agent_service.profiles import video_animation_film_module_mixed as mixed_role
    role = mixed_role if child['document'].get('schema') == 'video.animation-film-module-input.v2' else historical_role
    bundle_name = role.PROFILE.replace('.', '-') if role is mixed_role else 'animation-film-module'
    require(type(job) is dict and stopped_module_job(job, role.PROFILE, child['configuration'].get('profile_revision'))
        and job.get('job_id') == child.get('job_id')
        and job.get('business_ref') == 'video-film-module:' + child['id']
        and job.get('state') == 'failed' and job.get('error_code') in ('worker_output_invalid', 'model_error')
        and job.get('publication_authorized') is False and job.get('not_started') is False
        and job.get('artifact_manifest_sha256') is None and job.get('checkpoint_ref') is None
        and type(artifacts) is dict and set(artifacts) == {'items'} and artifacts['items'] == [])
    binding = job['pins'].get('execution_binding')
    require(type(binding) is dict and binding.get('profile') == job['pins']['profile']
        and binding.get('profile_revision') == job['pins']['profile_revision']
        and binding.get('bundle_name') == bundle_name
        and type(binding.get('bundle_revision')) is str
        and binding['bundle_revision'] in role.HISTORICAL_BUNDLES
        and role.HISTORICAL_BUNDLES[binding['bundle_revision']][1] == child['configuration'].get('bundle_manifest_sha256')
        and binding.get('sha256') == digest({k: v for k, v in binding.items() if k != 'sha256'}))
    usage = job.get('usage_evidence')
    require(type(usage) is dict and usage.get('authoritative') is True
        and usage.get('all_attempts') is True and usage.get('job_id') == job['job_id']
        and usage.get('state') == 'failed' and usage.get('stop_proven') is True
        and usage.get('attempt_id') == job['attempt']['attempt_id']
        and usage.get('fence') == job['attempt']['fence']
        and usage.get('execution_binding_sha256') == job['pins'].get('execution_binding', {}).get('sha256')
        and usage.get('sha256') == digest({k: v for k, v in usage.items() if k != 'sha256'}))
    attempts = usage.get('attempts')
    require(type(attempts) is list and attempts and all(type(r) is dict
        and r.get('state') in {'failed', 'cancelled', 'timed_out', 'quarantined'}
        and r.get('stop_proven') is True for r in attempts))
    requests = usage.get('requests')
    require(usage.get('attempt_count') == len(attempts) and type(requests) is list and requests
        and type(usage.get('request_count')) is int and usage['request_count'] == len(requests)
        and all(type(r) is dict for r in requests))
    _check_usage(job, usage, requests)
    current = [r for r in attempts if (r.get('attempt_id'), r.get('fence'))
        == (job['attempt']['attempt_id'], job['attempt']['fence'])]
    require(len(current) == 1 and current[0].get('execution_request_sha256') == job['stop_proof']['request_sha256']
        and current[0].get('stop_result_sha256') == job['stop_proof']['result_sha256'])
    result = dict(schema=SCHEMA, operation_id=child['id'], operation_sha256=digest(child),
        native_job=deepcopy(job), artifacts=deepcopy(artifacts))
    result['sha256'] = digest(result)
    return result


def checked_receipt(run, receipt):
    require(receipt.get('schema') == SCHEMA
        and receipt.get('sha256') == digest({k: v for k, v in receipt.items() if k != 'sha256'})
        and receipt.get('run_id') == run['id'] and receipt.get('owner') == run['owner']
        and receipt.get('project_id') == run['project_id']
        and receipt.get('film_sha256') == run['film_sha256']
        and receipt.get('binding_sha256') == run['binding_sha256']
        and receipt.get('library_binding') == run.get('library_binding')
        and receipt.get('configuration_sha256') == run['film_creation_configuration']['configuration_sha256'])


def verify_failed_child(db, run, receipt, child):
    checked_receipt(run, receipt)
    require(child.get('id') == receipt['previous_operation_id']
        and child.get('job_id') == receipt['previous_job_id']
        and digest(child) == receipt['previous_operation_sha256']
        and child.get('status') == 'failed' and child.get('error') == 'agent_failed'
        and child.get('stop_proven') is True and child.get('submit_attempted') is True
        and not child.get('cancel_requested') and child.get('version_id') is None
        and child.get('result') is None
        and child.get('input_sha256') == receipt['previous_input_sha256'] == digest(child['document'])
        and child.get('request_sha256') == receipt['previous_request_sha256'] == digest(child['request'])
        and digest(core(child['document'])) == receipt['previous_core_task_sha256']
        and db.execute('SELECT 1 FROM film_module_versions WHERE operation_id=?', (child['id'],)).fetchone() is None)
    history = [r for r in run.get('module_retries', ()) if r.get('schema') == SCHEMA
               and r.get('scene_id') == receipt['scene_id']]
    require(1 <= len(history) <= 2 and not history[0].get('parent_retry_sha256')
        and ':terminal-retry:' not in history[0]['previous_intent_key'])
    if len(history) == 2:
        parent, latest = history
        require(latest.get('parent_retry_sha256') == parent['sha256']
            and latest['previous_intent_key'] == parent['replacement_intent_key']
            and latest['native_failure']['native_job']['error_code'] == 'model_error'
            and latest['previous_operation_id'] != parent['previous_operation_id']
            and latest['previous_job_id'] != parent['previous_job_id']
            and all(latest[k] == parent[k] for k in ('prefix_count', 'previous_request_sha256',
                'recordings', 'prefix', 'resource_plan_sha256')))
    evidence = receipt['native_failure']
    require(evidence == native_evidence(child, evidence['native_job'], evidence['artifacts']))


def _retry_parent(db, run, index, child):
    """A second admission can only replace the exact first retry for this scene."""
    from .production_recording_reuse import SCHEMA as PREPARATION
    history = [r for r in run.get('module_retries', ()) if r.get('schema') != PREPARATION
               and r.get('scene_id') == child['scene_id']]
    if not history:
        require(':terminal-retry:' not in child['request_key'])
        return None
    require(len(history) == 1 and history[0].get('schema') == SCHEMA, EXHAUSTED)
    parent = history[0]
    require(parent['prefix_count'] == index and not parent.get('parent_retry_sha256')
        and parent['replacement_intent_key'] == child['request_key']
        and parent['previous_operation_id'] != child['id'] and parent['previous_job_id'] != child['job_id']
        and parent['previous_request_sha256'] == child['request_sha256'])
    require(parent['replacement_intent_key'].startswith(
        'production-run:' + run['id'] + ':module:' + str(index) + ':terminal-retry:'))
    guard_child(db, run['owner'], run['project_id'], child['scene_id'], child['request'], child['request_key'],
                document=child['document'], operation_id=child['id'])
    return parent


def inspect(runs, db, run, project, *, late_collection=False, original_review=False):
    from .production_module_reuse import _child
    from .production_recording_reuse import _recordings, _prefix, _no_orphans, _recording_plan, verify_before_admission
    error = 'film_module_after_deadline' if late_collection else 'agent_failed'
    child_status = 'timed_out' if late_collection else 'failed'
    require(run.get('status') == 'failed' and run.get('phase') == 'module'
        and run.get('error') == error and runs._uses_film(run)
        and run.get('audio_mode', 'narration') == 'narration'
        and not any(run.get(k) for k in ('draining', 'blocked_reason', 'cancel_requested', 'draft_render_id'))
        and not any(k in run for k in ('module_reuse', 'source_runtime_admission_receipt', 'resource_authoring'))
        and not any(run.get('prepared_resource_references', {}).values())
        and all(i['phase'] in {'audio', 'module'} and not i.get('active') for i in run['intents'].values()))
    require(runs._matches(run, project, db), 'production_run_inputs_changed')
    require(digest(run['frozen']) == run['binding_sha256'] and digest(run['film']) == run['film_sha256']
        and run['module_targets'] == runs._module_targets(run['id'], len(run['items'])))
    for row in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
            (run['owner'], run['project_id'], run['id'])):
        require(not runs._unfinished(json.loads(row[0])), 'production_run_in_progress')
    runs._require_idle_project_children(db, run['project_id'])
    verify_before_admission(runs, db, run)
    _no_orphans(db, run)
    index = next((i for i, item in enumerate(run['items']) if not item.get('module_version_id')), None)
    require(type(index) is int)
    if index and not original_review:
        previous = run['items'][index - 1].get('shot_preview') or {}
        if previous.get('original_review_retry'):
            require(previous.get('status') == 'completed' and not previous.get('error')
                and previous.get('selected_version_id') == run['items'][index - 1]['module_version_id'],
                'production_original_review_required')
    item = run['items'][index]; intent = run['intents'].get('module:' + str(index))
    require(type(intent) is dict and intent.get('index') == index
        and all(not later.get('module_operation_id') and not later.get('module_version_id')
            for later in run['items'][index + 1:]))
    child = _child(db, run, intent)
    require(child['id'] == item.get('module_operation_id') and child.get('status') == child_status
        and child.get('error') == error and child.get('submit_attempted') is True
        and child.get('job_id') and not child.get('cancel_requested') and child.get('version_id') is None
        and child.get('result') is None and child.get('finished_at') is not None
        and db.execute('SELECT 1 FROM film_module_versions WHERE operation_id=?', (child['id'],)).fetchone() is None)
    require(child['input_sha256'] == digest(child['document'])
        and child['request'] == runs._film_module_request(run, index, child['request']['expected_revision'])
        and child['configuration'] == runs._film_service().configuration
        and child['configuration_sha256'] == run['film_creation_configuration']['configuration_sha256'])
    task = core(child['document'])
    require(task['film_context']['film'] == run['film']
        and task['film_context']['film_sha256'] == run['film_sha256']
        and task['film_context']['current_scene_index'] == index
        and task['scene']['scene_id'] == item['scene_id'] and task['target'] == run['module_targets'][index])
    material = dict(index=index, child=child, run_sha256=digest(run), recordings=_recordings(runs, db, run),
        prefix=_prefix(runs, db, run, index), core_task_sha256=digest(task), resource_plan_sha256=_recording_plan(run))
    if not late_collection:
        parent = _retry_parent(db, run, index, child)
        if parent:
            require(all(parent[k] == material[k] for k in ('recordings', 'prefix', 'resource_plan_sha256')))
            material['parent_retry_sha256'] = parent['sha256']
    return material


def collect(runs, material):
    service = runs._film_service()
    method = getattr(service, 'module_retry_failure_evidence', None)
    require(callable(method), 'production_run_terminal_module_retry_native_unavailable')
    result = method(material['child']['owner'], material['child']['id'])
    require(type(result) is dict and type(result.get('native_job')) is dict and type(result.get('artifacts')) is dict)
    require(result == native_evidence(material['child'], result['native_job'], result['artifacts']))
    if material.get('parent_retry_sha256'):
        require(result['native_job']['error_code'] == 'model_error', EXHAUSTED)
    return result


def preflight(runs, owner, run_id):
    """Use two read-only snapshots around native GETs; never hold a write lock."""
    from contextlib import closing
    from pathlib import Path
    import sqlite3
    from agent_service.contracts import ServiceError
    path = Path(runs.store.path).resolve(strict=True)

    def snapshot():
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            run = runs._read(db, run_id, owner)
            project = runs.store._project(db, owner, run['project_id'])
            return run, project, inspect(runs, db, run, project)

    result = dict(schema='video.production-module-retry-preflight.v1', run_id=run_id,
        admission_readiness_checked=False, submissions=0, new_recordings=0, eligible=False)
    try:
        run, project, material = snapshot()
        result.update(project_id=run['project_id'], expected_revision=project['revision'], run_sha256=digest(run))
        evidence = collect(runs, material)
        again, current, checked = snapshot()
        require(again == run and current == project and checked == material,
            'production_run_terminal_module_retry_changed')
        result.update(eligible=True, reason=None, recovery_schema=SCHEMA, prefix_count=material['index'],
            film_sha256=run['film_sha256'], binding_sha256=run['binding_sha256'],
            library_binding=deepcopy(run.get('library_binding')), recordings=material['recordings'],
            modules=material['prefix'], native_failure=evidence,
            source_configuration_sha256=run['film_creation_configuration']['configuration_sha256'],
            target_configuration_sha256=run['film_creation_configuration']['configuration_sha256'],
            new_scene_modules=len(run['items']) - material['index'], whole_film_renders=1)
    except ServiceError as error:
        if error.status == 404:
            raise
        result['reason'] = error.code
    return result


def resume(runs, owner, run_id, expected_revision, idem):
    with runs.store.lock, runs.store.transaction() as db:
        run = runs._read(db, run_id, owner); project = runs.store._project(db, owner, run['project_id'])
        for old in run.get('module_retries', []):
            if old['request_id'] == idem:
                require(old['expected_revision'] == expected_revision, 'idempotency_conflict')
                return runs.public(run, current=runs._matches(run, project, db))
        runs.store._revision(project, expected_revision)
        material = inspect(runs, db, run, project)
    evidence = collect(runs, material)
    with runs.store.lock, runs.store.transaction() as db:
        run = runs._read(db, run_id, owner); project = runs.store._project(db, owner, run['project_id'])
        for old in run.get('module_retries', []):
            if old['request_id'] == idem:
                require(old['expected_revision'] == expected_revision, 'idempotency_conflict')
                return runs.public(run, current=runs._matches(run, project, db))
        runs.store._revision(project, expected_revision)
        require(inspect(runs, db, run, project) == material, 'production_run_terminal_module_retry_changed')
        index = material['index']; item = run['items'][index]; child = material['child']; name = 'module:' + str(index)
        key = 'production-run:' + run_id + ':' + name + ':terminal-retry:' + uuid4().hex
        receipt = dict(schema=SCHEMA, request_id=idem, expected_revision=expected_revision,
            run_id=run_id, owner=owner, project_id=run['project_id'], scene_id=item['scene_id'], prefix_count=index,
            binding_sha256=run['binding_sha256'], film_sha256=run['film_sha256'], library_binding=deepcopy(run.get('library_binding')),
            configuration_sha256=child['configuration_sha256'], previous_operation_id=child['id'], previous_job_id=child['job_id'],
            previous_operation_sha256=digest(child), previous_intent_key=run['intents'][name]['key'],
            previous_request_sha256=child['request_sha256'], previous_input_sha256=child['input_sha256'],
            previous_core_task_sha256=material['core_task_sha256'], recordings=material['recordings'], prefix=material['prefix'],
            resource_plan_sha256=material['resource_plan_sha256'],
            native_failure=evidence, replacement_intent_key=key, created_at=time.time(), stop_proven=True)
        if material.get('parent_retry_sha256'):
            receipt['parent_retry_sha256'] = material['parent_retry_sha256']
        receipt['sha256'] = digest(receipt)
        run.setdefault('module_retries', []).append(receipt)
        run['intents'][name] = dict(phase='module', index=index, key=key, request=None, active=False,
            previous_content_sha256=digest({k: v for k, v in child['request'].items() if k != 'expected_revision'}))
        item.update(status='queued', module_status='queued', module_operation_id=None, error=None)
        run.update(status='queued', error=None, finished_at=None)
        verify(runs, db, run)
        runs._write(db, run)
        return runs.public(run, current=True)


def verify(runs, db, run):
    from .production_recording_reuse import _recordings, _prefix, _no_orphans, _recording_plan
    for receipt in run.get('module_retries', []):
        if receipt.get('schema') != SCHEMA:
            continue
        checked_receipt(run, receipt)
        require(_recording_plan(run) == receipt['resource_plan_sha256']
            and _recordings(runs, db, run) == receipt['recordings']
            and _prefix(runs, db, run, receipt['prefix_count']) == receipt['prefix'])
        row = db.execute('SELECT document FROM film_module_operations WHERE id=? AND owner=?',
            (receipt['previous_operation_id'], run['owner'])).fetchone()
        require(row is not None); child = json.loads(row[0]); verify_failed_child(db, run, receipt, child)
        request = runs._film_module_request(run, receipt['prefix_count'], child['request']['expected_revision'])
        require(request == child['request'])
        require(runs._film_service().configuration == child['configuration'])
    _no_orphans(db, run)


def frozen_child(db, owner, project_id, scene_id, request, key):
    """Read a receipt-verified stopped parent; no creative bytes are replaced."""
    if ':terminal-retry:' not in key or not key.startswith('production-run:'):
        return
    run_id = key.split(':', 2)[1]
    row = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
        (run_id, owner, project_id)).fetchone()
    require(row is not None); run = json.loads(row[0])
    receipts = [r for r in run.get('module_retries', []) if r.get('replacement_intent_key') == key]
    require(len(receipts) == 1); receipt = receipts[0]; checked_receipt(run, receipt)
    row = db.execute('SELECT document FROM film_module_operations WHERE id=? AND owner=?',
        (receipt['previous_operation_id'], owner)).fetchone()
    require(row is not None); old = json.loads(row[0]); verify_failed_child(db, run, receipt, old)
    require(scene_id == receipt['scene_id'] and {k: v for k, v in request.items() if k != 'expected_revision'}
        == {k: v for k, v in old['request'].items() if k != 'expected_revision'})
    return old, receipt


def inherited_preview_sources(task, project_id, assets):
    """Resolve only already-pinned project cast entries for incidental use, e.g. prop lettering."""
    bounds = task['constraints']
    if ('online_characters' in bounds or 'art_direction' not in task
            or 'canvas' not in bounds.get('allowed_engines', ())):
        return task
    prefix = 'assets/art/project-cast-' + project_id + '/'
    sources = {}
    for name, sha in task['assets'].items():
        if not (name.startswith(prefix) and re.fullmatch(r'[a-zA-Z0-9_-]+/character[.]mjs', name[len(prefix):])):
            continue
        data = assets.get(name)
        require(type(data) is bytes and 0 < len(data) <= 128 * 1024 and hashlib.sha256(data).hexdigest() == sha)
        sources[name] = data.decode('utf-8')
    if not sources:
        return task
    require(len(sources) <= 8)
    return dict(task, constraints=dict(bounds, online_characters=dict(required=False, sources=sources)))


def preview_authoring_task(task):
    """Hide the renderer's font collection from Pi's optional asset choices.

    The isolated preview host cannot serve TTC files. Earlier modules may
    already name this asset, in which case their references must remain valid.
    """
    assets = task['assets']
    predecessor = (task.get('film_context') or {}).get('predecessor') or {}
    if RENDERER_FONT not in assets or any(RENDERER_FONT in (module or {}).get('assets', ())
            for module in (task.get('base_module'), predecessor.get('module'))):
        return task
    return dict(task, assets={name: value for name, value in assets.items() if name != RENDERER_FONT})


def _check_retry_core(candidate, project_id, previous_sha256, *, original_assets=None):
    if original_assets and RENDERER_FONT in original_assets and RENDERER_FONT not in candidate['assets']:
        # Reconstruct only the omitted digest from the verified parent. The
        # frozen core must still match, including every other asset and field.
        restored = dict(candidate, assets={**candidate['assets'], RENDERER_FONT: original_assets[RENDERER_FONT]})
        require(preview_authoring_task(restored) == candidate)
        candidate = restored
    if digest(candidate) == previous_sha256:
        return
    # Preserve the entire frozen commission. Only the byte representation of
    # an existing asset digest may be added, without requiring an actor.
    bounds = dict(candidate.get('constraints', {}))
    extra = bounds.pop('online_characters', None)
    prior = dict(candidate, constraints=bounds)
    require(digest(prior) == previous_sha256 and type(extra) is dict and type(extra.get('sources')) is dict)
    require(all(type(v) is str for v in extra['sources'].values()))
    raw = {k: v.encode('utf-8') for k, v in extra['sources'].items()}
    require(inherited_preview_sources(prior, project_id, raw) == candidate and extra.get('required') is False)


def guard_child(db, owner, project_id, scene_id, request, key, *, task=None, document=None, operation_id=None):
    """Check unchanged creative bytes before local child/consumer admission."""
    frozen = frozen_child(db, owner, project_id, scene_id, request, key)
    if frozen is None:
        return
    old, receipt = frozen
    candidate = task if task is not None else core(document)
    _check_retry_core(candidate, project_id, receipt['previous_core_task_sha256'],
                      original_assets=old['document'].get('assets'))
    if document is not None:
        before, after = old['document']['skill_catalog'], document['skill_catalog']
        # Optional preview bytes change the task checksum. Validate both
        # checksums against their own task before comparing catalog content.
        require(before['consumer_id'] == 'video-film-module:' + old['id']
            and after['consumer_id'] == 'video-film-module:' + operation_id
            and before['task_sha256'] == receipt['previous_core_task_sha256']
            and after['task_sha256'] == digest(candidate)
            and {k: v for k, v in before.items() if k not in {'consumer_id', 'sha256', 'task_sha256'}}
                == {k: v for k, v in after.items() if k not in {'consumer_id', 'sha256', 'task_sha256'}})
