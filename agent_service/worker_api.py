"""One-attempt Worker capsule API; host code supplies isolation and native driver.

No default engine, executable, network, model credential or stop controller is
constructed here. The API never accepts these settings from a task. A real host
must assemble and verify those dependencies before its capsule can be ready.
"""
from __future__ import annotations

from .profiles.video_animation_film_module_mixed import FILM_PREVIEW_PROFILES

from contextlib import asynccontextmanager, closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import stat
import threading
import time

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.requests import ClientDisconnect

from .contracts import (MAX_ARTIFACT_BYTES, MAX_INPUT_METADATA_BYTES, ExecutionEnvelope, InlineFile,
                        StagedInputFile, ProfilePolicy, ServiceError, TERMINAL_STATES,
                        WireModel, WorkerResult, canonical_bytes, sign_receipt, uses_staged_inputs)
from .engines import EngineRequest, NativeOutcome, StopEvidence
from .execution_budget import native_execution_window
from .artifacts import freeze_files, frozen_manifest, unique_paths
from .staging import ExecutionContext, stage_inputs
from .input_inbox import InputInbox
from .transport import MAX_WORKER_WIRE_BYTES
from .diagnostics import STAGED_JOINT_PLAN_OUTPUT_CODES, log_execution_failure
from .worker_events import (OUTPUT_FAILURE_STAGES, JSON_FAILURE_REASONS, JAVASCRIPT_OUTPUT_FILE_CODES,
                            FILM_COLLECTION_FAILURES, FILM_PREVIEW_FAILURES)
from .learning_source_validation import SYNTAX_ERROR


_SCHEMA_OUTPUT_CODES = frozenset({'reference_learning_protocol_invalid','reference_learning_result_binding_mismatch',
    'spatial_rendering_intent_invalid', 'spatial_rendering_feature_unknown',
    'film_module_path_invalid',
    'reference_learning_input_binding_mismatch','reference_learning_source_changed','invalid_video_source',
    'learning_source_manifest_invalid', 'learning_source_utf8_invalid', 'worker_output_invalid'}) | STAGED_JOINT_PLAN_OUTPUT_CODES
_FILE_OUTPUT_CODES = frozenset({'learning_output_manifest_file_invalid', 'learning_source_file_invalid'})


def _output_failure_diagnostic(stage, error):
    """Fixed labels and numeric locations only; no exception/source strings."""
    details = getattr(error, 'details', None)
    details = details if type(details) is dict else {}
    code = getattr(error, 'code', None)
    diagnostic = dict(stage=stage if type(stage) is str and stage in OUTPUT_FAILURE_STAGES else 'unknown',
        classification='handoff_failure')
    if code in ('invalid_video_json', 'learning_output_json_invalid') or isinstance(error, json.JSONDecodeError):
        diagnostic['classification'] = 'invalid_json'
        reason = details.get('reason')
        diagnostic['reason'] = reason if type(reason) is str and reason in JSON_FAILURE_REASONS else 'strict_json'
    elif code == SYNTAX_ERROR:
        diagnostic['classification'] = 'invalid_javascript'
        path = details.get('path')
        if type(path) is str and path in JAVASCRIPT_OUTPUT_FILE_CODES:
            diagnostic['file'] = JAVASCRIPT_OUTPUT_FILE_CODES[path]
    elif type(code) is str and code in _SCHEMA_OUTPUT_CODES:
        diagnostic['classification'] = 'invalid_output_contract'
    elif isinstance(error, OSError) or (type(code) is str and code in _FILE_OUTPUT_CODES):
        diagnostic['classification'] = 'output_io_failure'
    elif (diagnostic['stage'] == 'collect_output' and isinstance(error, ServiceError)
          and type(code) is str and code in FILM_COLLECTION_FAILURES):
        diagnostic['reason'] = code
        preview = details.get('preview_error')
        if (code == 'film_preview_final_draft_unseen' and type(preview) is str
                and preview in FILM_PREVIEW_FAILURES):
            diagnostic['preview_error'] = preview
        return diagnostic
    for key in ('line','column','offset'):
        value = details.get(key, getattr(error, {'line':'lineno','column':'colno','offset':'pos'}[key], None))
        if type(value) is int and 0 <= value <= 2**31-1:
            diagnostic[key] = value
    return diagnostic


