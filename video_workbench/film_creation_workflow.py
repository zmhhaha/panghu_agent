"""Reconcile durable film children using the shared Agent and renderer services.

There is no fallback author, scene MP4 renderer or independent execution daemon.
An uncertain paid admission is only looked up by its original immutable key.
"""
import logging
import math
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_film_module import PROFILE as HISTORICAL_PROFILE
from agent_service.profiles.video_animation_film_module_mixed import PROFILE, FILM_CHARACTER_PROFILE_REVISION
from .agent import _uuid
from .film_creation_store import ACTIVE, PENDING_SCHEMA
from .film_production_config import FILM_AUTHOR_TIMEOUTS, author_revision
from .hyperframes_film_limits import MAX_SECONDS

LOG = logging.getLogger(__name__)
_SHA = re.compile(r'[0-9a-f]{64}\Z')
CANCEL_DELAYS = (2, 5, 15, 30)


def stopped_module_job(job, profile=HISTORICAL_PROFILE, profile_revision='1'):
    """A terminal state alone is not evidence that all original writers stopped."""
    attempt, proof, pins = (job.get(name) for name in ('attempt', 'stop_proof', 'pins'))
    if not (job.get('stop_proven') is True and type(attempt) is dict and _uuid(attempt.get('attempt_id'))
            and type(attempt.get('fence')) is int and attempt['fence'] >= 1
            and type(proof) is dict and proof.get('stop_proven') is True
            and proof.get('attempt_id') == attempt['attempt_id']
            and type(proof.get('fence')) is int and proof['fence'] == attempt['fence']
            and type(pins) is dict and pins.get('profile') == profile
            and type(profile_revision) is str and profile_revision in FILM_AUTHOR_TIMEOUTS
            and (profile == PROFILE or profile_revision == '1') and pins.get('profile_revision') == profile_revision
            and all(type(proof.get(name)) is str and _SHA.fullmatch(proof[name])
                for name in ('request_sha256', 'result_sha256'))
            and type(proof.get('resource_ids')) is list and 1 <= len(proof['resource_ids']) <= 64
            and all(type(value) is str and 1 <= len(value) <= 200
                and all(ord(c) >= 32 and ord(c) != 127 for c in value) for value in proof['resource_ids'])
            and len(set(proof['resource_ids'])) == len(proof['resource_ids'])
            and type(proof.get('observed_at')) in {int, float}
            and math.isfinite(proof['observed_at']) and proof['observed_at'] > 0):
        return False
    return True


def module_completion_evidence(op, job):
    """Bind an authenticated Agent completion to this film operation's deadline."""
    from agent_service.contracts import digest
    from agent_service.profiles import video_animation_film_module as historical
    from agent_service.profiles import video_animation_film_module_mixed as mixed

    role = mixed if op['document'].get('schema') == 'video.animation-film-module-input.v2' else historical
    bundle_name = role.PROFILE.replace('.', '-') if role is mixed else 'animation-film-module'
    if not (job.get('job_id') == op['job_id'] and job.get('business_ref') == 'video-film-module:' + op['id']
            and job.get('state') == 'completed' and stopped_module_job(job, role.PROFILE,
                author_revision(op))
            and job.get('not_started') is False and job.get('publication_authorized') is False
            and job.get('error_code') is None and job.get('checkpoint_ref') is None
            and type(job.get('event_cursor')) is int and job['event_cursor'] > 0
            and type(job.get('artifact_manifest_sha256')) is str and _SHA.fullmatch(job['artifact_manifest_sha256'])
            and all(type(job.get(key)) in (int, float) and math.isfinite(job[key])
                    for key in ('created_at', 'deadline_at'))
            and op['created_at'] <= job['created_at'] <= job['stop_proof']['observed_at']
                < job['deadline_at'] <= op['deadline_at']):
        return None
    binding = job['pins'].get('execution_binding')
    if not (type(binding) is dict and binding.get('profile') == role.PROFILE
            and binding.get('profile_revision') == job['pins']['profile_revision']
            and binding.get('bundle_name') == bundle_name
            and type(binding.get('bundle_revision')) is str
            and binding['bundle_revision'] in role.HISTORICAL_BUNDLES
            and role.HISTORICAL_BUNDLES[binding['bundle_revision']][1] == op['configuration']['bundle_manifest_sha256']):
        return None
    if binding.get('sha256') != digest({key: value for key, value in binding.items() if key != 'sha256'}):
        return None
    return {key: job.get(key) for key in ('job_id', 'business_ref', 'state', 'created_at', 'deadline_at',
        'artifact_manifest_sha256', 'attempt', 'stop_proof', 'pins', 'event_cursor', 'stop_proven',
        'not_started', 'publication_authorized', 'error_code', 'checkpoint_ref')}


