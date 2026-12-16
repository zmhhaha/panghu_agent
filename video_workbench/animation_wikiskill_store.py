"""Owner-scoped, durable whole-library releases and single-admission ledger.

The five-version limit controls browsing, not artifact retention. Old releases,
snapshots and original job receipts remain available to frozen production tasks.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from agent_service.execution_budget import compilation_data_revision
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from agent_service.animation_wikiskill_contract import (
    RELEASE_SCHEMA, EVIDENCE_SCOPE, require, identity, uuid_identity, text,
    validate_snapshot, validate_input, validate_result, validate_release,
)
from agent_service.contracts import canonical_bytes, digest

JOB_SCHEMA = 'video.animation-wikiskill-job.v1'
CATALOGUE_SCHEMA = 'video.animation-wikiskill-catalogue.v1'
ACTIVATION_SCHEMA = 'video.animation-wikiskill-activation.v1'
TERMINAL = frozenset({'failed', 'published'})
STATES = TERMINAL | {'queued', 'uploading', 'prepared', 'submitting', 'running', 'submission_unknown'}
PUBLICATION_SECONDS = 1200
PUBLICATION_TIMING = dict(schema='video.animation-wikiskill-publication-timing.v1',
    publication_seconds=PUBLICATION_SECONDS, native_max_seconds=900, collection_reserve_seconds=250)
EXTENDED_PUBLICATION_SECONDS = 4200
EXTENDED_PUBLICATION_TIMING = dict(schema='video.animation-wikiskill-publication-timing.v2',
    publication_seconds=EXTENDED_PUBLICATION_SECONDS, native_max_seconds=3600, collection_reserve_seconds=450)
FULL_PUBLICATION_SECONDS = 9600
FULL_PUBLICATION_TIMING = dict(schema='video.animation-wikiskill-publication-timing.v3',
    publication_seconds=FULL_PUBLICATION_SECONDS, native_max_seconds=7200,
    preparation_seconds=3600, execution_seconds=3600, collection_reserve_seconds=450)
_TABLES = {'wikiskill_snapshots', 'wikiskill_jobs', 'wikiskill_releases',
           'wikiskill_active', 'wikiskill_activations'}


def validate_start(body):
    require(type(body) is dict and {'request_id'} <= set(body) <= {'request_id', 'note', 'mode'})
    request = dict(request_id=uuid_identity(body['request_id']), note=text(body.get('note', ''), 4000, empty=True))
    if 'mode' in body:
        require(type(body['mode']) is str and body['mode'] in {'full', 'incremental'},
                'animation_wikiskill_publication_mode_invalid')
        request['mode'] = body['mode']
    # Do not add a default field to historical request fingerprints.
    return request


def _json(value):
    return canonical_bytes(value).decode('utf-8')


def collection_reserve_seconds(operation):
    """New jobs reserve collection time; historical jobs keep their exact clocks."""
    revision = stored_compiler_revision(operation)
    if 'publication_timing' not in operation:
        require(revision not in {'3', '4', '5'}, 'animation_wikiskill_publication_timing_invalid', 409)
        return None
    expected = (FULL_PUBLICATION_TIMING if revision == '5' else
        EXTENDED_PUBLICATION_TIMING if revision in {'3', '4'} else PUBLICATION_TIMING)
    retry = operation.get('stopped_runtime_retry')
    started_at = operation['created_at']
    if retry is not None:
        require(revision == '5' and retry['previous_deadline_at'] == started_at + expected['publication_seconds']
                and retry['retried_at'] >= started_at, 'animation_wikiskill_publication_timing_invalid', 409)
        started_at = retry['retried_at']
    require(operation['publication_timing'] == expected
        and operation['deadline_at'] == started_at + expected['publication_seconds'],
        'animation_wikiskill_publication_timing_invalid', 409)
    return expected['collection_reserve_seconds']


def stored_compiler_revision(operation):
    """Missing markers belong to the unchanged historical compiler contract."""
    revision = operation.get('compiler_revision', '1')
    require(type(revision) is str and revision in {'1', '2', '3', '4', '5'},
            'animation_wikiskill_compiler_revision_invalid', 409)
    return revision


def _metadata(release):
    result = {key: deepcopy(release[key]) for key in ('id', 'owner', 'sequence', 'created_at',
        'summary', 'sha256', 'snapshot_id', 'snapshot_sha256', 'evidence_scope')}
    result.update(package_count=len(release['packages']),
        file_count=sum(len(row['files']) for row in release['packages']))
    return result


class AnimationWikiSkillStore:
    def __init__(self, path, *, clock=time.time):
        target = Path(path).absolute()
        require(not any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)()
            for p in (target, *target.parents)), 'animation_wikiskill_path_invalid', 409)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.clock = str(target), clock
        from .wikiskill_archive import WikiSkillArchive
        self.archive = WikiSkillArchive(target.parent / 'wikiskill-record-archive')
        with self._transaction() as db:
            existing = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            require(existing <= _TABLES, 'animation_wikiskill_database_not_isolated', 409)
            for sql in (
                '''CREATE TABLE IF NOT EXISTS wikiskill_snapshots (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, sha256 TEXT NOT NULL, document TEXT NOT NULL)''',
                '''CREATE TABLE IF NOT EXISTS wikiskill_jobs (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL, state TEXT NOT NULL,
                    lease_token TEXT, lease_until REAL NOT NULL DEFAULT 0, document TEXT NOT NULL,
                    UNIQUE(owner, request_id))''',
                '''CREATE TABLE IF NOT EXISTS wikiskill_releases (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, sequence INTEGER NOT NULL,
                    job_id TEXT NOT NULL UNIQUE, document TEXT NOT NULL, UNIQUE(owner, sequence))''',
                '''CREATE TABLE IF NOT EXISTS wikiskill_active (
                    owner TEXT PRIMARY KEY, release_id TEXT NOT NULL, activated_at REAL NOT NULL)''',
                '''CREATE TABLE IF NOT EXISTS wikiskill_activations (
                    owner TEXT NOT NULL, request_id TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, PRIMARY KEY(owner, request_id))''',
            ):
                db.execute(sql)

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.execute('COMMIT')
        except BaseException:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise
        finally:
            db.close()

    @staticmethod
    def _job(db, owner, job_id):
        row = db.execute('SELECT * FROM wikiskill_jobs WHERE owner=? AND id=?', (owner, job_id)).fetchone()
        require(row is not None, 'animation_wikiskill_job_not_found', 404)
        value = json.loads(row['document'])
        require(value['id'] == job_id and value['owner'] == owner and value['state'] == row['state'],
                'animation_wikiskill_ledger_changed', 409)
        return row, value

    @staticmethod
    def _save(db, value):
        db.execute('UPDATE wikiskill_jobs SET state=?,document=? WHERE owner=? AND id=?',
            (value['state'], _json(value), value['owner'], value['id']))

    @staticmethod
    def _present(value):
        return {key: deepcopy(item) for key, item in value.items()
            if key not in {'input_document', 'input_refs', 'base_release', 'incremental_plan',
                           'source_input_document'}}

    def create_current(self, owner, body, source, compilation, document, *, base=None, plan=None,
                       compilation_mode, compilation_fallback=None):
        """Commit already frozen on-disk sources and exact incremental inputs."""
        from .wikiskill_archive import ARCHIVE_SCHEMA
        identity(owner)
        request = validate_start(body)
        requested_full = request.get('mode') == 'full'
        document = validate_input(document, compilation_revision='4')
        for item in (source, compilation):
            require(item['schema'] == ARCHIVE_SCHEMA and item['snapshot']['owner'] == owner,
                    'animation_wikiskill_input_binding_mismatch', 409)
            with self.archive.open(owner, item['snapshot']['id'],
                    expected_sha256=item['snapshot']['sha256'], expected_archive_sha256=item['sha256']) as frozen:
                if requested_full and item == compilation:
                    from .wikiskill_publication import snapshot_input
                    require(document == snapshot_input(frozen, note=request['note']),
                            'animation_wikiskill_input_binding_mismatch', 409)
        require(document['snapshot'] == compilation['snapshot'] and document['note'] == request['note'],
                'animation_wikiskill_input_binding_mismatch', 409)
        require(not requested_full or compilation_mode == 'full' and source == compilation
                and plan is None and compilation_fallback is None,
                'animation_wikiskill_input_binding_mismatch', 409)
        if base is not None:
            validate_release(base)
            require(base['owner'] == owner and (
                requested_full and plan is None
                or not requested_full and type(plan) is dict
                    and plan['base_release_sha256'] == base['sha256']
                    and plan['current_snapshot'] == source['snapshot']),
                'animation_wikiskill_input_binding_mismatch', 409)
        else:
            require(plan is None and source == compilation,
                    'animation_wikiskill_input_binding_mismatch', 409)
        unchanged = plan is not None and plan['requires_compilation'] is False and not request['note']
        require(compilation_mode in {'full', 'incremental', 'unchanged'}
            and (compilation_mode == 'unchanged') == unchanged
            and (compilation_mode != 'incremental' or base is not None and compilation != source)
            and (compilation_mode != 'full' or source == compilation),
            'animation_wikiskill_input_binding_mismatch', 409)
        from .wikiskill_publication import _INCREMENTAL_CAPACITY_ERRORS
        require((compilation_fallback is None and (base is None or compilation_mode != 'full' or requested_full))
            or (compilation_mode == 'full' and base is not None and type(compilation_fallback) is dict
                and set(compilation_fallback) == {'reason', 'code'}
                and compilation_fallback['reason'] == 'incremental_input_exceeds_capacity'
                and compilation_fallback['code'] in _INCREMENTAL_CAPACITY_ERRORS),
            'animation_wikiskill_input_binding_mismatch', 409)
        fingerprint = digest(request)
        with self._transaction() as db:
            prior = db.execute('SELECT request_sha256,document FROM wikiskill_jobs WHERE owner=? AND request_id=?',
                (owner, request['request_id'])).fetchone()
            if prior:
                require(prior['request_sha256'] == fingerprint, 'animation_wikiskill_request_conflict', 409)
                return self._present(json.loads(prior['document']))
            require(db.execute("SELECT id FROM wikiskill_jobs WHERE owner=? AND state NOT IN ('published','failed')",
                (owner,)).fetchone() is None, 'animation_wikiskill_publication_in_progress', 409)
            pointer = db.execute('SELECT release_id FROM wikiskill_active WHERE owner=?', (owner,)).fetchone()
            require((pointer[0] if pointer else None) == (base['id'] if base else None),
                    'animation_wikiskill_base_changed', 409)
            now, job_id = self.clock(), str(uuid4())
            revision = '5' if compilation_mode == 'full' else '4'
            timing = FULL_PUBLICATION_TIMING if revision == '5' else EXTENDED_PUBLICATION_TIMING
            value = dict(schema=JOB_SCHEMA, id=job_id, owner=owner, request_id=request['request_id'],
                request_sha256=fingerprint, state='published' if unchanged else 'queued',
                snapshot_id=source['snapshot']['id'], snapshot_sha256=source['snapshot']['sha256'],
                compilation_snapshot_id=compilation['snapshot']['id'],
                compilation_snapshot_sha256=compilation['snapshot']['sha256'],
                input_sha256=digest(document), input_document=document, input_refs=None,
                operation_id=job_id, job_id=None, release_id=base['id'] if unchanged else None, error=None,
                created_at=now, updated_at=now, remote_state=None, remote_stop_proven=False,
                remote_receipt=None, submission_attempted=False,
                deadline_at=now + timing['publication_seconds'],
                publication_timing=deepcopy(timing), compiler_revision=revision,
                freeze_objectives=True,
                freeze_production_scope=True,
                base_release=deepcopy(base), incremental_plan=deepcopy(plan),
                compilation_mode=compilation_mode, compilation_fallback=deepcopy(compilation_fallback),
                requested_publication_mode=request.get('mode', 'incremental'),
                no_model_request=unchanged,
                compilation_summary=dict(source_records=source['record_count'],
                    supplied_records=0 if unchanged else compilation['record_count'],
                    added=None if requested_full and base is not None else len(plan['added']) if plan else source['record_count'],
                    changed=None if requested_full and base is not None else len(plan['changed']) if plan else 0,
                    removed=None if requested_full and base is not None else len(plan['removed']) if plan else 0,
                    delta_counts_available=not (requested_full and base is not None),
                    base_release_id=base['id'] if base else None))
            for item in (source, compilation):
                head = item['snapshot']
                prior_snapshot = db.execute('SELECT sha256,document FROM wikiskill_snapshots WHERE id=?',
                    (head['id'],)).fetchone()
                if prior_snapshot is not None:
                    require(prior_snapshot[0] == head['sha256'] and json.loads(prior_snapshot[1]) == item,
                            'animation_wikiskill_snapshot_changed', 409)
                else:
                    db.execute('INSERT INTO wikiskill_snapshots VALUES (?,?,?,?)',
                        (head['id'], owner, head['sha256'], _json(item)))
            db.execute('INSERT INTO wikiskill_jobs VALUES (?,?,?,?,?,?,?,?)',
                (job_id, owner, request['request_id'], fingerprint, value['state'], None, 0, _json(value)))
            return self._present(value)

    def create(self, owner, body, snapshot, document, *, compilation_revision='1'):
        identity(owner)
        request = validate_start(body)
        stored_compiler_revision({'compiler_revision': compilation_revision})
        snapshot = validate_snapshot(snapshot, compilation_revision=compilation_data_revision(compilation_revision))
        document = validate_input(document, compilation_revision=compilation_data_revision(compilation_revision))
        require(snapshot['owner'] == owner and document['snapshot']['sha256'] == snapshot['sha256']
            and document['snapshot']['owner'] == owner and document['note'] == request['note'],
            'animation_wikiskill_input_binding_mismatch', 409)
        fingerprint = digest(request)
        with self._transaction() as db:
            prior = db.execute('SELECT request_sha256,document FROM wikiskill_jobs WHERE owner=? AND request_id=?',
                (owner, request['request_id'])).fetchone()
            if prior:
                require(prior['request_sha256'] == fingerprint, 'animation_wikiskill_request_conflict', 409)
                return self._present(json.loads(prior['document']))
            active_job = db.execute("SELECT id FROM wikiskill_jobs WHERE owner=? AND state NOT IN ('published','failed')",
                (owner,)).fetchone()
            require(active_job is None, 'animation_wikiskill_publication_in_progress', 409)
            now, job_id = self.clock(), str(uuid4())
            timing = (FULL_PUBLICATION_TIMING if compilation_revision == '5' else
                EXTENDED_PUBLICATION_TIMING if compilation_revision in {'3', '4'} else PUBLICATION_TIMING)
            value = dict(schema=JOB_SCHEMA, id=job_id, owner=owner, request_id=request['request_id'],
                request_sha256=fingerprint, state='queued', snapshot_id=snapshot['id'],
                snapshot_sha256=snapshot['sha256'], input_sha256=digest(document),
                operation_id=job_id, job_id=None, release_id=None, error=None,
                created_at=now, updated_at=now, input_document=document, input_refs=None,
                remote_state=None, remote_stop_proven=False, remote_receipt=None,
                submission_attempted=False, deadline_at=now + timing['publication_seconds'],
                publication_timing=deepcopy(timing))
            if compilation_revision != '1':
                value['compiler_revision'] = compilation_revision
            db.execute('INSERT INTO wikiskill_snapshots VALUES (?,?,?,?)',
                (snapshot['id'], owner, snapshot['sha256'], _json(snapshot)))
            db.execute('INSERT INTO wikiskill_jobs VALUES (?,?,?,?,?,?,?,?)',
                (job_id, owner, request['request_id'], fingerprint, 'queued', None, 0, _json(value)))
            return self._present(value)

    def get(self, owner, job_id):
        identity(owner)
        uuid_identity(job_id)
        with self._transaction() as db:
            return self._present(self._job(db, owner, job_id)[1])

    get_job = get

    def recover(self, owner, request_id):
        identity(owner)
        uuid_identity(request_id)
        with self._transaction() as db:
            row = db.execute('SELECT document FROM wikiskill_jobs WHERE owner=? AND request_id=?',
                (owner, request_id)).fetchone()
            require(row is not None, 'animation_wikiskill_request_not_found', 404)
            return self._present(json.loads(row['document']))

    def snapshot(self, owner, snapshot_id, *, compilation_revision='1'):
        identity(owner)
        uuid_identity(snapshot_id)
        with self._transaction() as db:
            row = db.execute('SELECT document,sha256 FROM wikiskill_snapshots WHERE owner=? AND id=?',
                (owner, snapshot_id)).fetchone()
            require(row is not None, 'animation_wikiskill_snapshot_not_found', 404)
            value = json.loads(row['document'])
            from .wikiskill_archive import ARCHIVE_SCHEMA
            if value.get('schema') == ARCHIVE_SCHEMA:
                return self.archive.open(owner, snapshot_id, expected_sha256=row['sha256'],
                    expected_archive_sha256=value['sha256'])
            value = validate_snapshot(value, compilation_revision=compilation_data_revision(compilation_revision))
            require(value['sha256'] == row['sha256'], 'animation_wikiskill_snapshot_changed', 409)
            return value

    def operation(self, owner, job_id, token=None):
        with self._transaction() as db:
            row, value = self._job(db, owner, job_id)
            if token is not None:
                require(row['lease_token'] == token, 'animation_wikiskill_lease_lost', 409)
            return deepcopy(value)

    def acquire(self, owner, job_id, *, seconds=180):
        with self._transaction() as db:
            row, value = self._job(db, owner, job_id)
            if value['state'] in TERMINAL or row['lease_token'] and row['lease_until'] > self.clock():
                return None
            token = str(uuid4())
            db.execute('UPDATE wikiskill_jobs SET lease_token=?,lease_until=? WHERE owner=? AND id=?',
                (token, self.clock() + seconds, owner, job_id))
            return token

    def release_lease(self, owner, job_id, token):
        with self._transaction() as db:
            db.execute('UPDATE wikiskill_jobs SET lease_token=NULL,lease_until=0 WHERE owner=? AND id=? AND lease_token=?',
                (owner, job_id, token))

    def change(self, owner, publication_id, token, **updates):
        require(set(updates) <= {'state', 'input_refs', 'job_id', 'error', 'remote_state',
            'remote_stop_proven', 'remote_receipt', 'submission_attempted'})
        require('state' not in updates or updates['state'] in STATES)
        with self._transaction() as db:
            row, value = self._job(db, owner, publication_id)
            require(row['lease_token'] == token, 'animation_wikiskill_lease_lost', 409)
            require(value['state'] not in TERMINAL, 'animation_wikiskill_job_terminal', 409)
            value.update(deepcopy(updates), updated_at=self.clock())
            self._save(db, value)
            return self._present(value)

    def resolve_uncreated(self, owner, job_id, token, receipt):
        from .animation_wikiskill_gateway import uncreated_compiler_job
        from agent_service.execution_budget import compilation_native_max_seconds

        with self._transaction() as db:
            row, value = self._job(db, owner, job_id)
            require(row['lease_token'] == token and value['state'] == 'running',
                    'animation_wikiskill_lease_lost', 409)
            revision = stored_compiler_revision(value)
            require(uncreated_compiler_job(receipt, job_id=value['job_id'], operation_id=value['operation_id'],
                                           revision=revision), 'animation_wikiskill_uncreated_receipt_invalid', 409)
            history = value.setdefault('prelaunch_failures', [])
            history.append(dict(operation_id=value['operation_id'], job_id=value['job_id'], receipt=deepcopy(receipt)))
            reserve = collection_reserve_seconds(value) or 0
            admission_time = compilation_native_max_seconds(revision) if revision == '5' else 0
            if len(history) == 1 and value['input_refs'] and self.clock() + reserve + admission_time < value['deadline_at']:
                value.update(state='prepared', operation_id=str(uuid4()), job_id=None, remote_state=None,
                             remote_receipt=None, submission_attempted=False, error=None)
            else:
                value.update(state='failed', remote_state='failed', remote_receipt=deepcopy(receipt),
                             error=dict(code='animation_wikiskill_worker_not_created'))
            value.update(remote_stop_proven=False, updated_at=self.clock())
            self._save(db, value)

    def retry_stopped_runtime(self, owner, job_id, native_job_id, receipt):
        from .animation_wikiskill_gateway import stopped_runtime_failure

        with self._transaction() as db:
            _, value = self._job(db, owner, job_id)
            prior = value.get('stopped_runtime_retry')
            if prior is not None:
                require(prior['job_id'] == native_job_id, 'animation_wikiskill_runtime_retry_already_used', 409)
                return self._present(value)
            require(value['state'] == 'failed' and value['release_id'] is None and value.get('input_refs')
                    and value['job_id'] == native_job_id and value.get('compilation_mode') == 'full'
                    and value.get('remote_stop_proven') is True and stored_compiler_revision(value) == '5'
                    and receipt == value['remote_receipt'] and stopped_runtime_failure(receipt, job_id=native_job_id,
                        operation_id=value['operation_id'], revision='5'), 'animation_wikiskill_runtime_retry_invalid', 409)
            pointer = db.execute('SELECT release_id FROM wikiskill_active WHERE owner=?', (owner,)).fetchone()
            base = value.get('base_release')
            require((pointer[0] if pointer else None) == (base['id'] if base else None),
                    'animation_wikiskill_base_changed', 409)
            require(db.execute("SELECT 1 FROM wikiskill_jobs WHERE owner=? AND state NOT IN ('published','failed')",
                (owner,)).fetchone() is None, 'animation_wikiskill_publication_in_progress', 409)
            now = self.clock()
            value['stopped_runtime_retry'] = dict(job_id=native_job_id, operation_id=value['operation_id'],
                receipt=deepcopy(receipt), previous_deadline_at=value['deadline_at'], retried_at=now)
            value.update(state='prepared', operation_id=str(uuid4()), job_id=None, remote_state=None,
                remote_receipt=None, remote_stop_proven=False, submission_attempted=False, error=None,
                deadline_at=now + FULL_PUBLICATION_SECONDS, updated_at=now)
            self._save(db, value)
            return self._present(value)

    def pending(self, *, limit=20):
        require(type(limit) is int and 1 <= limit <= 1000)
        with self._transaction() as db:
            rows = db.execute("SELECT document FROM wikiskill_jobs WHERE state NOT IN ('published','failed') ORDER BY rowid LIMIT ?",
                (limit,)).fetchall()
            return [self._present(json.loads(row['document'])) for row in rows]

    def publish(self, owner, job_id, token, result):
        from .wikiskill_animation_targets import freeze_animation_objectives
        from .wikiskill_canvas_library import attach_canvas_library
        from .wikiskill_video_catalog import attach_cases

        operation = self.operation(owner, job_id, token)
        revision = stored_compiler_revision(operation)
        merge_receipt = None
        if revision == '4' and operation.get('compilation_mode') == 'incremental':
            from contextlib import ExitStack
            from .wikiskill_publication import snapshot_input
            from agent_service.animation_wikiskill_incremental import merge_incremental_patch
            patch_hash = digest(result)
            with ExitStack() as stack:
                source = stack.enter_context(self.snapshot(owner, operation['snapshot_id'], compilation_revision='4'))
                base = operation['base_release']
                old = self.snapshot(owner, base['snapshot_id'], compilation_revision='4')
                if hasattr(old, '__enter__'):
                    old = stack.enter_context(old)
                full_input = snapshot_input(source, note=operation['input_document']['note'])
                result = merge_incremental_patch(result, operation['incremental_plan'], base, old, source,
                    input_document=full_input, compilation_revision='4')
                result = attach_cases(result, source)
                result = attach_canvas_library(result, source)
                if operation.get('freeze_objectives') is True:
                    result = freeze_animation_objectives(result,
                        include_production_scope=operation.get('freeze_production_scope') is True)
                result = validate_result(result, digest(full_input), full_input,
                    compilation_revision='4', require_admitted_video_evidence=True)
                merge_receipt = dict(schema='video.animation-wikiskill-merge-receipt.v1',
                    patch_sha256=patch_hash, base_release_sha256=base['sha256'],
                    source_snapshot_sha256=source.header['sha256'],
                    source_input_sha256=digest(full_input), merged_result_sha256=digest(result),
                    scope='host_validated_authored_patch_merge_no_new_media_validation')
        else:
            result = self._full_result(operation, result, compilation_data_revision(revision))
        with self._transaction() as db:
            row, value = self._job(db, owner, job_id)
            require(row['lease_token'] == token and value['state'] == 'running'
                and value['remote_state'] == 'completed' and value['remote_stop_proven'] is True,
                'animation_wikiskill_stopped_result_required', 409)
            if collection_reserve_seconds(value) is not None:
                require(self.clock() < value['deadline_at'],
                    'animation_wikiskill_publication_deadline_expired', 409)
            if revision in {'4', '5'}:
                pointer = db.execute('SELECT release_id FROM wikiskill_active WHERE owner=?', (owner,)).fetchone()
                base = value.get('base_release')
                require((pointer[0] if pointer else None) == (base['id'] if base else None),
                        'animation_wikiskill_base_changed', 409)
            release = self._commit_release(db, value, result)
            value.update(state='published', release_id=release['id'], error=None, updated_at=self.clock())
            if merge_receipt is not None:
                value['compilation_merge'] = merge_receipt
            self._save(db, value)
            return deepcopy(release)

    def _full_result(self, operation, result, revision, *, check_archive=False):
        from .wikiskill_animation_targets import freeze_animation_objectives
        from .wikiskill_canvas_library import attach_canvas_library
        from .wikiskill_publication import snapshot_input
        from .wikiskill_video_catalog import attach_cases
        from agent_service.animation_wikiskill_contract import REQUIRED_VIDEO_EVIDENCE

        document, checksum = operation['input_document'], operation['input_sha256']
        result = validate_result(result, checksum, document, compilation_revision=revision)
        has_cases = any(row['kind'] in REQUIRED_VIDEO_EVIDENCE for row in document['records'])
        has_library = any(row['kind'] == 'drawing_library' for row in document['records'])
        if has_cases or has_library or check_archive:
            with self.snapshot(operation['owner'], operation['snapshot_id'], compilation_revision=revision) as source:
                if check_archive:
                    require(snapshot_input(source, note=document['note']) == document,
                            'animation_wikiskill_snapshot_changed', 409)
                if has_cases:
                    result = attach_cases(result, source)
                if has_library:
                    result = attach_canvas_library(result, source)
        if operation.get('freeze_objectives') is True:
            result = freeze_animation_objectives(result,
                include_production_scope=operation.get('freeze_production_scope') is True)
        if has_cases or has_library or operation.get('freeze_objectives') is True:
            result = validate_result(result, checksum, document, compilation_revision=revision,
                require_admitted_video_evidence=True)
        return result

    def publish_stopped_full_recovery(self, owner, job_id, operation, result, receipt):
        from .wikiskill_stopped_recovery import require_operation

        require_operation(operation)
        result = self._full_result(operation, result, '4', check_archive=True)
        with self._transaction() as db:
            _, value = self._job(db, owner, job_id)
            prior = value.get('stopped_full_recovery')
            if prior:
                require(all(prior[key] == item for key, item in receipt.items()),
                        'animation_wikiskill_recovery_conflict', 409)
                return prior
            require(value == operation, 'animation_wikiskill_recovery_conflict', 409)
            base = value.get('base_release')
            pointer = db.execute('SELECT release_id FROM wikiskill_active WHERE owner=?', (owner,)).fetchone()
            require((pointer[0] if pointer else None) == (base['id'] if base else None),
                    'animation_wikiskill_base_changed', 409)
            require(db.execute("SELECT 1 FROM wikiskill_jobs WHERE owner=? AND state NOT IN ('published','failed')",
                (owner,)).fetchone() is None, 'animation_wikiskill_publication_in_progress', 409)
            release = self._commit_release(db, value, result)
            receipt = dict(receipt, release_id=release['id'], release_sha256=release['sha256'],
                           release_sequence=release['sequence'], published_result_sha256=digest(result))
            receipt['sha256'] = digest(receipt)
            value['stopped_full_recovery'] = receipt
            self._save(db, value)
            return receipt

    def _publish_canvas_update(self, base, source, document, result):
        """Commit the validated local addition with an explicit no-model receipt."""
        owner = base['owner']
        with self._transaction() as db:
            current = db.execute('SELECT release_id FROM wikiskill_active WHERE owner=?', (owner,)).fetchone()
            require(current is not None and current[0] == base['id']
                and self._release(db, owner, current[0]) == base, 'animation_wikiskill_base_changed', 409)
            require(db.execute("SELECT id FROM wikiskill_jobs WHERE owner=? AND state NOT IN ('published','failed')",
                (owner,)).fetchone() is None, 'animation_wikiskill_publication_in_progress', 409)
            require(document['snapshot'] == source['snapshot'] and document['snapshot']['owner'] == owner
                and result['input_sha256'] == digest(document) and result['snapshot_sha256'] == source['snapshot']['sha256'],
                'animation_wikiskill_input_binding_mismatch', 409)
            now, job_id, request_id = self.clock(), str(uuid4()), str(uuid4())
            request = dict(request_id=request_id, base_release_id=base['id'], base_sha256=base['sha256'],
                action='canvas_library_only', input_sha256=result['input_sha256'])
            job = dict(schema=JOB_SCHEMA, id=job_id, owner=owner, request_id=request_id, request_sha256=digest(request),
                state='published', operation_id=job_id, job_id=None, snapshot_id=source['snapshot']['id'],
                snapshot_sha256=source['snapshot']['sha256'], input_sha256=result['input_sha256'],
                input_document=document, input_refs=None, error=None, created_at=now, updated_at=now,
                remote_state=None, remote_stop_proven=False, remote_receipt=None, submission_attempted=False,
                no_model_request=True, compilation_mode='canvas_library_only', library_update=request)
            db.execute('INSERT INTO wikiskill_snapshots VALUES (?,?,?,?)',
                (job['snapshot_id'], owner, job['snapshot_sha256'], _json(source)))
            release = self._commit_release(db, job, result)
            job['release_id'] = release['id']
            db.execute('INSERT INTO wikiskill_jobs VALUES (?,?,?,?,?,?,?,?)',
                (job_id, owner, request_id, job['request_sha256'], job['state'], None, 0, _json(job)))
            return release

    def _commit_release(self, db, value, result):
        owner, job_id = value['owner'], value['id']
        sequence = db.execute('SELECT COALESCE(MAX(sequence),0)+1 FROM wikiskill_releases WHERE owner=?',
            (owner,)).fetchone()[0]
        release = dict(schema=RELEASE_SCHEMA, id=str(uuid4()), owner=owner, sequence=sequence,
            job_id=job_id, snapshot_id=value['snapshot_id'], snapshot_sha256=value['snapshot_sha256'],
            input_sha256=value['input_sha256'], created_at=self.clock(),
            **{key: deepcopy(result[key]) for key in
                ('summary', 'packages', 'index', 'exclusions', 'limitations', 'evidence_scope')})
        release['sha256'] = digest(release)
        validate_release(release)
        db.execute('INSERT INTO wikiskill_releases VALUES (?,?,?,?,?)',
            (release['id'], owner, sequence, job_id, _json(release)))
        db.execute('INSERT INTO wikiskill_active VALUES (?,?,?) ON CONFLICT(owner) DO UPDATE SET release_id=excluded.release_id,activated_at=excluded.activated_at',
            (owner, release['id'], self.clock()))
        return release

    @staticmethod
    def _release(db, owner, release_id, *, include_archived=False):
        row = db.execute('SELECT document FROM wikiskill_releases WHERE owner=? AND id=?',
            (owner, release_id)).fetchone()
        require(row is not None, 'animation_wikiskill_release_not_found', 404)
        if not include_archived:
            recent = {item[0] for item in db.execute(
                'SELECT id FROM wikiskill_releases WHERE owner=? ORDER BY sequence DESC LIMIT 5', (owner,))}
            require(release_id in recent, 'animation_wikiskill_release_not_found', 404)
        return validate_release(json.loads(row['document']))

    def get_release(self, owner, release_id, *, include_archived=False):
        identity(owner)
        uuid_identity(release_id)
        with self._transaction() as db:
            return self._release(db, owner, release_id, include_archived=include_archived)

    def active(self, owner):
        identity(owner)
        with self._transaction() as db:
            row = db.execute('SELECT release_id FROM wikiskill_active WHERE owner=?', (owner,)).fetchone()
            return self._release(db, owner, row[0], include_archived=True) if row else None

    def list_recent(self, owner):
        identity(owner)
        with self._transaction() as db:
            rows = db.execute('SELECT document FROM wikiskill_releases WHERE owner=? ORDER BY sequence DESC LIMIT 5',
                (owner,)).fetchall()
            return [_metadata(validate_release(json.loads(row[0]))) for row in rows]

    def catalogue(self, owner):
        identity(owner)
        with self._transaction() as db:
            pointer = db.execute('SELECT release_id FROM wikiskill_active WHERE owner=?', (owner,)).fetchone()
            active = self._release(db, owner, pointer[0], include_archived=True) if pointer else None
            releases = db.execute('SELECT document FROM wikiskill_releases WHERE owner=? ORDER BY sequence DESC LIMIT 5',
                (owner,)).fetchall()
            rows = db.execute('SELECT document FROM wikiskill_jobs WHERE owner=? ORDER BY rowid DESC LIMIT 20',
                (owner,)).fetchall()
            return dict(schema=CATALOGUE_SCHEMA, active_release_id=active['id'] if active else None,
                active_release_sha256=active['sha256'] if active else None,
                releases=[_metadata(validate_release(json.loads(row[0]))) for row in releases],
                jobs=[self._present(json.loads(row[0])) for row in rows])

    def activate(self, owner, body):
        identity(owner)
        require(type(body) is dict and set(body) == {'request_id', 'release_id'})
        uuid_identity(body['request_id'])
        uuid_identity(body['release_id'])
        fingerprint = digest(body)
        with self._transaction() as db:
            prior = db.execute('SELECT request_sha256,document FROM wikiskill_activations WHERE owner=? AND request_id=?',
                (owner, body['request_id'])).fetchone()
            if prior:
                require(prior['request_sha256'] == fingerprint, 'animation_wikiskill_request_conflict', 409)
                return json.loads(prior['document'])
            release = self._release(db, owner, body['release_id'])
            receipt = dict(schema=ACTIVATION_SCHEMA, owner=owner, request_id=body['request_id'],
                release_id=release['id'], release_sha256=release['sha256'], activated_at=self.clock())
            db.execute('INSERT INTO wikiskill_activations VALUES (?,?,?,?)',
                (owner, body['request_id'], fingerprint, _json(receipt)))
            db.execute('INSERT INTO wikiskill_active VALUES (?,?,?) ON CONFLICT(owner) DO UPDATE SET release_id=excluded.release_id,activated_at=excluded.activated_at',
                (owner, release['id'], receipt['activated_at']))
            return deepcopy(receipt)

    def activation(self, owner, request_id):
        identity(owner)
        uuid_identity(request_id)
        with self._transaction() as db:
            row = db.execute('SELECT document FROM wikiskill_activations WHERE owner=? AND request_id=?',
                (owner, request_id)).fetchone()
            require(row is not None, 'animation_wikiskill_request_not_found', 404)
            return json.loads(row[0])

    recover_activation = activation
