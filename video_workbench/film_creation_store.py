"""Durable composable-film child intents in the existing business database.

The workflow performs external I/O after these transactions commit. Candidates
and whole-film media remain immutable and are never adopted by this store.
"""
from copy import deepcopy
import hashlib
import json
import math
import re
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.mixed_rendering_contract import choice_engines
from agent_service.profiles.video_animation_film_module_mixed import (
    PROFILE, BUNDLE_MANIFEST_SHA256, FILM_CHARACTER_PROFILE_REVISION, FILM_PREVIEW_REVISIONS,
)
from agent_service.profiles.video_animation_film_module_contract import (
    CONTEXT_SCHEMA, EXPLICIT_CONTEXT_SCHEMA, FILM_CLOCK_SCHEMA, validate_author_film,
)
from agent_service.profiles.video_animation_production_contract import validate_film_context
from .animation_runtime_capabilities import validate_runtime_capabilities
from .animation_skill_production import MAX_TASK_BYTES
from .audio_store import narration_alignment_beats, narration_binding, narration_document
from . import gpu_speech
from .creative_film_module_contract import (prepare_core_task, build_module_input,
    collect_module_result, validate_module_package, predecessor_from_package)
from .film_production_assembly import assemble_film_production
from .film_production_config import FILM_MODULE_TIMEOUTS, FILM_AUTHOR_TIMEOUTS, author_revision
from .film_render_adapter import validate_film_render_result
from .hyperframes_film_snapshot import _release, verify_film_execution_snapshot
from .motion import estimated_alignment
from .motion_snapshot import _audio
from .production_film_context import freeze_production_inputs, shot_objective
from .hyperframes_film_limits import MAX_SECONDS

ACTIVE = frozenset({'queued', 'submitting', 'running', 'cancelling'})
TERMINAL = frozenset({'completed', 'failed', 'needs_input', 'cancelled', 'timed_out'})
PENDING_SCHEMA = 'video.film-module-pending.v1'
_TABLES = {'module': 'film_module_operations', 'render': 'film_render_operations'}