class _RenderCancellation:
    def __init__(self, check, stopping):
        self.check, self.stopping = check, stopping

    def is_set(self):
        if self.stopping.is_set():
            # Application shutdown is not user cancellation. Abort this local
            # wait while retaining the original remote operation for recovery.
            raise ServiceError('film_creation_restart_pending', 503)
        return self.check()

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while not self.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.stopping.wait(min(.2, remaining))
        return True


class FilmCreationWorkflow:
    def __init__(self, creation_store, gateway, skill_adapter, renderer, *, enabled=False, render_readiness=None,
            resource_client=None, recorded_export_renderer=None, recorded_export_readiness=None,
            git_preview_release=None, git_preview_readiness=None):
        if type(enabled) is not bool:
            raise ValueError('An explicit film creation gate is required')
        self.creation, self.gateway, self.skill_adapter, self.renderer = creation_store, gateway, skill_adapter, renderer
        self.enabled, self.render_readiness = enabled, render_readiness
        self.resource_client = resource_client
        self.recorded_export_renderer = recorded_export_renderer
        self.recorded_export_readiness = recorded_export_readiness
        self.git_preview_release, self.git_preview_readiness = git_preview_release, git_preview_readiness
        self.lock, self.render_lock, self.stopping = threading.Lock(), threading.Lock(), threading.Event()
        self.thread, self.render_thread = None, None

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self.creation, name)

    @property
    def art_repository(self):
        return self.creation.art_repository

    @art_repository.setter
    def art_repository(self, repository):
        # Module preparation and rendering read directly from the inner store.
        self.creation.art_repository = repository

    def readiness(self):
        if not (self.enabled and self.creation.enabled and self.gateway is not None
                and getattr(self.gateway, 'profile', None) == PROFILE
                and getattr(self.gateway, 'profile_revision', '1') == self.creation.configuration['profile_revision']
                and self.skill_adapter is not None and callable(getattr(self.skill_adapter, 'freeze', None))
                and self.renderer is not None and callable(self.render_readiness)):
            raise ServiceError('film_creation_unavailable', 503)
        self.gateway.preflight(time.time() + 30)
        admitted = self.render_readiness()
        if admitted is not True and not (type(admitted) is dict and admitted.get('available') is True):
            raise ServiceError('hyperframes_film_not_admitted', 503)
        value = dict(available=True, renderer_mode='hyperframes-film',
            configuration_sha256=self.creation.configuration_sha256, max_seconds=MAX_SECONDS, fps=24)
        if 'capture_policy' in self.creation.configuration:
            value['capture_policy'] = dict(self.creation.configuration['capture_policy'])
        return value

    def freeze_configuration(self, owner, project_id):
        self.creation.store.project(owner, project_id)
        return self.readiness()

    def git_render_readiness(self):
        if not (self.enabled and self.creation.enabled and self.renderer is not None
                and callable(self.render_readiness)):
            raise ServiceError('film_creation_unavailable', 503)
        admitted = self.render_readiness()
        if admitted is not True and not (type(admitted) is dict and admitted.get('available') is True):
            raise ServiceError('hyperframes_film_not_admitted', 503)

    @property
    def git_preview_available(self):
        return bool(self.enabled and self.creation.enabled and self.renderer is not None
            and self.git_preview_release is not None and callable(self.git_preview_readiness))

    def check_git_preview_readiness(self):
        if not self.git_preview_available:
            raise ServiceError('production_workspace_preview_unavailable', 503)
        admitted = self.git_preview_readiness()
        if admitted is not True and not (type(admitted) is dict and admitted.get('available') is True):
            raise ServiceError('production_workspace_preview_not_admitted', 503)

    def render_git_preview(self, snapshot, *, owner, operation_id, deadline_at, stopping, cancel_event=None):
        def cancelled():
            return (cancel_event is not None and cancel_event.is_set()) or time.time() >= deadline_at

        cancel = _RenderCancellation(cancelled, stopping)
        with tempfile.TemporaryDirectory(prefix='git-preview-', dir=Path(self.creation.store.path).parent) as directory:
            result = self.renderer.render(snapshot, directory, expected_snapshot_sha256=snapshot['sha256'],
                runtime_fingerprint=snapshot['runtime_fingerprint'], trusted_host_sha256=snapshot['trusted_host_sha256'],
                image=snapshot['image'], operation_id=operation_id, owner=owner, cancel_event=cancel)
            path = Path(result['path'])
            if path != Path(directory) / 'video.mp4' or path.is_symlink() or not path.is_file():
                error = ServiceError('film_creation_video_path_invalid', 502)
                error.stop_proven = True
                raise error
            return {key: value for key, value in result.items() if key != 'path'}, path.read_bytes()

    def export_readiness(self):
        """Independent execution gate; this continuation never probes an author."""
        settings = self.creation.recorded_export
        if (not self.enabled or settings is None or settings.enabled is not True
                or self.recorded_export_renderer is None or not callable(self.recorded_export_readiness)):
            raise ServiceError('film_recorded_export_not_configured', 503)
        settings.validate_author_configuration(self.creation.configuration)
        ready = self.recorded_export_readiness()
        if not (type(ready) is dict and ready.get('available') is True):
            raise ServiceError('film_recorded_export_not_admitted', 503)
        return dict(available=True, configuration_sha256=settings.configuration['sha256'])

    def module_reuse_material(self, db, owner, version_id):
        """Forward read-only prefix custody using the caller's transaction."""
        return self.creation.module_reuse_material(db, owner, version_id)

    def module_retry_failure_evidence(self, owner, operation_id):
        """Read the exact stopped native child and its empty artifact inventory."""
        from .production_terminal_module_retry import native_evidence, require
        child = self.creation.operation('module', operation_id)
        require(child.get('owner') == owner and child.get('status') == 'failed'
            and child.get('error') == 'agent_failed' and child.get('stop_proven') is True
            and child.get('job_id') and self.gateway is not None)
        job = self.gateway.lookup(operation_id)
        require(type(job) is dict and job.get('job_id') == child['job_id'])
        self._module_gateway(child)._refs(child['document'], child['input_ref'])
        artifacts = self.gateway._remote(self.gateway.client.artifacts, child['job_id'])
        return native_evidence(child, job, artifacts)

    def recover_module_completion(self, owner, operation_id):
        """Read the original stopped Agent result via its immutable admission key."""
        from .production_module_completion import ERROR
        from .film_creation_store import require

        child = self.creation.operation('module', operation_id, owner)
        require(child['status'] == 'timed_out' and child['error'] == 'film_module_after_deadline'
            and child['stop_proven'] is True and not child['cancel_requested'] and self.gateway is not None,
            ERROR, 409)
        completion = self._verified_module_completion(child, self.gateway.lookup(operation_id))
        gateway = self._module_gateway(child)
        gateway.validate_input_receipt(child['document'], child['input_ref'])
        delivered = gateway.collect(child['job_id'], child['input_sha256'], child['document'],
            expected_manifest_sha256=completion['native']['artifact_manifest_sha256'])
        recovered = dict(completion, package=self.creation.module_result_package(child, delivered))
        if 'revision_evidence' in child:
            recovered['revision_model_delivery'] = gateway.verify_revision_delivery(gateway.poll(child['job_id']))
        return recovered

    def _verified_module_completion(self, op, job):
        from .production_module_completion import ERROR, verify_event
        from .film_creation_store import require

        evidence = module_completion_evidence(op, job)
        require(evidence is not None, ERROR, 409)
        page = self.gateway._remote(self.gateway.client.events, op['job_id'],
            after=evidence['event_cursor'] - 1, limit=1)
        return dict(native=evidence, event=verify_event(evidence, page))

    def source_runtime_policy(self):
        return self.creation.source_runtime_policy()

    def authorize_source_runtime_reuse(self, db, owner, source_run, target_run_id):
        return self.creation.authorize_source_runtime_reuse(db, owner, source_run, target_run_id)

    def source_runtime_configuration_for_child(self, run, phase, index=None):
        return self.creation.source_runtime_configuration_for_child(run, phase, index)

    def preflight_resources(self, owner):
        from .manim_film_admission import validate_producer_capabilities
        configuration = self.creation.configuration or {}
        context = configuration.get('resource_authoring')
        if self.resource_client is None or context is None:
            raise ServiceError('film_resource_not_admitted', 503)
        return validate_producer_capabilities(self.resource_client.capabilities(owner), context)

    def start_module(self, owner, project_id, scene_id, request, idem, *, revision_evidence=None,
                     character_revision=None, canvas_revision=None, canvas_model_limits=None, canvas_candidate=None):
        parent_evidence = None
        if canvas_revision is not None and not isinstance(canvas_revision, dict):
            raise ServiceError('canvas_revision_invalid', 409)
        try:
            existing = self.creation.module_by_request_key(owner, idem)
        except ServiceError as exc:
            if exc.status != 404:
                raise
            existing = None
        if canvas_revision is not None and existing is None:
            # Resolve real service custody before queue admission or any paid call.
            from .canvas_revision import verify_rollback
            with self.creation.store.transaction() as db:
                version, package = self.creation._version(db, owner, canvas_revision['parent_version_id'])
                parent = self.creation._read(db, 'module', version['operation_id'], owner)
            if (version['project_id'] != project_id or version['scene_id'] != scene_id
                    or parent.get('status') != 'completed' or not parent.get('job_id')):
                raise ServiceError('canvas_revision_parent_changed', 409)
            if self.gateway is None:
                raise ServiceError('direction_canvas_unavailable', 503)
            parent_evidence = self.gateway.client.character_views(parent['job_id'])
            verify_rollback(package, parent_evidence, job_id=parent['job_id'])
            if digest(package) != canvas_revision['parent_package_sha256'] or digest(parent_evidence) != canvas_revision['parent_observations_sha256']:
                raise ServiceError('canvas_revision_parent_changed', 409)
        try:
            self.creation.module_by_request_key(owner, idem)
        except ServiceError as exc:
            if exc.status != 404:
                raise
            self.readiness()
            if character_revision == FILM_CHARACTER_PROFILE_REVISION:
                character_gateway = self.gateway.for_profile_revision(character_revision)
                if canvas_model_limits is not None:
                    character_gateway = character_gateway.with_model_limits(canvas_model_limits)
                character_gateway.preflight(
                    time.time() + FILM_AUTHOR_TIMEOUTS[character_revision])
            if revision_evidence is not None:
                self.gateway.for_revision_evidence(revision_evidence).preflight(time.time() + 600)
            if 'resource_authoring' in request:
                self.preflight_resources(owner)
        options = {} if revision_evidence is None else {'revision_evidence': revision_evidence}
        if canvas_candidate is not None:
            options['canvas_candidate'] = canvas_candidate
        if character_revision is not None:
            options['character_revision'] = character_revision
        if canvas_revision is not None:
            options.update(canvas_revision=canvas_revision, canvas_parent_evidence=parent_evidence)
        if canvas_model_limits is not None:
            options['canvas_model_limits'] = canvas_model_limits
        return self.creation.start_module(owner, project_id, scene_id, request, idem, **options)

    def start_render(self, owner, project_id, request, idem):
        try:
            self.creation.render_by_request_key(owner, idem)
        except ServiceError as exc:
            if exc.status != 404:
                raise
            if 'execution_mode' in request:
                self.export_readiness()
            else:
                self.readiness()
        return self.creation.start_render(owner, project_id, request, idem)

    def start(self):
        active = self.enabled or bool(self.creation.active_operations())
        if self.thread is None and active:
            self.thread = threading.Thread(target=self._run, args=('module',), name='video-film-module-reconcile', daemon=True)
            self.thread.start()
        if self.render_thread is None and active:
            self.render_thread = threading.Thread(target=self._run, args=('render',), name='video-film-render-reconcile', daemon=True)
            self.render_thread.start()

    def stop(self):
        self.stopping.set()
        for worker in (self.thread, self.render_thread):
            if worker is not None:
                worker.join(timeout=12)

    def _run(self, kind):
        while not self.stopping.is_set():
            try:
                self._tick_kind(kind)
            except sqlite3.OperationalError as error:
                primary_code = getattr(error, 'sqlite_errorcode', 0) & 0xFF
                if primary_code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise
                LOG.warning('Film %s reconciliation will retry after SQLite contention: %s', kind, error)
            self.stopping.wait(2)

    def tick(self):
        """One synchronous reconciliation pass, also useful without threads."""
        self._tick_kind('module')
        self._tick_kind('render')

    def _tick_kind(self, kind):
        if self.stopping.is_set():
            return
        lock = self.lock if kind == 'module' else self.render_lock
        if not lock.acquire(blocking=False):
            return
        try:
            operations = [op for op in self.creation.active_operations() if op['kind'] == kind]
            # A single bounded full-film worker does not block module polling or
            # cancellation in the other reconciliation thread.
            for op in operations[:1] if kind == 'render' else operations:
                self._reconcile(op)
        finally:
            lock.release()

    def _reconcile(self, op):
        try:
            (self._module if op['kind'] == 'module' else self._render)(op)
        except ServiceError as exc:
            current = self.creation.operation(op['kind'], op['id'])
            # Admission/read/cleanup uncertainty remains recoverable.
            if (current['submit_attempted'] and not current['stop_proven']
                    or current.get('resource_submit_attempted') and not current.get('resource_stop_proven')):
                self.creation.update_operation(op['kind'], op['id'], error=exc.code)
            else:
                self.creation.update_operation(op['kind'], op['id'], status='failed', error=exc.code)
        except Exception:
            LOG.exception('Film child reconciliation failed: %s', op['id'])
            self.creation.update_operation(op['kind'], op['id'], error='film_creation_reconciliation_failed')

    def _new_admission(self, op):
        if 'execution_mode' in op.get('request', {}):
            from .production_export_retry import validate_child_request
            if op['kind'] != 'render':
                raise ServiceError('film_recorded_export_authoring_forbidden', 409)
            with self.creation.store.transaction() as db:
                settings = validate_child_request(self.creation, db, op['owner'], op['project_id'],
                    op['request'], op['request_key'])
            if op['configuration'] != settings.configuration or op['configuration_sha256'] != settings.configuration['sha256']:
                raise ServiceError('film_recorded_export_configuration_changed', 409)
            self.export_readiness()
            return
        if op['configuration_sha256'] != self.creation.configuration_sha256:
            raise ServiceError('film_creation_configuration_changed', 409)
        if op.get('git_edit') is not None:
            self.git_render_readiness()
            return
        receipt = op.get('request', {}).get('source_runtime_admission_receipt')
        if receipt is not None:
            from agent_service.contracts import digest
            from .film_source_runtime_admission import exact, validate_receipt
            policy = self.creation.source_runtime_policy()
            if policy is None or not exact(op.get('configuration'), self.creation.configuration):
                raise ServiceError('film_source_runtime_admission_required', 409)
            request = op['request']
            validate_receipt(policy, receipt, target_run_id=request['production_run_id'],
                target_configuration_sha256=self.creation.configuration_sha256,
                film_sha256=op['film_sha256'])
            if op.get('kind') != 'render' or op.get('request_sha256') != digest(request):
                raise ServiceError('film_source_runtime_receipt_mismatch', 409)
            with self.creation.store.transaction() as db:
                row = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
                    (receipt['source_run_id'], op['owner'], op['project_id'])).fetchone()
                if row is None:
                    raise ServiceError('film_source_runtime_source_mismatch', 409)
                import json
                expected = self.creation.authorize_source_runtime_reuse(
                    db, op['owner'], json.loads(row[0]), request['production_run_id'], require_target_run=True)
                if not exact(receipt, expected):
                    raise ServiceError('film_source_runtime_receipt_mismatch', 409)
        self.readiness()

    def _module_gateway(self, op):
        gateway = self.gateway
        revision = author_revision(op)
        if getattr(gateway, 'profile_revision', '1') != revision:
            authorized = (revision == FILM_CHARACTER_PROFILE_REVISION
                          and op['configuration']['profile_revision'] == getattr(gateway, 'profile_revision', None)
                          and op['request'].get('character_drawing') is True)
            if (not authorized and not op['submit_attempted']) or not hasattr(gateway, 'for_profile_revision'):
                raise ServiceError('film_creation_configuration_changed', 409)
            gateway = gateway.for_profile_revision(revision)
        if 'canvas_model_limits' in op:
            gateway = gateway.with_model_limits(op['canvas_model_limits'])
        if 'revision_evidence' in op:
            evidence = self.creation.module_revision_evidence(op['owner'], op['id'])
            return gateway.for_revision_evidence(evidence)
        return gateway

    def _module(self, initial):
        op = self.creation.operation('module', initial['id'])
        if op['status'] not in ACTIVE:
            return
        if (not op['submit_attempted'] and (not op.get('resource_submit_attempted') or op.get('resource_stop_proven'))
                and (op['cancel_requested'] or time.time() >= op['deadline_at'])):
            self.creation.update_operation('module', op['id'],
                status='cancelled' if op['cancel_requested'] else 'timed_out', stop_proven=True)
            return
        if op.get('resource_authoring') and not op.get('generated_resource'):
            if not self._resource(op):
                return
            op = self.creation.operation('module', op['id'])
        if self.gateway is None:
            raise ServiceError('film_module_profile_unavailable', 503)
        gateway = self._module_gateway(op)
        if not op['job_id']:
            if not op['submit_attempted']:
                self._new_admission(op)
                if op['document']['schema'] == PENDING_SCHEMA:
                    op = self.creation.prepare_module(op['id'], self.skill_adapter)
                if op['cancel_requested']:
                    return
                if op['input_ref'] is None:
                    receipt = gateway.upload(op['document'])
                    op = self.creation.update_operation('module', op['id'], input_ref=receipt)
                admit = gateway.prepare_submission(op['id'], op['document'], op['deadline_at'], input_ref=op['input_ref'])
                if self.stopping.is_set():
                    return
                op = self.creation.claim_submission('module', op['id'])
                if op is None:
                    return
                try:
                    job = admit()
                except ServiceError as exc:
                    if exc.status < 500:
                        self.creation.update_operation('module', op['id'], status='failed',
                            error=exc.code, stop_proven=True)
                    else:
                        self.creation.update_operation('module', op['id'], error='film_module_submission_uncertain')
                    return
            else:
                try:
                    job = gateway.lookup(op['id'])
                except ServiceError as exc:
                    if exc.status == 404:
                        self.creation.update_operation('module', op['id'],
                            error='film_module_submission_unconfirmed')
                        return
                    raise
            op = self.creation.update_operation('module', op['id'], job_id=job['job_id'], error=None)
        job = gateway.poll(op['job_id'])
        op = self.creation.operation('module', op['id'])
        state = job['state']
        if state in {'completed', 'failed', 'needs_input', 'cancelled', 'timed_out', 'quarantined'}:
            expected_profile = PROFILE if op['document'].get('schema') == 'video.animation-film-module-input.v2' else HISTORICAL_PROFILE
            if not stopped_module_job(job, expected_profile, author_revision(op)):
                self.creation.update_operation('module', op['id'], status='cancelling', error='film_module_stop_unproven')
                return
            self.creation.update_operation('module', op['id'], stop_proven=True)
            if state == 'completed':
                delivered = gateway.collect(op['job_id'], op['input_sha256'], op['document'])
                options = {}
                if 'revision_evidence' in op:
                    options['revision_delivery'] = gateway.verify_revision_delivery(job)
                self.creation.complete_module(op['id'], delivered,
                    read_completion=lambda: self._verified_module_completion(op, job), **options)
            elif (op['request'].get('character_drawing') and not op['cancel_requested']
                    and (state == 'timed_out' or state == 'cancelled' and op['cancel_attempts'] > 0
                         and time.time() >= op['deadline_at'])):
                # A workbench deadline triggers a remote cancellation. Preserve
                # its cause once the original writer has actually stopped.
                self.creation.update_operation('module', op['id'], status='timed_out',
                    error='direction_canvas_timeout', stop_proven=True)
            else:
                self.creation.update_operation('module', op['id'],
                    status='failed' if state == 'quarantined' else state,
                    error=None if state == 'cancelled' else 'agent_' + state, stop_proven=True)
        elif state == 'cancelling':
            self.creation.update_operation('module', op['id'], status='cancelling')
        elif op['cancel_requested'] or time.time() >= op['deadline_at']:
            attempts = op['cancel_attempts']
            if attempts < len(CANCEL_DELAYS) and time.time() >= op['next_cancel_at']:
                self.creation.update_operation('module', op['id'], status='cancelling',
                    cancel_attempts=attempts + 1, next_cancel_at=time.time() + CANCEL_DELAYS[attempts])
                gateway.cancel(op['job_id'])
            elif attempts >= len(CANCEL_DELAYS):
                self.creation.update_operation('module', op['id'], status='cancelling', error='film_module_cancellation_unconfirmed')
        else:
            self.creation.update_operation('module', op['id'], status='running', error=None)

    def _resource(self, initial):
        """One frozen producer operation; no recipe permission for the module."""
        from agent_service.contracts import digest
        op = self.creation.operation('module', initial['id'])
        if self.resource_client is None:
            raise ServiceError('film_resource_client_unavailable', 503)
        cancelled = op['cancel_requested'] or time.time() >= op['deadline_at']
        if not op.get('resource_submit_attempted'):
            if cancelled or self.stopping.is_set():
                return False
            self._new_admission(op)
            self.preflight_resources(op['owner'])
            op = self.creation.claim_resource(op['id'])
            if op is None:
                return False
            # This POST only reserves an idempotent remote resource intent.
            # Its producer claims are separate and precede actual paid work.
            result = self.resource_client.start(op['owner'], op['resource_request'])
        else:
            try:
                result = self.resource_client.get(op['owner'], op['id'])
            except ServiceError as error:
                if error.status != 404 or op.get('resource_reservation_confirmed'):
                    raise
                # Cover the local-claim -> POST crash window by replaying only
                # this exact unpaid reservation. Never invent a key, request,
                # producer attempt or Cairo operation. A previously confirmed
                # remote record disappearing is not recreated.
                result = (self.resource_client.cancel_reservation(op['owner'], op['resource_request'])
                    if cancelled else self.resource_client.start(op['owner'], op['resource_request']))
        if not (type(result) is dict and result.get('operation_id') == op['id']
                and result.get('project_id') == op['project_id'] and result.get('scene_id') == op['scene_id']
                and result.get('film_sha256') == op['film_sha256']
                and result.get('request_sha256') == digest(op['resource_request'])
                and type(result.get('stop_proven')) is bool and type(result.get('status')) is str):
            raise ServiceError('film_resource_response_binding_mismatch', 502)
        self.creation.confirm_resource_reservation(op['id'])
        op = self.creation.operation('module', op['id'])
        cancelled = op['cancel_requested'] or time.time() >= op['deadline_at']
        status, stopped = result['status'], result['stop_proven']
        if status in {'completed', 'failed', 'cancelled'}:
            if not stopped:
                raise ServiceError('film_resource_stop_unproven', 502)
            # Persist actual stop evidence before collection/validation so a
            # rejected envelope does not masquerade as an outstanding process.
            self.creation.record_resource(op['id'], status='stopped', stop_proven=True)
            if cancelled or status != 'completed':
                self.creation.update_operation('module', op['id'], stop_proven=True,
                    status='cancelled' if op['cancel_requested'] or status == 'cancelled'
                        else 'timed_out' if cancelled else 'failed',
                    error=None if op['cancel_requested'] else 'film_resource_' + status)
                return False
            envelope = self.resource_client.envelope(op['owner'], op['id'])
            adopted = self.creation.record_resource(op['id'], status='completed', stop_proven=True,
                descriptor=result.get('descriptor'), envelope=envelope, image=result.get('resource_image'))
            return bool(adopted.get('generated_resource'))
        self.creation.record_resource(op['id'], status=status, stop_proven=False)
        if cancelled:
            self.resource_client.cancel(op['owner'], op['id'])
            self.creation.update_operation('module', op['id'], status='cancelling')
        else:
            self.creation.update_operation('module', op['id'], status='running', error=None)
        return False

    def _render(self, initial):
        from . import gpu_render_client
        op = self.creation.operation('render', initial['id'])
        if op['status'] not in ACTIVE:
            return
        first = not op['submit_attempted']
        if first:
            if op['cancel_requested'] or time.time() >= op['deadline_at']:
                self.creation.update_operation('render', op['id'],
                    status='cancelled' if op['cancel_requested'] else 'timed_out', stop_proven=True)
                return
            self._new_admission(op)
            if self.stopping.is_set():
                return
            op = self.creation.claim_submission('render', op['id'])
            if op is None:
                return
        renderer = self.recorded_export_renderer if 'execution_mode' in op.get('request', {}) else self.renderer
        if renderer is None:
            raise ServiceError('film_renderer_unavailable', 503)
        snapshot = self.creation.render_snapshot(op['id'])
        configuration = op['configuration']
        def cancelled():
            current = self.creation.operation('render', op['id'])
            return current['cancel_requested'] or time.time() >= current['deadline_at']

        cancel = _RenderCancellation(cancelled, self.stopping)
        with tempfile.TemporaryDirectory(prefix='film-render-', dir=Path(self.creation.store.path).parent) as directory:
            try:
                if op.get('gpu_render'):
                    previous = dict(op['gpu_render'])

                    def save_route():
                        nonlocal previous
                        self.creation.save_gpu_route(op['id'], previous, op['gpu_render'])
                        previous = dict(op['gpu_render'])

                    rendered = gpu_render_client.render(op, snapshot, first=first, cancel=cancel,
                                                       stopping=self.stopping, save=save_route)
                    if rendered is not None:
                        try:
                            self.creation.complete_render(op['id'], *rendered)
                        except ServiceError as error:
                            if error.status < 500:
                                error.stop_proven = True
                            raise
                        return
                result = renderer.render(snapshot, directory,
                    expected_snapshot_sha256=op['snapshot_sha256'], runtime_fingerprint=configuration['runtime_fingerprint'],
                    trusted_host_sha256=configuration['trusted_host_sha256'], image=configuration['image'],
                    operation_id=op['id'], owner=op['owner'], cancel_event=cancel)
                path = Path(result['path'])
                require_path = Path(directory) / 'video.mp4'
                if path != require_path or path.is_symlink() or not path.is_file():
                    raise ServiceError('film_creation_video_path_invalid', 502)
                data = path.read_bytes()
                self.creation.complete_render(op['id'], result, data)
            except ServiceError as exc:
                if getattr(exc, 'stop_proven', False):
                    self.creation.update_operation('render', op['id'], stop_proven=True,
                        status='cancelled' if exc.code == 'media_render_cancelled' else
                            'timed_out' if getattr(exc, 'remote_state', None) == 'timed_out' else 'failed', error=exc.code)
                    return
                raise