def _native_deadline(timestamp: float) -> datetime:
    """Convert an exact envelope clock inward to native microsecond precision.

    fromtimestamp rounds to the nearest microsecond, which can exceed the exact
    scoped model grant by a fraction of a microsecond. Only the native datetime
    is shortened; the authoritative envelope, lease and watchdog keep their
    original float values.
    """
    deadline = datetime.fromtimestamp(timestamp, timezone.utc)
    if deadline.timestamp() > timestamp:
        deadline -= timedelta(microseconds=1)
    return deadline


class LeaseRequest(WireModel):
    fence: int = Field(ge=1)
    lease_expires_at: float


class CapsuleLock:
    """Lifetime OS lock; unresolved execution cannot be reclaimed by another app."""
    def __init__(self, path):
        self.path, self.stream = path, None

    def acquire(self):
        flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
        descriptor = os.open(self.path, flags, 0o600)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(descriptor)
            raise RuntimeError('Unsafe capsule lock')
        self.stream = os.fdopen(descriptor, 'r+b')
        try:
            if os.name == 'nt':
                import msvcrt
                if self.path.stat().st_size == 0:
                    self.stream.write(b'0')
                    self.stream.flush()
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.stream.close()
            self.stream = None
            raise RuntimeError('Worker capsule already owned') from None

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None