def require(value, code='film_creation_request_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def packed(value):
    return canonical_bytes(value).decode('utf-8')


class FilmCreationStore:
    def __init__(self, store, *, runtime_capabilities=None, runtime_fingerprint=None, host_files=None,
            trusted_host_sha256=None, image=None, assets=None, enabled=False, resource_authoring=None,
            source_runtime_admission=None, source_runtime_admission_file=None,
            execution_admission_sha256=None, recorded_export=None, capture_policy=None,
            profile_revision='1', _mode='configured'):
        require(type(enabled) is bool)
        self.store, self.enabled, self.recorded_export = store, enabled, recorded_export
        self.art_repository = None
        require(_mode in {'configured', 'recovery'}, 'film_creation_configuration_invalid')
        if _mode == 'recovery':
            require(not enabled and all(value is None for value in (runtime_capabilities,
                runtime_fingerprint, host_files, trusted_host_sha256, image, assets,
                source_runtime_admission, source_runtime_admission_file, execution_admission_sha256, recorded_export, capture_policy)),
                'film_creation_configuration_invalid')
            self.runtime_capabilities = self.runtime = self.hosts = self.image = None
            self.host_files = self.assets = self.configuration = None
            self._init_schema()
            return
        self.runtime_capabilities = validate_runtime_capabilities(runtime_capabilities)
        self.runtime, self.hosts = _release(runtime_fingerprint, image, trusted_host_sha256)
        self.image, self.host_files, self.assets = image, deepcopy(host_files), deepcopy(assets)
        caps = self.runtime_capabilities
        require(type(assets) is dict and caps['runtime_identity']['image_digest'] == self.runtime['image_digest']
            and caps['runtime_identity']['engine_runtime_sha256'] == self.runtime['engine_runtime_sha256']
            and caps['runtime_identity']['host_sha256'] == digest(self.hosts)
            and {name: hashlib.sha256(raw).hexdigest() for name, raw in assets.items()}
                == {'assets/' + name: checksum for name, checksum in caps['assets'].items()}
            and set(host_files) == set(self.hosts)
            and all(hashlib.sha256(raw).hexdigest() == self.hosts[name] for name, raw in host_files.items()),
            'film_creation_configuration_invalid')
        require(type(profile_revision) is str and profile_revision in FILM_MODULE_TIMEOUTS,
            'film_creation_configuration_invalid')
        self.configuration = dict(schema='video.film-creation-configuration.v1',
            profile=PROFILE, profile_revision=profile_revision,
            bundle_manifest_sha256=BUNDLE_MANIFEST_SHA256, runtime_capabilities=deepcopy(caps),
            runtime_fingerprint=self.runtime, trusted_host_sha256=self.hosts, image=image,
            renderer_mode='hyperframes-film', max_seconds=MAX_SECONDS, fps=24)
        if capture_policy is not None:
            from .hyperframes_film_limits import validate_ordinary_capture_policy
            self.configuration['capture_policy'] = validate_ordinary_capture_policy(capture_policy)
        if resource_authoring is not None:
            from .manim_film_admission import validate_consumer_context
            self.configuration['resource_authoring'] = validate_consumer_context(resource_authoring,
                runtime=self.runtime, hosts=self.hosts, image=self.image)
        self.source_runtime_admission_file = source_runtime_admission_file
        require(source_runtime_admission_file is None or source_runtime_admission is not None,
            'film_source_runtime_admission_invalid', 409)
        if source_runtime_admission is not None:
            from .film_source_runtime_admission import validate_policy
            require(execution_admission_sha256 is not None, 'film_source_runtime_admission_invalid', 409)
            self.configuration['source_runtime_admission'] = validate_policy(source_runtime_admission)
        self.configuration['sha256'] = digest(self.configuration)
        if source_runtime_admission is not None:
            from .film_source_runtime_admission import exact, load_policy_file, validate_loaded_authority
            self.source_runtime_authority = validate_loaded_authority(source_runtime_admission, self.configuration,
                execution_admission_sha256=execution_admission_sha256)
            if source_runtime_admission_file is not None:
                require(exact(load_policy_file(source_runtime_admission_file), source_runtime_admission),
                    'film_source_runtime_policy_changed', 409)
            # A historical mount is retained and verified at its frozen target;
            # source_runtime_policy() still rejects reuse under the new target.
            if self.source_runtime_authority['current_target_authorized']:
                self.source_runtime_policy()
        if recorded_export is not None:
            recorded_export.validate_author_configuration(self.configuration)
        self._init_schema()

    @classmethod
    def for_recovery(cls, store):
        """Read/drain persisted children without authorizing any new release.

        Submitted operations retain their own exact release identities. This
        mode never invents current capabilities or borrows another Agent role.
        """
        return cls(store, _mode='recovery')

    def _init_schema(self):
        with self.store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS film_module_operations (
                    id TEXT PRIMARY KEY,owner TEXT NOT NULL,project_id TEXT NOT NULL,scene_id TEXT NOT NULL,
                    idem TEXT NOT NULL,request_hash TEXT NOT NULL,document TEXT NOT NULL,UNIQUE(owner,idem));
                CREATE TABLE IF NOT EXISTS film_module_versions (
                    id TEXT PRIMARY KEY,owner TEXT NOT NULL,project_id TEXT NOT NULL,scene_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL UNIQUE,document TEXT NOT NULL,package TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS film_render_operations (
                    id TEXT PRIMARY KEY,owner TEXT NOT NULL,project_id TEXT NOT NULL,idem TEXT NOT NULL,
                    request_hash TEXT NOT NULL,document TEXT NOT NULL,snapshot TEXT NOT NULL,data BLOB,
                    UNIQUE(owner,idem));
                CREATE INDEX IF NOT EXISTS film_module_project ON film_module_operations(project_id,scene_id);
                CREATE INDEX IF NOT EXISTS film_render_project ON film_render_operations(project_id);
                CREATE TABLE IF NOT EXISTS film_module_resources (
                    operation_id TEXT PRIMARY KEY,owner TEXT NOT NULL,project_id TEXT NOT NULL,
                    document TEXT NOT NULL,envelope BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS film_module_revision_frames (
                    operation_id TEXT NOT NULL,owner TEXT NOT NULL,file_name TEXT NOT NULL,data BLOB NOT NULL,
                    PRIMARY KEY(operation_id,file_name));
                CREATE TABLE IF NOT EXISTS film_prepared_resources (
                    resource_version_id TEXT PRIMARY KEY,owner TEXT NOT NULL,project_id TEXT NOT NULL,
                    document TEXT NOT NULL,envelope BLOB NOT NULL);
            ''')

    @property
    def configuration_sha256(self):
        return None if self.configuration is None else self.configuration['sha256']

    @staticmethod
    def public(op, *, current=True):
        names = ('id', 'kind', 'project_id', 'scene_id', 'request_key', 'request_sha256', 'status',
            'error', 'job_id', 'version_id', 'film_sha256', 'input_sha256', 'snapshot_sha256',
            'configuration_sha256', 'stop_proven', 'cancel_requested', 'created_at', 'finished_at')
        result = {name: op.get(name) for name in names}
        if 'author_profile_revision' in op:
            result['author_profile_revision'] = op['author_profile_revision']
        for key in ('canvas_revision', 'canvas_revision_diff', 'canvas_model_limits'):
            if key in op:
                result[key] = deepcopy(op[key])
        if op['kind'] == 'render':
            result.update(renderer_mode='hyperframes-film', visual_mode='hyperframes-film', quality='draft',
                duration_seconds=op['duration_seconds'], result=deepcopy(op.get('result')),
                actual_duration_seconds=op['result']['duration_seconds'] if op.get('result') else None,
                selection='draft_only', content_state='current' if current else 'stale')
            if op.get('result'):
                result.update({key: value for key, value in op['result'].items() if key != 'path'})
            if 'corrective_receipt_sha256' in op:
                result['corrective_receipt_sha256'] = op['corrective_receipt_sha256']
            if op.get('git_registered') is True:
                result['formal_registration'] = 'registered'
                result['git_edit'] = {key: deepcopy(value) for key, value in op['git_edit'].items()
                                      if key != 'source_paths'}
        if op.get('resource_authoring'):
            result['resource_authoring'] = dict(kind='manim', status=op.get('resource_status', 'queued'),
                stop_proven=op.get('resource_stop_proven', False),
                envelope_sha256=op.get('generated_resource', {}).get('envelope_sha256'))
        return result

    def register_prepared_resource(self, owner, project_id, output, envelope):
        """Register already verified passive assets; never invoke a producer."""
        from .film_authoring_resources import expected_scope
        from .manim_method_resources import method_resource
        require(type(output) is dict and output.get('schema') == 'video.resource-version.v1'
            and output.get('owner') == owner and output.get('project_id') == project_id
            and output.get('producer') == 'manim' and output.get('kind') == 'animation'
            and type(output.get('resource_version_id')) is str
            and re.fullmatch('[0-9a-f]{64}', output['resource_version_id'])
            and output.get('source_task_id') == output.get('content', {}).get('operation_id')
            and output.get('content_sha256') == digest(output.get('content')), 'film_prepared_resource_invalid', 409)
        content = output['content']
        context = self.configuration.get('resource_authoring', {})
        require(content['resource_image'] == context.get('resource_image'), 'film_resource_not_admitted', 503)
        descriptor, _ = method_resource(envelope, expected_sha256=envelope['sha256'],
            expected_scope=expected_scope(owner, content['operation_id']),
            image_digest=content['resource_image'].rsplit('@', 1)[1])
        require(descriptor == content['descriptor'] and envelope['request']['global_start_frame'] == 0
            and output['local_timing'].get('fps') == 24
            and output['local_timing'].get('frame_count') == descriptor['manifest']['frame_count'],
            'film_prepared_resource_changed', 409)
        record = dict(output=deepcopy(output), descriptor=descriptor, image=content['resource_image'])
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT owner,project_id,document,envelope FROM film_prepared_resources '
                'WHERE resource_version_id=?', (output['resource_version_id'],)).fetchone()
            if existing is not None:
                require(existing['owner'] == owner and existing['project_id'] == project_id
                    and json.loads(existing['document']) == record and json.loads(existing['envelope']) == envelope,
                    'film_prepared_resource_changed', 409)
            else:
                db.execute('INSERT INTO film_prepared_resources VALUES(?,?,?,?,?)',
                    (output['resource_version_id'], owner, project_id, packed(record), packed(envelope)))
        return output['resource_version_id']

    def _prepared_records(self, db, owner, project_id, references, frame_count=None):
        from .resource_placement import validate_manim_placement
        from .film_authoring_resources import expected_scope
        from .manim_method_resources import method_resource
        require(type(references) is list and len(references) <= 16, 'film_resource_references_invalid')
        result = []
        for reference in references:
            require(type(reference) is dict and set(reference) == {'resource_version_id', 'placement'},
                'film_resource_references_invalid')
            row = db.execute('SELECT owner,project_id,document,envelope FROM film_prepared_resources '
                'WHERE resource_version_id=?', (reference['resource_version_id'],)).fetchone()
            require(row is not None and row['owner'] == owner and row['project_id'] == project_id,
                'film_prepared_resource_not_found', 404)
            record, envelope = json.loads(row['document']), json.loads(row['envelope'])
            output = record['output']
            require(output['resource_version_id'] == reference['resource_version_id']
                and output['owner'] == owner and output['project_id'] == project_id
                and output['kind'] == 'animation' and output['producer'] == 'manim'
                and output['source_task_id'] == output['content']['operation_id']
                and output['content_sha256'] == digest(output['content']), 'film_prepared_resource_changed', 409)
            descriptor, assets = method_resource(envelope, expected_sha256=envelope['sha256'],
                expected_scope=expected_scope(owner, output['content']['operation_id']),
                image_digest=record['image'].rsplit('@', 1)[1])
            require(descriptor == record['descriptor'], 'film_prepared_resource_changed', 409)
            if frame_count is not None:
                validate_manim_placement(reference['placement'], descriptor, project_frame_count=frame_count)
            result.append(dict(record, envelope=envelope, reference=reference,
                assets={'assets/' + name: raw for name, raw in assets.items()}))
        return result

    def _resource_records(self, db, owner, operation_ids, seen=None):
        """Resolve only this module's authenticated predecessor/base lineage."""
        seen = set() if seen is None else seen
        records = []
        for operation_id in operation_ids:
            if operation_id in seen:
                continue
            seen.add(operation_id)
            op = self._read(db, 'module', operation_id, owner)
            records.extend(self._resource_records(db, owner, op.get('resource_dependencies', []), seen))
            prepared = self._prepared_records(db, owner, op['project_id'], op.get('resource_references', []),
                round(op['request']['film']['total_seconds'] * 24))
            seen_resources = {record['descriptor']['sha256'] for record in records}
            records.extend(record for record in prepared if record['descriptor']['sha256'] not in seen_resources)
            row = db.execute('SELECT owner,project_id,document,envelope FROM film_module_resources WHERE operation_id=?',
                (operation_id,)).fetchone()
            if row is None:
                require('generated_resource' not in op, 'film_resource_record_missing', 409)
                continue
            record, envelope = json.loads(row['document']), json.loads(row['envelope'])
            require(row['owner'] == owner and row['project_id'] == op['project_id']
                and record['descriptor'] == op.get('generated_resource'), 'film_resource_record_changed', 409)
            from .film_authoring_resources import verify_film_resource
            verify_film_resource(op, record['descriptor'], envelope, image=record['image'])
            records.append(dict(record, envelope=envelope))
        return records

    def _assets_for_operations(self, db, owner, operation_ids):
        from .film_authoring_resources import merge_film_resources
        assets = merge_film_resources(self.assets, self._resource_records(db, owner, operation_ids))
        for name, raw in self._art_assets_for_operations(db, owner, operation_ids).items():
            if name in assets and assets[name] != raw:
                require(False, 'series_art_file_collision', 409)
            assets[name] = raw
        from .film_pose_library import ASSET, enabled, restore_asset
        for operation_id in operation_ids:
            operation = self._read(db, 'module', operation_id, owner)
            document = operation['document']
            core = document.get('core_task', document)
            if enabled(core):
                raw = restore_asset(operation.get('pose_asset_source'), core)
                require(ASSET not in assets or assets[ASSET] == raw, 'film_pose_asset_collision', 409)
                assets[ASSET] = raw
        return assets

    def _art_assets_for_lock(self, lock):
        require(self.art_repository is not None, 'series_art_repository_unavailable', 503)
        from .art_library import module_assets, validate_lock
        return module_assets(validate_lock(lock), self.art_repository.locked_files(lock))

    def _art_assets_for_operations(self, db, owner, operation_ids):
        assets = {}
        seen = set()
        for operation_id in operation_ids:
            row = db.execute('SELECT document FROM film_module_operations WHERE id=? AND owner=?',
                (operation_id, owner)).fetchone()
            if row is None:
                continue
            request = json.loads(row[0]).get('request') or {}
            lock = request.get('art_lock')
            if lock is None:
                continue
            digest = lock.get('manifest_sha256')
            if digest in seen:
                continue
            seen.add(digest)
            for name, raw in self._art_assets_for_lock(lock).items():
                if name in assets and assets[name] != raw:
                    require(False, 'series_art_file_collision', 409)
                assets[name] = raw
        return assets

    def claim_resource(self, operation_id):
        from .film_authoring_resources import resource_request
        from .manim_film_resource_service import validate_request as validate_resource_request
        with self.store.transaction() as db:
            op = self._read(db, 'module', operation_id)
            if op['status'] not in ACTIVE or op.get('resource_submit_attempted'):
                return None
            require(op.get('resource_authoring') and not op['submit_attempted'], 'film_resource_state_invalid', 409)
            if op['cancel_requested'] or time.time() >= op['deadline_at']:
                return None
            resource = resource_request(op)
            if 'library_binding' in op:
                resource['library_binding'] = deepcopy(op['library_binding'])
            frozen = validate_resource_request(resource)
            op.update(resource_submit_attempted=True, resource_status='submitting', resource_stop_proven=False,
                resource_request=frozen, resource_reservation_confirmed=False)
            self._write(db, op)
            return op

    def confirm_resource_reservation(self, operation_id):
        with self.store.transaction() as db:
            op = self._read(db, 'module', operation_id)
            require(op.get('resource_submit_attempted') is True, 'film_resource_state_invalid', 409)
            op['resource_reservation_confirmed'] = True
            self._write(db, op)
            return op

    def record_resource(self, operation_id, *, status, stop_proven, descriptor=None, envelope=None, image=None):
        require(type(status) is str and type(stop_proven) is bool, 'film_resource_state_invalid')
        initial = self.operation('module', operation_id)
        from .film_authoring_resources import attach_film_resource, verify_film_resource
        new_assets = None
        if status == 'completed':
            require(stop_proven and type(descriptor) is dict and type(envelope) is dict,
                'film_resource_stop_unproven', 409)
            require(image == initial['configuration']['resource_authoring']['resource_image'],
                'film_resource_image_changed', 409)
            new_assets = verify_film_resource(initial, descriptor, envelope, image=image)
        with self.store.transaction() as db:
            op = self._read(db, 'module', operation_id)
            if op['status'] not in ACTIVE:
                return op
            require(op.get('resource_submit_attempted') is True
                and not op['submit_attempted'], 'film_resource_state_invalid', 409)
            require(not op.get('resource_stop_proven') or stop_proven, 'film_resource_stop_evidence_changed', 409)
            op.update(resource_status=status, resource_stop_proven=stop_proven)
            if status == 'completed' and not op['cancel_requested'] and time.time() < op['deadline_at']:
                if op.get('generated_resource'):
                    require(op['generated_resource'] == descriptor, 'film_resource_record_changed', 409)
                    return op
                require(op['document']['schema'] == PENDING_SCHEMA, 'film_resource_state_invalid', 409)
                existing = self._assets_for_operations(db, op['owner'], op.get('resource_dependencies', []))
                # Check aggregate decoded bytes/file slots before accepting the
                # resource or submitting the module author.
                from .film_authoring_resources import merge_film_resources
                prior = self._resource_records(db, op['owner'], op.get('resource_dependencies', []))
                merge_film_resources(self.assets, [*prior, dict(descriptor=descriptor, envelope=envelope, image=image)])
                require(not (set(existing) & set(new_assets) - {'assets/manim_frame_layer.mjs', 'assets/manim_method_frames.mjs'}),
                    'film_resource_asset_collision', 409)
                core = attach_film_resource(op['document']['core_task'], descriptor, new_assets)
                op['document'] = dict(schema=PENDING_SCHEMA, core_task=core)
                op['generated_resource'] = deepcopy(descriptor)
                db.execute('INSERT INTO film_module_resources VALUES(?,?,?,?,?)',
                    (op['id'], op['owner'], op['project_id'], packed(dict(descriptor=descriptor, image=image)), packed(envelope)))
            self._write(db, op)
            return op

    @staticmethod
    def _read(db, kind, operation_id, owner=None):
        row = db.execute('SELECT owner,document FROM ' + _TABLES[kind] + ' WHERE id=?', (operation_id,)).fetchone()
        if row is None or owner is not None and row['owner'] != owner:
            raise ServiceError('not_found', 404)
        return json.loads(row['document'])

    @staticmethod
    def _write(db, op):
        db.execute('UPDATE ' + _TABLES[op['kind']] + ' SET document=? WHERE id=?', (packed(op), op['id']))

    def operation(self, kind, operation_id, owner=None):
        with self.store.transaction() as db:
            op = self._read(db, kind, operation_id, owner)
            if owner is not None:
                self.store._project(db, owner, op['project_id'])
            return op

    def _get(self, owner, operation_id, kind):
        with self.store.transaction() as db:
            op = self._read(db, kind, operation_id, owner)
            project = self.store._project(db, owner, op['project_id'])
            return self.public(op, current=self._current(op, project))

    def _current(self, op, project):
        try:
            return op['request']['film']['content_binding_sha256'] == digest(
                freeze_production_inputs(self.store, project, film_aware=True))
        except (ServiceError, KeyError, TypeError, ValueError):
            # Current invalid editing state does not erase historical media.
            return False

    def get_module(self, owner, operation_id):
        return self._get(owner, operation_id, 'module')

    def get_render(self, owner, operation_id):
        return self._get(owner, operation_id, 'render')

    def _by_key(self, owner, idem, kind):
        with self.store.transaction() as db:
            row = db.execute('SELECT document FROM ' + _TABLES[kind] + ' WHERE owner=? AND idem=?', (owner, idem)).fetchone()
            if row is None:
                raise ServiceError('not_found', 404)
            op = json.loads(row[0])
            project = self.store._project(db, owner, op['project_id'])
            return self.public(op, current=self._current(op, project))

    def module_by_request_key(self, owner, idem):
        return self._by_key(owner, idem, 'module')

    def render_by_request_key(self, owner, idem):
        return self._by_key(owner, idem, 'render')

    def _replay(self, db, owner, idem, kind, fingerprint):
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem), 'idempotency_key_required')
        row = db.execute('SELECT request_hash,document FROM ' + _TABLES[kind] + ' WHERE owner=? AND idem=?', (owner, idem)).fetchone()
        if row is not None:
            require(row[0] == fingerprint, 'idempotency_conflict', 409)
            op = json.loads(row[1])
            project = self.store._project(db, owner, op['project_id'])
            return self.public(op, current=self._current(op, project))

    def _film(self, db, owner, project_id, request):
        project = self.store._project(db, owner, project_id)
        self.store._revision(project, request['expected_revision'])
        require(not project.get('workflow_needs_plan'), 'production_workflow_replan_required', 409)
        film = request['film']
        validate_author_film(film, request['film_sha256'], explicit=film.get('schema') == FILM_CLOCK_SCHEMA)
        frozen = freeze_production_inputs(self.store, project, film_aware=True)
        joint = frozen.get('joint_plan') or {}
        require(film['project_id'] == project_id
            and film['content_binding_sha256'] == digest(frozen)
            and film['title'] == frozen['title'] and film['script'] == frozen['script']
            and film['understanding_goal'] == (joint.get('understanding_goal') or joint.get('summary') or frozen['title'])
            and film['style'] == (joint.get('visual_style') or frozen['style'])
            and (not joint.get('version_id') or film['joint_plan_version_id'] == joint['version_id'])
            and [row['scene_id'] for row in film['scenes']] == [scene['id'] for scene in project['scenes']],
            'film_creation_project_binding_mismatch', 409)
        for row, scene in zip(film['scenes'], frozen['scenes']):
            silent = row.get('clock_source') == 'silent'
            interval = scene.get('silent_interval')
            if interval is not None:
                require(silent and row['start_seconds'] == interval['start_frame'] / 24
                    and row['end_seconds'] == interval['end_frame'] / 24,
                    'film_creation_project_binding_mismatch', 409)
                duration = (interval['end_frame'] - interval['start_frame']) / 24
            else:
                duration = (math.ceil(scene['duration_seconds'] * 24) / 24 if silent else
                    math.ceil((row['audio_seconds'] + scene['leading_seconds'] + scene['trailing_seconds']) * 24) / 24)
            require(row['title'] == scene['title'] and row['visual_intent'] == scene['visual_intent']
                and ('communication_objective' not in row
                    or row['communication_objective'] == scene.get('communication_objective'))
                and row['leading_silence_seconds'] == (0 if silent else scene['leading_seconds'])
                and abs(row['end_seconds'] - row['start_seconds'] - duration) < 1e-8,
                'film_creation_project_binding_mismatch', 409)
        require(film['total_seconds'] <= MAX_SECONDS, 'film_creation_duration_budget', 422)
        return project, film

    def _recordings(self, db, project, film):
        result = []
        voices = set()
        receipt = (project.get('joint_plan') or {}).get('recording_adoption') or {}
        adopted = {r['scene_id']:r for r in receipt.get('recordings', [])}
        for row in film['scenes']:
            if row.get('clock_source') == 'silent':
                # The full explicit clock was validated before entering here.
                # No missing/failed recording is converted into this branch.
                continue
            scene = self.store._scene(project, row['scene_id'])
            record = db.execute('SELECT document,data FROM audio_versions WHERE id=? AND project_id=? AND scene_id=?',
                (row['audio_version_id'], project['id'], row['scene_id'])).fetchone()
            require(record is not None, 'film_creation_recording_missing', 409)
            audio = dict(json.loads(record[0]), data=bytes(record[1]))
            require(audio['input_sha256'] == narration_binding(narration_document(scene,
                self.store._project_speech_provider(project))), 'film_creation_recording_stale', 409)
            checked = _audio(audio)
            require(checked['sha256'] == row['audio_sha256'] and checked['duration_seconds'] == row['audio_seconds']
                and scene['narration'] == row['narration'], 'film_creation_recording_binding_mismatch', 409)
            if audio.get('origin') == 'tts':
                model, voice = audio.get('model'), audio.get('voice')
                if model == gpu_speech.MODEL:
                    # Only explicitly adopted scene voices may vary across the film.
                    take = adopted.get(row['scene_id'], {})
                    require(voice in gpu_speech.VOICES and audio['settings']['voice'] == voice
                        and audio['settings']['model'] == model
                        and take.get('audio_version_id') == row['audio_version_id']
                        and take.get('audio_sha256') == checked['sha256'],
                        'film_creation_voice_conflict', 409)
                    voice = 'adopted'
                voices.add((model,voice))
            result.append(dict(scene_id=row['scene_id'], audio_version_id=row['audio_version_id'],
                sha256=checked['sha256'], spoken_text=checked['spoken_text'], data=audio['data']))
        require(len(voices) <= 1, 'film_creation_voice_conflict', 409)
        return result

    def _version(self, db, owner, version_id):
        require(type(version_id) is str and 1 <= len(version_id) <= 100)
        row = db.execute('SELECT v.document,v.package FROM film_module_versions v JOIN projects p ON p.id=v.project_id '
            'WHERE v.id=? AND v.owner=? AND p.owner=?', (version_id, owner, owner)).fetchone()
        if row is None:
            raise ServiceError('not_found', 404)
        version, package = json.loads(row[0]), validate_module_package(json.loads(row[1]))
        self.store._project(db, owner, version['project_id'])
        require(version['package_sha256'] == digest(package), 'film_creation_package_changed', 409)
        return version, package

    def module_package(self, owner, version_id):
        with self.store.transaction() as db:
            return self._version(db, owner, version_id)[1]

    def module_reuse_material(self, db, owner, version_id):
        """Read original custody on the admission caller's existing connection.

        Starting another business transaction here would block the caller's
        BEGIN IMMEDIATE. This method performs no admission or database write.
        """
        version, package = self._version(db, owner, version_id)
        assets = self._assets_for_operations(db, owner, [version['operation_id']])
        return dict(version=version, package=package, assets=assets)

    def source_runtime_policy(self):
        """Return current operator authority, never a request-selected policy."""
        from .film_source_runtime_admission import (
            exact, load_policy_file, validate_target_configuration,
        )
        policy = (self.configuration or {}).get('source_runtime_admission')
        if policy is None:
            return None
        path = getattr(self, 'source_runtime_admission_file', None)
        if path is not None:
            require(exact(load_policy_file(path), policy), 'film_source_runtime_policy_changed', 409)
        return validate_target_configuration(policy, self.configuration)

    def authorize_source_runtime_reuse(self, db, owner, source_run, target_run_id, *, require_target_run=False):
        """Bind exact stopped original material on the caller's existing DB."""
        from .film_source_runtime_admission import exact, make_receipt, validate_packages
        policy = self.source_runtime_policy()
        require(policy is not None and owner == policy['source']['owner'],
            'film_source_runtime_admission_required', 409)
        receipt = make_receipt(policy, source_run, target_run_id, self.configuration)
        scope = policy['source']
        original = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
            (scope['run_id'], owner, scope['project_id'])).fetchone()
        require(original is not None and exact(json.loads(original[0]), source_run),
            'film_source_runtime_source_mismatch', 409)
        row = db.execute('SELECT id,owner,project_id,idem,request_hash,document,snapshot FROM film_render_operations '
            'WHERE id=? AND owner=? AND project_id=?',
            (scope['render_id'], owner, scope['project_id'])).fetchone()
        require(row is not None, 'film_source_runtime_source_mismatch', 409)
        child, snapshot = json.loads(row[5]), json.loads(row[6])
        require(tuple(row[:4]) == (child.get('id'), owner, scope['project_id'], child.get('request_key'))
            and row[4] == digest(dict(project_id=scope['project_id'], request=child.get('request')))
            and child.get('request_sha256') == digest(child.get('request'))
            and child.get('owner') == owner and child.get('project_id') == scope['project_id']
            and child.get('status') == 'failed' and child.get('stop_proven') is True
            and not child.get('cancel_requested') and child.get('result') is None
            and child.get('snapshot_sha256') == scope['snapshot_sha256']
            and child.get('request', {}).get('production_run_id') == scope['run_id']
            and exact(child.get('configuration'), scope['configuration']),
            'film_source_runtime_source_mismatch', 409)
        verify_film_execution_snapshot(snapshot, expected_snapshot_sha256=scope['snapshot_sha256'],
            runtime_fingerprint=scope['configuration']['runtime_fingerprint'],
            trusted_host_sha256=scope['configuration']['trusted_host_sha256'],
            image=scope['configuration']['image'])
        packages = []
        for expected in scope['modules']:
            version, package = self._version(db, owner, expected['version_id'])
            require(version['operation_id'] == expected['operation_id']
                and version['project_id'] == scope['project_id']
                and version['scene_id'] == expected['scene_id'],
                'film_source_runtime_package_scope_mismatch', 409)
            packages.append(package)
        validate_packages(policy, receipt, packages, film=source_run['film'],
            module_targets=source_run['module_targets'], target_run_id=target_run_id,
            target_configuration_sha256=self.configuration_sha256)
        target_row = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
            (target_run_id, owner, scope['project_id'])).fetchone()
        require(target_row is not None or not require_target_run, 'film_source_runtime_receipt_mismatch', 409)
        if target_row is not None:
            # Attach establishes these custody pins before the journal exists.
            # Every later use, including queued -> external render admission,
            # compares all original child bytes against that durable selection.
            target = json.loads(target_row[0])
            reuse = target.get('module_reuse')
            require(target.get('id') == target_run_id and target.get('owner') == owner
                and target.get('project_id') == scope['project_id']
                and target.get('film_sha256') == scope['film_sha256']
                and target.get('film_creation_configuration', {}).get('configuration_sha256') == self.configuration_sha256
                and exact(target.get('source_runtime_admission_receipt'), receipt)
                and type(reuse) is dict and reuse.get('schema') == 'video.production-module-prefix-reuse.v1'
                and target.get('module_reuse_sha256') == digest(reuse)
                and reuse.get('source_run_id') == scope['run_id']
                and reuse.get('source_run_sha256') == scope['run_sha256']
                and reuse.get('prefix_count') == 12
                and target.get('module_work_budget') == dict(reused_scene_modules=12,
                    new_scene_modules=0, whole_film_renders=1, new_recordings=0),
                'film_source_runtime_receipt_mismatch', 409)
            stopped = {child['id']: digest(child)}
            for expected in scope['modules']:
                module_row = db.execute('SELECT id,owner,project_id,scene_id,idem,request_hash,document '
                    'FROM film_module_operations WHERE id=? AND owner=? AND project_id=?',
                    (expected['operation_id'], owner, scope['project_id'])).fetchone()
                require(module_row is not None, 'film_source_runtime_source_mismatch', 409)
                module = json.loads(module_row[6])
                require(tuple(module_row[:5]) == (module.get('id'), owner, scope['project_id'],
                        expected['scene_id'], module.get('request_key'))
                    and module.get('owner') == owner and module.get('project_id') == scope['project_id']
                    and module.get('scene_id') == expected['scene_id']
                    and module.get('request_sha256') == digest(module.get('request'))
                    and module_row[5] == digest(dict(project_id=scope['project_id'],
                        scene_id=expected['scene_id'], request=module.get('request'))),
                    'film_source_runtime_source_mismatch', 409)
                stopped[module['id']] = digest(module)
            require(len(stopped) == 13 and exact(reuse.get('stopped_child_receipts'), stopped),
                'film_source_runtime_source_mismatch', 409)
        return receipt

    def source_runtime_configuration_for_child(self, run, phase, index=None):
        from .film_source_runtime_admission import expected_child_configuration
        require(run['film_creation_configuration']['configuration_sha256'] == self.configuration_sha256,
            'film_creation_configuration_changed', 409)
        return expected_child_configuration(run, phase, index, policy=self.source_runtime_policy())

    def module_predecessor(self, owner, version_id):
        return dict(version_id=version_id, predecessor=predecessor_from_package(self.module_package(owner, version_id)))

    def _configured(self, request):
        require(self.enabled, 'film_creation_disabled', 503)
        require(request['configuration_sha256'] == self.configuration_sha256,
            'film_creation_configuration_changed', 409)

    @staticmethod
    def _validate_request(request, fields, optional=()):
        require(type(request) is dict and set(fields) <= set(request) <= set(fields) | set(optional)
            and type(request['expected_revision']) is int and request['expected_revision'] >= 1)
        require(len(canonical_bytes(request)) <= 4 * 1024 * 1024, 'film_creation_request_budget', 413)

    def _base_module(self, db, owner, project_id, scene_id, request):
        """Resolve an exact compatible scene, without rewriting its source."""
        version, package = self._version(db, owner, request['base_module_version_id'])
        original, caps = package['input_document'], self.runtime_capabilities
        module = package['result']['module']
        index = request['current_scene_index']
        row = request['film']['scenes'][index]
        require(version['id'] == request['base_module_version_id'] and version['owner'] == owner
            and version['project_id'] == project_id and version['scene_id'] == scene_id
            and version['film_sha256'] == request['film_sha256']
            and original['scene']['scene_id'] == scene_id
            and original['film_context']['film_sha256'] == request['film_sha256']
            and original['film_context']['film'] == request['film']
            and original['film_context']['current_scene_index'] == index
            and original['target'] == request['target']
            and original['scene']['audio_sha256'] == row['audio_sha256']
            and original['constraints']['duration_seconds'] == (row['end_seconds'] - row['start_seconds']
                if row.get('clock_source') == 'silent' else row['audio_seconds']),
            'film_creation_base_module_mismatch', 409)
        require(original['constraints']['runtime_identity'] == caps['runtime_identity']
            and module['engine'] in caps['allowed_engines'],
            'film_creation_base_module_runtime_mismatch', 409)
        available = self._assets_for_operations(db, owner, [version['operation_id']])
        require(all(original['assets'].get(name) == hashlib.sha256(available[name]).hexdigest() if name in available else False
            for name in module['assets']), 'film_creation_base_module_assets_changed', 409)
        reference = dict(version_id=version['id'], package_sha256=version['package_sha256'],
            input_sha256=package['input_sha256'], result_sha256=package['result_sha256'])
        return module, reference

    @staticmethod
    def _spatial_offer(request, capabilities, *, frozen=False):
        """Resolve every current per-shot choice against the admitted film host."""
        from .mixed_rendering import rendering_offer, default_choices
        require('rendering_qualities' not in request or 'rendering_choices' in request,
            'film_creation_rendering_requirements_incomplete')
        require('rendering_intent' not in request and 'rendering_quality' not in request,
            'production_rendering_choices_required', 409)
        offer = rendering_offer(request.get('rendering_choices', default_choices(capabilities['allowed_engines'])),
            capabilities, frozen=frozen)
        require('rendering_qualities' not in request or request['rendering_qualities'] == offer['qualities'],
            'film_creation_rendering_quality_changed', 409)
        return offer

    def _check_spatial_binding(self, op):
        """Persisted new inputs retain their exact offer through retries/recovery."""
        core = op['document'].get('core_task', op['document'])
        actual = core['constraints'].get('spatial_rendering')
        if not ('spatial_rendering' in op or 'rendering_intent' in op['request'] or actual is not None):
            return None
        from agent_service.mixed_rendering_contract import OFFER_SCHEMA, validate_rendering_offer, choice_engines
        if actual is not None and actual.get('schema') == OFFER_SCHEMA:
            expected = validate_rendering_offer(op.get('spatial_rendering'))
            require(op['request_sha256'] == digest(op['request']) and actual == expected
                and core['constraints']['allowed_engines'] == choice_engines(expected['choices']),
                'film_creation_rendering_requirements_changed', 409)
            requested = self._spatial_offer(dict(op['request'], rendering_choices=expected['choices'])
                if op.get('base_module_reference') and not any(key in op['request'] for key in ('rendering_choices', 'rendering_intent'))
                else op['request'], op['configuration']['runtime_capabilities'], frozen=True)
            require(requested == expected, 'film_creation_rendering_requirements_changed', 409)
            return expected
        from agent_service.profiles.video_animation_film_module_spatial import validate_spatial_offer
        expected = validate_spatial_offer(op.get('spatial_rendering'))
        require(op['request_sha256'] == digest(op['request']) and actual == expected
            and core['constraints']['allowed_engines'] == [expected['intent']['engine']],
            'film_creation_rendering_requirements_changed', 409)
        requested = None
        if 'rendering_intent' in op['request']:
            from agent_service.profiles.video_animation_film_module_spatial import make_spatial_offer
            from agent_service.spatial_rendering_contract import resolve_quality
            from .spatial_rendering_route import film_features
            intent = op['request']['rendering_intent']
            quality = resolve_quality(intent, film_features(op['configuration']['runtime_capabilities'], intent['engine'], frozen=True))
            require(op['request']['rendering_quality'] == quality, 'film_creation_rendering_quality_changed', 409)
            requested = make_spatial_offer(intent, quality)
        require(requested is None or requested == expected, 'film_creation_rendering_requirements_changed', 409)
        return expected

    def module_revision_evidence(self, owner, operation_id):
        from agent_service.film_revision_evidence import validate_revision_evidence

        with self.store.transaction() as db:
            op = self._read(db, 'module', operation_id, owner)
            manifest = op.get('revision_evidence')
            require(manifest is not None, 'film_revision_evidence_not_found', 404)
            files = {row['file_name']: bytes(row['data']) for row in db.execute(
                'SELECT file_name,data FROM film_module_revision_frames WHERE owner=? AND operation_id=?',
                (owner, operation_id))}
            return validate_revision_evidence(dict(manifest=manifest, files=files))

    def start_module(self, owner, project_id, scene_id, request, idem, *, revision_evidence=None,
                     character_revision=None, canvas_revision=None, canvas_parent_evidence=None,
                     canvas_model_limits=None, canvas_candidate=None):
        self._validate_request(request, {'expected_revision', 'film', 'film_sha256', 'current_scene_index',
            'predecessor_version_id', 'target', 'instruction', 'configuration_sha256'},
            {'base_module_version_id', 'resource_authoring', 'resource_references', 'library_binding',
             'rendering_intent', 'rendering_quality', 'rendering_choices', 'rendering_qualities',
             'predecessor_cut_placement', 'art_lock', 'require_online_character', 'cross_shot_references',
             'layer_manifests', 'production_timeline_sha256', 'art_direction', 'character_drawing'})
        if 'cross_shot_references' in request:
            references = request['cross_shot_references']
            require(type(references) is list and len(references) <= 16
                and all(type(row) is dict and type(row.get('id')) is str
                    and type(row.get('mode')) is str and type(row.get('source')) is dict
                    and type(row.get('target')) is dict for row in references),
                'film_cross_shot_references_invalid')
        if 'layer_manifests' in request:
            manifests = request['layer_manifests']
            require(type(manifests) is list and len(manifests) <= 32
                and all(type(row) is dict and type(row.get('scope')) is dict
                    and type(row.get('layers')) is list for row in manifests),
                'film_layer_manifests_invalid')
        if 'production_timeline_sha256' in request:
            require(type(request['production_timeline_sha256']) is str
                and re.fullmatch(r'[0-9a-f]{64}',
                    request['production_timeline_sha256']),
                'film_production_timeline_invalid')
        require(('rendering_intent' in request) == ('rendering_quality' in request),
            'film_creation_rendering_requirements_incomplete')
        art_lock = request.get('art_lock')
        if 'require_online_character' in request:
            require(request['require_online_character'] is True and art_lock is not None
                and (request['current_scene_index'] == 0 or 'art_direction' in request), 'film_character_trial_invalid')
        if art_lock is not None:
            from .art_library import validate_lock
            art_lock = validate_lock(art_lock)
            require(all(not module.get('allowed_projects') or project_id in module['allowed_projects']
                for module in art_lock['modules'].values()), 'production_art_not_allowed', 403)
        if 'base_module_version_id' in request:
            require(type(request['base_module_version_id']) is str and 1 <= len(request['base_module_version_id']) <= 100)
        identity = dict(project_id=project_id, scene_id=scene_id, request=request)
        if canvas_candidate is not None:
            require(canvas_candidate in ("draft", "promotion") and character_revision == FILM_CHARACTER_PROFILE_REVISION
                    and canvas_model_limits is not None and request.get("character_drawing") is True,
                    "canvas_candidate_invalid",409)
            require((canvas_candidate == "promotion") == bool(request.get("base_module_version_id")),
                    "canvas_candidate_invalid",409)
            identity["canvas_candidate"] = canvas_candidate
        if canvas_model_limits is not None:
            from agent_service.contracts import JobModelLimits
            from pydantic import ValidationError
            try:
                canvas_model_limits = JobModelLimits.model_validate(canvas_model_limits).model_dump()
            except (ValidationError, TypeError, ValueError):
                raise ServiceError('canvas_model_limits_invalid', 409) from None
            require(character_revision == FILM_CHARACTER_PROFILE_REVISION,
                    'canvas_model_limits_invalid', 409)
            identity['canvas_model_limits'] = canvas_model_limits
        if canvas_revision is not None:
            require(type(canvas_revision) is dict
                    and character_revision == FILM_CHARACTER_PROFILE_REVISION and revision_evidence is None
                    and canvas_model_limits is not None
                    and request.get('base_module_version_id') == canvas_revision.get('parent_version_id'),
                    'canvas_revision_parent_changed', 409)
            identity['canvas_revision'] = deepcopy(canvas_revision)
        if character_revision is not None:
            require(character_revision in FILM_PREVIEW_REVISIONS and request.get('character_drawing') is True
                    and idem.startswith('canvas-author:'), 'direction_canvas_changed', 409)
            # Historical rev2 directions used the original request fingerprint.
            if character_revision == FILM_CHARACTER_PROFILE_REVISION:
                identity['author_profile_revision'] = character_revision
        if revision_evidence is not None:
            from agent_service.film_revision_evidence import validate_revision_evidence
            revision_evidence = validate_revision_evidence(revision_evidence)
            identity['revision_evidence_sha256'] = digest(revision_evidence['manifest'])
        fingerprint = digest(identity)
        with self.store.transaction() as db:
            if replay := self._replay(db, owner, idem, 'module', fingerprint):
                return replay
            self._configured(request)
            require('rendering_intent' not in request and 'rendering_quality' not in request,
                'production_rendering_choices_required', 409)
            spatial_offer = self._spatial_offer(request, self.runtime_capabilities)
            project, film = self._film(db, owner, project_id, request)
            if art_lock is not None:
                from .character_studies import matches_published_character
                from .art_library import authored_lock, project_cast
                require((not authored_lock(art_lock) and project.get('series_id') == art_lock['series_id'])
                    or (request.get('require_online_character') and 'art_direction' in request
                        and project_cast(art_lock, project_id) and self.art_repository is not None
                        and self.art_repository.git.remote == art_lock['repository'])
                    or matches_published_character(db, owner, project_id, art_lock),
                    'series_art_series_changed', 409)
            library_binding = deepcopy(request.get('library_binding', project.get('joint_plan', {}).get('library_binding')))
            if library_binding is not None:
                require(library_binding == project.get('joint_plan', {}).get('library_binding'),
                    'film_creation_library_binding_mismatch', 409)
            recordings = self._recordings(db, project, film)
            index = request['current_scene_index']
            require(type(index) is int and 0 <= index < len(film['scenes'])
                and film['scenes'][index]['scene_id'] == scene_id)
            predecessor = predecessor_package = placed_module = None
            resource_dependencies = []
            if index:
                if 'predecessor_cut_placement' in request:
                    from .film_cut_placement import admit_predecessor_cut, placed_predecessor
                    previous, package, placed_module = admit_predecessor_cut(self, db, owner, project_id, request)
                    predecessor = placed_predecessor(package, placed_module)
                else:
                    previous, package = self._version(db, owner, request['predecessor_version_id'])
                    require(previous['project_id'] == project_id
                        and previous['scene_id'] == film['scenes'][index - 1]['scene_id']
                        and previous['film_sha256'] == request['film_sha256'], 'film_creation_predecessor_mismatch', 409)
                    predecessor = predecessor_from_package(package)
                predecessor_package = package
                resource_dependencies.append(previous['operation_id'])
            else:
                require(request['predecessor_version_id'] is None and 'predecessor_cut_placement' not in request,
                        'film_creation_predecessor_mismatch', 409)
            row = film['scenes'][index]
            recording = next((item for item in recordings if item['scene_id'] == row['scene_id']), None)
            target = request['target']
            require(type(target) is dict and set(target) == {'module_id', 'namespace', 'transition_target'})
            base_module = base_reference = None
            if 'base_module_version_id' in request:
                base_module, base_reference = self._base_module(db, owner, project_id, scene_id, request)
                base_version = self._version(db, owner, request['base_module_version_id'])[0]
                base_op = self._read(db, 'module', base_version['operation_id'], owner)
                original_binding = base_op.get('library_binding', base_op['request'].get('library_binding'))
                require(library_binding is None or library_binding == original_binding,
                    'film_creation_library_binding_mismatch', 409)
                library_binding = deepcopy(original_binding)
                resource_dependencies.append(base_version['operation_id'])
                base_package = self._version(db, owner, request['base_module_version_id'])[1]
                if canvas_revision is not None:
                    from .canvas_revision import verify_rollback
                    from agent_service.canvas_revision import validate_control
                    validate_control(canvas_revision, base_module)
                    require(base_op['status'] == 'completed' and base_op.get('job_id')
                            and base_op.get('author_profile_revision') == FILM_CHARACTER_PROFILE_REVISION
                            and canvas_revision['parent_package_sha256'] == digest(base_package)
                            and canvas_revision['parent_observations_sha256'] == digest(canvas_parent_evidence),
                            'canvas_revision_parent_changed', 409)
                    verify_rollback(base_package, canvas_parent_evidence, job_id=base_op['job_id'])
                    ignored = {'expected_revision', 'instruction', 'base_module_version_id'}
                    require({k:v for k,v in request.items() if k not in ignored}
                            == {k:v for k,v in base_op['request'].items() if k not in ignored},
                            'canvas_revision_conditions_changed', 409)
                inherited_offer = base_package['input_document']['constraints'].get('spatial_rendering')
                if inherited_offer is not None:
                    from agent_service.mixed_rendering_contract import OFFER_SCHEMA, validate_rendering_offer
                    from agent_service.profiles.video_animation_film_module_spatial import validate_spatial_offer
                    if inherited_offer.get('schema') == OFFER_SCHEMA:
                        inherited_offer = validate_rendering_offer(inherited_offer)
                    else:
                        from agent_service.mixed_rendering_contract import CHOICES_SCHEMA, make_rendering_offer
                        historical_offer = validate_spatial_offer(inherited_offer)
                        inherited_intent = historical_offer['intent']
                        inherited_offer = make_rendering_offer(dict(schema=CHOICES_SCHEMA,
                            preferred_engine=inherited_intent['engine'], options=[inherited_intent]),
                            {inherited_intent['engine']: historical_offer['quality']})
                    if not any(key in request for key in ('rendering_choices', 'rendering_intent')):
                        spatial_offer = inherited_offer
                    require(spatial_offer is None or spatial_offer == inherited_offer,
                        'film_creation_base_rendering_requirements_changed', 409)
                    spatial_offer = inherited_offer
            caps = self.runtime_capabilities
            references = request.get('resource_references', [])
            prepared = self._prepared_records(db, owner, project_id, references, round(film['total_seconds'] * 24))
            for resource in prepared:
                placement = resource['reference']['placement']
                require(round(row['start_seconds'] * 24) <= placement['global_start_frame']
                    and placement['global_start_frame'] + placement['frame_count'] <= round(row['end_seconds'] * 24),
                    'film_resource_clock_outside_scene', 409)
            silent = row.get('clock_source') == 'silent'
            scene = self.store._scene(project, scene_id)
            beats = None
            if not silent:
                audio_input = narration_document(scene, self.store._project_speech_provider(project))
                beats = narration_alignment_beats(project, scene_id, dict(audio_input, spoken_text=recording['spoken_text']))
            objective = shot_objective(scene) if 'communication_objective' not in row else None
            instruction = request['instruction']
            if objective is not None:
                path = f"modules/{target['namespace']}/scene.mjs"
                guidance = ('Use the frozen scene.communication_objective to shape what the viewer should '
                    'understand and what the frame must show. Return the full module path in both module.entry '
                    f'and the corresponding module.files key, for example {path}.')
                instruction = '\n\n'.join(filter(None, (instruction, guidance)))
            available_assets = self._assets_for_operations(db, owner, resource_dependencies)
            from .production_terminal_module_retry import frozen_child
            frozen_retry = frozen_child(db, owner, project_id, scene_id, request, idem)
            legacy_retry = None
            retry_pose_source = None
            if frozen_retry is not None:
                original, _ = frozen_retry
                from .film_pose_library import ASSET, enabled, restore_asset
                if enabled(original['document']):
                    legacy_retry = original['document']
                    retry_pose_source = original.get('pose_asset_source')
                    retry_pose_asset = restore_asset(retry_pose_source, legacy_retry)
            if art_lock is not None:
                for name, raw in self._art_assets_for_lock(art_lock).items():
                    if name in available_assets and available_assets[name] != raw:
                        require(False, 'series_art_file_collision', 409)
                    available_assets[name] = raw
            # Dependencies may restore an older shot for replay, but never grant
            # its pose protocol to a newly commissioned author or revision.
            available_assets.pop('assets/film_pose.mjs', None)
            if legacy_retry is not None:
                # Only a receipt-authorized retry may reconstruct the retired
                # framework fields. The exact core guard below still compares
                # every newly resolved user, clock, asset and continuity byte.
                available_assets[ASSET] = retry_pose_asset
            from .character_drawing import drawing_assignment
            engines = choice_engines(spatial_offer['choices'])
            drawing = (True if canvas_revision is not None or canvas_candidate == 'promotion' else drawing_assignment(
                request, self.configuration['profile_revision'], engines, correcting=revision_evidence is not None))
            core = prepare_core_task(scene_id=scene_id, title=row['title'], visual_description=row['visual_intent'],
                narration=row['narration'], beats=beats,
                alignment=None if silent else estimated_alignment(beats, row['audio_sha256'], row['audio_seconds']),
                audio_sha256=row['audio_sha256'], duration_seconds=row['end_seconds'] - row['start_seconds']
                    if silent else row['audio_seconds'],
                film_context=dict(schema=EXPLICIT_CONTEXT_SCHEMA if film.get('schema') == FILM_CLOCK_SCHEMA
                    else CONTEXT_SCHEMA, film=film, film_sha256=request['film_sha256'],
                    current_scene_index=index, predecessor=predecessor), instruction=instruction,
                module_id=target['module_id'], namespace=target['namespace'], transition_target=target['transition_target'],
                runtime_identity=caps['runtime_identity'],
                allowed_engines=engines, character_drawing=drawing,
                assets={name: hashlib.sha256(raw).hexdigest() for name, raw in
                    available_assets.items()}, style=film['style'],
                base_module=base_module, spatial_rendering=spatial_offer, communication_objective=objective,
                canvas_revision=canvas_revision,
                character_direction=base_package['input_document']['art_direction'] if canvas_revision is not None else None,
                canvas_candidate=canvas_candidate)
            from .film_authoring_resources import attach_authoring_libraries
            core = attach_authoring_libraries(core, caps)
            from .spatial_three_library import attach_spatial_libraries
            core = attach_spatial_libraries(core, caps)
            from .formal_drawing_libraries import attach_drawing_libraries
            if 'canvas' in core['constraints']['allowed_engines']:
                core = attach_drawing_libraries(core, caps)
            from .film_authoring_resources import attach_film_resource, merge_film_resources
            merge_film_resources(self.assets, [*self._resource_records(db, owner, resource_dependencies), *prepared])
            for resource in prepared:
                core = attach_film_resource(core, resource['descriptor'], resource['assets'],
                    placement=resource['reference']['placement'],
                    resource_version_id=resource['reference']['resource_version_id'])
            from .film_composition_library import attach_composition_library
            core = attach_composition_library(core, caps)
            if 'art_direction' in request:
                # A client-provided scene plan cannot grant a character commission.
                direction = request['art_direction']
                require(not drawing and type(direction) is dict and type(direction.get('assets')) is list
                        and all(type(asset) is dict and asset.get('kind') in ('scene', 'prop')
                                for asset in direction['assets']), 'direction_plan_invalid')
                from .film_direction import resolve
                from .mixed_rendering import validate_core_task
                from agent_service.profiles.video_animation_film_module_mixed import FILM_SHOT_REVISIONS
                require(self.configuration['profile_revision'] in FILM_SHOT_REVISIONS,
                        'direction_preview_required', 409)
                core['art_direction'] = resolve(self, db, owner, project_id, request)
                core = validate_core_task(core)
            from agent_service.profiles.video_animation_film_module_mixed_contract import character_study
            if art_lock is not None:
                from .art_library import attach_series_art
                from agent_service.profiles.video_animation_film_module_mixed import FILM_SHOT_PROFILE_REVISION
                core = attach_series_art(core, art_lock, assets=available_assets,
                    require_online_character=request.get('require_online_character', False),
                    shot_staging=(legacy_retry is None
                        and self.configuration['profile_revision'] == FILM_SHOT_PROFILE_REVISION
                        and not character_study(core)))
                if legacy_retry is not None:
                    core['constraints'].pop('observed_character_calls_required', None)
                if 'online_characters' in core['constraints']:
                    from agent_service.profiles.video_animation_film_module_mixed import FILM_SHOT_REVISIONS
                    require(self.configuration['profile_revision'] in FILM_SHOT_REVISIONS,
                            'film_module_character_preview_required', 409)
            if legacy_retry is None and any('assets/film_pose.mjs' in module.get('assets', ()) for module in
                   (base_module or {}, (predecessor or {}).get('module', {}))):
                core['scene']['instruction'] += (
                    '\nHistorical source is read-only continuity reference. Its film_pose dependency '
                    'is unavailable. Recreate the current shot with admitted assets and your chosen '
                    'drawing or algorithms; preserve required appearance, states and clock. '
                    'Preview the final draft.')
            from .film_author_autonomy import authorize_first_author, attach_first_author_framing
            framing_boundary = {}
            core = authorize_first_author(core, revision_evidence=revision_evidence,
                frozen_retry=frozen_retry, character_drawing=drawing,
                profile_revision=character_revision or self.configuration['profile_revision'],
                framing_boundary=framing_boundary)
            if film.get('schema') == FILM_CLOCK_SCHEMA:
                from .film_appearance_context import attach_structured_predecessor_appearance
                core = attach_structured_predecessor_appearance(core, predecessor_package, placed_module=placed_module)
            else:
                from .film_appearance_context import attach_structured_recording_predecessor_appearance
                core = attach_structured_recording_predecessor_appearance(core, predecessor_package,
                                                                         placed_module=placed_module)
            framing_evidence = attach_first_author_framing(core, framing_boundary)
            if base_reference is not None or 'art_direction' in core:
                require(len(canonical_bytes(core)) <= MAX_TASK_BYTES,
                    'film_creation_base_module_input_too_large', 413)
            require(db.execute('SELECT count(*) FROM film_module_operations WHERE project_id=?', (project_id,)).fetchone()[0] < 256,
                'film_creation_operation_limit', 409)
            from .production_terminal_module_retry import guard_child
            guard_child(db, owner, project_id, scene_id, request, idem, task=core)
            now = time.time()
            op = dict(id=str(uuid4()), kind='module', owner=owner, project_id=project_id, scene_id=scene_id,
                request_key=idem, request_sha256=digest(request), request=deepcopy(request),
                configuration_sha256=self.configuration_sha256, configuration=deepcopy(self.configuration),
                status='queued', error=None, created_at=now, finished_at=None,
                deadline_at=now + FILM_AUTHOR_TIMEOUTS[character_revision or self.configuration['profile_revision']],
                document=dict(schema=PENDING_SCHEMA, core_task=core), input_sha256=None,
                film_sha256=request['film_sha256'], predecessor_version_id=request['predecessor_version_id'],
                version_id=None, input_ref=None, job_id=None, submit_attempted=False, cancel_requested=False,
                cancel_attempts=0, next_cancel_at=0, stop_proven=False)
            if framing_evidence:
                op['first_author_framing'] = framing_evidence
            if retry_pose_source is not None:
                op['pose_asset_source'] = retry_pose_source
            if character_revision is not None:
                op['author_profile_revision'] = character_revision
            if canvas_revision is not None:
                op['canvas_revision'] = deepcopy(canvas_revision)
            if canvas_model_limits is not None:
                op['canvas_model_limits'] = deepcopy(canvas_model_limits)
            op['resource_dependencies'] = resource_dependencies
            if spatial_offer is not None:
                op['spatial_rendering'] = deepcopy(spatial_offer)
            if library_binding is not None:
                op['library_binding'] = library_binding
            op['resource_references'] = deepcopy(references)
            if 'resource_authoring' in request:
                require(self.configuration.get('resource_authoring'), 'film_resource_not_admitted', 503)
                from .film_authoring_resources import freeze_resource_options
                op.update(resource_authoring=freeze_resource_options(request['resource_authoring'], row, film['total_seconds']),
                    resource_submit_attempted=False, resource_status='queued', resource_stop_proven=False)
            if base_reference is not None:
                op['base_module_reference'] = base_reference
            if revision_evidence is not None:
                manifest = revision_evidence['manifest']
                source = manifest['source']
                source_run = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
                    (source['run_id'], owner, project_id)).fetchone()
                source_run = json.loads(source_run[0]) if source_run is not None else {}
                source_items = source_run.get('items', [])
                require(source['scene_id'] == scene_id and source['film_sha256'] == request['film_sha256']
                    and source['module_version_id'] == request.get('base_module_version_id')
                    and source_run.get('film_sha256') == request['film_sha256'] and index < len(source_items)
                    and source_items[index].get('module_version_id') == source['module_version_id'],
                    'film_revision_evidence_task_mismatch', 409)
                op['revision_evidence'] = manifest
                db.executemany('INSERT INTO film_module_revision_frames VALUES(?,?,?,?)',
                    [(op['id'], owner, name, raw) for name, raw in revision_evidence['files'].items()])
            db.execute('INSERT INTO film_module_operations VALUES(?,?,?,?,?,?,?)',
                (op['id'], owner, project_id, scene_id, idem, fingerprint, packed(op)))
            return self.public(op)

    def prepare_module(self, operation_id, adapter):
        op = self.operation('module', operation_id)
        if op['document'].get('schema') != PENDING_SCHEMA or op['cancel_requested']:
            return op
        core = op['document']['core_task']
        self._check_spatial_binding(op)
        if callable(getattr(adapter, 'pin', None)):
            require('library_binding' in op, 'production_skill_batch_required', 409)
        require(not op.get('resource_authoring') or op.get('generated_resource'), 'film_resource_not_ready', 409)
        producer = op['configuration'].get('resource_authoring', {}).get('producer') \
            if op.get('generated_resource') or op.get('resource_references') else None
        delivery = adapter.freeze(op['owner'], 'video-film-module:' + op['id'], core, core['constraints']['allowed_engines'],
            **({'resource_authoring': producer} if producer else {}),
            **({'drawing_libraries': op['configuration']['runtime_capabilities']['drawing_libraries']}
                if op['configuration']['runtime_capabilities'].get('drawing_libraries') else {}),
            **({'library_binding': op['library_binding']} if 'library_binding' in op else {}))
        document = build_module_input(core, delivery)
        with self.store.transaction() as db:
            current = self._read(db, 'module', operation_id)
            if current['document'].get('schema') != PENDING_SCHEMA:
                require(current['document'] == document, 'film_creation_frozen_input_changed', 409)
            elif current['status'] in ACTIVE and not current['cancel_requested']:
                require(current['document'] == op['document'] and not current['submit_attempted'],
                    'film_creation_frozen_input_changed', 409)
                from .production_terminal_module_retry import guard_child
                guard_child(db, current['owner'], current['project_id'], current['scene_id'],
                    current['request'], current['request_key'], document=document, operation_id=operation_id)
                current.update(document=document, input_sha256=digest(document))
                self._write(db, current)
            return current

    def start_render(self, owner, project_id, request, idem):
        self._validate_request(request, {'expected_revision', 'film', 'film_sha256', 'module_version_ids',
            'module_targets', 'production_run_id', 'timeout_seconds', 'configuration_sha256'},
            optional={'source_runtime_admission_receipt', 'execution_mode', 'word_keywords', 'final_cut_placement',
                      'shot_cut_placements', 'production_timeline_sha256'})
        if 'production_timeline_sha256' in request:
            require(type(request['production_timeline_sha256']) is str
                and re.fullmatch(r'[0-9a-f]{64}',
                    request['production_timeline_sha256']),
                'film_production_timeline_invalid')
        fingerprint = digest(dict(project_id=project_id, request=request))
        with self.store.transaction() as db:
            if replay := self._replay(db, owner, idem, 'render', fingerprint):
                return replay
            recorded = None
            if 'execution_mode' in request:
                from .production_export_retry import validate_child_request
                recorded = validate_child_request(self, db, owner, project_id, request, idem)
            else:
                self._configured(request)
            project, film = self._film(db, owner, project_id, request)
            keywords = request.get('word_keywords')
            if keywords is not None:
                row = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
                                 (request['production_run_id'], owner, project_id)).fetchone()
                run = json.loads(row[0]) if row is not None else {}
                require(keywords == run.get('word_keywords') and request['film_sha256'] == run.get('film_sha256'),
                        'production_word_keywords_changed', 409)
            ids = request['module_version_ids']
            require(type(ids) is list and len(ids) == len(film['scenes'])
                and all(type(value) is str and 1 <= len(value) <= 100 for value in ids)
                and len(set(ids)) == len(ids))
            from .film_cut_placement import admit_render_cuts, render_cuts
            cuts = render_cuts(request)
            cut_sources = admit_render_cuts(self, db, owner, project_id, request, cuts)
            packages, source_operations = [], []
            for index, version_id in enumerate(ids):
                if index in cut_sources:
                    version, package, _ = cut_sources[index]
                else:
                    version, package = self._version(db, owner, version_id)
                    require(version['project_id'] == project_id and version['scene_id'] == film['scenes'][index]['scene_id']
                        and version['film_sha256'] == request['film_sha256'], 'film_creation_render_module_mismatch', 409)
                packages.append(package)
                source_operations.append(version['operation_id'])
            source_receipt = request.get('source_runtime_admission_receipt')
            source_policy = (recorded.policy if recorded is not None else
                self.source_runtime_policy() if source_receipt is not None else None)
            if source_receipt is not None and recorded is None:
                from .film_source_runtime_admission import exact, validate_receipt
                require(source_policy is not None, 'film_source_runtime_admission_required', 409)
                validate_receipt(source_policy, source_receipt, target_run_id=request['production_run_id'],
                    target_configuration_sha256=self.configuration_sha256, film_sha256=request['film_sha256'])
                source = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
                    (source_receipt['source_run_id'], owner, project_id)).fetchone()
                require(source is not None and exact(source_receipt,
                    self.authorize_source_runtime_reuse(db, owner, json.loads(source[0]), request['production_run_id'],
                        require_target_run=True)),
                    'film_source_runtime_receipt_mismatch', 409)
            configuration = self.configuration if recorded is None else recorded.configuration
            runtime = self.runtime if recorded is None else recorded.runtime_fingerprint
            caps = self.runtime_capabilities if recorded is None else recorded.runtime_capabilities
            hosts = self.hosts if recorded is None else recorded.trusted_host_sha256
            host_files = self.host_files if recorded is None else recorded.host_files
            image = self.image if recorded is None else recorded.image
            character_upgrade = None
            upgrade_row = (db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
                (request['production_run_id'], owner, project_id)).fetchone()
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='production_runs'").fetchone()
                else None)
            if upgrade_row:
                upgrade_run = json.loads(upgrade_row[0])
                if upgrade_run.get('character_upgrade'):
                    from .canvas_continuity import assembly_admission
                    character_upgrade = assembly_admission(upgrade_run, packages, ids,
                        request.get('production_timeline_sha256'))
            assembled = assemble_film_production(packages=packages, film=film, film_sha256=request['film_sha256'],
                recordings=self._recordings(db, project, film), assets=self._assets_for_operations(db, owner, source_operations), runtime_fingerprint=runtime,
                runtime_identity=caps['runtime_identity'], module_targets=request['module_targets'],
                host_files=host_files, trusted_host_sha256=hosts, image=image,
                project_revision=request['expected_revision'], production_run_id=request['production_run_id'],
                timeout_seconds=request['timeout_seconds'], source_runtime_admission=source_policy,
                source_runtime_admission_receipt=source_receipt,
                target_configuration_sha256=configuration['sha256'] if source_receipt is not None else None,
                execution_mode=request.get('execution_mode'), word_keywords=keywords,
                ordinary_capture_policy=configuration.get('capture_policy') if recorded is None else None,
                cut_placements=cuts or None,
                character_upgrade=character_upgrade,
                production_timeline_sha256=request.get('production_timeline_sha256'))
            require(db.execute('SELECT count(*) FROM film_render_operations WHERE project_id=?', (project_id,)).fetchone()[0] < 64,
                'film_creation_render_limit', 409)
            now = time.time()
            snapshot = assembled['snapshot']
            op = dict(id=str(uuid4()), kind='render', owner=owner, project_id=project_id, request_key=idem,
                request_sha256=digest(request), request=deepcopy(request), status='queued', error=None,
                created_at=now, finished_at=None, deadline_at=now + request['timeout_seconds'],
                duration_seconds=film['total_seconds'], film_sha256=request['film_sha256'],
                snapshot_sha256=snapshot['sha256'], assembly_manifest=assembled['manifest'],
                configuration_sha256=configuration['sha256'], configuration=deepcopy(configuration),
                submit_attempted=False, cancel_requested=False, stop_proven=False, result=None)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='production_runs'").fetchone():
                saved = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
                    (request['production_run_id'],owner,project_id)).fetchone()
                if saved:
                    active = json.loads(saved[0])
                    overlays = [i['overlay'] for i in active.get('items',[]) if i.get('overlay')]
                    if overlays:
                        require(active['film_sha256']==request['film_sha256'] and
                            [i['module_version_id'] for i in active['items']]==ids,
                            'production_overlay_version_changed',409)
                        op['overlays'] = overlays
            db.execute('INSERT INTO film_render_operations VALUES(?,?,?,?,?,?,?,NULL)',
                (op['id'], owner, project_id, idem, fingerprint, packed(op), packed(snapshot)))
            return self.public(op)

    def admit_git_render(self, db, base, snapshot, proof, render_id, preview_id, revision):
        project_id, owner = base['project_id'], base['owner']
        require(db.execute('SELECT count(*) FROM film_render_operations WHERE project_id=?',
                           (project_id,)).fetchone()[0] < 64, 'film_creation_render_limit', 409)
        request = dict(base['request'], expected_revision=revision, timeout_seconds=snapshot['timeout_seconds'],
                       configuration_sha256=self.configuration_sha256)
        self._film(db, owner, project_id, request)
        idem = 'git-preview:' + preview_id
        now = time.time()
        op = dict(base, id=render_id, request_key=idem, request_sha256=digest(request), request=request,
            status='queued', error=None, created_at=now, finished_at=None, deadline_at=now + request['timeout_seconds'],
            configuration=deepcopy(self.configuration), configuration_sha256=self.configuration_sha256,
            snapshot_sha256=snapshot['sha256'], submit_attempted=False, cancel_requested=False, stop_proven=False,
            result=None, git_edit=proof, git_registered=False)
        # The original assembly's Agent receipts do not describe the Git edit.
        op.pop('assembly_manifest', None)
        db.execute('INSERT INTO film_render_operations VALUES(?,?,?,?,?,?,?,NULL)',
                   (render_id, owner, project_id, idem, digest(proof), packed(op), packed(snapshot)))
        return self.public(op)

    def active_operations(self):
        with self.store.transaction() as db:
            return [json.loads(row[0]) for table in _TABLES.values()
                for row in db.execute('SELECT document FROM ' + table)
                if json.loads(row[0])['status'] in ACTIVE]

    def update_operation(self, kind, operation_id, **fields):
        allowed = {'status', 'error', 'job_id', 'input_ref', 'stop_proven', 'finished_at',
            'cancel_attempts', 'next_cancel_at'}
        require(set(fields) <= allowed)
        if 'status' in fields:
            require(type(fields['status']) is str and fields['status'] in ACTIVE | TERMINAL)
        if 'stop_proven' in fields:
            require(type(fields['stop_proven']) is bool)
        with self.store.transaction() as db:
            op = self._read(db, kind, operation_id)
            if op['status'] in TERMINAL:
                return op
            require(not op['stop_proven'] or fields.get('stop_proven', True), 'film_creation_stop_evidence_changed', 409)
            if fields.get('status') in TERMINAL:
                require(fields.get('stop_proven', op['stop_proven']) is True or not op['submit_attempted'],
                    'film_creation_stop_not_proven', 409)
                if not op['submit_attempted']:
                    fields['stop_proven'] = True
                fields['finished_at'] = time.time()
            op.update(fields)
            self._write(db, op)
            return op

    def claim_submission(self, kind, operation_id):
        with self.store.transaction() as db:
            op = self._read(db, kind, operation_id)
            if op['status'] not in ACTIVE or op['submit_attempted']:
                return None
            if op['cancel_requested'] or time.time() >= op['deadline_at']:
                op.update(status='cancelled' if op['cancel_requested'] else 'timed_out', stop_proven=True,
                    finished_at=time.time())
                self._write(db, op)
                return None
            op.update(submit_attempted=True, status='submitting', error=None)
            self._write(db, op)
            return op

    def _cancel(self, owner, operation_id, kind):
        with self.store.transaction() as db:
            op = self._read(db, kind, operation_id, owner)
            self.store._project(db, owner, op['project_id'])
            if op['status'] in ACTIVE:
                op.update(cancel_requested=True, status='cancelling')
                self._write(db, op)
            return self.public(op)

    def cancel_module(self, owner, operation_id):
        return self._cancel(owner, operation_id, 'module')

    def cancel_render(self, owner, operation_id):
        return self._cancel(owner, operation_id, 'render')

    def module_result_package(self, op, delivered):
        spatial_offer = self._check_spatial_binding(op)
        configuration = op['configuration']
        package = collect_module_result(op['document'], **delivered,
            profile_revision=author_revision(op),
            bundle_manifest_sha256=configuration['bundle_manifest_sha256'],
            revision_evidence_sha256=digest(op['revision_evidence']) if 'revision_evidence' in op else None)
        if spatial_offer is not None and 'choices' in spatial_offer:
            from agent_service.mixed_rendering_contract import validate_rendering_selection
            validate_rendering_selection(package['result']['rendering_selection'], spatial_offer, package['result']['module'])
        elif spatial_offer is not None:
            require(package['engine'] == spatial_offer['intent']['engine']
                and package['result']['module']['engine'] == spatial_offer['intent']['engine'],
                'film_creation_rendering_engine_mismatch', 409)
        if op.get('resource_references'):
            with self.store.transaction() as db:
                resources = self._prepared_records(db, op['owner'], op['project_id'], op['resource_references'])
            for resource in resources:
                required = {resource['descriptor']['manifest_path'], 'assets/manim_frame_layer.mjs',
                    *(row['path'] for row in resource['descriptor']['manifest']['frames'])}
                require(required <= set(package['result']['module']['assets']),
                    'film_resource_not_declared_by_module', 409)
        if op.get('generated_resource'):
            descriptor = op['generated_resource']
            required = {descriptor['manifest_path'], 'assets/manim_frame_layer.mjs',
                *(row['path'] for row in descriptor['manifest']['frames'])}
            require(required <= set(package['result']['module']['assets']),
                'film_resource_not_declared_by_module', 409)
        from .film_pose_library import ASSET, enabled
        if enabled(package['input_document']):
            require(ASSET in package['result']['module']['assets'], 'film_pose_asset_not_declared', 409)
        return package

    @staticmethod
    def register_module_result(db, op, package, *, completion=None, revision_delivery=None):
        if 'canvas_revision' in op:
            from agent_service.canvas_revision import validate_change
            control = op['canvas_revision']
            require(package['input_document']['constraints'].get('canvas_revision') == control,
                    'canvas_revision_parent_changed', 409)
            op['canvas_revision_diff'] = validate_change(control, package['input_document']['base_module'],
                                                        package['result']['module'])
        if 'revision_evidence' in op:
            expected_frames = [row['frame_id'] for row in op['revision_evidence']['frames']]
            require(type(revision_delivery) is dict and revision_delivery.get('frame_ids') == expected_frames
                and revision_delivery.get('evidence_scope') == 'completed_upstream_transport',
                'film_revision_evidence_delivery_mismatch', 409)
            op['revision_model_delivery'] = deepcopy(revision_delivery)
        now = time.time()
        version = dict(id=str(uuid4()), operation_id=op['id'], owner=op['owner'],
            project_id=op['project_id'], scene_id=op['scene_id'], film_sha256=op['film_sha256'],
            package_sha256=digest(package), created_at=now)
        db.execute('INSERT INTO film_module_versions VALUES(?,?,?,?,?,?,?)',
            (version['id'], op['owner'], op['project_id'], op['scene_id'], op['id'], packed(version), packed(package)))
        op.update(status='completed', version_id=version['id'], error=None, stop_proven=True, finished_at=now)
        if completion is not None:
            op['native_completion'] = completion
        FilmCreationStore._write(db, op)
        return version

    def complete_module(self, operation_id, delivered, *, read_completion=None, revision_delivery=None):
        op = self.operation('module', operation_id)
        package = self.module_result_package(op, delivered)
        completion = None
        while True:
            with self.store.transaction() as db:
                op = self._read(db, 'module', operation_id)
                if op['status'] in TERMINAL:
                    return self.public(op)
                expired = time.time() >= op['deadline_at']
                if op['cancel_requested'] or (expired and read_completion is None and completion is None):
                    op.update(status='completed' if op['cancel_requested'] else 'timed_out',
                        error='cancel_arrived_after_completion' if op['cancel_requested'] else 'film_module_after_deadline',
                        stop_proven=True, finished_at=time.time())
                    self._write(db, op)
                    return self.public(op)
                if not expired or completion is not None:
                    if expired:
                        from .production_module_completion import verify_completion
                        verify_completion(op, completion)
                    self.register_module_result(db, op, package, completion=completion if expired else None,
                        revision_delivery=revision_delivery)
                    return self.public(op)
            # A terminal event is needed only when collection misses the deadline.
            # Keep the transaction closed while reading that event from Agent.
            try:
                completion = read_completion()
            except ServiceError:
                # Preserve the specific timeout for explicit recovery if custody
                # evidence is unavailable or fails verification during this pass.
                completion = None
            read_completion = None

    def render_snapshot(self, operation_id):
        with self.store.transaction() as db:
            op = self._read(db, 'render', operation_id)
            row = db.execute('SELECT snapshot FROM film_render_operations WHERE id=?', (operation_id,)).fetchone()
            if row is None:
                raise ServiceError('not_found', 404)
            configuration = op['configuration']
            return verify_film_execution_snapshot(json.loads(row[0]), expected_snapshot_sha256=op['snapshot_sha256'],
                runtime_fingerprint=configuration['runtime_fingerprint'],
                trusted_host_sha256=configuration['trusted_host_sha256'], image=configuration['image'])

    def complete_render(self, operation_id, result, data):
        snapshot = self.render_snapshot(operation_id)
        checked = validate_film_render_result({key: value for key, value in result.items() if key != 'path'},
            snapshot, runtime_fingerprint=snapshot['runtime_fingerprint'])
        require(type(data) is bytes and len(data) == checked['bytes']
            and hashlib.sha256(data).hexdigest() == checked['sha256'], 'film_creation_video_changed', 409)
        with self.store.transaction() as db:
            pending = self._read(db, 'render', operation_id)
        original = None
        if pending.get('overlays') and pending['status'] not in TERMINAL:
            from .production_overlays import apply_layers
            original = deepcopy(checked)
            data = apply_layers(self.store, pending['owner'], pending['project_id'], data, pending['overlays'])
            checked = dict(checked, bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        with self.store.transaction() as db:
            op = self._read(db, 'render', operation_id)
            if original:
                op['base_render_result'] = original
            if op['status'] in TERMINAL:
                return self.public(op)
            if op['cancel_requested']:
                op.update(status='completed', error='cancel_arrived_after_completion')
            elif time.time() >= op['deadline_at']:
                op.update(status='timed_out', error='film_render_after_deadline')
            else:
                db.execute('UPDATE film_render_operations SET data=? WHERE id=?', (data, operation_id))
                op.update(status='completed', result=checked, error=None)
            op.update(stop_proven=True, finished_at=time.time())
            self._write(db, op)
            return self.public(op)

    def renders(self, owner, project_id):
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            return [self.public(op, current=self._current(op, project))
                for row in db.execute(
                'SELECT document FROM film_render_operations WHERE owner=? AND project_id=? ORDER BY rowid DESC',
                (owner, project_id)) if (op := json.loads(row[0])) and op.get('git_registered') is not False]

    def video(self, owner, operation_id):
        with self.store.transaction() as db:
            op = self._read(db, 'render', operation_id, owner)
            self.store._project(db, owner, op['project_id'])
            row = db.execute('SELECT data FROM film_render_operations WHERE id=?', (operation_id,)).fetchone()
            require(op['status'] == 'completed' and op.get('result') is not None and row[0] is not None,
                'film_creation_video_not_ready', 409)
            raw = bytes(row[0])
            require(hashlib.sha256(raw).hexdigest() == op['result']['sha256'], 'film_creation_video_changed', 409)
            return raw
