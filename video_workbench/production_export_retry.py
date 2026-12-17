"""One same-run export continuation over complete, immutable narrated inputs.

This journal grants no authoring or speech work. The stopped original render
and its snapshot remain immutable; one replacement key survives lost responses.
"""
from copy import deepcopy
import json
import math
import time
from uuid import uuid4

from agent_service.contracts import digest

SCHEMA = 'video.production-export-retry.v1'
ERROR = 'production_run_export_retry_invalid'
STOPPED_FAILURES = frozenset({'failed', 'needs_input', 'cancelled', 'timed_out'})


def require(value, code=ERROR):
    from .production_run_store import require as checked
    checked(value, code, 409)


def validate_request(request):
    from .hyperframes_film_limits import STREAM_MODE
    require(type(request) is dict and set(request) == {
        'expected_revision', 'timeout_seconds', 'execution_mode'}, 'invalid_production_export_retry_request')
    require(type(request['expected_revision']) is int and request['expected_revision'] >= 1
        and type(request['timeout_seconds']) is int and 1 <= request['timeout_seconds'] <= 3600
        and request['execution_mode'] == STREAM_MODE, 'invalid_production_export_retry_request')


def receipt(run):
    """Validate the local, immutable allowance without probing remote admission."""
    values = run.get('export_retries', [])
    require(type(values) is list and len(values) <= 1)
    if not values:
        return None
    value = values[0]
    require(type(value) is dict and value.get('schema') == SCHEMA
        and value.get('sha256') == digest({k: v for k, v in value.items() if k != 'sha256'}))
    validate_request(value['request'])
    require(value['run_id'] == run['id'] and value['owner'] == run['owner']
        and value['project_id'] == run['project_id']
        and value['binding_sha256'] == run['binding_sha256'] == digest(run['frozen'])
        and value['film_sha256'] == run['film_sha256'] == digest(run['film'])
        and value['module_targets_sha256'] == digest(run['module_targets'])
        and value['items_sha256'] == digest(run['items'])
        and value['library_binding'] == run.get('library_binding')
        and value['request_sha256'] == digest(value['request'])
        and type(value.get('source_run')) is dict
        and digest(value['source_run']) == value['source_run_sha256']
        and value['source_run'].get('id') == run['id']
        and value['source_run'].get('owner') == run['owner']
        and value['source_run'].get('project_id') == run['project_id']
        and not value['source_run'].get('export_retries')
        and value['source_run']['intents']['draft'] == value['previous_intent']
        and value['work_budget'] == dict(new_recordings=0, new_scene_modules=0,
            reused_recordings=len(run['items']), reused_scene_modules=len(run['items']), whole_film_renders=1)
        and value['previous_intent']['phase'] == 'draft'
        and value['previous_intent'].get('index') is None
        and value['previous_intent'].get('active') is False
        and value['source_configuration']['sha256'] == run['film_creation_configuration']['configuration_sha256'])
    for name in ('source_configuration', 'target_configuration'):
        configuration = value[name]
        require(type(configuration) is dict
            and configuration.get('sha256') == digest({k: v for k, v in configuration.items() if k != 'sha256'}))
    intent = run['intents'].get('draft')
    require(type(intent) is dict and intent.get('phase') == 'draft' and intent.get('index') is None
        and intent.get('key') == value['replacement_intent_key']
        and intent['key'] != value['previous_intent']['key'])
    return value