class WorkerHost:
    def __init__(self, policy: ProfilePolicy, driver, control_dir: Path, workspace_root: Path,
                 receipt_key: bytes, *, clock=time.time, output_name='output.json'):
        from .contracts import safe_name
        self.policy, self.driver = policy, driver
        self.control_dir, self.workspace_root = Path(os.path.abspath(control_dir)), Path(os.path.abspath(workspace_root))
        if (self.control_dir == self.workspace_root or self.control_dir in self.workspace_root.parents
                or self.workspace_root in self.control_dir.parents or len(receipt_key) < 32):
            raise ValueError('Worker control and domain storage must be separate')
        self.receipt_key, self.clock, self.output_name = receipt_key, clock, safe_name(output_name)
        self._guard, self._cancel = threading.RLock(), threading.Event()
        self._thread = None
        self._lock = None
        self._state = None
        self._storage_failed = False
        self._cancel_cause = None
        self._inbox = InputInbox(self.control_dir)
        self._staging_blocked = False

    @staticmethod
    def _checked_directory(path):
        for part in (*reversed(path.parents), path):
            if part.exists() and (part.is_symlink() or getattr(part.lstat(), 'st_file_attributes', 0) & 0x400):
                raise RuntimeError('Worker storage contains a link')
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.is_dir():
            raise RuntimeError('Worker storage is not a directory')

    def _check_control_file(self, path):
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, 'st_file_attributes', 0) & 0x400
                    or os.name != 'nt' and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
                raise RuntimeError('Unsafe Worker control file')

    def initialize(self):
        self._checked_directory(self.control_dir)
        self._checked_directory(self.workspace_root)
        info = self.control_dir.stat()
        if os.name != 'nt' and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise RuntimeError('Worker control directory must be private and host-owned')
        for name in ('capsule.lock', 'execution.sqlite', 'execution.sqlite-journal', 'execution.sqlite-wal', 'execution.sqlite-shm',
                     'input-inbox.sqlite', 'input-inbox.sqlite-journal', 'input-inbox.sqlite-wal', 'input-inbox.sqlite-shm'):
            self._check_control_file(self.control_dir / name)
        self._lock = CapsuleLock(self.control_dir / 'capsule.lock')
        self._lock.acquire()
        try:
            with closing(sqlite3.connect(self.control_dir / 'execution.sqlite')) as con:
                with con:
                    con.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)')
                    con.execute('CREATE TABLE IF NOT EXISTS immutable_envelope (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)')
                    row = con.execute('SELECT data FROM state WHERE id=1').fetchone()
            (self.control_dir / 'execution.sqlite').chmod(0o600)
            if row is not None:
                self._state = json.loads(row[0])
                if self._state.get('staged_envelope') is True:
                    with closing(sqlite3.connect(self.control_dir / 'execution.sqlite')) as con:
                        self._state['envelope'] = json.loads(con.execute(
                            'SELECT data FROM immutable_envelope WHERE id=1').fetchone()[0])
                if self._state['state'] not in TERMINAL_STATES:
                    changed = self._copy_state()
                    changed['state'] = 'quarantined'
                    changed['result'] = WorkerResult(state='quarantined', error_code='worker_restart_unresolved').model_dump()
                    self._commit(changed)
            # A process restart cannot infer that an interrupted upload or
            # admission is reusable. The same physical capsule stays consumed.
            self._staging_blocked = self._inbox.initialize()
        except BaseException:
            self._lock.close()
            raise

    def _write(self, state):
        # This DB is host-owned, never mounted into the untrusted Agent runtime.
        with closing(sqlite3.connect(self.control_dir / 'execution.sqlite')) as con:
            with con:
                if uses_staged_inputs(self.policy) and 'envelope' in state:
                    saved = con.execute('SELECT 1 FROM immutable_envelope WHERE id=1').fetchone()
                    if saved is None:
                        con.execute('INSERT INTO immutable_envelope VALUES(1,?)',
                                    (canonical_bytes(state['envelope']).decode('utf-8'),))
                    # Progress/lease events never rewrite a large immutable
                    # descriptor manifest into the journal on every event.
                    state = {key: value for key, value in state.items() if key != 'envelope'}
                    state['staged_envelope'] = True
                con.execute('INSERT INTO state(id,data) VALUES (1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                            (canonical_bytes(state).decode('utf-8'),))

    def _commit(self, state):
        try:
            self._write(state)
        except Exception:
            self._storage_failed = True
            self._cancel_cause = 'worker_storage_failed'
            self._cancel.set()
            raise ServiceError('worker_storage_failed', 503) from None
        self._state = state

    def _save(self):
        # Test/diagnostic seeding only; live mutations use commit-before-expose.
        self._commit(deepcopy(self._state))

    def _copy_state(self):
        if uses_staged_inputs(self.policy):
            return dict(deepcopy({key: value for key, value in self._state.items() if key != 'envelope'}),
                        envelope=self._state['envelope'])
        return deepcopy(self._state)

    def capabilities(self):
        with self._guard:
            try:
                value = self.driver.ready
                native_ready = value() is True if callable(value) else value is True
            except Exception:
                native_ready = False
            contextual = (callable(getattr(self.driver, 'execute_with_context', None))
                          and callable(getattr(self.driver, 'release_context', None)))
            if self.policy.output_schema != 'text-output.v1' and not contextual:
                native_ready = False
            return dict(api_version='1', **self.policy.pins(), ready=self.policy.enabled and native_ready and self._state is None and not self._storage_failed and not self._staging_blocked and not self._cancel.is_set(),
                        supports_inputs=self.policy.supports_inputs and contextual,
                        native_resume=False, checkpoint_formats=['workspace-tree.v1'] if self.policy.supports_inputs else [],
                        publication_authorized=False)

    def _matching(self, attempt_id):
        if self._state is None or self._state['envelope']['attempt_id'] != attempt_id:
            raise ServiceError('execution_not_found', 404)

    def status(self, attempt_id):
        with self._guard:
            self._matching(attempt_id)
            return dict(attempt_id=attempt_id, state='quarantined' if self._storage_failed else self._state['state'],
                        request_sha256=self._state['request_sha256'])

    def start(self, envelope):
        with self._guard:
            if self._state is not None:
                if self._state['request_sha256'] != envelope.request_sha256:
                    raise ServiceError('execution_conflict', 409)
                return self.status(envelope.attempt_id)
            self._validate_envelope(envelope)
            if any(isinstance(item, StagedInputFile) for item in envelope.inputs):
                self._live_staging(envelope.attempt_id)
                self._inbox.require_complete(envelope)
            elif self._inbox.envelope is not None:
                raise ServiceError('execution_conflict', 409)
            changed = dict(envelope=envelope.model_dump(), request_sha256=envelope.request_sha256,
                               state='running', result=None, events=[], lease_expires_at=envelope.lease_expires_at)
            self._commit(changed)  # Durable identity exists before any native API.
            self._thread = threading.Thread(target=self._execute, args=(envelope,), daemon=True,
                                            name='agent-capsule-' + envelope.attempt_id)
            self._thread.start()
            return self.status(envelope.attempt_id)

    def _validate_envelope(self, envelope, *, require_ready=True):
        capabilities = self.capabilities()
        available = (capabilities['ready'] if require_ready else
            self.policy.enabled and self._state is None and not self._storage_failed
            and not self._staging_blocked and not self._cancel.is_set()
            and (self.policy.output_schema == 'text-output.v1'
                 or callable(getattr(self.driver, 'execute_with_context', None))
                 and callable(getattr(self.driver, 'release_context', None))))
        if not available:
            raise ServiceError('worker_not_ready', 503)
        if (not self.policy.matches(envelope)
                or self.driver.engine != envelope.engine
                or envelope.task_schema != self.policy.task_schema
                or envelope.output_schema != self.policy.output_schema
                or any(getattr(envelope, key) != value
                       for key, value in self.policy.execution_limits().items())):
            raise ServiceError('execution_pins_mismatch', 422)
        if envelope.deadline_at <= self.clock() or envelope.lease_expires_at <= self.clock():
            raise ServiceError('execution_expired', 409)
        if envelope.lease_expires_at > envelope.deadline_at + 45 or envelope.lease_expires_at > self.clock() + 300:
            raise ServiceError('invalid_lease', 422)
        self.policy.task_validator(envelope.task)
        from .profiles import implementation_for_binding
        profile = implementation_for_binding(self.policy)
        if (profile.task_schema != envelope.task_schema or profile.output_schema != envelope.output_schema):
            raise ServiceError('execution_schema_mismatch', 422)
        profile.validate_task(envelope.task)
        if (envelope.inputs or envelope.checkpoint_inputs) and not capabilities['supports_inputs']:
            raise ServiceError('input_staging_not_ready', 422)
        if bool(envelope.checkpoint_inputs) and envelope.checkpoint_ref is None:
            raise ServiceError('invalid_checkpoint_reference', 422)
        files = [*envelope.inputs, *envelope.checkpoint_inputs]
        if len(files) > envelope.max_input_files:
            raise ServiceError('input_size_limit', 413)
        unique_paths(item.name for item in envelope.inputs)
        unique_paths(item.name for item in envelope.checkpoint_inputs)
        staged = any(isinstance(item, StagedInputFile) for item in envelope.inputs)
        if uses_staged_inputs(self.policy) and envelope.inputs and not staged:
            raise ServiceError('staged_input_required', 422)
        if staged and len({item.input_id for item in envelope.inputs}) != len(envelope.inputs):
            raise ServiceError('invalid_inputs', 422)
        if staged and any(item.size > envelope.max_input_bytes for item in envelope.inputs):
            raise ServiceError('input_size_limit', 413)
        size = (sum(item.size for item in envelope.inputs) if staged else
                sum(len(item.content(limit=envelope.max_input_bytes)) for item in envelope.inputs))
        size += sum(len(item.content(limit=envelope.max_artifact_file_bytes))
                    for item in envelope.checkpoint_inputs)
        if size > envelope.max_input_total_bytes:
            raise ServiceError('input_size_limit', 413)

    def _validate_staging_envelope(self, envelope):
        self._validate_envelope(envelope)

    def begin_staging(self, envelope):
        with self._guard:
            if self._state is not None:
                raise ServiceError('execution_conflict', 409)
            self._validate_staging_envelope(envelope)
            if self._inbox.envelope is not None:
                self._live_staging(self._inbox.envelope.attempt_id)
            if not envelope.inputs or not all(isinstance(item, StagedInputFile) for item in envelope.inputs):
                raise ServiceError('staged_input_required', 422)
            if len(canonical_bytes(envelope.model_dump())) > MAX_INPUT_METADATA_BYTES:
                raise ServiceError('request_too_large', 413)
            return self._inbox.bind(envelope)

    def _live_staging(self, attempt_id):
        self._inbox.matching(attempt_id)
        if (self._state is not None or self._staging_blocked or self._storage_failed or self._cancel.is_set()
                or self.clock() >= min(self._inbox.envelope.deadline_at, self._inbox.lease_expires_at)):
            raise ServiceError('staged_input_expired', 409)

    def staging_status(self, attempt_id):
        with self._guard:
            self._live_staging(attempt_id)
            return self._inbox.status(attempt_id)

    def renew_staging(self, attempt_id, lease):
        with self._guard:
            self._live_staging(attempt_id)
            if (not math.isfinite(lease.lease_expires_at) or lease.lease_expires_at <= 0
                    or lease.lease_expires_at > min(self._inbox.envelope.deadline_at + 45, self.clock() + 300)):
                raise ServiceError('invalid_lease', 422)
            self._inbox.renew(attempt_id, lease.fence, lease.lease_expires_at)
            return dict(request_sha256=self._inbox.request_sha256)

    def open_staged_upload(self, attempt_id, index):
        with self._guard:
            self._live_staging(attempt_id)
            return self._inbox.open(attempt_id, index)

    def write_staged_upload(self, upload, chunk):
        with self._guard:
            self._live_staging(self._inbox.envelope.attempt_id)
            self._inbox.write(upload, chunk)

    def finish_staged_upload(self, upload):
        with self._guard:
            self._live_staging(self._inbox.envelope.attempt_id)
            return self._inbox.finish(upload)

    def abort_staged_upload(self, upload):
        with self._guard:
            self._inbox.abort(upload)

    def renew(self, attempt_id, lease):
        with self._guard:
            self._matching(attempt_id)
            e = self._state['envelope']
            if (lease.fence != e['fence'] or self._state['state'] in TERMINAL_STATES
                    or self.clock() >= self._state['lease_expires_at'] or self._cancel.is_set()
                    or not math.isfinite(lease.lease_expires_at)
                    or not self._state['lease_expires_at'] <= lease.lease_expires_at <= min(e['deadline_at'] + 45, self.clock() + 300)):
                raise ServiceError('worker_lease_rejected', 409)
            changed = self._copy_state()
            changed['lease_expires_at'] = lease.lease_expires_at
            self._commit(changed)
            return self.status(attempt_id)

    def cancel(self, attempt_id):
        with self._guard:
            if self._state is None and self._inbox.envelope is not None:
                self._inbox.matching(attempt_id)
                self._cancel_cause = self._cancel_cause or 'user_cancel'
                self._cancel.set()
                self._inbox.cleanup()
                return dict(attempt_id=attempt_id, state='cancelling',
                            request_sha256=self._inbox.request_sha256)
            self._matching(attempt_id)
            if self._state['state'] not in TERMINAL_STATES:
                self._cancel_cause = self._cancel_cause or 'user_cancel'
                self._cancel.set()
                changed = self._copy_state()
                changed['state'] = 'cancelling'
                self._commit(changed)
            return self.status(attempt_id)

    def result(self, attempt_id):
        with self._guard:
            self._matching(attempt_id)
            if self._storage_failed:
                return WorkerResult(state='quarantined', error_code='worker_storage_failed').model_dump()
            if self._state['result'] is None:
                raise ServiceError('result_not_ready', 409)
            return self._state['result']

    def events(self, attempt_id, after, limit=100):
        if (type(after) is not int or after < 0
                or type(limit) is not int or not 1 <= limit <= 100):
            raise ServiceError('invalid_cursor', 422)
        with self._guard:
            self._matching(attempt_id)
            if after > len(self._state['events']):
                raise ServiceError('invalid_cursor', 409)
            items = deepcopy(self._state['events'][after:after + limit])
            next_cursor = items[-1]['seq'] if items else after
            return {'attempt_id': attempt_id, 'request_sha256': self._state['request_sha256'],
                    'items': items, 'next_cursor': next_cursor,
                    'has_more': next_cursor < len(self._state['events'])}

    def _emit(self, event):
        # Native tool data/prose is never forwarded to the business event stream.
        kind = event.get('type') if isinstance(event, dict) else None
        if kind not in {'pi_event', 'runtime_finished', 'engine_started', 'engine_progress'}:
            return
        with self._guard:
            changed = self._copy_state()
            events = changed['events']
            if len(events) < 495:  # Reserve five fixed diagnostic events for a failed handoff.
                events.append({'seq': len(events) + 1, 'type': 'engine.progress', 'payload': {'event': kind}})
                self._commit(changed)

    def _record_output_failure(self, stage, error):
        diagnostic = _output_failure_diagnostic(stage, error)
        with self._guard:
            changed = self._copy_state()
            changed['output_failure'] = diagnostic
            events = changed['events']
            # These use the existing public event/phase/code/count vocabulary.
            # Keep the signed WorkerResult and historical result identities intact.
            payloads = [dict(event='output_validation_failed', phase=diagnostic['stage'],
                code=diagnostic['classification'])]
            if 'reason' in diagnostic:
                payloads.append(dict(event='output_validation_reason', phase=diagnostic['stage'],
                    code=diagnostic['reason']))
            if 'preview_error' in diagnostic:
                payloads.append(dict(event='output_validation_reason', phase=diagnostic['stage'],
                    code=diagnostic['preview_error']))
            if 'file' in diagnostic:
                payloads.append(dict(event='output_validation_file', phase=diagnostic['stage'],
                    code=diagnostic['file']))
            syntax = diagnostic['classification'] == 'invalid_javascript'
            prefix = 'javascript_' if syntax else 'json_'
            locations = ('line', 'column') if syntax else ('line', 'column', 'offset')
            payloads.extend(dict(event='output_validation_location', phase=diagnostic['stage'],
                code=prefix+key, count=diagnostic[key]) for key in locations if key in diagnostic)
            for payload in payloads:
                if len(events) >= 500:
                    break
                events.append(dict(seq=len(events)+1, type='engine.progress', payload=payload))
            self._commit(changed)

    def _execute(self, envelope):
        finished = threading.Event()
        native = None
        context = ExecutionContext()
        request = None
        context_released = False
        unmount_failed = False
        stage = 'stage_inputs'
        workspace = self.workspace_root / envelope.attempt_id
        def watch():
            while not finished.wait(0.05):
                with self._guard:
                    if self.clock() >= min(envelope.deadline_at, self._state['lease_expires_at']):
                        if not self._cancel.is_set():
                            self._cancel_cause = 'timed_out' if self.clock() >= envelope.deadline_at else 'worker_lease_expired'
                        self._cancel.set()
        watchdog = threading.Thread(target=watch, daemon=True)
        watchdog.start()
        try:
            from .profiles import implementation_for_binding
            profile = implementation_for_binding(self.policy)
            staged_input = staged_checkpoint = None
            if envelope.inputs:
                staged_input = stage_inputs(self.control_dir / 'input-sources',
                    envelope.attempt_id, envelope.inputs, max_bytes=envelope.max_input_total_bytes,
                    max_file_bytes=envelope.max_input_bytes, max_files=envelope.max_input_files,
                    subtree='inputs', source_root=self._inbox.root)
                context = ExecutionContext(inputs=staged_input)
            if envelope.checkpoint_inputs:
                staged_checkpoint = stage_inputs(self.control_dir / 'checkpoint-sources',
                    envelope.attempt_id, envelope.checkpoint_inputs, max_bytes=envelope.max_input_total_bytes,
                    max_file_bytes=envelope.max_artifact_file_bytes, max_files=envelope.max_input_files,
                    subtree='base')
            stage = 'build_prompt'
            context = ExecutionContext(inputs=staged_input, checkpoint=staged_checkpoint,
                                       prompt=profile.build_prompt(envelope.task))
            stage = 'validate_request'
            now = self.clock()
            try:
                seconds, deadline = native_execution_window(self.policy, envelope.deadline_at, now)
            except ValueError as exc:
                raise ServiceError(str(exc), 409) from None
            request = EngineRequest(envelope.attempt_id, envelope.profile, envelope.task,
                seconds, _native_deadline(deadline))
            execute_context = getattr(self.driver, 'execute_with_context', None)
            stage = 'execute_native'
            native = (execute_context(request, workspace, self._emit, self._cancel, context=context)
                      if callable(execute_context) else self.driver.execute(request, workspace, self._emit, self._cancel))
            stage = 'validate_completion'
            if type(native) is not NativeOutcome or native.stopped is not True or not native.resource_ids:
                raise ServiceError('writers_not_stopped', 503)
            state = native.status if native.status in TERMINAL_STATES else 'failed'
            if self._cancel.is_set():
                state = ('timed_out' if self.clock() >= envelope.deadline_at else
                         'cancelled' if self._cancel_cause == 'user_cancel' else 'failed')
            artifacts = []
            if state in {'completed', 'needs_input'}:
                stage = 'collect_output'
                proof = StopEvidence(envelope.attempt_id, True, native.resource_ids)
                if envelope.output_schema == 'text-output.v1' and native.output is not None:
                    value = ({'schema_version': '1', 'text': native.output}
                             if type(native.output) is str else native.output)
                    self._validate_text_output(value)
                    artifacts.append(InlineFile.from_bytes('response.json', canonical_bytes(value)))
                elif state == 'completed' or envelope.output_schema != 'text-output.v1':
                    collect_with_evidence = getattr(profile, 'collect_output_with_host_evidence', None)
                    if callable(collect_with_evidence):
                        collect_evidence = getattr(self.driver, 'collect_tool_evidence', None)
                        if not callable(collect_evidence):
                            raise ServiceError('skill_tool_observer_unavailable', 503)
                        artifacts = collect_with_evidence(workspace, envelope, proof,
                                                          collect_evidence(request))
                    else:
                        artifacts = profile.collect_output(workspace, envelope, proof)
            usage = native.usage
            if (state == 'completed' and (envelope.profile, envelope.profile_revision) in FILM_PREVIEW_PROFILES):
                from .character_delivery import host_usage
                usage = host_usage(self.driver, envelope, usage)
            try:
                stage = 'release_context'
                self._release_context(request, context)
            except Exception:
                unmount_failed = True
                raise
            context_released = True
            if state in {'completed', 'needs_input'}:
                stage = 'freeze_artifacts'
                artifacts = freeze_files(artifacts, envelope, proof)
                # The frozen bytes, rather than Agent-written manifest claims,
                # become both the signed result and the control-plane handoff.
                stage = 'freeze_manifest'
                self._freeze_manifest(envelope, artifacts)
            stage = 'sign_result'
            code = self._cancel_cause if state == 'failed' and self._cancel_cause else native.error_code
            result = WorkerResult(state=state, error_code=code, usage=usage, artifacts=artifacts)
            receipt = sign_receipt(envelope, result, self.receipt_key, native.resource_ids, self.clock())
            result = result.model_copy(update={'stop_receipt': receipt})
        except Exception as error:
            log_execution_failure('worker_host', stage, error)
            try:
                self._record_output_failure(stage, error)
            except Exception:
                pass  # Diagnostic persistence never changes stop/cleanup policy.
            # Output failure after proven stop is a failed handoff, not an
            # unresolved writer. It must not permanently consume the queue slot.
            if (not unmount_failed and type(native) is NativeOutcome
                    and native.stopped is True and native.resource_ids):
                try:
                    if not context_released:
                        self._release_context(request, context)
                        context_released = True
                    from .diagnostics import SAFE_OUTPUT_CODES
                    code = getattr(error, 'code', None)
                    result = WorkerResult(state='failed', usage=native.usage, error_code=(
                        code if type(code) is str and code in SAFE_OUTPUT_CODES else 'worker_output_invalid'))
                    result = result.model_copy(update={'stop_receipt': sign_receipt(envelope, result,
                        self.receipt_key, native.resource_ids, self.clock())})
                except Exception as release_error:
                    log_execution_failure('worker_host', 'release_context', release_error)
                    result = WorkerResult(state='quarantined', error_code='worker_execution_unresolved')
            else:
                result = WorkerResult(state='quarantined', error_code='worker_execution_unresolved')
        finally:
            finished.set()
            watchdog.join(timeout=1)
            if (context_released and type(native) is NativeOutcome
                    and native.stopped is True and native.resource_ids):
                for staged in (context.inputs, context.checkpoint):
                    if staged is not None:
                        try:
                            staged.cleanup()
                        except Exception:
                            # Sources may remain for operator cleanup; failure
                            # never upgrades an uncertain writer to stopped.
                            pass
        with self._guard:
            # Recheck cancel under the same lock as publishing the final result.
            if self._cancel.is_set() and result.state in {'completed', 'needs_input'}:
                state = ('timed_out' if self.clock() >= envelope.deadline_at else
                         'cancelled' if self._cancel_cause == 'user_cancel' else 'failed')
                result = WorkerResult(state=state, error_code=self._cancel_cause, usage=result.usage)
                result = result.model_copy(update={'stop_receipt': sign_receipt(envelope, result,
                    self.receipt_key, native.resource_ids, self.clock())})
            changed = self._copy_state()
            changed['state'], changed['result'] = result.state, result.model_dump()
            try:
                self._commit(changed)
            except ServiceError:
                pass  # storage failure remains fenced and never exposes success

    def _release_context(self, request, context):
        release = getattr(self.driver, 'release_context', None)
        if callable(release):
            if release(request) is not None:
                raise ServiceError('input_unmount_unverified', 503)
        elif context.input_root is not None or context.checkpoint_root is not None:
            raise ServiceError('input_unmount_unverified', 503)

    def _freeze_manifest(self, envelope, files):
        """One private, immutable host manifest, after exact stop evidence."""
        body = frozen_manifest(envelope.job_id, envelope.attempt_id,
            [dict(name=file.name, sha256=file.sha256, size=len(file.content(limit=envelope.max_artifact_file_bytes)))
             for file in files])
        target = self.control_dir / 'artifact-manifest.json'
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
        descriptor = os.open(target, flags, 0o400)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(canonical_bytes(body))
            stream.flush()
            os.fsync(stream.fileno())
        return body

    @staticmethod
    def _validate_text_output(value):
        if (type(value) is not dict or set(value) != {'schema_version', 'text'}
                or value['schema_version'] != '1' or type(value['text']) is not str
                or len(canonical_bytes(value)) > 1024 * 1024):
            raise ServiceError('worker_output_invalid', 422)

    def close(self):
        self._cancel_cause = self._cancel_cause or 'worker_host_shutdown'
        self._cancel.set()
        if self._thread:
            self._thread.join(timeout=5)
        # Keep ownership for this process if native execution cannot be stopped.
        if self._lock and (self._thread is None or not self._thread.is_alive()):
            try:
                self._inbox.cleanup()
            except Exception:
                pass  # Retain unsafe sources for the outer exact-resource cleanup.
            self._lock.close()


def create_worker_app(host: WorkerHost, token: str):
    if len(token.encode()) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ValueError('Dedicated worker token required')

    @asynccontextmanager
    async def lifespan(app):
        host.initialize()
        try:
            yield
        finally:
            host.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def auth(request, call_next):
        if not hmac.compare_digest(request.headers.get('authorization', '').encode(), ('Bearer ' + token).encode()):
            return JSONResponse({'detail': {'code': 'authentication_required'}}, status_code=401)
        # The binary inbox route consumes and bounds each chunk directly on
        # disk. Never prebuffer that body, let alone an entire input library.
        binary = request.method == 'PUT' and re.fullmatch(
            r'/v1/staged-inputs/[0-9a-f-]{36}/[0-9]{1,5}', request.url.path)
        if binary:
            return await call_next(request)
        # Bound allocation even for a malicious authenticated control client.
        size = 0
        chunks = []
        async for chunk in request.stream():
            size += len(chunk)
            bound = MAX_INPUT_METADATA_BYTES if request.url.path.startswith('/v1/staged-inputs/') else MAX_WORKER_WIRE_BYTES
            if size > bound:
                return JSONResponse({'detail': {'code': 'request_too_large'}}, status_code=413)
            chunks.append(chunk)
        request._body = b''.join(chunks)
        return await call_next(request)

    @app.exception_handler(ServiceError)
    async def error(request, exc):
        return JSONResponse({'detail': {'code': exc.code}}, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation(request, exc):
        return JSONResponse({'detail': {'code': 'invalid_request'}}, status_code=422)

    @app.get('/v1/capabilities')
    def caps():
        return host.capabilities()

    @app.put('/v1/staged-inputs/{attempt_id}', status_code=202)
    def begin_staging(attempt_id: str, envelope: ExecutionEnvelope):
        if attempt_id != envelope.attempt_id:
            raise ServiceError('execution_identity_mismatch', 422)
        return host.begin_staging(envelope)

    @app.get('/v1/staged-inputs/{attempt_id}')
    def staging_status(attempt_id: str):
        return host.staging_status(attempt_id)

    @app.post('/v1/staged-inputs/{attempt_id}/lease')
    def staging_lease(attempt_id: str, body: LeaseRequest):
        return host.renew_staging(attempt_id, body)

    @app.put('/v1/staged-inputs/{attempt_id}/{index}', status_code=201)
    async def upload_staged_input(attempt_id: str, index: int, request: Request):
        upload = host.open_staged_upload(attempt_id, index)
        try:
            async for chunk in request.stream():
                host.write_staged_upload(upload, chunk)
            return host.finish_staged_upload(upload)
        except ClientDisconnect:
            raise ServiceError('staged_upload_interrupted', 422) from None
        finally:
            host.abort_staged_upload(upload)

    @app.put('/v1/executions/{attempt_id}', status_code=202)
    def start(attempt_id: str, envelope: ExecutionEnvelope):
        if attempt_id != envelope.attempt_id:
            raise ServiceError('execution_identity_mismatch', 422)
        return host.start(envelope)

    @app.get('/v1/executions/{attempt_id}')
    def status(attempt_id: str):
        return host.status(attempt_id)

    @app.post('/v1/executions/{attempt_id}/lease')
    def lease(attempt_id: str, body: LeaseRequest):
        return host.renew(attempt_id, body)

    @app.post('/v1/executions/{attempt_id}/cancel')
    def cancel(attempt_id: str):
        return host.cancel(attempt_id)

    @app.get('/v1/executions/{attempt_id}/result')
    def result(attempt_id: str):
        return host.result(attempt_id)

    @app.get('/v1/executions/{attempt_id}/events')
    def events(attempt_id: str, after: int = 0, limit: int = 100):
        return host.events(attempt_id, after, limit)

    return app
