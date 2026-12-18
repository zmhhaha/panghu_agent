"""Per-task attempts, failure isolation, parallel limits and run statistics."""
from copy import deepcopy
import json
import math
import re
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, digest


RUN_SCHEMA = 'video.production-task-run.v1'
STATUS_SCHEMA = 'video.production-task-run-status.v1'
CLAIM_SCHEMA = 'video.production-task-claim.v1'
ACTION_SCHEMA = 'video.production-task-action.v1'
DECISION_SCHEMA = 'video.production-task-decision.v1'
_TASK_ID = re.compile(r'[A-Za-z][A-Za-z0-9_.:-]{0,127}\Z')
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_IDEM = re.compile(r'[A-Za-z0-9_.:-]{8,128}\Z')


def require(value, code='production_task_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _text(value, maximum=200):
    require(type(value) is str and 0 < len(value) <= maximum)
    return value


def _checksum(value):
    require(type(value) is str and _SHA.fullmatch(value),
        'production_task_output_invalid')
    return value


def _cost(value):
    require(type(value) is int and 0 <= value <= 10 ** 15,
        'production_task_cost_invalid')
    return value


def _seconds(value):
    require(type(value) in (int, float) and math.isfinite(value)
        and 0 <= value <= 10 ** 9, 'production_task_wait_invalid')
    return float(value)


def _repairs(value):
    require(type(value) is int and 0 <= value <= 1000,
        'production_task_repairs_invalid')
    return value


def _idempotency(value):
    require(type(value) is str and _IDEM.fullmatch(value),
        'production_task_idempotency_invalid')
    return value


def _task_id(value):
    require(type(value) is str and _TASK_ID.fullmatch(value),
        'production_task_id_invalid')
    return value


def _callback(value, validate):
    require(type(value) is dict)
    data = dict(value)
    identity = data.pop('attempt_id', None)
    return dict(validate(data), attempt_id=identity)


def _complete_request(value):
    require(type(value) is dict and set(value) == {
        'output_sha256', 'cost_micros', 'wait_seconds', 'manual_repairs'})
    return dict(output_sha256=_checksum(value['output_sha256']),
        cost_micros=_cost(value['cost_micros']),
        wait_seconds=_seconds(value['wait_seconds']),
        manual_repairs=_repairs(value['manual_repairs']))


def _fail_request(value):
    require(type(value) is dict and set(value) == {
        'error', 'cost_micros', 'wait_seconds', 'manual_repairs'})
    return dict(error=_text(value['error'], 4000),
        cost_micros=_cost(value['cost_micros']),
        wait_seconds=_seconds(value['wait_seconds']),
        manual_repairs=_repairs(value['manual_repairs']))


def _configure_request(value):
    require(type(value) is dict and set(value) == {'max_parallel'}
        and type(value['max_parallel']) is int
        and 1 <= value['max_parallel'] <= 16,
        'production_task_parallel_limit_invalid')
    return deepcopy(value)


def _collapse_request(value):
    require(type(value) is dict and set(value) == {'reason'},
        'production_task_collapse_request_invalid')
    return dict(reason=_text(value['reason'], 4000))


class ProductionTaskExecutionStore:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_task_runs (
                    owner TEXT NOT NULL, project_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    max_parallel INTEGER NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'multi_agent',
                    PRIMARY KEY(owner, project_id, run_id));
                CREATE TABLE IF NOT EXISTS production_task_executions (
                    owner TEXT NOT NULL, project_id TEXT NOT NULL, run_id TEXT NOT NULL,
                    task_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
                    output_sha256 TEXT, cost_micros INTEGER NOT NULL,
                    wait_seconds REAL NOT NULL, manual_repairs INTEGER NOT NULL,
                    PRIMARY KEY(owner, project_id, run_id, task_id));
                CREATE TABLE IF NOT EXISTS production_task_attempts (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    run_id TEXT NOT NULL, task_id TEXT NOT NULL, attempt INTEGER NOT NULL,
                    status TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE(owner, project_id, run_id, task_id, attempt));
                CREATE TABLE IF NOT EXISTS production_task_actions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    run_id TEXT NOT NULL, task_id TEXT NOT NULL, kind TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, UNIQUE(owner, idempotency_key));
                CREATE TABLE IF NOT EXISTS production_task_decisions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    run_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE(owner, idempotency_key));''')
            columns = {row['name'] for row in
                db.execute('PRAGMA table_info(production_task_runs)')}
            if 'mode' not in columns:
                db.execute("ALTER TABLE production_task_runs ADD COLUMN "
                    "mode TEXT NOT NULL DEFAULT 'multi_agent'")

    def configure_run(self, owner, project_id, run_id, request):
        _text(run_id)
        checked = _configure_request(request)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            db.execute('INSERT INTO production_task_runs '
                '(owner, project_id, run_id, max_parallel) VALUES (?,?,?,?) '
                'ON CONFLICT(owner, project_id, run_id) '
                'DO UPDATE SET max_parallel=excluded.max_parallel',
                (owner, project_id, run_id, checked['max_parallel']))
            max_parallel, mode = self._config(db, owner, project_id, run_id)
            return dict(schema=RUN_SCHEMA, project_id=project_id, run_id=run_id,
                max_parallel=max_parallel, mode=mode)

    @staticmethod
    def _config(db, owner, project_id, run_id):
        row = db.execute('SELECT max_parallel, mode FROM production_task_runs '
            'WHERE owner=? AND project_id=? AND run_id=?',
            (owner, project_id, run_id)).fetchone()
        return ((row['max_parallel'], row['mode']) if row
            else (1, 'multi_agent'))

    @staticmethod
    def _task_rows(db, owner, project_id, run_id):
        return [(row['id'], row['task_id'], json.loads(row['document']))
            for row in db.execute('SELECT id, task_id, document FROM production_tasks '
                'WHERE owner=? AND project_id=? AND run_id=? ORDER BY rowid',
                (owner, project_id, run_id))]

    @staticmethod
    def _states(db, owner, project_id, run_id):
        return {row['task_id']: dict(row) for row in db.execute(
            'SELECT task_id, status, attempts, output_sha256, cost_micros, '
            'wait_seconds, manual_repairs FROM production_task_executions '
            'WHERE owner=? AND project_id=? AND run_id=?',
            (owner, project_id, run_id))}

    @staticmethod
    def _attempts(db, owner, project_id, run_id):
        return [(row['task_id'], row['attempt'], json.loads(row['document']))
            for row in db.execute('SELECT task_id, attempt, document '
                'FROM production_task_attempts WHERE owner=? AND project_id=? AND run_id=? '
                'ORDER BY task_id, attempt', (owner, project_id, run_id))]

    def _run_status(self, db, owner, project_id, run_id):
        rows = self._task_rows(db, owner, project_id, run_id)
        states = self._states(db, owner, project_id, run_id)
        attempts = self._attempts(db, owner, project_id, run_id)
        tasks_by_id = {task_id: document for _, task_id, document in rows}
        base = {task_id: states.get(task_id, {}).get('status', 'pending')
            for task_id in tasks_by_id}
        memo = {}

        def derived(task_id):
            if task_id in memo:
                return memo[task_id]
            status = base.get(task_id, 'pending')
            if status != 'pending':
                memo[task_id] = status
                return status
            dependencies = tasks_by_id[task_id]['dependencies']
            if any(dependency not in tasks_by_id for dependency in dependencies):
                memo[task_id] = 'blocked'
                return 'blocked'
            dependency_states = [derived(dependency) for dependency in dependencies]
            if any(state in {'failed', 'blocked', 'cancelled'}
                    for state in dependency_states):
                memo[task_id] = 'blocked'
            elif all(state == 'completed' for state in dependency_states):
                memo[task_id] = 'ready'
            else:
                memo[task_id] = 'waiting'
            return memo[task_id]

        summaries = []
        for record_id, task_id, document in rows:
            state = states.get(task_id, {})
            task_status = derived(task_id)
            blocked_by = []
            if task_status == 'blocked':
                blocked_by = [dependency for dependency in document['dependencies']
                    if dependency not in tasks_by_id
                    or derived(dependency) in {'failed', 'blocked', 'cancelled'}]
            summaries.append(dict(record_id=record_id, task_id=task_id,
                role=document['role'], dependencies=deepcopy(document['dependencies']),
                writable_files=deepcopy(document['writable_files']),
                derived_status=task_status,
                base_status=state.get('status', 'pending'),
                attempts=state.get('attempts', 0),
                max_attempts=document['budget']['max_attempts'],
                output_sha256=state.get('output_sha256'),
                cost_micros=state.get('cost_micros', 0),
                wait_seconds=state.get('wait_seconds', 0.0),
                manual_repairs=state.get('manual_repairs', 0),
                blocked_by=blocked_by))
        attempt_documents = [document for _, _, document in attempts]
        by_status = {}
        for row in summaries:
            by_status[row['derived_status']] = by_status.get(row['derived_status'], 0) + 1
        stats = dict(tasks=len(summaries), attempts=len(attempt_documents),
            failures=sum(1 for document in attempt_documents
                if document['status'] == 'failed'),
            cost_micros=sum(document.get('cost_micros', 0)
                for document in attempt_documents),
            wait_seconds=sum(document.get('wait_seconds', 0.0)
                for document in attempt_documents),
            manual_repairs=sum(document.get('manual_repairs', 0)
                for document in attempt_documents),
            by_status=by_status)
        max_parallel, mode = self._config(db, owner, project_id, run_id)
        decision = db.execute('SELECT document FROM production_task_decisions '
            'WHERE owner=? AND project_id=? AND run_id=? ORDER BY rowid DESC LIMIT 1',
            (owner, project_id, run_id)).fetchone()
        return dict(schema=STATUS_SCHEMA, project_id=project_id, run_id=run_id,
            max_parallel=max_parallel, mode=mode,
            tasks=summaries,
            ready=[row['task_id'] for row in summaries if row['derived_status'] == 'ready'],
            waiting=[row['task_id'] for row in summaries if row['derived_status'] == 'waiting'],
            running=[row['task_id'] for row in summaries if row['derived_status'] == 'running'],
            failed=[row['task_id'] for row in summaries if row['derived_status'] == 'failed'],
            blocked=[row['task_id'] for row in summaries if row['derived_status'] == 'blocked'],
            cancelled=[row['task_id'] for row in summaries
                if row['derived_status'] == 'cancelled'],
            completed=[row['task_id'] for row in summaries
                if row['derived_status'] == 'completed'],
            decision=json.loads(decision['document']) if decision else None,
            stats=stats)

    def run_status(self, owner, project_id, run_id):
        _text(run_id)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            return self._run_status(db, owner, project_id, run_id)

    @staticmethod
    def _action(db, owner, idem, fingerprint):
        row = db.execute('SELECT request_sha256, document FROM production_task_actions '
            'WHERE owner=? AND idempotency_key=?', (owner, idem)).fetchone()
        if not row:
            return None
        require(row['request_sha256'] == fingerprint,
            'production_task_idempotency_conflict', 409)
        return json.loads(row['document'])

    @staticmethod
    def _insert_action(db, owner, project_id, run_id, task_id, kind, idem,
                       fingerprint, document):
        db.execute('INSERT INTO production_task_actions VALUES (?,?,?,?,?,?,?,?,?)',
            (str(uuid4()), owner, project_id, run_id, task_id, kind, idem,
             fingerprint, json.dumps(document, ensure_ascii=False, sort_keys=True,
                 separators=(',', ':'))))

    @staticmethod
    def _task(db, owner, project_id, run_id, task_id):
        row = db.execute('SELECT id, document FROM production_tasks '
            'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
            (owner, project_id, run_id, task_id)).fetchone()
        require(row is not None, 'production_task_not_found', 404)
        return row['id'], json.loads(row['document'])

    @staticmethod
    def _fingerprint(project_id, run_id, task_id, kind, request=None):
        return digest(dict(project_id=project_id, run_id=run_id, task_id=task_id,
            kind=kind, request=request))

    def claim(self, owner, project_id, run_id, task_id, idem):
        _text(run_id)
        task_id = _task_id(task_id)
        idem = _idempotency(idem)
        fingerprint = self._fingerprint(project_id, run_id, task_id, 'claim')
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            replay = self._action(db, owner, idem, fingerprint)
            if replay is not None:
                return replay
            _, document = self._task(db, owner, project_id, run_id, task_id)
            status = self._run_status(db, owner, project_id, run_id)
            require(status['mode'] == 'multi_agent',
                'production_task_single_agent_mode', 409)
            summary = next(row for row in status['tasks']
                if row['task_id'] == task_id)
            errors = dict(waiting='production_task_not_ready',
                blocked='production_task_blocked', failed='production_task_failed',
                completed='production_task_completed', running='production_task_running',
                cancelled='production_task_cancelled')
            require(summary['derived_status'] == 'ready',
                errors.get(summary['derived_status'], 'production_task_not_ready'), 409)
            require(summary['attempts'] < summary['max_attempts'],
                'production_task_attempts_exhausted', 409)
            conflicts = [row['task_id'] for row in status['tasks']
                if row['derived_status'] == 'running'
                and set(row['writable_files']) & set(summary['writable_files'])]
            if conflicts:
                error = ServiceError('production_task_file_conflict', 409)
                error.details = dict(task_ids=sorted(conflicts))
                raise error
            require(len(status['running']) < status['max_parallel'],
                'production_task_parallel_limit', 409)
            started_at = time.time()
            attempt = summary['attempts'] + 1
            state = db.execute('SELECT attempts FROM production_task_executions '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                (owner, project_id, run_id, task_id)).fetchone()
            if state:
                db.execute('UPDATE production_task_executions SET status=?, attempts=?, '
                    'output_sha256=NULL WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                    ('running', attempt, owner, project_id, run_id, task_id))
            else:
                db.execute('INSERT INTO production_task_executions VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (owner, project_id, run_id, task_id, 'running', attempt, None,
                     0, 0.0, 0))
            attempt_document = dict(status='running', output_sha256=None, error=None,
                cost_micros=0, wait_seconds=0.0, manual_repairs=0,
                started_at=started_at, finished_at=None)
            attempt_id = str(uuid4())
            db.execute('INSERT INTO production_task_attempts VALUES (?,?,?,?,?,?,?,?)',
                (attempt_id, owner, project_id, run_id, task_id, attempt, 'running',
                 json.dumps(attempt_document, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'))))
            updated = self._run_status(db, owner, project_id, run_id)
            summary = next(row for row in updated['tasks']
                if row['task_id'] == task_id)
            response = dict(schema=CLAIM_SCHEMA, project_id=project_id, run_id=run_id,
                task_id=task_id, attempt=attempt, attempt_id=attempt_id, started_at=started_at,
                task=summary, run=updated)
            self._insert_action(db, owner, project_id, run_id, task_id, 'claim',
                idem, fingerprint, response)
            return response

    def complete(self, owner, project_id, run_id, task_id, request, idem):
        _text(run_id)
        task_id = _task_id(task_id)
        idem = _idempotency(idem)
        checked = _callback(request, _complete_request)
        fingerprint = self._fingerprint(project_id, run_id, task_id, 'complete',
            checked)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            replay = self._action(db, owner, idem, fingerprint)
            if replay is not None:
                return replay
            state = db.execute('SELECT status, attempts FROM production_task_executions '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                (owner, project_id, run_id, task_id)).fetchone()
            require(state is not None and state['status'] == 'running',
                'production_task_not_running', 409)
            attempt = state['attempts']
            attempt_row = db.execute('SELECT id, document FROM production_task_attempts '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=? AND attempt=?',
                (owner, project_id, run_id, task_id, attempt)).fetchone()
            require(attempt_row is not None, 'production_task_attempt_missing', 409)
            # A replay of an older claim must never settle a retried task.
            require(checked['attempt_id'] == attempt_row['id']
                or (attempt == 1 and checked['attempt_id'] is None),
                'production_task_stale_attempt', 409)
            attempt_document = json.loads(attempt_row['document'])
            attempt_document.update(status='completed',
                output_sha256=checked['output_sha256'], cost_micros=checked['cost_micros'],
                wait_seconds=checked['wait_seconds'],
                manual_repairs=checked['manual_repairs'], finished_at=time.time())
            db.execute('UPDATE production_task_attempts SET status=?, document=? WHERE id=?',
                ('completed', json.dumps(attempt_document, ensure_ascii=False,
                    sort_keys=True, separators=(',', ':')), attempt_row['id']))
            db.execute('UPDATE production_task_executions SET status=?, output_sha256=?, '
                'cost_micros=cost_micros+?, wait_seconds=wait_seconds+?, '
                'manual_repairs=manual_repairs+? '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                ('completed', checked['output_sha256'], checked['cost_micros'],
                 checked['wait_seconds'], checked['manual_repairs'],
                 owner, project_id, run_id, task_id))
            status = self._run_status(db, owner, project_id, run_id)
            summary = next(row for row in status['tasks'] if row['task_id'] == task_id)
            response = dict(schema=ACTION_SCHEMA, project_id=project_id, run_id=run_id,
                task_id=task_id, kind='complete', task=summary, run=status)
            self._insert_action(db, owner, project_id, run_id, task_id, 'complete',
                idem, fingerprint, response)
            return response

    def fail(self, owner, project_id, run_id, task_id, request, idem):
        _text(run_id)
        task_id = _task_id(task_id)
        idem = _idempotency(idem)
        checked = _callback(request, _fail_request)
        fingerprint = self._fingerprint(project_id, run_id, task_id, 'fail', checked)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            replay = self._action(db, owner, idem, fingerprint)
            if replay is not None:
                return replay
            state = db.execute('SELECT status, attempts FROM production_task_executions '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                (owner, project_id, run_id, task_id)).fetchone()
            require(state is not None and state['status'] == 'running',
                'production_task_not_running', 409)
            attempt = state['attempts']
            attempt_row = db.execute('SELECT id, document FROM production_task_attempts '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=? AND attempt=?',
                (owner, project_id, run_id, task_id, attempt)).fetchone()
            require(attempt_row is not None, 'production_task_attempt_missing', 409)
            # A replay of an older claim must never settle a retried task.
            require(checked['attempt_id'] == attempt_row['id']
                or (attempt == 1 and checked['attempt_id'] is None),
                'production_task_stale_attempt', 409)
            attempt_document = json.loads(attempt_row['document'])
            attempt_document.update(status='failed', output_sha256=None,
                error=checked['error'], cost_micros=checked['cost_micros'],
                wait_seconds=checked['wait_seconds'],
                manual_repairs=checked['manual_repairs'], finished_at=time.time())
            db.execute('UPDATE production_task_attempts SET status=?, document=? WHERE id=?',
                ('failed', json.dumps(attempt_document, ensure_ascii=False,
                    sort_keys=True, separators=(',', ':')), attempt_row['id']))
            db.execute('UPDATE production_task_executions SET status=?, output_sha256=NULL, '
                'cost_micros=cost_micros+?, wait_seconds=wait_seconds+?, '
                'manual_repairs=manual_repairs+? '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                ('failed', checked['cost_micros'], checked['wait_seconds'],
                 checked['manual_repairs'], owner, project_id, run_id, task_id))
            status = self._run_status(db, owner, project_id, run_id)
            summary = next(row for row in status['tasks'] if row['task_id'] == task_id)
            response = dict(schema=ACTION_SCHEMA, project_id=project_id, run_id=run_id,
                task_id=task_id, kind='fail', task=summary, run=status)
            self._insert_action(db, owner, project_id, run_id, task_id, 'fail',
                idem, fingerprint, response)
            return response

    def retry(self, owner, project_id, run_id, task_id, idem):
        _text(run_id)
        task_id = _task_id(task_id)
        idem = _idempotency(idem)
        fingerprint = self._fingerprint(project_id, run_id, task_id, 'retry')
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            replay = self._action(db, owner, idem, fingerprint)
            if replay is not None:
                return replay
            _, mode = self._config(db, owner, project_id, run_id)
            require(mode == 'multi_agent', 'production_task_single_agent_mode', 409)
            state = db.execute('SELECT status, attempts FROM production_task_executions '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                (owner, project_id, run_id, task_id)).fetchone()
            require(state is not None and state['status'] == 'failed',
                'production_task_not_failed', 409)
            _, document = self._task(db, owner, project_id, run_id, task_id)
            require(state['attempts'] < document['budget']['max_attempts'],
                'production_task_attempts_exhausted', 409)
            db.execute('UPDATE production_task_executions SET status=?, output_sha256=NULL '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                ('pending', owner, project_id, run_id, task_id))
            status = self._run_status(db, owner, project_id, run_id)
            summary = next(row for row in status['tasks'] if row['task_id'] == task_id)
            response = dict(schema=ACTION_SCHEMA, project_id=project_id, run_id=run_id,
                task_id=task_id, kind='retry', task=summary, run=status)
            self._insert_action(db, owner, project_id, run_id, task_id, 'retry',
                idem, fingerprint, response)
            return response

    def collapse(self, owner, project_id, run_id, request, idem):
        _text(run_id)
        idem = _idempotency(idem)
        checked = _collapse_request(request)
        fingerprint = digest(dict(project_id=project_id, run_id=run_id,
            kind='collapse', request=checked))
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT request_sha256, document '
                'FROM production_task_decisions WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_task_idempotency_conflict', 409)
                return dict(schema=DECISION_SCHEMA,
                    decision=json.loads(existing['document']),
                    run=self._run_status(db, owner, project_id, run_id))
            status = self._run_status(db, owner, project_id, run_id)
            require(status['mode'] == 'multi_agent',
                'production_task_already_single_agent', 409)
            require(status['tasks'], 'production_task_run_empty', 409)
            cancelled = [row['task_id'] for row in status['tasks']
                if row['base_status'] in {'pending', 'failed'}]
            for task_id in cancelled:
                row = db.execute('SELECT 1 FROM production_task_executions '
                    'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                    (owner, project_id, run_id, task_id)).fetchone()
                if row:
                    db.execute('UPDATE production_task_executions SET status=?, '
                        'output_sha256=NULL WHERE owner=? AND project_id=? AND run_id=? '
                        'AND task_id=?', ('cancelled', owner, project_id, run_id, task_id))
                else:
                    db.execute('INSERT INTO production_task_executions VALUES '
                        '(?,?,?,?,?,?,?,?,?,?)',
                        (owner, project_id, run_id, task_id, 'cancelled', 0,
                         None, 0, 0.0, 0))
            db.execute('INSERT INTO production_task_runs '
                '(owner, project_id, run_id, max_parallel, mode) VALUES (?,?,?,?,?) '
                'ON CONFLICT(owner, project_id, run_id) '
                'DO UPDATE SET mode=excluded.mode',
                (owner, project_id, run_id, 1, 'single_agent'))
            updated = self._run_status(db, owner, project_id, run_id)
            decision = dict(schema=DECISION_SCHEMA, project_id=project_id,
                run_id=run_id, mode_before='multi_agent', mode_after='single_agent',
                decided_by=owner, reason=checked['reason'],
                task_ids=[row['task_id'] for row in status['tasks']],
                cancelled_task_ids=cancelled,
                running_task_ids=deepcopy(status['running']),
                completed_task_ids=deepcopy(status['completed']),
                stats_before=deepcopy(status['stats']),
                stats_after=deepcopy(updated['stats']))
            decision['sha256'] = digest(decision)
            db.execute('INSERT INTO production_task_decisions VALUES (?,?,?,?,?,?,?)',
                (str(uuid4()), owner, project_id, run_id, idem, fingerprint,
                 json.dumps(decision, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'))))
            return dict(schema=DECISION_SCHEMA, decision=decision, run=updated)