def _render(db, run, intent):
    """Verify original request, configuration, bytes and terminal stop custody."""
    from .hyperframes_film_snapshot import decode_film_execution_snapshot
    require(type(intent) is dict and intent.get('phase') == 'draft'
        and intent.get('index') is None and intent.get('active') is False
        and type(intent.get('request')) is dict and set(intent['request']) == {'expected_revision'})
    row = db.execute('SELECT id,owner,project_id,idem,request_hash,document,snapshot '
        'FROM film_render_operations WHERE owner=? AND idem=?', (run['owner'], intent['key'])).fetchone()
    require(row is not None, 'production_run_export_retry_render_missing')
    child = json.loads(row[5]); request = child.get('request'); configuration = child.get('configuration')
    fields = {'expected_revision', 'film', 'film_sha256', 'module_version_ids', 'module_targets',
        'production_run_id', 'timeout_seconds', 'configuration_sha256'}
    require(type(request) is dict
        and fields <= set(request) <= fields | {'production_timeline_sha256'}
        and ('production_timeline_sha256' not in request
            or request['production_timeline_sha256'] == run.get('production_timeline_sha256'))
        and type(configuration) is dict
        and configuration.get('sha256') == child.get('configuration_sha256') == request['configuration_sha256']
        and digest({k: v for k, v in configuration.items() if k != 'sha256'}) == configuration['sha256']
        and configuration['sha256'] == run['film_creation_configuration']['configuration_sha256'])
    require(tuple(row[:4]) == (child.get('id'), run['owner'], run['project_id'], intent['key'])
        and row[4] == digest(dict(project_id=run['project_id'], request=request))
        and child.get('owner') == run['owner'] and child.get('project_id') == run['project_id']
        and child.get('kind') == 'render' and child.get('request_key') == intent['key']
        and child.get('request_sha256') == intent.get('request_sha256') == digest(request)
        and request['expected_revision'] == intent['request']['expected_revision']
        and request['production_run_id'] == run['id'] and request['film'] == run['film']
        and request['film_sha256'] == child.get('film_sha256') == run['film_sha256']
        and request['module_version_ids'] == [item['module_version_id'] for item in run['items']]
        and request['module_targets'] == run['module_targets'])
    require(child.get('status') in STOPPED_FAILURES and child.get('stop_proven') is True
        and not child.get('cancel_requested') and child.get('result') is None
        and all(type(child.get(k)) in {int, float} and math.isfinite(child[k]) and child[k] > 0
            for k in ('created_at', 'deadline_at', 'finished_at'))
        and child['deadline_at'] == child['created_at'] + request['timeout_seconds']
        and child['finished_at'] >= child['created_at'], 'production_run_export_retry_stop_unverified')
    snapshot = json.loads(row[6])
    files = decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=child['snapshot_sha256'],
        runtime_fingerprint=configuration['runtime_fingerprint'],
        trusted_host_sha256=configuration['trusted_host_sha256'], image=configuration['image'])
    require(snapshot['production_run_id'] == run['id'] and snapshot['project_id'] == run['project_id']
        and snapshot['film_sha256'] == run['film_sha256']
        and snapshot['project_revision'] == request['expected_revision']
        and snapshot['timeout_seconds'] == request['timeout_seconds']
        and snapshot['clock']['authority'] == 'recordings_with_explicit_silent_intervals'
        and snapshot['clock']['frame_count'] == round(run['film']['total_seconds'] * 24)
        and snapshot['recording_sha256'] == {
            f'recordings/{index:03d}.wav': item['audio_sha256'] for index, item in enumerate(run['items'])})
    return child, snapshot, files


def verify_previous_render(db, run, value):
    """Called by orphan checks: only this exact stopped old render is allowed."""
    child, snapshot, _ = _render(db, run, value['previous_intent'])
    require(child['id'] == value['previous_operation_id']
        and digest(child) == value['previous_operation_sha256']
        and child['snapshot_sha256'] == value['previous_snapshot_sha256'] == snapshot['sha256']
        and child['configuration'] == value['source_configuration'])
    return child


def _inputs(runs, db, run):
    from .production_recording_reuse import _recordings, _prefix, _recording_plan
    require(run.get('renderer_mode') == 'hyperframes-film' and run.get('audio_mode', 'narration') == 'narration'
        and not any(k in run for k in ('module_reuse', 'audio_reuse', 'source_runtime_admission_receipt'))
        and digest(run['frozen']) == run['binding_sha256'] and digest(run['film']) == run['film_sha256']
        and run['module_targets'] == runs._module_targets(run['id'], len(run['items']))
        and all(item.get('module_status') == 'completed' and item.get('module_version_id')
            and item.get('audio_version_id') for item in run['items'])
        and set(run['intents']) == {'draft', *('audio:' + str(i) for i in range(len(run['items']))),
            *('module:' + str(i) for i in range(len(run['items'])))}
        and all(not intent.get('active') for name, intent in run['intents'].items() if name != 'draft'))
    return dict(recordings=_recordings(runs, db, run), modules=_prefix(runs, db, run, len(run['items'])),
        resource_plan_sha256=_recording_plan(run))


