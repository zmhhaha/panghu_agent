"""Register an on-time Agent module that the film reconciler read after deadline."""
from contextlib import closing
import math
from pathlib import Path
import sqlite3
import time

from agent_service.contracts import ServiceError, digest

from .production_run_store import require as _require

SCHEMA = 'video.production-module-completion-recovery.v1'
ERROR = 'production_run_module_completion_unverified'


def require(value, code=ERROR):
    _require(value, code, 409)


def is_late_collection(run):
    return run.get('phase') == 'module' and run.get('error') == 'film_module_after_deadline'


def verify_event(native, page):
    cursor = native['event_cursor']
    require(type(cursor) is int and cursor > 0 and type(page) is dict
        and type(page.get('items')) is list and len(page['items']) == 1
        and page.get('next_cursor') == cursor and page.get('has_more') is False)
    event = page['items'][0]
    require(type(event) is dict and event.get('seq') == cursor and event.get('type') == 'job.completed'
        and event.get('payload') == {} and type(event.get('created_at')) in (int, float)
        and math.isfinite(event['created_at'])
        and native['stop_proof']['observed_at'] <= event['created_at'] < native['deadline_at'])
    return event


def verify_completion(child, result):
    from .film_creation_workflow import module_completion_evidence

    native = result['native']
    require(module_completion_evidence(child, native) == native)
    verify_event(native, dict(items=[result['event']], next_cursor=native['event_cursor'], has_more=False))


def _inspect(runs, db, run, project):
    from .production_recording_reuse import _verify_same_configuration_recording_ledger
    from .production_terminal_module_retry import inspect

    material = inspect(runs, db, run, project, late_collection=True)
    child = material['child']
    require(child['created_at'] < child['deadline_at'] <= child['finished_at'] <= run['finished_at'])
    _verify_same_configuration_recording_ledger(runs, run, material['resource_plan_sha256'],
        child['configuration'], child['configuration'])
    return material


def _collect(runs, material):
    from .creative_film_module_contract import validate_module_package

    child = material['child']
    service = runs._film_service()
    result = service.recover_module_completion(child['owner'], child['id'])
    verify_completion(child, result)
    package = validate_module_package(result['package'])
    require(package['input_document'] == child['document'] and package['input_sha256'] == child['input_sha256'])
    return result


def preflight(runs, owner, run_id):
    path = Path(runs.store.path).resolve(strict=True)

    def snapshot():
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            run = runs._read(db, run_id, owner)
            project = runs.store._project(db, owner, run['project_id'])
            return run, project, _inspect(runs, db, run, project)

    result = dict(schema='video.production-module-retry-preflight.v1', run_id=run_id,
        admission_readiness_checked=False, submissions=0, new_recordings=0, eligible=False)
    try:
        run, project, material = snapshot()
        result.update(project_id=run['project_id'], expected_revision=project['revision'], run_sha256=digest(run))
        collected = _collect(runs, material)
        require(snapshot() == (run, project, material), 'production_run_module_completion_changed')
        result.update(eligible=True, reason=None, recovery_schema=SCHEMA, prefix_count=material['index'],
            film_sha256=run['film_sha256'], binding_sha256=run['binding_sha256'],
            library_binding=run.get('library_binding'), recordings=material['recordings'], modules=material['prefix'],
            recovered_operation_id=material['child']['id'], native_completion=collected['native'],
            completion_event=collected['event'], recovered_package_sha256=digest(collected['package']),
            new_scene_modules=len(run['items']) - material['index'] - 1, whole_film_renders=1)
    except ServiceError as error:
        if error.status == 404 and 'project_id' not in result:
            raise
        result['reason'] = error.code
    return result


def resume(runs, owner, run_id, expected_revision, idem):
    from .creative_film_module_contract import predecessor_from_package

    def existing(run):
        receipts = run.get('module_completion_recoveries', []) + run.get('module_retries', [])
        for receipt in receipts:
            if receipt['request_id'] == idem:
                require(receipt['expected_revision'] == expected_revision, 'idempotency_conflict')
                return True
        return False

    with runs.store.transaction() as db:
        run = runs._read(db, run_id, owner)
        project = runs.store._project(db, owner, run['project_id'])
        if existing(run):
            return runs.public(run, current=runs._matches(run, project, db))
        runs.store._revision(project, expected_revision)
        material = _inspect(runs, db, run, project)
    collected = _collect(runs, material)

    with runs.store.transaction() as db:
        run = runs._read(db, run_id, owner)
        project = runs.store._project(db, owner, run['project_id'])
        if existing(run):
            return runs.public(run, current=runs._matches(run, project, db))
        runs.store._revision(project, expected_revision)
        require(_inspect(runs, db, run, project) == material, 'production_run_module_completion_changed')
        child, index, package = material['child'], material['index'], collected['package']
        service = runs._film_service()
        predecessor = None
        if index:
            prior_id = run['items'][index - 1]['module_version_id']
            prior = service.module_reuse_material(db, owner, prior_id)
            predecessor = predecessor_from_package(prior['package'])
        receipt = dict(schema=SCHEMA, request_id=idem, expected_revision=expected_revision,
            previous_run_sha256=material['run_sha256'], previous_run_finished_at=run['finished_at'],
            operation_id=child['id'], previous_operation_sha256=digest(child),
            previous_error=child['error'], previous_finished_at=child['finished_at'],
            film_deadline_at=child['deadline_at'], native_completion=collected['native'],
            completion_event=collected['event'], package_sha256=digest(package), created_at=time.time())
        options = {}
        if 'revision_model_delivery' in collected:
            options['revision_delivery'] = collected['revision_model_delivery']
        version = service.register_module_result(db, child, package,
            completion=dict(native=collected['native'], event=collected['event']), **options)
        runs._bind_module_result(run, index, child, package, predecessor)
        receipt['version_id'] = version['id']
        receipt['sha256'] = digest(receipt)
        run.setdefault('module_completion_recoveries', []).append(receipt)
        run.update(status='queued', error=None, finished_at=None)
        runs._write(db, run)
        return runs.public(run, current=True)