def inspect(runs, db, run, project):
    from .production_recording_reuse import _no_orphans, verify_before_admission
    require(run.get('status') == 'failed' and run.get('phase') == 'draft'
        and run.get('finished_at') is not None
        and not any(run.get(k) for k in ('draining', 'blocked_reason', 'cancel_requested')),
        'production_run_export_retry_unavailable')
    require(not run.get('export_retries'), 'production_run_export_retry_exhausted')
    require(runs._matches(run, project, db), 'production_run_inputs_changed')
    require(not any(k in run for k in ('sequence_intent', 'sequence_intent_sha256', 'sequence_intent_history'))
        and run.get('sequence_registration', {}).get('status', 'awaiting_draft') == 'awaiting_draft',
        'production_run_export_retry_unavailable')
    child, snapshot, _ = _render(db, run, run['intents'].get('draft'))
    require(child['id'] == run.get('draft_render_id')
        and run.get('render_snapshot_sha256') in (None, snapshot['sha256']))
    verify_before_admission(runs, db, run)
    _no_orphans(db, run)
    material = _inputs(runs, db, run)
    material.update(previous_operation=child, previous_snapshot=snapshot)
    return material


def verify(runs, db, run):
    value = receipt(run)
    if value is None:
        return None
    from .production_recording_reuse import _no_orphans
    project = runs.store._project(db, run['owner'], run['project_id'])
    require(project['revision'] == value['request']['expected_revision'] and runs._matches(run, project, db),
        'production_run_inputs_changed')
    material = _inputs(runs, db, run)
    require(all(material[k] == value[k] for k in ('recordings', 'modules', 'resource_plan_sha256')))
    verify_previous_render(db, run, value)
    _no_orphans(db, run)
    return value


def resume(runs, db, run, project, request, idem):
    validate_request(request)
    material = inspect(runs, db, run, project)
    for row in db.execute('SELECT document FROM production_runs WHERE project_id=? AND id<>?',
            (run['project_id'], run['id'])):
        require(not runs._unfinished(json.loads(row[0])), 'production_run_in_progress')
    runs._require_idle_project_children(db, run['project_id'])
    child = material['previous_operation']
    key = 'production-run:' + run['id'] + ':draft:retry:' + uuid4().hex
    target, runtime_receipt = authorize_execution(runs, db, run, request, child, key)
    value = dict(schema=SCHEMA, run_id=run['id'], owner=run['owner'], project_id=run['project_id'],
        request_id=idem, request=deepcopy(request), request_sha256=digest(request), created_at=time.time(),
        source_run=deepcopy(run), source_run_sha256=digest(run), binding_sha256=run['binding_sha256'], film_sha256=run['film_sha256'],
        items_sha256=digest(run['items']), module_targets_sha256=digest(run['module_targets']),
        library_binding=deepcopy(run.get('library_binding')), recordings=material['recordings'], modules=material['modules'],
        resource_plan_sha256=material['resource_plan_sha256'], previous_intent=deepcopy(run['intents']['draft']),
        previous_operation_id=child['id'], previous_operation_sha256=digest(child),
        previous_snapshot_sha256=child['snapshot_sha256'], source_configuration=deepcopy(child['configuration']),
        target_configuration=target, runtime_admission_receipt=runtime_receipt, replacement_intent_key=key,
        work_budget=dict(new_recordings=0, new_scene_modules=0, reused_recordings=len(run['items']),
            reused_scene_modules=len(run['items']), whole_film_renders=1))
    value['sha256'] = digest(value)
    run['export_retries'] = [value]
    run['intents']['draft'] = dict(phase='draft', index=None, key=key, request=None, active=False)
    run.update(status='queued', phase='draft', error=None, finished_at=None, draft_render_id=None)
    verify(runs, db, run)
    runs._write(db, run)
    return runs.public(run, current=True)


def source_document(run, value):
    """The stopped source is frozen separately from later journal progress."""
    original = value['source_run']
    require(digest(original) == value['source_run_sha256'] and original['id'] == run['id']
        and original['owner'] == run['owner'] and original['project_id'] == run['project_id'])
    return deepcopy(original)


def authorize_execution(runs, db, run, request, previous, export_intent_key):
    """The runtime bridge supplies exact admission; never infer it from a mode."""
    from .film_source_runtime_admission_recorded import make_receipt
    creation = runs._film_service()
    settings = getattr(creation, 'recorded_export', None)
    require(settings is not None and settings.enabled is True, 'film_recorded_export_not_configured')
    settings.revalidate()
    settings.validate_author_configuration(creation.configuration)
    require(previous['configuration'] == creation.configuration, 'production_run_export_configuration_changed')
    runtime_receipt = make_receipt(settings.policy, run, run['id'], settings.configuration,
        export_intent_key=export_intent_key)
    require(request['execution_mode'] == settings.configuration['capture_mode']
        and request['timeout_seconds'] <= runtime_receipt['max_timeout_seconds'])
    return deepcopy(settings.configuration), runtime_receipt


def validate_child_request(creation, db, owner, project_id, request, idem):
    """Recheck durable selection in start_render and immediately before dispatch.

    This uses the same local WAV/package validators as the run service, without
    constructing a run workflow, migrating a database, or contacting an author.
    """
    from .production_run_store import ProductionRunStore
    from .production_recording_reuse import _recordings, _prefix, _recording_plan, _no_orphans
    from .film_source_runtime_admission_recorded import (make_receipt, validate_packages,
        validate_source_run, validate_receipt)
    settings = getattr(creation, 'recorded_export', None)
    require(settings is not None and settings.enabled is True, 'film_recorded_export_not_configured')
    settings.revalidate()
    settings.validate_author_configuration(creation.configuration)
    run = ProductionRunStore._read(db, request['production_run_id'], owner)
    require(run['project_id'] == project_id, 'not_found')
    value = receipt(run)
    require(value is not None and value['replacement_intent_key'] == idem
        and value['target_configuration'] == settings.configuration)
    original = source_document(run, value)
    validate_source_run(settings.policy, original)
    runtime_receipt = make_receipt(settings.policy, original, run['id'], settings.configuration,
        export_intent_key=idem)
    validate_receipt(settings.policy, runtime_receipt, target_run_id=run['id'],
        target_configuration_sha256=settings.configuration['sha256'], film_sha256=run['film_sha256'],
        export_intent_key=idem)
    expected = dict(expected_revision=value['request']['expected_revision'], film=run['film'],
        film_sha256=run['film_sha256'], module_version_ids=[i['module_version_id'] for i in run['items']],
        module_targets=run['module_targets'], production_run_id=run['id'],
        timeout_seconds=value['request']['timeout_seconds'], execution_mode=value['request']['execution_mode'],
        configuration_sha256=settings.configuration['sha256'], source_runtime_admission_receipt=runtime_receipt)
    if run.get('production_timeline_sha256') and 'production_timeline_sha256' in request:
        expected['production_timeline_sha256'] = run['production_timeline_sha256']
    if 'word_keywords' in run:
        expected['word_keywords'] = run['word_keywords']
    require(request == expected and value['runtime_admission_receipt'] == runtime_receipt
        and run['intents']['draft'].get('request_sha256') == digest(request)
        and run['intents']['draft'].get('request') == {'expected_revision': request['expected_revision']}
        and creation.store._project(db, owner, project_id)['revision'] == request['expected_revision'])
    require(_recordings(ProductionRunStore, db, run) == value['recordings']
        and _prefix(ProductionRunStore, db, run, len(run['items']), creation=creation) == value['modules']
        and _recording_plan(run) == value['resource_plan_sha256'])
    verify_previous_render(db, run, value)
    _no_orphans(db, run)
    packages = [creation.module_reuse_material(db, owner, item['module_version_id'])['package']
        for item in run['items']]
    validate_packages(settings.policy, runtime_receipt, packages, film=run['film'],
        module_targets=run['module_targets'], target_run_id=run['id'],
        target_configuration_sha256=settings.configuration['sha256'])
    return settings
