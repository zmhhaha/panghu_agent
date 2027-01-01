"""Resumable draft journals with recorded or explicit visual clocks.

Only local child admissions run here. Their request and stable key are committed
before calling existing stores, so a restart finds or replays the same child.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import math
import re
import sqlite3
import time
from uuid import uuid4

from . import production_shot_pipeline as pipeline

from agent_service.contracts import ServiceError, digest
from .audio_store import narration_binding, speech_options
from .generated_image_batch import IMAGE, scene_ids
from .generated_image_budget import can_generate, image_budget as resolve_image_budget
from .media import MAX_PROJECT_SECONDS, MAX_SCENES
from .production_film_context import freeze_production_inputs
from .speech import inspect_wav
from .hyperframes_film_limits import MAX_SECONDS, SILENT_MAX_SECONDS, ordinary_render_timeout
from . import production_shot_scope as shot_scope
from . import production_timeline
from .staged_narration_cues import DEFAULT_DURATION_TOLERANCE, compare_recording_duration, resolve_recording_cues


ACTIVE = frozenset({'queued', 'running'})
CHARACTER_AUTHOR_GUIDANCE = (
    '人物先看身体朝向、体块、剪影与重心，再看细节。肩肘腕连接自然，手臂体积与长度连贯。'
    '按画面朝向区分近臂与远臂。远肩被躯干遮挡时，远侧上臂应有相应遮挡，前臂和手可随动作自然绕出轮廓。'
    '跨动作段保持同一空间关系，转身或机位变化时依据实际画面重新判断。'
    '试画时对照不同动作的关节、伸展、接触与遮挡，让表演清楚自然。具体表演与绘制技术由你选择。')
CHILD_ACTIVE = frozenset({'queued', 'submitting', 'running', 'cancelling'})
REFERENCE_REOPEN_SCHEMA = 'video.production-reference-reopen-plan.v1'
CHILD_TERMINAL = frozenset({'completed', 'failed', 'needs_input', 'cancelled', 'timed_out'})
TABLES = {'audio': 'audio_operations', 'motion': 'motion_operations', 'draft': 'video_renders'}
PUBLIC_ITEM = ('scene_id', 'title', 'audio_operation_id', 'audio_version_id', 'audio_sha256',
               'audio_seconds', 'motion_operation_id', 'motion_version_id', 'status', 'error',
               'module_operation_id', 'module_version_id', 'module_status', 'module_sha256', 'module_engine',
               'shot_preview', 'overlay')
FILM_RENDERER = 'hyperframes-film'
SILENT_FILM_CLOCK = 'video.hyperframes-film-clock.v1'
RESOURCE_PLAN_SECONDS = 7200
MAX_RUN_BYTES = 1024 * 1024
MAX_RECORDING_FIRST_UPDATE_BYTES = 2 * 1024 * 1024
RUN_GROWTH_RESERVE_BYTES = 64 * 1024


def _resource_seconds(plan, budget):
    if not budget or 'max_images' not in budget:
        return RESOURCE_PLAN_SECONDS
    seconds = sum(900 + 120 * len(node.get('inputs', {}).get('postprocess', ()))
                  for node in plan['nodes'] if node['producer'] == IMAGE)
    return max(RESOURCE_PLAN_SECONDS, 900 + seconds * (1 + budget['max_repairs']))


def require(value, code='invalid_production_run_request', status=422):
    if not value:
        raise ServiceError(code, status)


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _same_recording_adoption(db, run):
    """Only extend a journal that was already admitted with the same frozen recordings."""
    def receipt(doc):
        return ((doc.get('frozen') or {}).get('joint_plan') or {}).get('recording_adoption')

    adopted = receipt(run)
    if not isinstance(adopted, dict) or not adopted:
        return False
    row = db.execute('SELECT document FROM production_runs WHERE id=?', (run['id'],)).fetchone()
    return row is not None and receipt(json.loads(row[0])) == adopted


def _pack_run(run, *, reserve_growth=False, update_db=None):
    """Measure the full UTF-8 journal, keeping room for later updates at admission."""
    raw = packed(run)
    limit = MAX_RUN_BYTES - (RUN_GROWTH_RESERVE_BYTES if reserve_growth else 0)
    size = len(raw.encode('utf-8'))
    if (not reserve_growth and update_db is not None and MAX_RUN_BYTES < size <= MAX_RECORDING_FIRST_UPDATE_BYTES
            and _same_recording_adoption(update_db, run)):
        limit = MAX_RECORDING_FIRST_UPDATE_BYTES
    require(size <= limit, 'production_run_storage_limit', 413)
    return raw


class ProductionRunStore:
    def __init__(self, store, joint_plan_store, motion_store, production, *, film_creation=None, sequence_store=None,
            resource_stage=None, scene_space_adapter=None, workspace=None, animatic_store=None,
            resource_prefab_store=None, reference_store=None, layer_store=None,
            image_reviewer=None, image_producer_options=None):
        self.store, self.joint, self.motion, self.production = store, joint_plan_store, motion_store, production
        self.film_creation = film_creation
        self.sequence_store = sequence_store
        self.scene_space_adapter = scene_space_adapter
        self.workspace = workspace
        self.animatic_store = animatic_store
        self.reference_store = reference_store
        self.layer_store = layer_store
        self.shot_previews = None
        if resource_stage is None and film_creation is not None:
            from .production_resource_stage import ProductionResourceStage
            resource_stage = ProductionResourceStage(store, film_creation,
                prefab_store=resource_prefab_store, image_reviewer=image_reviewer,
                image_producer_options=image_producer_options)
        self.resource_stage = resource_stage
        with store.transaction() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS production_runs (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                idem TEXT NOT NULL, request_hash TEXT NOT NULL, document TEXT NOT NULL,
                UNIQUE(owner, idem));
                CREATE INDEX IF NOT EXISTS production_runs_project ON production_runs(project_id);
                CREATE TABLE IF NOT EXISTS production_run_narration_evidence (
                    run_id TEXT NOT NULL, scene_id TEXT NOT NULL, binding_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, PRIMARY KEY(run_id,scene_id));
                CREATE TABLE IF NOT EXISTS production_run_word_alignments (
                    run_id TEXT NOT NULL, scene_id TEXT NOT NULL, audio_version_id TEXT NOT NULL,
                    document TEXT NOT NULL, document_sha256 TEXT NOT NULL,
                    PRIMARY KEY(run_id,scene_id));''')

    @staticmethod
    def public(run, *, current=False):
        result = {key: run.get(key) for key in ('id', 'project_id', 'joint_plan_version_id',
            'request_key', 'status', 'phase', 'voice', 'draft_render_id', 'error', 'blocked_reason', 'draining',
            'created_at', 'finished_at', 'renderer_mode', 'draft_render_source', 'library_binding')}
        silent = run.get('audio_mode') == 'silent'
        if 'audio_mode' in run:
            result['audio_mode'] = run['audio_mode']
        if 'staged_narration' in run:
            result['staged_narration'] = deepcopy(run['staged_narration'])
        if 'workflow_mode' in run:
            result.update(workflow_mode=run['workflow_mode'],
                workflow_stages=list(run['workflow_stages']),
                workflow_approved=list(run['workflow_approved']),
                workflow_checkpoint=ProductionRunStore._checkpoint(run) if current else None)
        if 'production_scope' in run:
            result['production_scope'] = shot_scope.public(run['production_scope'])
            result['production_scope_options'] = ProductionRunStore._scope_batch_options(run)
            result['continuity_checks'] = ProductionRunStore._batch_continuity(run)
        if 'art_lock' in run:
            result['art_lock'] = deepcopy(run['art_lock'])
            result['art_lock_sha256'] = run['art_lock_sha256']
            if run.get('project_cast'):
                result['project_cast'] = True
            if run.get('character_candidate_id'):
                result['character_candidate_id'] = run['character_candidate_id']
        if 'character_upgrade' in run:
            result['character_upgrade'] = {key:deepcopy(value) for key,value in run['character_upgrade'].items()
                if not key.startswith('previous_') and key not in {'old_lock','new_lock'}}
            result['character_upgrade_sha256'] = digest(run['character_upgrade'])
            result['character_call_evidence'] = [dict(scene_id=item['scene_id'],
                module_version_id=item.get('module_version_id'), character_calls={key: deepcopy(value)
                    for key, value in (item.get('character_calls') or {}).items() if key != 'receipt'})
                for item in run['items']]
        if 'direction' in run:
            result.update(direction_id=run['direction_id'], direction_sha256=run['direction_sha256'],
                          art_components=[deepcopy(item.get('art_components', {})) for item in run['items']])
        if 'production_timeline' in run:
            result['production_timeline'] = deepcopy(run['production_timeline'])
            result['production_timeline_sha256'] = run['production_timeline_sha256']
        if 'film_export_timeline_sha256' in run:
            result['film_export_timeline_sha256'] = run['film_export_timeline_sha256']
        if run.get('animatic_handoffs'):
            result['animatic_handoffs'] = deepcopy(run['animatic_handoffs'])
        if run.get('cross_shot_references'):
            result['cross_shot_references'] = deepcopy(run['cross_shot_references'])
        if run.get('creative_inheritance'):
            result['creative_inheritance'] = True
            result['creative_inheritance_contexts'] = {item['scene_id']: deepcopy(item['creative_inheritance_context'])
                for item in run['items'] if item.get('creative_inheritance_context')}
        if run.get('prefab_cache_plan'):
            result['prefab_cache_plan'] = deepcopy(run['prefab_cache_plan'])
        if 'scene_source_recovery' in run:
            result['scene_source_recovery'] = {key:deepcopy(run['scene_source_recovery'][key]) for key in (
                'schema','source_run_id','source_run_sha256','source_scene_sha256','source_task_sha256',
                'source_usage_sha256','author_job_id','author_input_sha256','author_result_sha256',
                'source_sha256','plan_sha256','configuration_sha256','film_sha256',
                'measured_author_usage','original_deadline_at','execution_deadline_at','extra_author_jobs')}
        if 'scene_review_continuation' in run:
            result['scene_review_continuation']=deepcopy(run['scene_review_continuation'])
        if 'scene_source_import' in run:
            result['scene_source_import']=deepcopy(run['scene_source_import'])
        if 'scene_source_import_resume' in run:
            result['scene_source_import_resume']=deepcopy(run['scene_source_import_resume'])
        if 'rendering_route' in run:
            result['rendering_route'] = deepcopy(run['rendering_route'])
        raw_items = run.get('items') if type(run.get('items')) is list else []
        frozen = run.get('frozen') if type(run.get('frozen')) is dict else {}
        frozen_scenes = frozen.get('scenes') if type(frozen.get('scenes')) is list else []
        if ((frozen.get('joint_plan') or {}).get('scene_adaptation') or {}).get('status') == 'ready':
            result['staged_plan'] = True
        items = []
        for item, frozen in zip(raw_items, frozen_scenes):
            seconds = item.get('audio_seconds')
            interval = frozen.get('silent_interval')
            duration = None
            if interval is not None:
                duration = (interval['end_frame'] - interval['start_frame']) / 24
            elif silent:
                duration = math.ceil(frozen['duration_seconds'] * 24) / 24
            elif seconds is not None:
                duration = math.ceil((seconds + frozen['leading_seconds'] + frozen['trailing_seconds']) * 24) / 24
            items.append(dict({key: item.get(key) for key in PUBLIC_ITEM}, duration_seconds=duration,
                              candidate_current=bool(current and (item.get('motion_version_id')
                                                     or item.get('module_version_id')
                                                     or run.get('renderer_mode')=='scene-space' and item.get('world_source_sha256')))))
            from .production_layer_producers import planned_layers
            if item.get('scene_id') and planned_layers(run,item):
                items[-1]['has_layer_program'] = True
            if team := item.get('team_result'):
                items[-1]['team_roles'] = [r['role'] for r in team['calls']]
                items[-1]['team_cast'] = {k:v['identity'] for k,v in team['art'].items()}
            if silent:
                items[-1].update(audio_status=item['audio_status'], clock_source='silent')
        result.update(items=items, current=bool(current),
            duration_seconds=sum(item['duration_seconds'] for item in items)
                if items and all(item['duration_seconds'] is not None for item in items) else None,
            duration_source=('planned_visual_durations_on_24fps_clock' if silent
                else 'measured_recordings_and_frame_quantized_pauses') if items else None,
            review_status='not_reviewed', selection='draft_only',
            progress=dict(done=sum((0 if silent else bool(item.get('audio_version_id')))
                                   + bool(item.get('motion_version_id') or item.get('module_version_id'))
                                   for item in raw_items) + int(run['status'] == 'completed'),
                          total=(1 if silent else 2) * len(raw_items) + 1))
        if 'audio_reuse' in run:
            result.update(audio_reuse=deepcopy(run['audio_reuse']),
                audio_reuse_sha256=run['audio_reuse_sha256'], work_budget=deepcopy(run['work_budget']))
        if 'staged_recording_reuse' in run:
            result['staged_recording_reuse'] = deepcopy(run['staged_recording_reuse'])
        placements = [item['cut_placement'] for item in raw_items if 'cut_placement' in item]
        if placements:
            result['shot_cut_placements'] = deepcopy(placements)
            if placements[-1]['target_index'] == len(raw_items) - 1:
                result['final_cut_placement'] = deepcopy(placements[-1])
        if staged_review := run.get('staged_review'):
            result['staged_preview_review'] = dict(candidate_version_id=staged_review['candidate_version_id'],
                outstanding=deepcopy(staged_review.get('outstanding', [])))
        if 'narration_resumes' in run:
            result['narration_resumes'] = deepcopy(run['narration_resumes'])
        if 'export_retries' in run:
            result['export_retries'] = deepcopy(run['export_retries'])
        if 'module_reuse' in run:
            result.update(module_reuse=deepcopy(run['module_reuse']),
                module_reuse_sha256=run['module_reuse_sha256'],
                module_work_budget=deepcopy(run['module_work_budget']))
        if 'source_runtime_admission_receipt' in run:
            result['source_runtime_admission_receipt'] = deepcopy(run['source_runtime_admission_receipt'])
        if 'sequence_registration' in run:
            result.update(sequence_id=run['sequence_registration']['sequence_id'],
                sequence_registration=deepcopy(run['sequence_registration']))
        if 'resource_authoring' in run:
            result.update(resource_authoring=deepcopy(run['resource_authoring']),
                resource_work_budget=deepcopy(run['resource_work_budget']))
        if 'resource_plan_registration' in run:
            result.update(resource_plan_registration=deepcopy(run['resource_plan_registration']),
                resources=deepcopy(run.get('resource_progress', {})))
        for key in ('image_budget', 'image_count', 'image_jobs_used', 'image_repairs_used', 'image_pause', 'image_manifest',
                    'image_manifest_sha256', 'adopted_image_manifest_sha256'):
            if key in run:
                result[key] = deepcopy(run[key])
        if 'scene_space' in run:
            result['scene_space'] = deepcopy(run['scene_space'])
            preview_prefix = f"/api/production-runs/{run['id']}/scene-previews/"
            spatial = result['scene_space']
            previews = [*spatial.get('previews', []), *spatial.get('preview_clips', [])]
            for attempt in spatial.get('retained_attempts', []):
                previews.extend(attempt.get('previews', []))
            for preview in previews:
                url = preview.get('url')
                if not isinstance(url, str) or not url.startswith(preview_prefix):
                    continue
                identifier = url[len(preview_prefix):]
                if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}', identifier) and preview.get('render_id', identifier) == identifier:
                    preview['url'] = '/api/v1/' + url[len('/api/'):]
            for public_item, item in zip(result['items'],raw_items):
                public_item.update(world_source_sha256=item.get('world_source_sha256'),
                    scene_space_plan_sha256=item.get('scene_space_plan_sha256'))
            result['progress']['done'] = sum(bool(item.get('world_source_sha256')) for item in raw_items) + int(run['status']=='completed')
        if 'resource_deadline_resumes' in run:
            result['resource_deadline_resumes'] = deepcopy(run['resource_deadline_resumes'])
        if 'module_retries' in run:
            result['module_retries'] = deepcopy(run['module_retries'])
        if 'recorded_preparation_retries' in run:
            result['recorded_preparation_retries'] = deepcopy(run['recorded_preparation_retries'])
        if 'cancelled_preview_retries' in run:
            result['cancelled_preview_retries'] = deepcopy(run['cancelled_preview_retries'])
        if 'professional_review_retries' in run:
            result['professional_review_retries'] = deepcopy(run['professional_review_retries'])
        if 'failed_correction_retries' in run:
            result['failed_correction_retries'] = deepcopy(run['failed_correction_retries'])
        if 'module_completion_recoveries' in run:
            result['module_completion_recoveries'] = deepcopy(run['module_completion_recoveries'])
        if 'word_keywords' in run:
            result['word_keywords'] = deepcopy(run['word_keywords'])
        if run.get('shot_preview_indices'):
            result['shot_pipeline'] = pipeline.public(run)
        return result

    @staticmethod
    def _registration(sequence_id=None, parent_source=None):
        return dict(schema='video.production-run-sequence-registration.v1', status='awaiting_draft',
            sequence_id=sequence_id, source=None, parent_source=deepcopy(parent_source), error=None)

    def _verified_sequence_source(self, run):
        """Resolve actual immutable film bytes and the already admitted snapshot.

        This is a local custody check, not another render or media observation.
        Call outside a business transaction: creation owns its own connections.
        """
        if self._uses_scene_space(run):
            require(run['status']=='completed' and not (run.get('cancel_requested') or run.get('draining')
                or run.get('blocked_reason')),'production_run_sequence_source_not_completed',409)
            require(digest(run['frozen'])==run['binding_sha256'] and digest(run['film'])==run['film_sha256'],
                'production_run_sequence_source_changed',409)
            return self._scene_space_service().verified_source(run)
        from .gpu_render_client import validate_saved_result
        self._require_module_reuse(run)
        require(self._uses_film(run) and run['status'] == 'completed'
            and not (run.get('cancel_requested') or run.get('draining') or run.get('blocked_reason')),
            'production_run_sequence_source_not_completed', 409)
        require(digest(run['frozen']) == run['binding_sha256']
            and digest(run['film']) == run['film_sha256']
            and run['film']['content_binding_sha256'] == run['binding_sha256'],
            'production_run_sequence_source_changed', 409)
        intent = run.get('intents', {}).get('draft')
        require(type(intent) is dict and intent.get('phase') == 'draft',
            'production_run_sequence_source_invalid', 409)
        child = self._lookup(run, intent)
        require(type(child) is dict and child.get('id') == run.get('draft_render_id')
            and child.get('status') == 'completed' and child.get('stop_proven') is True
            and not child.get('cancel_requested') and child.get('error') is None,
            'production_run_sequence_source_invalid', 409)
        previous_snapshot = run.get('render_snapshot_sha256')
        self._validate_film_draft(run, child)
        require(previous_snapshot in (None, run['render_snapshot_sha256']),
            'production_run_sequence_source_changed', 409)
        snapshot = self._film_service().render_snapshot(child['id'])
        expected_modules = {target['module_id']: item['module_sha256']
                            for target, item in zip(run['module_targets'], run['items'])}
        if run.get('word_keywords'):
            from .hyperframes_film_project import module_identity
            from .production_word_keywords import compile_keyword_modules
            modules, boundaries = [], []
            for index, item in enumerate(run['items']):
                result = self._frozen_module_package(run, index)['result']
                module = result['module']
                require(module['module_id'] in expected_modules
                        and module_identity(module) == item['module_sha256'],
                        'production_run_module_package_changed', 409)
                modules.append(module)
                incoming = result['incoming_boundary']
                if incoming is not None:
                    boundaries.append(incoming['boundary'])
                    if incoming['transition_module'] is not None:
                        modules.append(incoming['transition_module'])
            compiled, _ = compile_keyword_modules(modules, boundaries, run['film'], run['word_keywords'])
            expected_modules = {module['module_id']: module_identity(module) for module in compiled}
        if child.get('corrective_receipt_sha256'):
            from .production_corrective_registration import registered_overlays
            operation = self._film_service().operation('render', child['id'], run['owner'])
            for overlay in registered_overlays(operation, snapshot):
                module = overlay['module_id']
                require(run['module_targets'][overlay['scene_index']]['module_id'] == module
                    and expected_modules.get(module) == overlay['original_module_sha256'],
                    'production_run_sequence_snapshot_mismatch', 409)
                expected_modules[module] = overlay['derived_module_sha256']
        require(snapshot['sha256'] == run['render_snapshot_sha256']
            and snapshot['project_id'] == run['project_id'] and snapshot['production_run_id'] == run['id']
            and snapshot['film_sha256'] == run['film_sha256']
            and snapshot['module_sha256'] == expected_modules,
            'production_run_sequence_snapshot_mismatch', 409)
        checked = validate_saved_result(self._film_service(), run['owner'], child, snapshot,
            operator_receipt_sha256=child.get('corrective_receipt_sha256'))
        raw = self._film_service().video(run['owner'], child['id'])
        require(type(raw) is bytes and len(raw) == checked['bytes']
            and hashlib.sha256(raw).hexdigest() == checked['sha256'],
            'production_run_sequence_media_changed', 409)
        return dict(source=dict(run_id=run['id'], version_id=child['id'], sha256=checked['sha256']),
            snapshot_sha256=snapshot['sha256'], film_sha256=run['film_sha256'],
            request_sha256=child['request_sha256'], configuration_sha256=child['configuration_sha256'])

    def _sequence_parent(self, owner, project_id, source_run_id, seen=None):
        """A mutation-side preparation; GET/list never register historical work."""
        with self.store.lock:
            with self.store.transaction() as db:
                run = self._read(db, source_run_id, owner)
                self.store._project(db, owner, project_id)
                require(run['owner'] == owner and run['project_id'] == project_id, 'not_found', 404)
            seen = set() if seen is None else set(seen)
            require(source_run_id not in seen and len(seen) < 64,
                'production_run_sequence_lineage_invalid', 409)
            seen.add(source_run_id)
            try:
                self._register_sequence(run, seen=seen)
            except ServiceError as error:
                self._registration_error(run, error.code, blocked=True)
                raise
            except (OSError, sqlite3.Error):
                self._registration_error(run, 'production_run_sequence_unavailable', blocked=True)
                raise ServiceError('production_run_sequence_unavailable', 503) from None
            except Exception:
                self._registration_error(run, 'production_run_sequence_registration_interrupted', blocked=False)
                raise ServiceError('production_run_sequence_registration_interrupted', 503) from None
            registration = run['sequence_registration']
            require(registration['status'] == 'registered', 'production_run_sequence_registration_pending', 409)
            return dict(sequence_id=registration['sequence_id'], source=deepcopy(registration['source']),
                snapshot_sha256=run['sequence_intent']['binding']['snapshot_sha256'])

    def _registration_error(self, run, code, *, blocked):
        if 'sequence_registration' not in run:
            run['sequence_registration'] = self._registration()
        run['sequence_registration'].update(status='blocked' if blocked else 'pending', error=code)
        self._save(run)

    def _require_sequence_admission(self, run):
        if 'sequence_registration' not in run:
            return
        require(self.sequence_store is not None, 'production_run_sequence_unavailable', 503)
        try:
            # Read-only lookup also checks the existing sidecar before any new
            # paid child. A lost database is never recreated by this path.
            self.sequence_store.source_for_run(run['owner'], run['project_id'], run['id'])
            lineage = run['sequence_lineage']
            require(digest(lineage) == run['sequence_lineage_sha256'],
                'production_run_sequence_lineage_changed', 409)
            parent = lineage['parent']
            if parent is not None:
                prior = self.sequence_store.source_for_run(run['owner'], run['project_id'],
                    parent['source']['run_id'], parent['source']['version_id'])
                require(prior is not None and prior['source'] == parent['source']
                    and prior['sequence']['id'] == parent['sequence_id'],
                    'production_run_sequence_parent_missing', 409)
        except (OSError, sqlite3.Error):
            raise ServiceError('production_run_sequence_unavailable', 503) from None

    def _freeze_sequence_intent(self, run, binding, *, seen=None):
        lineage = run.get('sequence_lineage')
        if lineage is None:
            parent = None
            if 'audio_reuse' in run:
                parent = self._sequence_parent(run['owner'], run['project_id'],
                    run['audio_reuse']['source_run_id'], seen=seen)
            lineage = dict(origin_run_id=run['id'] if parent is None else None, parent=parent)
            run['sequence_lineage'], run['sequence_lineage_sha256'] = lineage, digest(lineage)
        require(digest(lineage) == run.get('sequence_lineage_sha256'),
            'production_run_sequence_lineage_changed', 409)
        parent = lineage['parent']
        registration = run.get('sequence_registration') or self._registration(
            parent['sequence_id'] if parent else None, parent['source'] if parent else None)
        require(registration.get('source') in (None, binding['source']),
            'production_run_sequence_source_changed', 409)
        existing = self.sequence_store.source_for_run(run['owner'], run['project_id'],
            run['id'], binding['source']['version_id'])
        sequence_id = parent['sequence_id'] if parent else registration['sequence_id']
        # A known binding may be recovered; a missing known binding must never
        # become a fresh sequence with replenished allowances.
        if sequence_id is not None:
            self.sequence_store.get(run['owner'], run['project_id'], sequence_id)
        if existing is not None:
            require(existing['source'] == binding['source']
                and sequence_id in (None, existing['sequence']['id']),
                'production_run_sequence_binding_changed', 409)
        elif registration['status'] == 'registered':
            raise ServiceError('production_run_sequence_binding_missing', 409)
        if parent:
            prior = self.sequence_store.source_for_run(run['owner'], run['project_id'],
                parent['source']['run_id'], parent['source']['version_id'])
            require(prior is not None and prior['source'] == parent['source']
                and prior['sequence']['id'] == parent['sequence_id'],
                'production_run_sequence_parent_missing', 409)
        action = 'bind' if parent else 'create'
        revision = (self.sequence_store.get(run['owner'], run['project_id'], sequence_id)['revision']
            if parent else None)
        intent = dict(schema='video.production-run-sequence-intent.v1', action=action,
            key='production-sequence:' + run['id'] + ':' + action + ':0',
            binding=deepcopy(binding), sequence_id=sequence_id, expected_revision=revision,
            parent=deepcopy(parent), attempt=0)
        if run.get('character_upgrade'):
            intent['key'] += ':character-upgrade:' + run['character_upgrade']['request_sha256'][:24]
        registration.update(status='pending', source=deepcopy(binding['source']), error=None)
        run['sequence_registration'], run['sequence_intent'] = registration, intent
        run['sequence_intent_sha256'] = digest(intent)
        self._save(run)  # Durable outbox precedes the independent ledger write.

    def _register_sequence(self, run, *, seen=None):
        require(self.sequence_store is not None, 'production_run_sequence_unavailable', 503)
        binding = self._verified_sequence_source(run)
        if 'sequence_intent' not in run:
            self._freeze_sequence_intent(run, binding, seen=seen)
        intent = run['sequence_intent']
        require(digest(intent) == run.get('sequence_intent_sha256')
            and intent['binding'] == binding
            and digest(run['sequence_lineage']) == run['sequence_lineage_sha256']
            and intent['parent'] == run['sequence_lineage']['parent']
            and run['sequence_registration']['source'] == binding['source']
            and run['sequence_registration']['parent_source'] == (intent['parent']['source'] if intent['parent'] else None),
            'production_run_sequence_intent_changed', 409)
        owner, project_id, source = run['owner'], run['project_id'], binding['source']
        existing = self.sequence_store.source_for_run(owner, project_id, run['id'], source['version_id'])
        recorded_id = run['sequence_registration']['sequence_id']
        if existing is not None:
            require(existing['source'] == source and recorded_id in (None, existing['sequence']['id'])
                and intent['sequence_id'] in (None, existing['sequence']['id']),
                'production_run_sequence_binding_changed', 409)
            if intent['action'] == 'create':
                require(existing['sequence']['origin_run_id'] == run['id']
                    and existing['sequence']['origin_source'] == source,
                    'production_run_sequence_lineage_invalid', 409)
            sequence_id = existing['sequence']['id']
        elif recorded_id is not None and intent['action'] == 'create':
            raise ServiceError('production_run_sequence_binding_missing', 409)
        elif intent['action'] == 'create':
            require(run['sequence_lineage']['origin_run_id'] == run['id']
                and 'audio_reuse' not in run and intent['parent'] is None,
                'production_run_sequence_lineage_invalid', 409)
            sequence_id = self.sequence_store.create(owner, project_id, source, intent['key'])['id']
        else:
            parent = intent['parent']
            prior = self.sequence_store.source_for_run(owner, project_id,
                parent['source']['run_id'], parent['source']['version_id'])
            require(prior is not None and prior['source'] == parent['source']
                and prior['sequence']['id'] == intent['sequence_id'] == recorded_id,
                'production_run_sequence_parent_missing', 409)
            try:
                self.sequence_store.bind_source(owner, project_id, intent['sequence_id'], source,
                    intent['key'], expected_revision=intent['expected_revision'])
            except ServiceError as error:
                if error.code != 'production_sequence_revision_conflict':
                    raise
                # Preserve the rejected CAS intent, then freeze a distinct
                # metadata-only attempt. No old key ever acquires a new body.
                current = self.sequence_store.get(owner, project_id, intent['sequence_id'])
                history = run.setdefault('sequence_intent_history', [])
                require(len(history) < 64, 'production_run_sequence_registration_conflict', 409)
                history.append(dict(intent_sha256=digest(intent), key=intent['key'],
                    expected_revision=intent['expected_revision'], error=error.code))
                updated = deepcopy(intent)
                updated.update(attempt=intent['attempt'] + 1, expected_revision=current['revision'],
                    key='production-sequence:' + run['id'] + ':bind:' + str(intent['attempt'] + 1))
                run['sequence_intent'], run['sequence_intent_sha256'] = updated, digest(updated)
                run['sequence_registration'].update(status='pending', error=error.code)
                self._save(run)
                return
            sequence_id = intent['sequence_id']
        run['sequence_registration'].update(status='registered', sequence_id=sequence_id,
            source=deepcopy(source), error=None)
        self._save(run)

    @staticmethod
    def _uses_film(run):
        return run.get('renderer_mode') == FILM_RENDERER

    @staticmethod
    def _uses_scene_space(run):
        return run.get('renderer_mode') == 'scene-space'

    def _scene_space_service(self):
        require(self.scene_space_adapter is not None,'scene_space_production_unavailable',503)
        return self.scene_space_adapter

    def _film_service(self):
        require(self.film_creation is not None, 'production_run_film_unavailable', 503)
        return self.film_creation

    @staticmethod
    def _check_film_configuration(value):
        require(type(value) is dict and value.get('available') is True
            and value.get('renderer_mode') == FILM_RENDERER
            and type(value.get('configuration_sha256')) is str
            and re.fullmatch(r'[0-9a-f]{64}', value['configuration_sha256'])
            and type(value.get('max_seconds')) in (int, float)
            and 0 < value['max_seconds'] <= MAX_SECONDS and value.get('fps') == 24,
            'production_run_film_unavailable', 503)
        require(len(packed(value).encode()) <= 16384, 'production_run_film_configuration_invalid', 503)
        return deepcopy(value)

    def _require_film_configuration(self, run):
        from .production_export_retry import receipt as export_receipt
        exported = export_receipt(run)
        if exported is not None:
            current = self._film_service().export_readiness()
            require(current.get('available') is True
                and current.get('configuration_sha256') == exported['target_configuration']['sha256'],
                'production_run_export_configuration_changed', 409)
            return
        current = self._check_film_configuration(self._film_service().readiness())
        require(current == run['film_creation_configuration'],
            'production_run_film_configuration_changed', 409)
        if 'source_runtime_admission_receipt' in run:
            self._film_service().source_runtime_configuration_for_child(run, 'draft')

    @staticmethod
    def _module_targets(run_id, count):
        prefix = run_id.replace('-', '')[:20]
        return [dict(module_id=f'film-{prefix}-scene-{index:03d}',
            namespace=f'f{prefix}_scene_{index:03d}', transition_target=None if index == 0 else dict(
                module_id=f'film-{prefix}-transition-{index:03d}', namespace=f'f{prefix}_transition_{index:03d}'))
            for index in range(count)]

    def _frozen_module_package(self, run, index):
        from .creative_film_module_contract import validate_module_package
        item = run['items'][index]
        package = validate_module_package(self._film_service().module_package(run['owner'], item['module_version_id']))
        require(digest(package) == item['module_package_sha256'],
            'production_run_module_package_changed', 409)
        return package

    @staticmethod
    def _read(db, run_id, owner=None):
        row = db.execute('SELECT owner,document FROM production_runs WHERE id=?', (run_id,)).fetchone()
        if row is None or owner is not None and row['owner'] != owner:
            raise ServiceError('not_found', 404)
        return json.loads(row['document'])

    @staticmethod
    def _write(db, run):
        raw = _pack_run(run, update_db=db)
        db.execute('UPDATE production_runs SET document=? WHERE id=?', (raw, run['id']))

    def _save(self, run):
        with self.store.transaction() as db:
            self._write(db, run)

    @staticmethod
    def _workflow_stages(run):
        stages = []
        if run.get('audio_mode') != 'silent':
            stages.append('audio')
        if any(node['producer'] != 'verified-recording' for node in run.get('resource_plan', {}).get('nodes', [])):
            stages.append('assets')
        stages.append('shots')
        if run.get('shot_preview_indices'):
            stages.append('preview')
        return [*stages, 'draft', 'review']

    @staticmethod
    def _checkpoint(run):
        if (run.get('staged_narration') and run.get('workflow_checkpoint') == 'audio'
                and run['status'] in ACTIVE and not (run.get('cancel_requested') or run.get('draining'))):
            return 'audio'
        if run.get('workflow_mode') != 'manual' or run.get('cancel_requested') or run.get('draining'):
            return None
        if run['status'] in ACTIVE:
            return run.get('workflow_checkpoint')
        if (run['status'] == 'completed' and 'draft' in run['workflow_approved']
                and 'review' not in run['workflow_approved']):
            return 'review'
        return None

    @staticmethod
    def _wait_for_checkpoint(run, stage):
        if (run.get('workflow_mode') != 'manual' or stage not in run['workflow_stages']
                or stage in run['workflow_approved']):
            return False
        if run.get('workflow_checkpoint') != stage:
            run.update(status='running', error=None, workflow_checkpoint=stage)
        return True

    def image_bytes(self, owner, run_id, sha256):
        with self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            self.store._project(db, owner, run['project_id'])
            manifest = run.get('image_manifest')
            require(manifest and digest(manifest) == run['image_manifest_sha256']
                    and not run.get('cancel_requested')
                    and manifest.get('run_id', run_id) == run_id
                    and manifest.get('project_id', run['project_id']) == run['project_id']
                    and any(candidate['png']['sha256'] == sha256
                            or ('depth' in candidate.get('postprocess', ())
                                and (candidate.get('depth_png') or {}).get('sha256') == sha256)
                            for candidate in (row['candidate'] for row in manifest['images'])),
                    'not_found', 404)
            return self._film_service().images._read(db, owner, run['project_id'], sha256)

    def retry_image(self, owner, run_id, pause_sha256):
        """Acknowledge one frozen failure. The ledger makes a crash between databases replayable."""
        with self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            require(self._matches(run, project, db), 'production_run_inputs_changed', 409)
            if pause_sha256 == run.get('last_image_retry') and pause_sha256:
                return self.public(run, current=True)
            pause = run.get('image_pause')
            require(pause and pause['sha256'] == pause_sha256 and run['status'] in ACTIVE
                    and not (run.get('cancel_requested') or run.get('draining'))
                    and run['resource_progress']['stop_proven'] and pause['retry'] in {'generation', 'review'},
                    'generated_image_retry_unavailable', 409)
            # Only a fully stopped batch may exclude human waiting time. Use the
            # original remaining duration so replays cannot compound an extension.
            ledger = self.resource_stage.ledger
            if pause['retry'] == 'generation':
                require(can_generate(run, ledger.get(owner, run_id), pause['node_id']),
                        'generated_image_budget_exhausted', 409)
            if pause.get('remaining_seconds', 0) > 0:
                ledger.extend_batch(owner, run_id, ledger.clock() + pause['remaining_seconds'])
            if pause['retry'] == 'generation':
                view = ledger.retry(owner, run_id, pause['node_id'], 'image-' + pause_sha256)
                self._resource_progress(run, view)
            run.pop('image_pause')
            run['last_image_retry'] = pause_sha256
            self._write(db, run)
            return self.public(run, current=True)

    def approve_checkpoint(self, owner, run_id, checkpoint, *, audio_evidence_sha256=None,
                           image_manifest_sha256=None):
        """Confirm exactly the current candidate and preserve retries of the same action."""
        with self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            require(self._matches(run, project, db), 'production_run_inputs_changed', 409)
            require(run.get('workflow_mode') == 'manual', 'production_workflow_checkpoint_unavailable', 409)
            if checkpoint == 'assets':
                require(image_manifest_sha256 == run.get('image_manifest_sha256'),
                        'generated_image_manifest_changed', 409)
            if checkpoint in run['workflow_approved']:
                return self.public(run, current=True)
            require(checkpoint is not None and checkpoint == self._checkpoint(run),
                    'production_workflow_checkpoint_unavailable', 409)
            if checkpoint == 'audio' and 'staged_narration' in run:
                self._refresh_staged_narration(db, run, project)
                evidence = run['staged_narration']
                require(evidence['status'] == 'ready', evidence['reason'], 409)
                if audio_evidence_sha256 is not None or db.execute(
                        'SELECT 1 FROM production_run_word_alignments WHERE run_id=? LIMIT 1', (run_id,)).fetchone():
                    require(audio_evidence_sha256 == evidence['review_sha256'],
                            'production_run_narration_evidence_changed', 409)
                evidence['approved_sha256'] = evidence['review_sha256']
            if checkpoint == 'assets' and 'image_manifest' in run:
                self._film_service().images.adopt(db, run, image_manifest_sha256, owner)
            run.pop('workflow_checkpoint', None)
            run['workflow_approved'].append(checkpoint)
            self._write(db, run)
            return self.public(run, current=True)

    def scope_action(self, owner, run_id, request, idem):
        """Apply one explicit trial/batch, adoption or pause decision."""
        allowed = {'action', 'expected_sha256', 'count', 'through_index', 'all', 'style'}
        require(type(request) is dict and set(request) <= allowed
            and type(request.get('action')) is str
            and request['action'] in shot_scope.ACTIONS
            and type(request.get('expected_sha256')) is str
            and re.fullmatch(r'[0-9a-f]{64}', request['expected_sha256'])
            and (('style' in request) == (request['action'] == 'change_style'))
            and type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_shot_scope_action_invalid')
        action = request['action']
        if action in {'change_style', 'replan_visuals'}:
            return self.change_style(owner, run_id, request, idem)
        range_keys = {'count', 'through_index', 'all'} & set(request)
        if action not in {'continue', 'adopt_and_continue'}:
            require(not range_keys, 'production_shot_scope_range_unexpected')
        with self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            require(self._matches(run, project, db), 'production_run_inputs_changed', 409)
            require(run['status'] in ACTIVE and not (run.get('cancel_requested') or run.get('draining')),
                'production_shot_scope_unavailable', 409)
            scope = run.get('production_scope')
            require(type(scope) is dict, 'production_shot_scope_unavailable', 409)
            fingerprint = digest(request)
            for row in scope.get('decisions', []):
                if row.get('idempotency_key') != idem:
                    continue
                require(row.get('request_sha256') == fingerprint,
                    'production_shot_scope_request_conflict', 409)
                return self.public(run, current=True)
            before = shot_scope.scope_sha256(scope)
            require(request['expected_sha256'] == before, 'production_shot_scope_changed', 409)
            now = time.time()
            updated = deepcopy(scope)
            adopted = []
            if action in {'continue', 'adopt', 'adopt_and_continue'}:
                require(scope.get('awaiting_decision') is True, 'production_shot_scope_not_awaiting', 409)
                require(not scope.get('paused'), 'production_shot_scope_paused', 409)
                require(not scope.get('blockers'), 'production_shot_scope_blockers_unresolved', 409)
                if action in {'adopt', 'adopt_and_continue'}:
                    batch = next((row for row in reversed(scope.get('batches', []))
                        if row.get('state') == 'awaiting_decision'), None)
                    require(batch is not None, 'production_shot_scope_batch_missing', 409)
                    indices = scope['authorized_indices']
                    require(not self._scope_preview_blockers(run, indices),
                            'production_shot_scope_blockers_unresolved', 409)
                    for index in indices:
                        item = run['items'][index]
                        require(item.get('module_version_id') and item.get('module_sha256'),
                            'production_shot_scope_module_missing', 409)
                        adopted.append(dict(scene_id=item['scene_id'],
                            module_version_id=item['module_version_id'],
                            module_sha256=item['module_sha256'],
                            module_package_sha256=item.get('module_package_sha256')))
                    updated = shot_scope.adopt(updated, adopted, now=now)
                    if shot_scope.complete(updated, len(run['items'])):
                        updated['awaiting_decision'] = False
                        updated['batches'][-1]['state'] = 'accepted'
                        updated['batches'][-1]['accepted_at'] = now
                if action in {'continue', 'adopt_and_continue'}:
                    updated, _ = shot_scope.expand(updated, len(run['items']),
                        count=request.get('count'), through_index=request.get('through_index'),
                        all_indices=request.get('all', False), now=now)
                    self._refresh_scope_previews(run, updated)
                    if 'resource_plan_registration' in run:
                        run.pop('prepared_resource_references', None)
                        if 'image_budget' in run:
                            for key in ('image_manifest', 'image_manifest_sha256', 'adopted_image_manifest_sha256'):
                                run.pop(key, None)
                            if 'assets' in run.get('workflow_approved', []):
                                run['workflow_approved'].remove('assets')
                        run['resource_batch_deadline'] = now + _resource_seconds(
                            run['resource_plan'], run.get('image_budget'))
            elif action == 'retry_preview':
                require(scope.get('awaiting_decision') and scope.get('blockers')
                        and not scope.get('paused'), 'production_scope_retry_not_ready', 409)
                require(self.shot_previews is not None and self.shot_previews.available,
                        'production_shot_preview_unavailable', 503)
                failed = {row['scene_id'] for row in scope['blockers']
                          if row['reason'] != 'production_visual_replan_required'}
                require(failed, 'production_visual_replan_required', 409)
                for index in scope['authorized_indices']:
                    item = run['items'][index]
                    if item['scene_id'] in failed:
                        item.pop('shot_preview', None)
                        item['preview_generation'] = item.get('preview_generation', 0) + 1
                updated.update(awaiting_decision=False, blockers=[])
                updated['batches'][-1]['state'] = 'serving'
                self._refresh_scope_previews(run, updated)
            elif action == 'pause':
                if not scope.get('paused'):
                    updated['paused_at'] = now
                    updated['paused'] = True
                    updated['pause_reason'] = 'user_paused'
            elif action == 'resume':
                if scope.get('paused'):
                    elapsed = max(0, now - updated.pop('paused_at', now))
                    if self.shot_previews is not None:
                        self.shot_previews.extend_queued_deadlines(db, run_id, elapsed)
                    updated['paused'] = False
                    updated['pause_reason'] = None
            else:
                raise ServiceError('production_shot_scope_action_invalid', 422)
            updated = shot_scope.append_decision(updated, dict(
                id=uuid4().hex, action=action, idempotency_key=idem,
                request_sha256=fingerprint, owner=owner, at=now,
                before_sha256=before, authorized_indices=list(updated['authorized_indices']),
                adopted=[row['scene_id'] for row in adopted]))
            run['production_scope'] = updated
            self._write(db, run)
            return self.public(run, current=True)

    def change_style(self, owner, run_id, request, idem):
        """Fork stage-four visual planning while preserving confirmed audio."""
        style = request.get('style')
        replan = request['action'] == 'replan_visuals'
        require((replan and set(request) == {'action', 'expected_sha256'}) or set(request) == {'action', 'expected_sha256', 'style'}
            and type(style) is str and 0 < len(style.strip()) <= 1200,
            'production_shot_scope_style_invalid')
        style = None if replan else style.strip()
        with self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            scope = run.get('production_scope')
            require(type(scope) is dict, 'production_shot_scope_unavailable', 409)
            fingerprint = digest(request)
            for row in scope.get('decisions', []):
                if row.get('idempotency_key') != idem:
                    continue
                require(row.get('request_sha256') == fingerprint,
                    'production_shot_scope_request_conflict', 409)
                return self.public(run, current=self._matches(run, project, db))
            require(self._matches(run, project, db), 'production_run_inputs_changed', 409)
            require(run['status'] in ACTIVE and not (run.get('cancel_requested') or run.get('draining')),
                'production_shot_scope_unavailable', 409)
            before = shot_scope.scope_sha256(scope)
            require(request['expected_sha256'] == before, 'production_shot_scope_changed', 409)
            row = db.execute('SELECT document FROM joint_plan_versions WHERE id=? AND owner=? AND project_id=?',
                (run['joint_plan_version_id'], owner, run['project_id'])).fetchone()
            require(row is not None, 'production_shot_scope_style_change_unavailable', 409)
            source_version = json.loads(row[0])
            operation_id = source_version.get('operation_id')
            require(type(operation_id) is str and operation_id,
                'production_shot_scope_style_change_unavailable', 409)
            operation = self.joint._op(db, operation_id, owner)
            head = self.joint._head(db, owner, run['project_id'])
            visual = self.joint._visual_planning(db, project, operation,
                self.joint._binding(project), head)
            require(visual and visual.get('token'),
                'production_shot_scope_style_change_unavailable', 409)
            token = visual['token']
            if replan:
                failed = [beat for index in scope['authorized_indices']
                    for beat in ((run['items'][index].get('shot_preview') or {}).get('staged_review')
                                 or {}).get('beats', [])
                    if beat['beat_status'] == 'technique_infeasible']
                require(scope.get('awaiting_decision') and failed and visual.get('style'),
                        'production_replan_evidence_required', 409)
                evidence = ', '.join(str(beat['beat_id']) for beat in failed)
                style = visual['style'] + '\n保留画风、原录音和词点。下列节拍在预演中无法按原技术实现，请重新设计画面调度并保留表达目标。' + evidence
                require(len(style) <= 1200, 'joint_plan_visual_style_invalid')
            # Retire this trial within the fork transaction. Other active work
            # must still pass the normal project-busy checks.
            require(not any(intent.get('active') for intent in run.get('intents', {}).values()),
                    'production_run_busy', 409)
            run.update(status='stale', finished_at=time.time())
            self._write(db, run)
            planned = self.joint.start_visual_planning(owner, operation_id, token, style, transaction=db)
            require(type(planned) is dict and type(planned.get('id')) is str,
                'production_shot_scope_style_change_unavailable', 409)
            updated = deepcopy(scope)
            updated['paused'] = True
            updated['pause_reason'] = 'visual_replan_requested' if replan else 'style_change_requested'
            updated = shot_scope.append_decision(updated, dict(
                id=uuid4().hex, action=request['action'], idempotency_key=idem,
                request_sha256=digest(request), owner=owner, at=time.time(),
                before_sha256=before, authorized_indices=list(updated['authorized_indices']),
                style=style, style_change_operation_id=planned['id'], adopted=[]))
            run['production_scope'] = updated
            self._write(db, run)
            return self.public(run, current=self._matches(run, project, db))

    def _refresh_scope_previews(self, run, scope):
        if (self.shot_previews is None or not self.shot_previews.available
                or not self._uses_film(run)):
            return
        authorized = set(scope['authorized_indices'])
        selected = {index for index in self.shot_previews.select(run) if index in authorized}
        selected.update(index for index in run.get('shot_preview_indices', []) if index in authorized)
        if scope.get('requires_selection'):
            selected.update(authorized)
        run['shot_preview_indices'] = sorted(selected)
        stages = list(run.get('workflow_stages', []))
        if run['shot_preview_indices'] and 'preview' not in stages:
            if 'draft' in stages:
                stages.insert(stages.index('draft'), 'preview')
            else:
                stages.append('preview')
            run['workflow_stages'] = stages

    def get(self, owner, run_id):
        with self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            return self.public(run, current=self._matches(run, project, db))

    def list(self, owner, project_id):
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            runs = [json.loads(row[0]) for row in db.execute(
                'SELECT document FROM production_runs WHERE owner=? AND project_id=? ORDER BY rowid DESC',
                (owner, project_id))]
            return [self.public(run, current=self._matches(run, project, db)) for run in runs]

    def _freeze(self, project, *, film_aware=False):
        return freeze_production_inputs(self.store, project, film_aware=film_aware)

    def _freeze_staged_preview_review(self, db, run):
        from agent_service.profiles.video_joint_plan_staged_contract import make_creative_input, validate_creative_result
        from .staged_preview_evidence import freeze_preview_beats, freeze_silent_preview_beats

        joint = run['frozen'].get('joint_plan') or {}
        adaptation, silent = joint.get('scene_adaptation'), joint.get('silent_handoff')
        if not (adaptation or silent) or not run.get('rendering_route', {}).get('scenes'):
            return
        row = db.execute('SELECT document FROM joint_plan_versions WHERE id=? AND owner=? AND project_id=?',
            (run['joint_plan_version_id'], run['owner'], run['project_id'])).fetchone()
        version = json.loads(row['document']) if row is not None else {}
        code = 'staged_preview_binding_invalid'
        if silent is not None:
            candidate = version.get('silent_candidate')
            require(candidate is not None and digest(candidate) == silent['candidate_sha256'], code, 409)
            original = candidate['handoff']
            require(original['shot_clock'] == silent['shot_clock']
                and original['scene_mapping'] == [{key: value for key, value in scene.items()
                    if key not in {'project_scene_id', 'visual_binding_sha256'}} for scene in silent['scenes']],
                code, 409)
            storyboard = next(step['result'] for step in candidate['stages'] if step['step'] == 'storyboard')
            self._apply_staged_preview_beats(run, freeze_silent_preview_beats(silent, storyboard))
            return
        binding = version.get('staged')
        mapping = (version.get('staged_adaptation') or {}).get('mapping')
        if not binding or not mapping or 'creative_result_sha256' not in binding:
            return
        operation_id = version.get('source_operation_id', version['operation_id'])
        row = db.execute('SELECT document FROM joint_plan_operations WHERE id=? AND owner=? AND project_id=?',
            (operation_id, run['owner'], run['project_id'])).fetchone()
        if row is None:
            return
        operation = json.loads(row['document'])
        staged = operation.get('staged') or {}
        creative = staged.get('creative_result')
        if creative is None:
            return
        original_mapping = dict(adaptation, scenes=[{key: value for key, value in scene.items()
            if key != 'project_scene_id'} for scene in adaptation['scenes']])
        creative_input = make_creative_input(operation['document'], staged['binding'],
                                             recording_timeline=staged.get('recording_timeline'))
        require(original_mapping == mapping
                and digest(creative_input) == staged['creative_input_sha256'] == binding['creative_input_sha256']
                and digest(creative) == staged['creative_result_sha256'] == binding['creative_result_sha256'], code, 409)
        checked = validate_creative_result(creative, creative_input)
        storyboard = next(step['result'] for step in checked['stages'] if step['step'] == 'storyboard')
        if 'shots' in storyboard:
            from .segment_storyboard_revision import add_required_event_beats
            self._apply_staged_preview_beats(run, add_required_event_beats(run, freeze_preview_beats(adaptation, storyboard)))

    @staticmethod
    def _apply_staged_preview_beats(run, beats):
        run['staged_review'] = dict(candidate_version_id=run['joint_plan_version_id'], beats=beats,
            outstanding=[dict(scene_id=scene_id, beat_id=beat['beat_id'], shot_id=beat['shot_id'])
                for scene_id, scene_beats in beats.items() for beat in scene_beats])

    def _staged_alignment_record(self, db, run, project, item, *, include_document=True):
        columns = 'document,document_sha256' if include_document else 'document_sha256'
        selected = db.execute(f'SELECT {columns} FROM production_run_word_alignments '
            'WHERE run_id=? AND scene_id=? AND audio_version_id=?',
            (run['id'], item['scene_id'], item['audio_version_id'])).fetchone()
        return selected if selected is not None else self.store._alignment_record(
            db, project, item['scene_id'], {'id': item['audio_version_id']}, include_document=include_document)

    def import_staged_word_alignment(self, owner, run_id, version_id, request):
        """Bind revised timing to the open checkpoint for one exact recording."""
        require(type(request) is dict and set(request) == {'expected_binding_sha256', 'alignment'}
                and type(request['expected_binding_sha256']) is str
                and re.fullmatch(r'[0-9a-f]{64}', request['expected_binding_sha256']),
                'invalid_word_alignment')
        with self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            require(self._matches(run, project, db), 'production_run_inputs_changed', 409)
            require(self._checkpoint(run) == 'audio' and 'staged_narration' in run
                    and 'approved_sha256' not in run['staged_narration'],
                    'production_run_narration_alignment_closed', 409)
            item = next((item for item in run['items'] if item['audio_version_id'] == version_id), None)
            require(item is not None, 'not_found', 404)
            scene = self.store._scene(project, item['scene_id'])
            _, audio = self.store._owned_audio_version(db, owner, version_id)
            require(audio['project_id'] == project['id'] and audio['scene_id'] == scene['id'], 'not_found', 404)
            beats, checked = self.store._alignment_beats(db, project, scene, audio)
            alignment = self.store._validated_alignment(request['alignment'], beats, checked)
            checksum = digest(alignment)
            self._refresh_staged_narration(db, run, project)
            current = next(row for row in run['staged_narration']['scenes'] if row['scene_id'] == scene['id'])
            previous = self._staged_alignment_record(db, run, project, item)
            if previous is None or self.store._stored_alignment(previous, beats, checked) != alignment:
                require(current['binding_sha256'] == request['expected_binding_sha256'],
                        'production_run_narration_evidence_changed', 409)
                db.execute('INSERT INTO production_run_word_alignments VALUES (?, ?, ?, ?, ?) '
                    'ON CONFLICT(run_id,scene_id) DO UPDATE SET audio_version_id=excluded.audio_version_id, '
                    'document=excluded.document,document_sha256=excluded.document_sha256',
                    (run['id'], scene['id'], version_id, packed(alignment), checksum))
                evidence = run['staged_narration']
                evidence['scenes'] = [row for row in evidence['scenes'] if row['scene_id'] != scene['id']]
                self._refresh_staged_narration(db, run, project)
            self._write(db, run)
            return self.public(run, current=True)

    def _staged_scene_evidence(self, db, run, project, frozen, item, clock, mapping, shots):
        audio_version_id = item['audio_version_id']
        alignment = self._staged_alignment_record(db, run, project, item, include_document=False)
        binding = digest(dict(audio_version_id=audio_version_id, audio_sha256=item['audio_sha256'],
            film_sha256=run['film_sha256'], alignment_sha256=alignment['document_sha256'] if alignment else None))
        previous = next((row for row in run['staged_narration']['scenes']
                         if row['scene_id'] == item['scene_id']), None)
        if previous is not None and previous['binding_sha256'] == binding:
            return previous

        _, audio = self.store._owned_audio_version(db, run['owner'], audio_version_id)
        require(audio['project_id'] == run['project_id'] and audio['scene_id'] == item['scene_id'],
                'production_run_audio_binding_mismatch', 409)
        from .motion_snapshot import _audio
        recording = _audio(audio, include_data=False)
        require(recording['sha256'] == item['audio_sha256'] and recording['duration_seconds'] == item['audio_seconds']
                and audio['input_sha256'] == narration_binding(frozen['audio_input']),
                'production_run_audio_binding_mismatch', 409)
        scene = self.store._scene(project, item['scene_id'])
        record = self._staged_alignment_record(db, run, project, item) if alignment else None
        word_alignment = self.store._recording_word_alignment(db, project, scene, audio,
            checked=recording, record=record) if record else None
        scene_start = Decimal(str(mapping['start_seconds']))
        cues = []
        for shot_id in mapping['shot_ids']:
            shot = shots[shot_id]
            cue = dict(shot['cue'], segment_id=shot['segment_id'], shot_id=shot_id)
            if shot['technique_priority'] == 'key' or 'timeline_sha256' in run['staged_narration']:
                cue['recording_window_seconds'] = [float(Decimal(str(shot[key])) - scene_start)
                    for key in ('start_seconds', 'end_seconds')]
            cues.append(cue)
        result = resolve_recording_cues(cues, audio_input=frozen['audio_input'], recording=recording,
            word_alignment=word_alignment, scene_start_seconds=clock['start_seconds'],
            leading_seconds=clock['leading_silence_seconds'], source_start=mapping['narration_start'])
        estimate = frozen['duration_seconds']
        if 'timeline_sha256' in run['staged_narration']:
            estimate = run['frozen']['joint_plan']['recording_adoption']['recordings'][mapping['order']]['estimated_seconds']
        duration = compare_recording_duration(estimate, recording['duration_seconds'],
            run['staged_narration']['policy'])
        document = packed(dict(resolution=result, duration=duration, narration_sha256=mapping['narration_sha256']))
        require(len(document.encode()) <= 512 * 1024, 'production_run_narration_evidence_too_large', 413)
        db.execute('INSERT INTO production_run_narration_evidence VALUES (?, ?, ?, ?) '
            'ON CONFLICT(run_id,scene_id) DO UPDATE SET binding_sha256=excluded.binding_sha256,document=excluded.document',
            (run['id'], item['scene_id'], binding, document))
        return dict(scene_id=item['scene_id'], segment_id=mapping['segment_id'],
            audio_version_id=audio_version_id, binding_sha256=binding, evidence_sha256=result['sha256'],
            duration=duration, cues=[{key: cue[key] for key in ('id', 'shot_id', 'status', 'reason',
                'production_seconds', 'recording_start_seconds') if key in cue} for cue in result['cues']])

    def _refresh_staged_narration(self, db, run, project):
        evidence = run['staged_narration']
        adaptation = run['frozen']['joint_plan']['scene_adaptation']
        scenes = {row['project_scene_id']: row for row in adaptation['scenes']}
        shots = {row['shot_id']: row for row in adaptation['storyboard_shots']}
        rows = [self._staged_scene_evidence(db, run, project, frozen, item, clock, scenes[item['scene_id']], shots)
                for frozen, item, clock in zip(run['frozen']['scenes'], run['items'], run['film']['scenes'])]
        limit = min(MAX_PROJECT_SECONDS, run.get('film_creation_configuration', {}).get('max_seconds', MAX_PROJECT_SECONDS))
        reason = None
        if run['film']['total_seconds'] > limit:
            reason = 'production_run_film_too_long'
        elif 'timeline_sha256' not in evidence and any(row['duration']['status'] == 'out_of_tolerance' for row in rows):
            reason = 'production_run_narration_out_of_tolerance'
        elif any(cue['status'] == 'out_of_range' for row in rows for cue in row['cues']):
            reason = 'production_run_narration_cue_out_of_range'
        elif any(cue['status'] == 'pending' for row in rows for cue in row['cues']):
            reason = 'production_run_narration_alignment_pending'
        evidence.update(status='pending' if reason else 'ready', reason=reason, scenes=rows,
                        review_sha256=None if reason else digest(rows))

    def _wait_for_staged_narration(self, run, project):
        self._freeze_film(run)
        with self.store.transaction() as db:
            previous = deepcopy(run['staged_narration'])
            waiting = run.get('workflow_checkpoint') == 'audio'
            self._refresh_staged_narration(db, run, project)
            evidence = run['staged_narration']
            if evidence['reason'] or self._wait_for_checkpoint(run, 'audio'):
                run.update(status='running', error=None, workflow_checkpoint='audio')
                if not waiting or evidence != previous:
                    self._write(db, run)
                return True
            if waiting:
                run.pop('workflow_checkpoint', None)
            if 'approved_sha256' not in evidence:
                evidence['approved_sha256'] = digest(evidence['scenes'])
            require(evidence['approved_sha256'] == digest(evidence['scenes']),
                    'production_run_narration_evidence_changed', 409)
            if waiting or evidence != previous:
                self._write(db, run)
        return False

    def _matches(self, run, project, db):
        try:
            source = run.get('resource_plan_source')
            if source is not None:
                row = db.execute('SELECT document FROM joint_plan_versions WHERE id=? AND owner=? AND project_id=?',
                    (source['version_id'], run['owner'], run['project_id'])).fetchone()
                actual = project.get('joint_plan', {}).get('resource_plan')
                version = json.loads(row[0]) if row else {}
                original = version.get('resource_plan')
                if (digest(actual) != source['requirements_sha256']
                        or digest(original) != source['source_sha256']):
                    return False
                adoption = source.get('adoption_source')
                if adoption is not None and (adoption != project.get('joint_plan', {}).get('resource_plan_source')
                        or adoption.get('version_id') != source['version_id']
                        or adoption.get('candidate_resource_plan_sha256') != digest(original)
                        or adoption.get('requirements_sha256') != digest(actual)
                        or adoption.get('resource_planning_input_sha256')
                            != version.get('resource_planning', {}).get('input_sha256')
                        or adoption.get('resource_planning_result_sha256')
                            != version.get('resource_planning', {}).get('result_sha256')):
                    return False
            head = self.joint._head(db, run['owner'], run['project_id'])
            return (head['version_id'] == run['joint_plan_version_id']
                and head['applied_binding_sha256'] == self.joint._binding(project)
                and digest(self._freeze(project, film_aware=bool(run.get('continuity_schema')))) == run['binding_sha256'])
        except (ServiceError, KeyError, TypeError):
            return False

    @staticmethod
    def _freeze_film(run):
        """Freeze measured speech or an explicitly requested visual clock.

        Padding includes the renderer's final partial-frame hold, so later
        authors receive the actual joined-video clock. Silence uses approved
        scene durations; missing speech never selects that mode. Old journals
        deliberately continue their original per-scene contract.
        """
        if not run.get('continuity_schema') or run.get('film') is not None:
            return
        frozen = run['frozen']
        silent, cursor_frames = run.get('audio_mode') == 'silent', 0
        adopted = ((frozen.get('joint_plan') or {}).get('recording_adoption') or {}).get('recordings', [])
        adopted_by_scene = {row['scene_id']: row for row in adopted}
        timeline_segments = []
        for item, scene in zip(run['items'], frozen['scenes']):
            segment_id = (scene.get('joint_plan') or {}).get('segment_id') or item['scene_id']
            if silent:
                ProductionRunStore._require_silent_item(item)
                seconds = scene['duration_seconds']
                require(type(seconds) in {int, float} and math.isfinite(seconds) and 0 < seconds <= 60,
                    'invalid_production_run_timing')
                frames = math.ceil(seconds * 24)
                if 'silent_interval' in scene:
                    interval = scene['silent_interval']
                    require(interval['start_frame'] == cursor_frames, 'joint_plan_silent_source_changed', 409)
                    frames = interval['end_frame'] - interval['start_frame']
                cursor_frames += frames
                timeline_segments.append(dict(segment_id=segment_id, scene_id=item['scene_id'],
                    title=scene['title'], clock_source='silent', audio_seconds=0,
                    frame_count=frames))
                continue
            seconds = item['audio_seconds']
            require(seconds is not None and item['audio_version_id'] and item['audio_sha256'],
                    'production_run_film_requires_recordings', 409)
            holds = []
            source_holds = adopted_by_scene.get(item['scene_id'], {}).get('holds')
            if source_holds:
                holds = [dict(event_id=row['event_id'], position=row['position'],
                    seconds=row['seconds']) for row in source_holds]
            else:
                if scene['leading_seconds']:
                    holds.append(dict(event_id='leading', position='before',
                        seconds=scene['leading_seconds']))
                if scene['trailing_seconds']:
                    holds.append(dict(event_id='trailing', position='after',
                        seconds=scene['trailing_seconds']))
            timeline_segments.append(dict(segment_id=segment_id, scene_id=item['scene_id'],
                title=scene['title'], clock_source='recording',
                audio_version_id=item['audio_version_id'], audio_sha256=item['audio_sha256'],
                audio_seconds=seconds, holds=holds))
        confirmed = run.get('confirmed_clock')
        if confirmed is None:
            timeline = production_timeline.build(timeline_segments, policy=run.get('timeline_policy'))
        else:
            timeline = production_timeline.match_confirmed(confirmed, timeline_segments)
            run.pop('confirmed_clock')
        rows = []
        for item, scene, segment in zip(run['items'], frozen['scenes'],
                timeline['segments'], strict=True):
            if silent:
                rows.append(dict(scene_id=item['scene_id'], title=scene['title'], narration='',
                    visual_intent=scene['visual_intent'], clock_source='silent',
                    audio_version_id=None, audio_sha256=None, audio_seconds=0,
                    start_seconds=segment['start_frame'] / 24,
                    end_seconds=segment['end_frame'] / 24,
                    leading_silence_seconds=0,
                    trailing_silence_seconds=segment['frame_count'] / 24))
            else:
                rows.append(dict(scene_id=item['scene_id'], title=scene['title'],
                    narration=scene['audio_input']['narration'], visual_intent=scene['visual_intent'],
                    audio_version_id=item['audio_version_id'], audio_sha256=item['audio_sha256'],
                    audio_seconds=segment['audio_seconds'],
                    start_seconds=segment['start_frame'] / 24,
                    end_seconds=segment['end_frame'] / 24,
                    leading_silence_seconds=segment['leading_seconds'],
                    trailing_silence_seconds=segment['frame_count'] / 24
                        - segment['audio_seconds'] - segment['leading_seconds']))
        run['production_timeline'] = timeline
        run['production_timeline_sha256'] = timeline['sha256']
        joint = frozen.get('joint_plan') or {}
        run['film'] = dict(project_id=run['project_id'], joint_plan_version_id=run['joint_plan_version_id'],
            content_binding_sha256=run['binding_sha256'], title=frozen['title'], script=frozen['script'],
            understanding_goal=joint.get('understanding_goal') or joint.get('summary') or frozen['title'],
            style=joint.get('visual_style') or frozen['style'], scenes=rows,
            total_seconds=timeline['total_seconds'])
        if silent:
            run['film']['schema'] = SILENT_FILM_CLOCK
        run['film_sha256'] = digest(run['film'])

    @staticmethod
    def _require_silent_item(item):
        require(item.get('audio_status') == 'not_requested'
            and type(item.get('audio_seconds')) in {int, float} and item['audio_seconds'] == 0
            and all(item.get(key) is None for key in
                ('audio_operation_id', 'audio_version_id', 'audio_sha256')),
            'production_run_silent_audio_identity_changed', 409)

    @staticmethod
    def _audio_ready(run):
        if run.get('audio_mode') == 'silent':
            for item in run['items']:
                ProductionRunStore._require_silent_item(item)
            return True
        return all(item['audio_version_id'] for item in run['items'])

    @staticmethod
    def _film_context(run, index, predecessor):
        if not run.get('continuity_schema'):
            return None
        if run.get('audio_mode') == 'silent':
            from agent_service.profiles.video_animation_film_module_contract import (
                EXPLICIT_CONTEXT_SCHEMA, validate_author_film,
            )
            film = validate_author_film(run['film'], run['film_sha256'], explicit=True)
            return dict(schema=EXPLICIT_CONTEXT_SCHEMA, film=film, film_sha256=run['film_sha256'],
                current_scene_index=index, predecessor=predecessor)
        from agent_service.profiles.video_animation_production_contract import validate_film_context
        return validate_film_context(dict(schema=run['continuity_schema'], film=run['film'],
            film_sha256=run['film_sha256'], current_scene_index=index, predecessor=predecessor))

    def _intent_context(self, run, intent):
        index = intent['index']
        predecessor = (None if index == 0 else self.motion.continuity_predecessor(
            run['owner'], intent['predecessor_motion_version_id'], run['items'][index - 1]['audio_version_id']))
        context = self._film_context(run, index, predecessor)
        require(digest(context) == intent['film_context_sha256'],
                'production_run_continuity_binding_mismatch', 409)
        return context

    @staticmethod
    def _unfinished(run):
        return (run['status'] in ACTIVE or run.get('draining') or run.get('blocked_reason')
            or run['status'] == 'completed' and run.get('sequence_registration', {}).get('status')
                in {'awaiting_draft', 'pending', 'blocked'})

    @staticmethod
    def _require_idle_project_children(db, project_id):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('audio_operations', 'motion_operations', 'operations', 'explanation_operations',
                      'joint_plan_operations', 'video_renders', 'video_batches',
                      'film_module_operations', 'film_render_operations'):
            if table in tables:
                for row in db.execute('SELECT document FROM ' + table + ' WHERE project_id=?', (project_id,)):
                    require(json.loads(row[0]).get('status') not in CHILD_ACTIVE | {'blocked'},
                            'production_run_project_busy', 409)

    @staticmethod
    def _reuse_audio(db, run, source_run_id):
        """Admit original WAVs, without adopting heads or reopening old work.

        Read versions on the caller's transaction: AudioStore.audio_version
        would open another BEGIN IMMEDIATE connection while this one is held.
        Visual intent can change, but speech inputs and scene order cannot.
        """
        source = ProductionRunStore._read(db, source_run_id, run['owner'])
        source_project = db.execute('SELECT project_id FROM production_runs WHERE id=?', (source_run_id,)).fetchone()[0]
        require(source_project == source.get('project_id') == run['project_id'], 'not_found', 404)
        require(source.get('id') == source_run_id and source.get('owner') == run['owner'],
            'production_run_audio_reuse_mismatch', 409)
        require(source.get('status') == 'completed' and not source.get('draining')
            and not source.get('blocked_reason') and not source.get('cancel_requested'),
            'production_run_audio_reuse_source_not_completed', 409)
        frozen, items = source.get('frozen'), source.get('items')
        scenes = frozen.get('scenes') if type(frozen) is dict else None
        if scenes and 'recording_adoption' in (frozen.get('joint_plan') or {}):
            raise ServiceError('production_run_recording_adoption_conflict', 409)
        require(type(scenes) is list and type(items) is list
            and len(scenes) == len(items) == len(run['items'])
            and digest(frozen) == source.get('binding_sha256'),
            'production_run_audio_reuse_mismatch', 409)
        source_film = source.get('film')
        if source_film is not None:
            require(type(source_film) is dict and digest(source_film) == source.get('film_sha256')
                and source_film.get('content_binding_sha256') == source['binding_sha256']
                and type(source_film.get('scenes')) is list and len(source_film['scenes']) == len(items),
                'production_run_audio_reuse_mismatch', 409)
            for item, recording in zip(items, source_film['scenes']):
                require(type(item) is dict and type(recording) is dict and all(
                    item.get(key) == recording.get(key)
                    for key in ('scene_id', 'audio_version_id', 'audio_sha256', 'audio_seconds')),
                    'production_run_audio_reuse_mismatch', 409)
        ProductionRunStore._require_audio_reuse(source)
        recordings = []
        for previous, original, current, target in zip(scenes, items, run['frozen']['scenes'], run['items']):
            require(type(previous) is dict and type(original) is dict
                and previous.get('id') == original.get('scene_id') == current['id']
                and previous.get('audio_input') == current['audio_input'],
                'production_run_audio_reuse_mismatch', 409)
            version_id = original.get('audio_version_id')
            require(type(version_id) is str and 1 <= len(version_id) <= 100,
                'production_run_audio_reuse_unavailable', 409)
            row = db.execute('SELECT id,project_id,scene_id,document,data FROM audio_versions WHERE id=?',
                (version_id,)).fetchone()
            require(row is not None and row['project_id'] == run['project_id']
                and row['scene_id'] == current['id'], 'production_run_audio_reuse_unavailable', 409)
            try:
                audio, data = json.loads(row['document']), bytes(row['data'])
                info = inspect_wav(data)
            except (ServiceError, ValueError, TypeError):
                raise ServiceError('production_run_audio_reuse_unavailable', 409) from None
            checksum = hashlib.sha256(data).hexdigest()
            input_sha256 = narration_binding(current['audio_input'])
            require(type(audio) is dict and audio.get('id') == version_id
                and audio.get('input_sha256') == input_sha256
                and audio.get('narration') == current['audio_input']['narration']
                and audio.get('settings') == current['audio_input']['settings']
                and audio.get('sha256') == original.get('audio_sha256') == checksum
                and audio.get('duration_seconds') == original.get('audio_seconds') == info.duration_seconds,
                'production_run_audio_reuse_mismatch', 409)
            require(info.duration_seconds + current['leading_seconds'] + current['trailing_seconds'] <= 60,
                'motion_scene_duration_exceeded', 422)
            target.update(audio_version_id=version_id, audio_sha256=checksum, audio_seconds=info.duration_seconds)
            recordings.append(dict(scene_id=current['id'], audio_version_id=version_id,
                audio_sha256=checksum, audio_seconds=info.duration_seconds, input_sha256=input_sha256))
        run['audio_reuse'] = dict(schema='video.production-run-audio-reuse.v1', source_run_id=source_run_id,
            source_frozen_sha256=source['binding_sha256'], recordings=recordings)
        # These technical work limits belong to this run. Source child intents
        # are not reopened. Formal refinement allowances, when configured, keep
        # their independent stable sequence identity in the caller below.
        run['work_budget'] = dict(schema='video.production-run-work-budget.v1', audio_operations=0,
            visual_operations=len(run['items']), draft_renders=1, automatic_retries=0)
        run['audio_reuse_sha256'] = digest(dict(receipt=run['audio_reuse'], work_budget=run['work_budget']))
        ProductionRunStore._freeze_film(run)
        require(run['film']['total_seconds'] <= MAX_PROJECT_SECONDS, 'media_project_too_long', 422)
        if ProductionRunStore._uses_film(run):
            require(run['film']['total_seconds'] <= run['film_creation_configuration']['max_seconds'],
                'production_run_film_too_long', 422)

    @staticmethod
    def _require_audio_reuse(run):
        if 'audio_reuse' not in run:
            return
        receipt, budget = run['audio_reuse'], run.get('work_budget')
        require(digest(dict(receipt=receipt, work_budget=budget)) == run.get('audio_reuse_sha256')
            and type(receipt) is dict and type(receipt.get('recordings')) is list
            and len(receipt['recordings']) == len(run['items']),
            'production_run_audio_reuse_mismatch', 409)
        for recording, item, scene in zip(receipt['recordings'], run['items'], run['frozen']['scenes']):
            require(all(item.get(key) == recording.get(key)
                for key in ('scene_id', 'audio_version_id', 'audio_sha256', 'audio_seconds'))
                and recording['input_sha256'] == narration_binding(scene['audio_input'])
                and item.get('audio_operation_id') is None,
                'production_run_audio_reuse_mismatch', 409)

    @staticmethod
    def _has_planned_resources(project):
        value = project.get('joint_plan', {}).get('resource_plan')
        if value is None:
            return False
        # Nonempty and malformed graphs retain the existing film validation
        # path. Only the planner's complete, valid empty contract means no work.
        if type(value) is not dict or type(value.get('nodes')) is not list or value['nodes']:
            return True
        budget = value.get('budget')
        require(set(value) == {'nodes', 'budget'} and type(budget) is dict
            and set(budget) == {'max_attempts', 'max_attempts_per_node'}
            and all(type(v) is int and 1 <= v <= 32 for v in budget.values())
            and budget['max_attempts_per_node'] <= budget['max_attempts'],
            'production_resource_plan_invalid')
        return False

    def start(self, owner, project_id, request, idem):
        required = {'expected_revision', 'joint_plan_version_id'}
        require(type(request) is dict and required <= set(request) <= required | {
            'reuse_audio_from_run_id', 'resource_authoring', 'resource_plan', 'audio_mode',
            'reuse_completed_prefix_from_run_id', 'word_keywords', 'reuse_staged_recordings_from_run_id',
            'reuse_staged_final_cut_from_run_id', 'production_scope', 'art_lock', 'layer_team_budget',
            'character_candidate_id', 'direction_id', 'creative_inheritance', 'image_budget'}
            and type(request['expected_revision']) is int and request['expected_revision'] >= 1
            and type(request['joint_plan_version_id']) is str and 1 <= len(request['joint_plan_version_id']) <= 100
            and ('reuse_audio_from_run_id' not in request or type(request['reuse_audio_from_run_id']) is str
                and 1 <= len(request['reuse_audio_from_run_id']) <= 100))
        require('creative_inheritance' not in request or type(request['creative_inheritance']) is bool)
        image_budget = resolve_image_budget(request)
        if 'reuse_completed_prefix_from_run_id' in request:
            source_id = request['reuse_completed_prefix_from_run_id']
            require(type(source_id) is str and 1 <= len(source_id) <= 100
                and request.get('audio_mode') == 'silent'
                and not any(key in request for key in
                    ('reuse_audio_from_run_id', 'resource_authoring', 'resource_plan')),
                'production_run_module_reuse_unsupported')
        audio_mode = request.get('audio_mode', 'narration')
        require(type(audio_mode) is str and audio_mode in {'narration', 'silent'})
        if 'reuse_staged_recordings_from_run_id' in request:
            source_id = request['reuse_staged_recordings_from_run_id']
            require(type(source_id) is str and 1 <= len(source_id) <= 100 and audio_mode == 'narration'
                    and not {'reuse_audio_from_run_id', 'reuse_completed_prefix_from_run_id'} & set(request),
                    'production_run_staged_recording_reuse_invalid')
        if 'reuse_staged_final_cut_from_run_id' in request:
            source_id = request['reuse_staged_final_cut_from_run_id']
            require(type(source_id) is str and 1 <= len(source_id) <= 100
                    and not {'reuse_completed_prefix_from_run_id', 'word_keywords'} & set(request),
                    'film_final_cut_placement_invalid')
        if 'word_keywords' in request:
            require(audio_mode == 'narration' and 'reuse_audio_from_run_id' in request,
                    'production_word_recording_reuse_required', 422)
        if audio_mode == 'silent':
            require('reuse_audio_from_run_id' not in request, 'production_run_silent_audio_reuse_conflict')
        resource_authoring = request.get('resource_authoring')
        if resource_authoring is not None:
            require(type(resource_authoring) is dict and 1 <= len(resource_authoring) <= 8
                and all(type(key) is str and 1 <= len(key) <= 100 and type(value) is dict
                    for key, value in resource_authoring.items()), 'production_run_resource_options_invalid')
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem), 'idempotency_key_required')
        fingerprint = digest(dict(project_id=project_id, request=request))
        # Frozen historical admissions survive a newly configured scene route,
        # including replays of old resource-bearing requests and deleted views.
        with self.store.transaction() as db:
            previous = db.execute('SELECT request_hash,document FROM production_runs WHERE owner=? AND idem=?',
                (owner,idem)).fetchone()
            if previous:
                require(previous[0]==fingerprint,'idempotency_conflict',409)
                run=json.loads(previous[1]);project=self.store._project(db,owner,project_id,include_deleted=True)
                lifecycle=self.store._lifecycle(db,project_id)
                current=not(lifecycle and lifecycle['deleted_at'] is not None)
                return self.public(run,current=current and self._matches(run,project,db))
            project = self.store._project(db, owner, project_id)
            adopted = project.get('joint_plan') or {}
            if ('reuse_audio_from_run_id' in request
                    and (self.sequence_store is None or self.film_creation is None)):
                original = self._read(db, request['reuse_audio_from_run_id'], owner)
                require(original['project_id'] == project_id, 'not_found', 404)
                if 'sequence_registration' in original:
                    self.store._revision(project, request['expected_revision'])
                    head = self.joint._head(db, owner, project_id)
                    require(head['version_id'] == request['joint_plan_version_id']
                            and adopted.get('version_id') == head['version_id'],
                            'joint_plan_head_conflict', 409)
                    require(head['applied_binding_sha256'] == self.joint._binding(project),
                            'joint_plan_stale', 409)
                    raise ServiceError('production_run_sequence_unavailable', 503)
            silent_handoff = adopted.get('silent_handoff')
            if self.joint.recording_first_enabled and project.get('production_mode') == 'motion':
                require(silent_handoff is not None or 'recording_adoption' in adopted,
                        'candidate_recording_required', 409)
        if silent_handoff is not None:
            require(request.get('audio_mode', 'silent') == 'silent'
                and not {'resource_plan', 'resource_authoring', 'reuse_audio_from_run_id',
                         'reuse_staged_recordings_from_run_id'} & request.keys(),
                'joint_plan_silent_source_changed', 409)
            audio_mode = 'silent'
        if audio_mode=='silent':
            require(self.film_creation is not None or self.scene_space_adapter is not None
                and getattr(self.scene_space_adapter,'enabled',True),
                'production_run_silent_requires_film',503)
        parent_sequence = None
        if self.sequence_store is not None and self.film_creation is not None and 'reuse_audio_from_run_id' in request:
            with self.store.transaction() as db:
                replay = db.execute('SELECT 1 FROM production_runs WHERE owner=? AND idem=?', (owner, idem)).fetchone()
            if replay is None:
                # Resolve the real completed candidate before admitting fresh
                # visual work. Failed registration never falls back to a new
                # sequence or fresh recordings. No GET performs this mutation.
                parent_sequence = self._sequence_parent(owner, project_id, request['reuse_audio_from_run_id'])
        configuration = resource_plan = resource_source = None
        with self.store.transaction() as db:
            rendering_project = self.store._project(db,owner,project_id)
            rendering_intent = deepcopy(rendering_project.get('joint_plan',{}).get('rendering_intent'))
            scene_choices = {scene['id']: deepcopy((scene.get('joint_plan') or {}).get('rendering_choices'))
                for scene in rendering_project['scenes']}
            has_scene_choices = bool(scene_choices) and all(scene_choices.values())
        require(not any(scene_choices.values()) or has_scene_choices, 'production_rendering_choices_required', 409)
        if self.film_creation is not None or self.scene_space_adapter is not None:
            require(has_scene_choices, 'production_rendering_choices_required', 409)
        from .direction_studio import adopted_direction
        planned = adopted_direction(rendering_project)
        scope = shot_scope.initial(request.get('production_scope'), len(rendering_project['scenes']),
            default_mode='trial' if planned or rendering_project.get('series_id') else 'chapter')
        team_budget = request.get('layer_team_budget')
        if team_budget is not None:
            require(type(team_budget) is int and 4 <= team_budget <= 9 and
                    (request.get('production_scope') or {}).get('mode') in ('trial','batch')
                    and not any(k.startswith('reuse_') for k in request),
                    'production_layer_team_scope_invalid',422)
        art_lock = request.get('art_lock')
        archive_trial = False
        if 'character_candidate_id' in request:
            from .film_direction import require_character_work
            require_character_work(rendering_project)
        direction = planned['plan'] if planned else None
        if planned:
            require(has_scene_choices and self.film_creation is not None
                    and 'character_candidate_id' not in request
                    and not {'reuse_completed_prefix_from_run_id', 'reuse_staged_final_cut_from_run_id'} & request.keys(),
                    'direction_incompatible',409)
        if planned and planned['lead']:
            require(not team_budget, 'direction_cast_required',409)
            candidate = None
            if art_lock is None or 'direction_id' in request:
                require(type(request.get('direction_id')) is str
                        and re.fullmatch('[0-9a-f]{32}', request['direction_id']), 'direction_cast_required',409)
                rehearsed,candidate = self.directions.freeze(owner, project_id, request['direction_id'])
                require(candidate and rehearsed == direction,'direction_changed',409)
            if art_lock is None:
                request = dict(request, character_candidate_id=candidate)
            else:
                # Keep the approved staging, but do not attribute this role to the previous actor.
                from .art_library import project_cast, validate_lock
                require((request.get('production_scope') or {}).get('mode') == 'trial'
                        and direction['scenes'][0]['actor'] and project_cast(validate_lock(art_lock), project_id),
                        'direction_cast_required', 409)
                repository = self.film_creation.art_repository
                require(repository is not None and repository.git.remote == art_lock['repository'],
                        'series_art_repository_invalid', 409)
                repository.locked_files(art_lock)
                archive_trial = True
        else:
            require('direction_id' not in request,'direction_changed',409)
        if 'character_candidate_id' in request:
            candidate_id = request['character_candidate_id']
            require(type(candidate_id) is str and re.fullmatch('[0-9a-f]{32}', candidate_id)
                    and (scope['mode'] == 'trial' or direction is not None) and not team_budget and art_lock is None
                    and self.film_creation is not None
                    and not {'reuse_completed_prefix_from_run_id', 'reuse_staged_final_cut_from_run_id'} & request.keys(),
                    'character_trial_required', 409)
            art_lock = self.character_studies.lock_for(owner, project_id, candidate_id)
        elif art_lock is not None:
            from .art_library import authored_lock, validate_lock
            art_lock = validate_lock(art_lock)
            if any(module.get('kind') == 'character' for module in art_lock['modules'].values()):
                from .film_direction import require_character_work
                require_character_work(rendering_project)
            require(not authored_lock(art_lock), 'direction_cast_required', 409)
            require(archive_trial or rendering_project.get('series_id') == art_lock['series_id'],
                'production_run_art_series_mismatch', 409)
        rendering_route = None
        if has_scene_choices:
            require(self.film_creation is not None, 'spatial_rendering_route_unavailable', 503)
            use_scene_space = False
        elif rendering_intent is not None:
            from .spatial_rendering_route import preferred_route
            use_scene_space = preferred_route(rendering_intent) == 'scene-space'
            if use_scene_space:
                use_scene_space = (self.scene_space_adapter is not None
                    and getattr(self.scene_space_adapter,'enabled',True)
                    and resource_authoring is None and 'resource_plan' not in request
                    and not self._has_planned_resources(rendering_project))
            if not use_scene_space:
                require(self.film_creation is not None,'spatial_rendering_route_unavailable',503)
        else:
            # Historical plans without the new frozen offer retain v1 routing.
            use_scene_space = (self.scene_space_adapter is not None
                and getattr(self.scene_space_adapter,'enabled',True) and audio_mode == 'silent')
        if use_scene_space:
            # The new route has its own admission. Never require or borrow the
            # old film-module profile/host merely to admit the scene compositor.
            require(resource_authoring is None and 'resource_plan' not in request,
                'scene_space_production_resource_not_admitted')
            with self.store.transaction() as db:
                replay = db.execute('SELECT 1 FROM production_runs WHERE owner=? AND idem=?',(owner,idem)).fetchone()
                planning_project = self.store._project(db,owner,project_id)
                require(not self._has_planned_resources(planning_project),
                    'scene_space_production_resource_not_admitted')
            if replay is None:
                configuration = self.scene_space_adapter.freeze_configuration(owner,project_id)
                require(type(configuration) is dict and configuration.get('available') is True
                    and configuration.get('renderer_mode')=='scene-space'
                    and configuration.get('fps')==24 and configuration.get('max_seconds')==300
                    and configuration.get('audio_modes')==['silent']
                    and type(configuration.get('configuration_sha256')) is str
                    and re.fullmatch(r'[0-9a-f]{64}',configuration['configuration_sha256']),
                    'scene_space_production_unavailable',503)
                if rendering_intent is not None:
                    from .spatial_rendering_route import admit_route
                    try:
                        admit_route(rendering_intent,configuration,audio_mode=audio_mode)
                    except ServiceError as error:
                        if self.film_creation is None or error.code not in {
                                'spatial_rendering_audio_mode_not_admitted',
                                'spatial_rendering_required_features_unavailable',
                                'spatial_rendering_optional_downgrade_forbidden'}:
                            raise
                        # A different admitted implementation must still satisfy
                        # every core request; no unsupported sound is discarded.
                        use_scene_space=False;configuration=None
        if self.film_creation is not None and not use_scene_space:
            # The facade authorizes through this same SQLite store and may do
            # network preflight. Do not hold BEGIN IMMEDIATE while calling it.
            # Historical idempotent replays do not need fresh admission.
            with self.store.transaction() as db:
                replay = db.execute('SELECT 1 FROM production_runs WHERE owner=? AND idem=?', (owner, idem)).fetchone()
            if replay is None:
                configuration = self._check_film_configuration(
                    self.film_creation.freeze_configuration(owner, project_id))
                with self.store.transaction() as db:
                    planning_project = self.store._project(db, owner, project_id)
                    if callable(getattr(getattr(self.joint, 'skill_adapter', None), 'pin', None)):
                        require('library_binding' in planning_project.get('joint_plan', {}),
                            'production_skill_new_plan_required', 409)
                    source_row = db.execute('SELECT document FROM joint_plan_versions WHERE id=? AND owner=? AND project_id=?',
                        (request['joint_plan_version_id'], owner, project_id)).fetchone()
                    selected_plan = planning_project.get('joint_plan', {}).get('resource_plan')
                    original_plan = json.loads(source_row[0]).get('resource_plan') if source_row else None
                if 'resource_plan' in request:
                    require(resource_authoring is None, 'production_run_conflicting_resource_plans')
                    selected_plan = request['resource_plan']
                elif resource_authoring is not None:
                    # The former optional map is normalized into the shared
                    # run-level graph. New module tasks never launch resources.
                    require(set(resource_authoring) <= {s['id'] for s in planning_project['scenes']},
                        'production_run_resource_scene_invalid', 409)
                    selected_plan = dict(nodes=[dict(id='manim_' + scene_id, kind='animation', producer='manim',
                        inputs=dict(resource_authoring=dict(options, global_start_frame=0)), dependencies=[],
                        objective=next(s['visual_description'] for s in planning_project['scenes'] if s['id'] == scene_id),
                        required_capabilities=['manim'], key_effects=[], local_timing={},
                        placement=dict(scene_id=scene_id, start_frame=options.get('global_start_frame', 0)))
                        for scene_id, options in resource_authoring.items()])
                else:
                    resource_source = dict(version_id=request['joint_plan_version_id'],
                        requirements_sha256=digest(selected_plan), source_sha256=digest(original_plan),
                        adoption_source=deepcopy(planning_project.get('joint_plan', {}).get('resource_plan_source')))
                from .production_resource_stage import production_plan
                resource_start = time.time()
                resource_plan = production_plan(selected_plan, self._freeze(planning_project, film_aware=True),
                    deadline_at=resource_start + RESOURCE_PLAN_SECONDS,
                    library_binding=planning_project.get('joint_plan', {}).get('library_binding'),
                    audio_mode=audio_mode, image_budget=image_budget)
                if resource_plan is not None:
                    resource_plan['deadline_at'] = resource_start + _resource_seconds(resource_plan, image_budget)
                    # Required character previews cannot omit an asset. The Pi
                    # preview environment does not serve prefab frame sequences.
                    if direction is None and 'character_candidate_id' in request:
                        first = planning_project['scenes'][0]['id']
                        require(not any(first in scene_ids(node)
                                        and node['producer'] in ('manim', 'python2d', IMAGE)
                                        for node in resource_plan['nodes']),
                                'character_preview_prefab_conflict', 409)
                    self.resource_stage.preflight(owner, resource_plan)
        require(resource_authoring is None or self.film_creation is not None,
            'production_run_resources_require_film', 503)
        require('resource_plan' not in request or self.film_creation is not None,
            'production_run_resources_require_film', 503)
        if has_scene_choices:
            from .mixed_rendering import admit_scene_choices
            rendering_route = admit_scene_choices(rendering_project, configuration,
                self.film_creation.configuration['runtime_capabilities'])
            if direction is None and 'character_candidate_id' in request:
                require('canvas' in rendering_route['scenes'][0]['qualities'],
                        'character_canvas_required', 409)
            if direction is not None:
                from agent_service.profiles.video_animation_film_module_mixed import FILM_SHOT_REVISIONS
                require(self.film_creation.configuration['profile_revision'] in FILM_SHOT_REVISIONS,
                        'direction_preview_required', 409)
                for row, route in zip(direction['scenes'], rendering_route['scenes'], strict=True):
                    if row['actor'] or row['uses']:
                        require('canvas' in route['qualities'], 'direction_canvas_required', 409)
                        require(not any(route['scene_id'] in scene_ids(n)
                                        and n['producer'] in ('manim','python2d', IMAGE)
                                        for n in (resource_plan or {}).get('nodes', [])),
                                'character_preview_prefab_conflict', 409)
        elif rendering_intent is not None:
            from .spatial_rendering_route import admit_route
            admission = deepcopy(configuration)
            if not use_scene_space:
                admission['runtime_capabilities'] = deepcopy(
                    self.film_creation.configuration.get('runtime_capabilities', {}))
            rendering_route = admit_route(rendering_intent,admission,audio_mode=audio_mode)
        with self.store.transaction() as db:
            row = db.execute('SELECT request_hash,document FROM production_runs WHERE owner=? AND idem=?',
                             (owner, idem)).fetchone()
            if row:
                require(row[0] == fingerprint, 'idempotency_conflict', 409)
                run = json.loads(row[1])
                project = self.store._project(db, owner, project_id, include_deleted=True)
                lifecycle = self.store._lifecycle(db, project_id)
                current = not (lifecycle and lifecycle['deleted_at'] is not None)
                return self.public(run, current=current and self._matches(run, project, db))
            project = self.store._project(db, owner, project_id)
            self.store._revision(project, request['expected_revision'])
            require(adopted_direction(project) == planned, 'direction_changed',409)
            require((project.get('joint_plan') or {}).get('silent_handoff') == silent_handoff,
                    'joint_plan_silent_source_changed', 409)
            require({scene['id']: (scene.get('joint_plan') or {}).get('rendering_choices') for scene in project['scenes']} == scene_choices,
                'spatial_rendering_choices_changed', 409)
            require(project.get('joint_plan',{}).get('rendering_intent') == rendering_intent,
                'spatial_rendering_intent_changed',409)
            head = self.joint._head(db, owner, project_id)
            require(head['version_id'] == request['joint_plan_version_id']
                and project.get('joint_plan', {}).get('version_id') == head['version_id'],
                'joint_plan_head_conflict', 409)
            require(head['applied_binding_sha256'] == self.joint._binding(project), 'joint_plan_stale', 409)
            require(1 <= len(project['scenes']) <= MAX_SCENES, 'production_run_requires_scenes', 409)
            if resource_authoring is not None:
                require(set(resource_authoring) <= {scene['id'] for scene in project['scenes']},
                    'production_run_resource_scene_invalid', 409)
                from .manim_method_coordinator import authoring_request
                from .manim_resource import MAX_DECODED_BYTES
                reserved = [authoring_request(value, 60) for value in resource_authoring.values()]
                caps = self.film_creation.configuration['runtime_capabilities']
                require(sum(value['width'] * value['height'] * value['frame_count'] * 4 for value in reserved)
                        <= MAX_DECODED_BYTES
                    and sum(value['frame_count'] + 1 for value in reserved) + 2 + len(caps['assets']) <= 128,
                    'production_run_resource_budget_exceeded', 413)
            for row in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=?',
                                  (owner, project_id)):
                require(not self._unfinished(json.loads(row[0])), 'production_run_in_progress', 409)
            self._require_idle_project_children(db, project_id)
            require(db.execute('SELECT count(*) FROM production_runs WHERE project_id=?', (project_id,))
                    .fetchone()[0] < 64 and db.execute('SELECT count(*) FROM production_runs').fetchone()[0] < 1024,
                    'production_run_storage_limit', 409)
            frozen = self._freeze(project, film_aware=True)
            recording_first = 'recording_adoption' in (frozen.get('joint_plan') or {})
            if recording_first:
                require(audio_mode == 'narration' and not any(key.startswith('reuse_') for key in request),
                        'production_run_recording_adoption_conflict', 409)
            for scene in frozen['scenes']:
                require(all(type(scene[key]) in (int, float) and math.isfinite(scene[key])
                    and 0 <= scene[key] <= 60 for key in ('leading_seconds', 'trailing_seconds')),
                    'invalid_production_run_timing')
            if configuration is not None:
                # This is an explicit plan budget, not a prediction of exact
                # TTS timing. Recheck the real frame clock after all recordings.
                planned_seconds = sum(scene['duration_seconds'] for scene in frozen['scenes'])
                pause_seconds = (0 if audio_mode == 'silent' else sum(
                    scene['leading_seconds'] + scene['trailing_seconds'] for scene in frozen['scenes']))
                if audio_mode == 'silent':
                    require(all(type(scene['duration_seconds']) in {int, float}
                        and math.isfinite(scene['duration_seconds']) and 0 < scene['duration_seconds'] <= 60
                        for scene in frozen['scenes']), 'invalid_production_run_timing')
                    planned_seconds = (silent_handoff['frame_count'] / 24 if silent_handoff is not None else
                        sum(math.ceil(scene['duration_seconds'] * 24) for scene in frozen['scenes']) / 24)
                production_limit = configuration['max_seconds']
                if audio_mode == 'silent':
                    production_limit = min(production_limit, SILENT_MAX_SECONDS)
                require(recording_first or max(planned_seconds, pause_seconds) <= production_limit,
                    'production_run_film_plan_too_long', 422)
            run = dict(id=str(uuid4()), owner=owner, project_id=project_id, request_key=idem,
                joint_plan_version_id=head['version_id'], voice=frozen['provider']['voice'],
                binding_sha256=digest(frozen), frozen=frozen, status='queued', phase='audio',
                error=None, blocked_reason=None, cancel_requested=False, draining=False,
                created_at=time.time(), finished_at=None, draft_render_id=None, intents={},
                continuity_schema='video.film-context.v1', film=None, film_sha256=None,
                items=[dict(scene_id=scene['id'], title=scene['title'], status='queued', error=None,
                    audio_operation_id=None, audio_version_id=None, audio_sha256=None,
                    audio_seconds=None, motion_operation_id=None, motion_version_id=None)
                    for scene in frozen['scenes']], production_scope=deepcopy(scope))
            if direction is not None:
                run['visual_cast'] = project.get('workflow_brief_visual_cast', 'auto')
                run.update(direction_id=request.get('direction_id',planned['sha256']), direction=direction,
                           direction_sha256=digest(direction),direction_depth=planned['depth'])
            if request.get('creative_inheritance'):
                require(self.film_creation is not None, 'creative_inheritance_requires_film', 409)
                from .creative_inheritance import selected_source
                run['creative_inheritance'] = True
                run['creative_inheritance_source'] = selected_source(db, owner, project_id)
            if art_lock is not None:
                run['art_lock'] = deepcopy(art_lock)
                run['art_lock_sha256'] = art_lock['manifest_sha256']
                if archive_trial:
                    run['project_cast'] = True
                if 'character_candidate_id' in request:
                    run['character_candidate_id'] = request['character_candidate_id']
            if project.get('workflow_brief_duration_range_seconds') is not None:
                run['timeline_policy'] = dict(mode=project.get('workflow_brief_duration_mode', 'hard'),
                    range_seconds=list(project['workflow_brief_duration_range_seconds']))
            if self.animatic_store is not None:
                handoffs = self.animatic_store.selected_with_db(db, owner, project_id)
                pinned = (project.get('joint_plan') or {}).get('animatic_selection_ids')
                if pinned:
                    by_id = {row['selection_id']: row for row in handoffs}
                    require(all(key in by_id for key in pinned), 'production_animatic_selection_changed', 409)
                    handoffs = [by_id[key] for key in pinned]
                if handoffs:
                    run['animatic_handoffs'] = handoffs
            if self.reference_store is not None:
                references = self.reference_store.list_with_db(db, owner, project_id)
                handoffs = self._reference_handoffs(run, references)
                if handoffs:
                    run['cross_shot_references'] = handoffs
            if 'audio_mode' in request or silent_handoff is not None:
                run['audio_mode'] = audio_mode
            adaptation = (frozen.get('joint_plan') or {}).get('scene_adaptation') or {}
            if audio_mode != 'silent' and 'storyboard_shots' in adaptation:
                run['staged_narration'] = dict(policy=dict(DEFAULT_DURATION_TOLERANCE),
                    status='pending', reason=None, scenes=[])
            if rendering_route is not None:
                run['rendering_route'] = rendering_route
            if audio_mode == 'silent':
                run.update(voice=None, phase='module')
                for item in run['items']:
                    item.update(audio_status='not_requested', audio_seconds=0)
                self._freeze_film(run)
            if 'library_binding' in project.get('joint_plan', {}):
                run['library_binding'] = deepcopy(project['joint_plan']['library_binding'])
            if configuration is not None:
                run.update(renderer_mode=FILM_RENDERER, draft_render_source=FILM_RENDERER,
                    character_author_guidance=CHARACTER_AUTHOR_GUIDANCE,
                    film_creation_configuration=configuration,
                    module_targets=self._module_targets(run['id'], len(run['items'])))
                if not use_scene_space:
                    from .whole_film_delivery import freeze
                    if delivery := freeze(frozen):
                        run['whole_film_delivery'] = delivery
                for item in run['items']:
                    item.update(module_operation_id=None, module_version_id=None, module_status='queued',
                        module_sha256=None, module_package_sha256=None, module_engine=None)
                if use_scene_space:
                    run.update(renderer_mode='scene-space',draft_render_source='scene-space',
                        scene_space_configuration=deepcopy(configuration),scene_space=dict(status='pending',
                            stop_proven=True,plan_sha256=None,source_sha256=None,render_id=None,error=None))
                if resource_plan is not None:
                    if any(n['producer'] == IMAGE for n in resource_plan['nodes']):
                        run.update(image_budget=deepcopy(image_budget), image_jobs_used=0, image_repairs_used=0,
                                   image_count=sum(n['producer'] == IMAGE for n in resource_plan['nodes']))
                    run.update(resource_plan=resource_plan,
                        resource_plan_registration=dict(status='pending', operation_id=run['id'],
                            request_sha256=digest(resource_plan)), resource_progress={})
                if resource_source is not None:
                    run['resource_plan_source'] = resource_source
                if resource_authoring is not None:
                    run.update(resource_authoring=deepcopy(resource_authoring), resource_work_budget=dict(
                        recipe_jobs=len(resource_authoring), resource_executions=len(resource_authoring)))
            if recording_first:
                from .recording_adoption import attach_adopted_recordings
                require('staged_narration' in run, 'joint_plan_recording_handoff_invalid', 409)
                attach_adopted_recordings(db, project, run)
                self._freeze_film(run)
                self._refresh_staged_narration(db, run, project)
                evidence = run['staged_narration']
                require(evidence['status'] == 'ready', evidence['reason'], 409)
                evidence['approved_sha256'] = evidence['review_sha256']
            if 'reuse_audio_from_run_id' in request:
                original = self._read(db, request['reuse_audio_from_run_id'], owner)
                if 'sequence_registration' in original:
                    require(self.sequence_store is not None and configuration is not None,
                        'production_run_sequence_unavailable', 503)
                self._reuse_audio(db, run, request['reuse_audio_from_run_id'])
            if 'reuse_staged_recordings_from_run_id' in request:
                from .staged_production_reuse import attach_recordings
                original = self._read(db, request['reuse_staged_recordings_from_run_id'], owner)
                require(original['project_id'] == project_id, 'not_found', 404)
                attach_recordings(self.store, db, project, run, original)
            if 'reuse_staged_final_cut_from_run_id' in request:
                source = self._read(db, request['reuse_staged_final_cut_from_run_id'], owner)
                require(source['project_id'] == project_id, 'not_found', 404)
                require(self._uses_film(run) and source['status'] == 'completed' and len(run['items']) > 1
                        and source['joint_plan_version_id'] != run['joint_plan_version_id'],
                        'film_final_cut_placement_invalid', 409)
                run['reuse_staged_final_cut_from_run_id'] = source['id']
            if 'word_keywords' in request:
                require(self._uses_film(run), 'production_word_keywords_renderer_unsupported', 409)
                from .production_word_keywords import freeze_keywords
                run['word_keywords'] = freeze_keywords(self.store, db, project, run, request['word_keywords'])
            if not shot_scope.complete(scope, len(run['items'])):
                # A scoped trial must not launch paid narration for later,
                # unauthorized segments. Recording adoption and recording
                # reuse already supply the complete confirmed input here.
                require(audio_mode == 'silent' or self._audio_ready(run),
                    'production_run_scope_requires_confirmed_audio', 409)
            if 'reuse_completed_prefix_from_run_id' in request:
                from .production_module_reuse import attach
                attach(self, db, run, request['reuse_completed_prefix_from_run_id'])
            if configuration is not None and self.sequence_store is not None:
                if 'reuse_audio_from_run_id' in request:
                    original = self._read(db, request['reuse_audio_from_run_id'], owner)
                    registration = original.get('sequence_registration', {})
                    require(parent_sequence is not None and registration.get('status') == 'registered'
                        and registration.get('sequence_id') == parent_sequence['sequence_id']
                        and registration.get('source') == parent_sequence['source'],
                        'production_run_sequence_parent_changed', 409)
                lineage = dict(origin_run_id=run['id'] if parent_sequence is None else None,
                    parent=deepcopy(parent_sequence))
                run.update(sequence_lineage=lineage, sequence_lineage_sha256=digest(lineage),
                    sequence_registration=self._registration(parent_sequence['sequence_id'] if parent_sequence else None,
                        parent_sequence['source'] if parent_sequence else None))
                self._require_sequence_admission(run)
            requires_shot_review = any(scene.get('spatial_review') for scene in run['frozen']['scenes'])
            shot_review_ready = (self.shot_previews is not None and self.shot_previews.available
                                 and self._uses_film(run))
            if shot_review_ready or silent_handoff is not None:
                self._freeze_staged_preview_review(db, run)
            if 'image_budget' in run:
                require(shot_review_ready and 'staged_review' in run, 'generated_image_clock_invalid', 409)
            require('image_budget' not in request or 'image_budget' in run, 'generated_image_budget_invalid')
            if requires_shot_review:
                require(shot_review_ready, 'production_shot_spatial_review_unavailable', 503)
            if shot_review_ready and 'module_reuse' in run and requires_shot_review:
                run['shot_preview_indices'] = [i for i, scene in enumerate(run['frozen']['scenes'])
                                              if scene.get('spatial_review')]
            elif shot_review_ready and 'module_reuse' not in run:
                run['shot_preview_indices'] = self.shot_previews.select(run)
            from .production_layer_producers import planned_layers
            planned = {i for i, item in enumerate(run['items']) if planned_layers(run, item)}
            if team_budget is not None:
                require(shot_review_ready, 'production_layer_preview_unavailable',503)
                run['layer_team_budget'] = team_budget
            if planned:
                require(shot_review_ready, 'production_layer_preview_unavailable', 503)
                run['shot_preview_indices'] = sorted(planned.union(run.get('shot_preview_indices', ())))
            if shot_review_ready and scope.get('requires_selection'):
                run['shot_preview_indices'] = sorted(scope['authorized_indices'])
            if project.get('workflow_mode') in {'manual', 'automatic'}:
                run.update(workflow_mode=project['workflow_mode'], workflow_stages=self._workflow_stages(run),
                           workflow_approved=[])
            elif 'staged_narration' in run:
                run.update(workflow_mode='automatic', workflow_stages=self._workflow_stages(run), workflow_approved=[])
            if recording_first:
                run['workflow_approved'].append('audio')
            raw = _pack_run(run)
            # Reserve the full-film copy before paying for recordings. Child
            # intents retain only exact references/hashes, never nested sources.
            probe = deepcopy(run)
            if audio_mode != 'silent' and not recording_first:
                for item in probe['items']:
                    item.update(audio_version_id='x' * 100, audio_sha256='a' * 64, audio_seconds=.1)
            self._freeze_film(probe)
            self._film_context(probe, 0, None)
            _pack_run(probe, reserve_growth=True)
            db.execute('INSERT INTO production_runs VALUES (?, ?, ?, ?, ?, ?)',
                (run['id'], owner, project_id, idem, fingerprint, raw))
            if self.workspace is not None:
                self.workspace.admit(db, run)
            return self.public(run, current=True)

    @staticmethod
    def _speech_request_sha256(document, speed):
        settings = document['settings']
        return digest(dict(model=settings['model'], input=document['spoken_text'],
                           voice=settings['voice'], speed=speed, response_format='wav'))

    def _source_import_lineage_jobs(self,db,owner,parent):
        ids=set(self._review_continuation_lineage_jobs(db,owner,parent))
        continuation=parent.get('scene_review_continuation')
        if continuation:
            from .scene_review_continuation import validate_grant
            ids.update(validate_grant(continuation)['lineage_job_ids'])
        require(len(ids)+1<=7,'scene_source_import_job_budget_unavailable',409)
        return sorted(ids)

    def source_import_preflight(self,owner,parent_id):
        """Read-only owner/CAS material. No source upload, task, grant or model POST."""
        from .scene_source_import import task_document, parent_ledgers
        with self.store.transaction() as db:
            parent=self._read(db,parent_id,owner)
            project=self.store._project(db,owner,parent['project_id'])
            lineage=self._source_import_lineage_jobs(db,owner,parent)
        adapter=self._scene_space_service();row=adapter._read(owner,parent_id)
        require(row['status'] in {'failed','cancelled'} and row['stop_proven'] is True
            and not row.get('source_import') and not row.get('repair')
            and not row.get('attempts') and row.get('attempt',0)==0,'scene_source_import_parent_unavailable',409)
        task=task_document(adapter.space_store.get(owner,parent_id))
        configuration=adapter.source_import_configuration(owner,parent['project_id'])
        author=adapter.author.poll(row['author_job_id'])
        evidence=author.get('usage_evidence') or {}
        require(type(evidence.get('sha256')) is str,'scene_source_import_author_usage_unproven',409)
        request=dict(expected_revision=project['revision'],expected_source_run_sha256=digest(parent),
            expected_scene_sha256=digest(row),expected_task_sha256=digest(task),
            expected_parent_usage_sha256=digest(parent_ledgers(task)),
            expected_author_job_id=row['author_job_id'],expected_author_input_sha256=row['author_input_sha256'],
            expected_author_result_sha256=digest(row['author_result']),expected_source_sha256=row['source_sha256'],
            expected_plan_sha256=row['plan_sha256'],
            expected_parent_configuration_sha256=row['configuration']['configuration_sha256'],
            expected_configuration_sha256=configuration['configuration_sha256'],
            expected_usage_evidence_sha256=evidence['sha256'],expected_lineage_job_ids=lineage)
        return dict(schema='video.scene-source-import-preflight.v1',parent_run_id=parent_id,
            request=request,configuration=configuration,model_requests=0,jobs_created=0,
            author_jobs=0,grant_created=False,production_post_performed=False)

    def source_import_resume_preflight(self,owner,parent_id):
        """Read-only CAS material; never refresh the original grant clock."""
        return self._source_import_resume_preflight(owner,parent_id)

    def source_import_resume_window_preflight(self,owner,parent_id):
        """Read-only preparation; no new authorization or window is issued."""
        return self._source_import_resume_preflight(owner,parent_id,allow_expired=True)

    def _source_import_resume_preflight(self,owner,parent_id,*,allow_expired=False):
        from .scene_source_import_resume import operation_key
        with self.store.transaction() as db:
            parent=self._read(db,parent_id,owner);project=self.store._project(db,owner,parent['project_id'])
            successor=db.execute("SELECT id FROM production_runs WHERE owner=? AND "
                "json_extract(document,'$.scene_source_import_resume.source_import_grant_sha256')=? LIMIT 1",
                (owner,(parent.get('scene_source_import') or {}).get('sha256'))).fetchone()
            require(successor is None,'scene_source_import_resume_already_exists',409)
        row,task,artifacts,route,review_input=self._scene_space_service().source_import_resume_snapshot(parent,allow_expired=allow_expired)
        grant=parent['scene_source_import']
        request=dict(expected_revision=project['revision'],expected_source_run_sha256=digest(parent),
            expected_scene_sha256=digest(row),expected_task_sha256=digest(task),expected_usage_sha256=task['usage']['sha256'],
            expected_configuration_sha256=grant['configuration_sha256'],expected_artifacts_sha256=artifacts,
            expected_grant_sha256=grant['sha256'],authorization_sha256=grant['authorization_sha256'],
            execution_deadline_at=grant['execution_deadline_at'])
        return dict(schema='video.scene-source-import-resume-window-preflight.v1' if allow_expired else 'video.scene-source-import-resume-preflight.v1',parent_run_id=parent_id,
            request=request,request_key=operation_key(owner,parent_id,grant['sha256']),
            model_requests=0,jobs_created=0,grant_created=False,production_post_performed=False,
            execution_usage=deepcopy(self._scene_space_service().space_store.get(owner,parent_id)['source_import_execution_status']))

    def resume_scene_source_import(self,owner,parent_id,request,idem):
        from .scene_source_import_resume import validate_request
        request=validate_request(request)
        return self._resume_scene_source_import(owner,parent_id,request,idem)

    def resume_scene_source_import_window(self,owner,parent_id,request,idem):
        from .scene_source_import_resume_window import validate_window_request,EXTRA_FIELDS
        from .scene_source_import_resume import REQUEST_FIELDS
        request=validate_window_request(request,self._scene_space_service().clock(),validate_clock=False)
        return self._resume_scene_source_import(owner,parent_id,{key:request[key] for key in REQUEST_FIELDS},idem,
            window={key:request[key] for key in EXTRA_FIELDS})

    def _resume_scene_source_import(self,owner,parent_id,request,idem,*,window=None):
        from .scene_source_import_resume import validate_resume_certificate,operation_key,CANONICALIZATION_REVISION
        fingerprint=digest(dict(kind='scene-source-import-resume-window' if window is not None else 'scene-source-import-resume',
            parent_id=parent_id,request=dict(request,**(window or {})),idem=idem))
        with self.store.lock:
            with self.store.transaction() as db:
                parent=self._read(db,parent_id,owner);grant=parent.get('scene_source_import') or {}
                require(idem==operation_key(owner,parent_id,grant.get('sha256')),
                    'scene_source_import_resume_fixed_key_required',409)
                replay=db.execute('SELECT request_hash,document FROM production_runs WHERE owner=? AND idem=?',(owner,idem)).fetchone()
                if replay:
                    result=json.loads(replay['document'])
                    require(replay['request_hash']==fingerprint
                        and result.get('scene_source_import_resume',{}).get('parent_run_id')==parent_id,'idempotency_conflict',409)
                    return self.public(result,current=True)
                if window is not None:
                    from .scene_source_import_resume_window import validate_window_request
                    validate_window_request(dict(request,**window),self._scene_space_service().clock())
                project=self.store._project(db,owner,parent['project_id']);self.store._revision(project,request['expected_revision'])
                require(parent['status']=='failed' and not parent.get('draining') and not parent.get('cancel_requested')
                    and not parent.get('blocked_reason') and not parent.get('intents')
                    and not parent.get('scene_source_import_resume') and self._uses_scene_space(parent)
                    and parent.get('audio_mode')=='silent' and self._matches(parent,project,db)
                    and digest(parent)==request['expected_source_run_sha256'],
                    'scene_source_import_resume_parent_changed',409)
                for old in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',(owner,parent['project_id'],parent_id)):
                    require(not self._unfinished(json.loads(old[0])),'production_run_in_progress',409)
                self._require_idle_project_children(db,parent['project_id'])
            row,task,artifacts,route,review_input=self._scene_space_service().source_import_resume_snapshot(parent,
                allow_expired=window is not None,probe_deadline_at=(window or {}).get('phase_execution_deadline_at'))
            require(digest(row)==request['expected_scene_sha256'] and digest(task)==request['expected_task_sha256']
                and task['usage']['sha256']==request['expected_usage_sha256'] and artifacts==request['expected_artifacts_sha256']
                and grant['configuration_sha256']==request['expected_configuration_sha256']
                and grant['sha256']==request['expected_grant_sha256'] and grant['authorization_sha256']==request['authorization_sha256']
                and grant['execution_deadline_at']==request['execution_deadline_at'],
                'scene_source_import_resume_parent_changed',409)
            value=dict(schema='video.scene-source-import-resume.v1',owner=owner,project_id=parent['project_id'],parent_run_id=parent_id,
                parent_run_sha256=digest(parent),parent_scene_sha256=digest(row),parent_task_sha256=digest(task),
                parent_usage_sha256=task['usage']['sha256'],configuration_sha256=grant['configuration_sha256'],artifacts_sha256=artifacts,
                source_import_grant_sha256=grant['sha256'],authorization_sha256=grant['authorization_sha256'],
                source_sha256=grant['source_sha256'],plan_sha256=grant['plan_sha256'],execution_deadline_at=grant['execution_deadline_at'],
                issued_at=self._scene_space_service().clock(),maximum_successors=1,request_key=idem,review_route=route,
                canonicalization_revision=CANONICALIZATION_REVISION,review_input_sha256=review_input)
            if window is not None:
                from .scene_source_import_resume_window import SCHEMA as WINDOW_SCHEMA
                value.update(window,schema=WINDOW_SCHEMA)
            certificate=validate_resume_certificate(dict(value,sha256=digest(value)),grant)
            with self.store.transaction() as db:
                current=self._read(db,parent_id,owner);project=self.store._project(db,owner,parent['project_id'])
                self.store._revision(project,request['expected_revision'])
                require(current==parent and self._matches(current,project,db),'scene_source_import_resume_parent_changed',409)
                existing=db.execute("SELECT id FROM production_runs WHERE owner=? AND "
                    "json_extract(document,'$.scene_source_import_resume.source_import_grant_sha256')=? LIMIT 1",(owner,grant['sha256'])).fetchone()
                require(existing is None,'scene_source_import_resume_already_exists',409)
                for old in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',(owner,parent['project_id'],parent_id)):
                    require(not self._unfinished(json.loads(old[0])),'production_run_in_progress',409)
                require(db.execute('SELECT count(*) FROM production_runs WHERE project_id=?',(parent['project_id'],)).fetchone()[0]<64
                    and db.execute('SELECT count(*) FROM production_runs').fetchone()[0]<1024,'production_run_storage_limit',409)
                run=deepcopy(parent)
                run.update(id=str(uuid4()),request_key=idem,status='queued',phase='scene_source_import_resume_pending',
                    error=None,blocked_reason=None,cancel_requested=False,draining=False,created_at=time.time(),finished_at=None,
                    draft_render_id=None,scene_source_import_resume=certificate,
                    scene_space=dict(status='source_import_resume_pending',stop_proven=True,plan_sha256=grant['plan_sha256'],
                        source_sha256=grant['source_sha256'],render_id=None,error=None))
                for item in run['items']:item.update(status='queued',error=None)
                if 'sequence_registration' in parent:
                    require(self.sequence_store is not None,'production_run_sequence_unavailable',503)
                    run.update(sequence_lineage=dict(origin_run_id=run['id'],parent=None),sequence_registration=self._registration())
                    run['sequence_lineage_sha256']=digest(run['sequence_lineage'])
                raw = _pack_run(run)
                db.execute('INSERT INTO production_runs VALUES (?,?,?,?,?,?)',(run['id'],owner,run['project_id'],idem,fingerprint,raw))
                return self.public(run,current=True)

    def _source_import_target(self,db,owner,parent_id,request):
        parent=self._read(db,parent_id,owner);project=self.store._project(db,owner,parent['project_id'])
        self.store._revision(project,request['expected_revision'])
        require(digest(parent)==request['expected_source_run_sha256']
            and parent['status'] in {'failed','cancelled'} and not parent.get('draining')
            and self._uses_scene_space(parent) and parent.get('audio_mode')=='silent'
            and not parent.get('scene_source_import') and not parent.get('draft_render_id')
            and not parent.get('intents') and self._matches(parent,project,db),
            'production_run_scene_source_import_unavailable',409)
        adapter=self._scene_space_service();row,task=adapter.source_import_snapshot(parent,request)
        previous=row.get('review_continuation') or row.get('source_recovery') or {}
        original=previous.get('original_run_id',previous.get('source_run_id',parent_id))
        existing=db.execute("SELECT 1 FROM production_runs WHERE owner=? AND project_id=? "
            "AND json_extract(document,'$.scene_source_import.original_run_id')=? LIMIT 1",
            (owner,parent['project_id'],original)).fetchone()
        require(existing is None,'scene_source_import_already_exists',409)
        for old in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
                (owner,parent['project_id'],parent_id)):
            require(not self._unfinished(json.loads(old[0])),'production_run_in_progress',409)
        self._require_idle_project_children(db,parent['project_id'])
        require(db.execute('SELECT count(*) FROM production_runs WHERE project_id=?',(parent['project_id'],)).fetchone()[0]<64
            and db.execute('SELECT count(*) FROM production_runs').fetchone()[0]<1024,'production_run_storage_limit',409)
        ids=self._source_import_lineage_jobs(db,owner,parent)
        require(ids==request['expected_lineage_job_ids'],'scene_source_import_lineage_changed',409)
        return parent,ids

    def import_scene_source(self,owner,parent_id,request,idem):
        from .scene_source_import import validate_request
        request=validate_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}',idem),'idempotency_key_required')
        fingerprint=digest(dict(kind='scene-source-import',parent_id=parent_id,request=request,idem=idem))
        def replay(db):
            row=db.execute('SELECT request_hash,document FROM production_runs WHERE owner=? AND idem=?',
                (owner,idem)).fetchone()
            if row is None:return None
            run=json.loads(row['document'])
            require(row['request_hash']==fingerprint and run.get('scene_source_import',{}).get('parent_run_id')==parent_id,
                'idempotency_conflict',409)
            return self.public(run,current=True)
        with self.store.lock:
            with self.store.transaction() as db:
                previous=replay(db)
                if previous is not None:return previous
                parent,ids=self._source_import_target(db,owner,parent_id,request)
            grant,configuration=self._scene_space_service().prepare_source_import(parent,request,lineage_job_ids=ids)
            with self.store.transaction() as db:
                previous=replay(db)
                if previous is not None:return previous
                current,current_ids=self._source_import_target(db,owner,parent_id,request)
                require(current==parent and current_ids==ids,'scene_source_import_parent_changed',409)
                run=deepcopy(parent);run.pop('scene_source_recovery',None);run.pop('scene_review_continuation',None)
                run.update(id=str(uuid4()),request_key=idem,status='queued',phase='scene_source_import_pending',
                    error=None,blocked_reason=None,cancel_requested=False,draining=False,created_at=time.time(),
                    finished_at=None,draft_render_id=None,scene_source_import=grant,
                    scene_space_configuration=configuration,
                    scene_space=dict(status='source_import_pending',stop_proven=True,
                        plan_sha256=grant['plan_sha256'],source_sha256=grant['source_sha256'],render_id=None,error=None))
                for item in run['items']:item.update(status='queued',error=None)
                if 'sequence_registration' in parent:
                    require(self.sequence_store is not None,'production_run_sequence_unavailable',503)
                    run.update(sequence_lineage=dict(origin_run_id=run['id'],parent=None),sequence_registration=self._registration())
                    run['sequence_lineage_sha256']=digest(run['sequence_lineage'])
                raw = _pack_run(run)
                db.execute('INSERT INTO production_runs VALUES (?,?,?,?,?,?)',
                    (run['id'],owner,run['project_id'],idem,fingerprint,raw))
                return self.public(run,current=True)

    def _scene_source_recovery_replay(self,db,owner,source_run_id,idem,fingerprint):
        row=db.execute('SELECT request_hash,document FROM production_runs WHERE owner=? AND idem=?',
            (owner,idem)).fetchone()
        if row is None:return None
        run=json.loads(row['document'])
        require(row['request_hash']==fingerprint
            and run.get('scene_source_recovery',{}).get('source_run_id')==source_run_id,
            'idempotency_conflict',409)
        return self.public(run,current=True)

    def _scene_source_recovery_target(self,db,owner,source_run_id,request):
        source=self._read(db,source_run_id,owner)
        project=self.store._project(db,owner,source['project_id'])
        self.store._revision(project,request['expected_revision'])
        require(digest(source)==request['expected_source_run_sha256']
            and source['status']=='failed' and source.get('error')=='scene_appearance_usage_unknown'
            and self._uses_scene_space(source) and source.get('audio_mode')=='silent'
            and not (source.get('cancel_requested') or source.get('draining') or source.get('blocked_reason'))
            and not source.get('scene_source_recovery') and not source.get('scene_review_continuation')
            and not source.get('draft_render_id')
            and not source.get('intents') and self._matches(source,project,db),
            'production_run_scene_source_recovery_unavailable',409)
        existing=db.execute("SELECT id FROM production_runs WHERE owner=? AND project_id=? "
            "AND json_extract(document,'$.scene_source_recovery.source_run_id')=? LIMIT 1",
            (owner,source['project_id'],source_run_id)).fetchone()
        require(existing is None,'production_run_scene_source_recovery_already_exists',409)
        for row in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
                (owner,source['project_id'],source_run_id)):
            require(not self._unfinished(json.loads(row[0])),'production_run_in_progress',409)
        self._require_idle_project_children(db,source['project_id'])
        require(db.execute('SELECT count(*) FROM production_runs WHERE project_id=?',(source['project_id'],)).fetchone()[0]<64
            and db.execute('SELECT count(*) FROM production_runs').fetchone()[0]<1024,'production_run_storage_limit',409)
        self._scene_space_service().source_recovery_snapshot(source,request)
        return source

    def recover_scene_source(self,owner,source_run_id,request,idem):
        fields={'expected_revision','expected_source_run_sha256','expected_scene_sha256','expected_usage_sha256',
            'expected_author_job_id','expected_author_input_sha256','expected_author_result_sha256',
            'expected_source_sha256','expected_plan_sha256','expected_configuration_sha256',
            'expected_usage_evidence_sha256','execution_deadline_at'}
        require(type(request) is dict and set(request)==fields
            and type(request['expected_revision']) is int and request['expected_revision']>=1
            and type(request['expected_author_job_id']) is str and 1<=len(request['expected_author_job_id'])<=100
            and all(type(request[key]) is str and re.fullmatch('[0-9a-f]{64}',request[key])
                for key in fields if key.endswith('_sha256'))
            and type(request['execution_deadline_at']) in {int,float} and math.isfinite(request['execution_deadline_at']),
            'invalid_scene_source_recovery_request')
        fingerprint=digest(dict(kind='scene-source-recovery',source_run_id=source_run_id,request=request,idem=idem))
        # Serialize against local workflow admissions while keeping network GETs
        # outside SQLite transactions. CAS is repeated after real job/artifact GET.
        with self.store.lock:
            with self.store.transaction() as db:
                replay=self._scene_source_recovery_replay(db,owner,source_run_id,idem,fingerprint)
                if replay is not None:return replay
                source=self._scene_source_recovery_target(db,owner,source_run_id,request)
            recovery=self._scene_space_service().prepare_source_recovery(source,request)
            with self.store.transaction() as db:
                replay=self._scene_source_recovery_replay(db,owner,source_run_id,idem,fingerprint)
                if replay is not None:return replay
                current=self._scene_source_recovery_target(db,owner,source_run_id,request)
                require(current==source,'production_run_scene_source_recovery_changed',409)
                run=deepcopy(source)
                run.update(id=str(uuid4()),request_key=idem,status='queued',phase='scene_source_recovery_pending',
                    error=None,blocked_reason=None,cancel_requested=False,draining=False,created_at=time.time(),
                    finished_at=None,draft_render_id=None,scene_source_recovery=recovery,
                    scene_space=dict(status='source_recovery_pending',stop_proven=True,
                        plan_sha256=recovery['plan_sha256'],source_sha256=recovery['source_sha256'],render_id=None,error=None))
                for item in run['items']:item.update(status='queued',error=None)
                if 'sequence_registration' in source:
                    require(self.sequence_store is not None,'production_run_sequence_unavailable',503)
                    run.update(sequence_lineage=dict(origin_run_id=run['id'],parent=None),
                        sequence_registration=self._registration())
                    run['sequence_lineage_sha256']=digest(run['sequence_lineage'])
                raw = _pack_run(run)
                # This durable intent is committed before any new task/scene DB
                # row. A restart installs the same IDs idempotently, never authors.
                db.execute('INSERT INTO production_runs VALUES (?,?,?,?,?,?)',
                    (run['id'],owner,run['project_id'],idem,fingerprint,raw))
                return self.public(run,current=True)

    def _review_continuation_lineage_jobs(self,db,owner,parent):
        """Recover named original planner/resource jobs from trusted local rows."""
        raw=db.execute('SELECT document FROM joint_plan_versions WHERE owner=? AND project_id=? AND id=?',
            (owner,parent['project_id'],parent['joint_plan_version_id'])).fetchone()
        require(raw is not None,'scene_review_continuation_planner_lineage_missing',409)
        version=json.loads(raw[0]);operation_id=version.get('operation_id')
        op_row=db.execute('SELECT document FROM joint_plan_operations WHERE owner=? AND project_id=? AND id=?',
            (owner,parent['project_id'],operation_id)).fetchone()
        require(op_row is not None,'scene_review_continuation_planner_lineage_missing',409)
        operation=json.loads(op_row[0])
        require(operation.get('version_id')==version['id'] and operation.get('status')=='completed'
            and operation.get('job_id'),'scene_review_continuation_planner_lineage_unproven',409)
        ids={operation['job_id']}
        stage=operation.get('resource_planning')
        if stage is not None:
            require(stage.get('status')=='completed' and stage.get('stop_proven') is True
                and stage.get('job_id'),'scene_review_continuation_resource_lineage_unproven',409)
            ids.add(stage['job_id'])
        recovery=operation.get('resource_recovery')
        if recovery:
            old_row=db.execute('SELECT COALESCE(archive.document, operation.document) FROM joint_plan_operations operation '
                'LEFT JOIN joint_plan_execution_archive archive ON archive.operation_id=operation.id '
                'WHERE operation.owner=? AND operation.project_id=? AND operation.id=?',
                (owner,parent['project_id'],recovery['source_operation_id'])).fetchone()
            require(old_row is not None,'scene_review_continuation_resource_lineage_missing',409)
            old=json.loads(old_row[0]);old_stage=old.get('resource_planning') or {}
            require(digest(old)==recovery['source_operation_sha256']
                and old.get('job_id')==recovery['source_planner_job_id']==operation['job_id']
                and old_stage.get('job_id')==recovery['source_resource_job_id']
                and old_stage.get('stop_proven') is True,
                'scene_review_continuation_resource_lineage_unproven',409)
            ids.update((old['job_id'],old_stage['job_id']))
        scene=self._scene_space_service()._read(owner,parent['id'])
        ids.update((scene['author_job_id'],scene['review']['job_id']))
        require(all(type(job_id) is str and 1<=len(job_id)<=100 for job_id in ids)
            and len(ids)+1<=7,'scene_review_continuation_job_budget_unavailable',409)
        return sorted(ids)

    def _review_continuation_replay(self,db,owner,parent_id,idem,fingerprint):
        row=db.execute('SELECT request_hash,document FROM production_runs WHERE owner=? AND idem=?',
            (owner,idem)).fetchone()
        if row is None:return None
        run=json.loads(row['document'])
        require(row['request_hash']==fingerprint
            and run.get('scene_review_continuation',{}).get('parent_run_id')==parent_id,
            'idempotency_conflict',409)
        return self.public(run,current=True)

    def _review_continuation_target(self,db,owner,parent_id,request):
        parent=self._read(db,parent_id,owner)
        project=self.store._project(db,owner,parent['project_id'])
        self.store._revision(project,request['expected_revision'])
        require(digest(parent)==request['expected_source_run_sha256']
            and parent['status']=='cancelled' and not parent.get('draining')
            and self._uses_scene_space(parent) and parent.get('audio_mode')=='silent'
            and type(parent.get('scene_source_recovery')) is dict
            and not parent.get('scene_review_continuation') and not parent.get('draft_render_id')
            and not parent.get('intents') and self._matches(parent,project,db),
            'production_run_scene_review_continuation_unavailable',409)
        previous=db.execute("SELECT id FROM production_runs WHERE owner=? AND project_id=? "
            "AND json_extract(document,'$.scene_review_continuation.original_run_id')=? LIMIT 1",
            (owner,parent['project_id'],parent['scene_source_recovery']['source_run_id'])).fetchone()
        require(previous is None,'scene_review_continuation_already_exists',409)
        for row in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
                (owner,parent['project_id'],parent_id)):
            require(not self._unfinished(json.loads(row[0])),'production_run_in_progress',409)
        self._require_idle_project_children(db,parent['project_id'])
        require(db.execute('SELECT count(*) FROM production_runs WHERE project_id=?',(parent['project_id'],)).fetchone()[0]<64
            and db.execute('SELECT count(*) FROM production_runs').fetchone()[0]<1024,'production_run_storage_limit',409)
        self._scene_space_service().review_continuation_snapshot(parent,request)
        jobs=self._review_continuation_lineage_jobs(db,owner,parent)
        require(jobs==request['expected_lineage_job_ids'],'scene_review_continuation_lineage_changed',409)
        return parent,jobs

    def continue_scene_review(self,owner,parent_id,request,idem):
        fields={'expected_revision','expected_source_run_sha256','expected_scene_sha256',
            'expected_task_sha256','expected_usage_sha256','expected_author_job_id',
            'expected_author_input_sha256','expected_author_result_sha256','expected_source_sha256',
            'expected_plan_sha256','expected_configuration_sha256','expected_usage_evidence_sha256',
            'expected_review_job_id','expected_review_input_sha256','expected_review_usage_evidence_sha256',
            'expected_lineage_job_ids','execution_deadline_at','accept_legacy_usage_unknown',
            'accept_original_token_cap_unproven','allow_export_with_legacy_unknown'}
        require(type(request) is dict and set(request)==fields
            and type(request['expected_revision']) is int and request['expected_revision']>=1
            and all(type(request[k]) is str and re.fullmatch('[0-9a-f]{64}',request[k])
                for k in fields if k.endswith('_sha256'))
            and all(type(request[k]) is str and 1<=len(request[k])<=100
                for k in ('expected_author_job_id','expected_review_job_id'))
            and type(request['expected_lineage_job_ids']) is list
            and 1<=len(request['expected_lineage_job_ids'])<=6
            and all(type(v) is str and 1<=len(v)<=100 for v in request['expected_lineage_job_ids'])
            and request['expected_lineage_job_ids']==sorted(set(request['expected_lineage_job_ids']))
            and type(request['execution_deadline_at']) in {int,float}
            and math.isfinite(request['execution_deadline_at'])
            and all(request[k] is True for k in ('accept_legacy_usage_unknown',
                'accept_original_token_cap_unproven','allow_export_with_legacy_unknown')),
            'invalid_scene_review_continuation_request')
        fingerprint=digest(dict(kind='scene-review-continuation',parent_id=parent_id,request=request,idem=idem))
        with self.store.lock:
            with self.store.transaction() as db:
                replay=self._review_continuation_replay(db,owner,parent_id,idem,fingerprint)
                if replay is not None:return replay
                parent,jobs=self._review_continuation_target(db,owner,parent_id,request)
            grant=self._scene_space_service().prepare_review_continuation(parent,request,lineage_job_ids=jobs)
            with self.store.transaction() as db:
                replay=self._review_continuation_replay(db,owner,parent_id,idem,fingerprint)
                if replay is not None:return replay
                current,current_jobs=self._review_continuation_target(db,owner,parent_id,request)
                require(current==parent and current_jobs==jobs,'scene_review_continuation_changed',409)
                run=deepcopy(parent)
                run.pop('scene_source_recovery',None)
                run.update(id=str(uuid4()),request_key=idem,status='queued',phase='scene_review_continuation_pending',
                    error=None,blocked_reason=None,cancel_requested=False,draining=False,created_at=time.time(),
                    finished_at=None,draft_render_id=None,scene_review_continuation=grant,
                    scene_space=dict(status='review_continuation_pending',stop_proven=True,
                        plan_sha256=grant['plan_sha256'],source_sha256=grant['source_sha256'],render_id=None,error=None))
                for item in run['items']:item.update(status='queued',error=None)
                if 'sequence_registration' in parent:
                    require(self.sequence_store is not None,'production_run_sequence_unavailable',503)
                    run.update(sequence_lineage=dict(origin_run_id=run['id'],parent=None),
                        sequence_registration=self._registration())
                    run['sequence_lineage_sha256']=digest(run['sequence_lineage'])
                raw = _pack_run(run)
                db.execute('INSERT INTO production_runs VALUES (?,?,?,?,?,?)',
                    (run['id'],owner,run['project_id'],idem,fingerprint,raw))
                return self.public(run,current=True)

    @staticmethod
    def _narration_resume_replay(run, idem, fingerprint):
        for receipt in run.get('narration_resumes', []):
            if receipt['request_id'] == idem:
                require(receipt['request_sha256'] == fingerprint, 'idempotency_conflict', 409)
                return True
        return False

    def _narration_resume_target(self, db, run, project, expected_revision):
        self.store._revision(project, expected_revision)
        require(self._matches(run, project, db), 'production_run_inputs_changed', 409)
        require(run['status'] == 'failed' and run['phase'] == 'audio'
                and run.get('audio_mode', 'narration') == 'narration'
                and not (run.get('cancel_requested') or run.get('draining'))
                and all(intent['phase'] == 'audio' and not intent.get('active')
                        for intent in run['intents'].values()),
                'production_run_narration_resume_unavailable', 409)
        for row in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
                              (run['owner'], run['project_id'], run['id'])):
            require(not self._unfinished(json.loads(row[0])), 'production_run_in_progress', 409)
        self._require_idle_project_children(db, run['project_id'])

        index = next((i for i, item in enumerate(run['items']) if not item.get('audio_version_id')), None)
        name = 'audio:' + str(index)
        intent = run['intents'].get(name)
        require(index is not None and intent is not None and intent['index'] == index,
                'production_run_narration_resume_unavailable', 409)
        item = run['items'][index]
        row = db.execute('SELECT document FROM audio_operations WHERE owner=? AND idem=?',
                         (run['owner'], intent['key'])).fetchone()
        require(row is not None, 'production_run_narration_resume_unavailable', 409)
        child = json.loads(row[0])
        document = run['frozen']['scenes'][index]['audio_input']
        stop_confirmed = child.get('upstream_stop_confirmed') is True
        require(stop_confirmed, 'speech_upstream_stop_unconfirmed', 409)
        input_sha256 = child.get('provider_input_sha256')
        original_speed = child.get('provider_speed', document['settings']['speed'])
        require(child['id'] == item.get('audio_operation_id') and child['kind'] == 'speech'
                and child['status'] == 'failed' and child.get('submit_attempted') is True
                and child['project_id'] == run['project_id'] and child['scene_id'] == item['scene_id']
                and child['input'] == document and child['input_sha256'] == narration_binding(document)
                and child['error'] == run['error'] == item['error']
                and run.get('blocked_reason') in {None, child['error']}
                and input_sha256 == self._speech_request_sha256(document, original_speed),
                'production_run_narration_resume_unavailable', 409)
        new_rejection = (child.get('error') == 'speech_duration_profile_unsupported'
            and child.get('provider_rejection') == dict(code=child['error'],
                input_sha256=input_sha256, inference_started=False))
        reconciliation = child.get('stop_reconciliation')
        legacy_rejection = (child.get('error') == 'speech_upstream_unavailable'
            and type(reconciliation) is dict
            and reconciliation.get('kind') == 'provider_restart_and_exact_preflight'
            and reconciliation.get('input_sha256') == input_sha256)
        require(new_rejection or legacy_rejection, 'production_run_narration_rejection_unverified', 409)
        evidence = child['provider_rejection'] if new_rejection else reconciliation
        return name, index, intent, item, child, document, evidence

    def resume_narration(self, owner, run_id, expected_revision, speed, idem, speech_client):
        """Preflight and atomically replace the stopped narration child."""
        require(type(expected_revision) is int and expected_revision >= 1)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem), 'idempotency_key_required')
        speed = speech_options(speed=speed)['speed']
        fingerprint = digest(dict(expected_revision=expected_revision, provider_speed=speed))
        with self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            if self._narration_resume_replay(run, idem, fingerprint):
                return self.public(run, current=self._matches(run, project, db))
            _, _, _, _, child, document, _ = self._narration_resume_target(db, run, project, expected_revision)
            source = digest(dict(run=run, child=child))

        require(speech_client is not None, 'speech_not_configured', 503)
        plan = speech_client.plan(document['spoken_text'], voice=document['settings']['voice'], speed=speed)
        provider_input_sha256 = self._speech_request_sha256(document, speed)
        require(type(plan) is dict and plan.get('input_sha256') == provider_input_sha256
                and plan.get('inference_started') is False, 'production_run_narration_plan_invalid', 502)
        require(plan.get('admissible') is True, 'production_run_narration_plan_rejected', 422)

        with self.store.lock, self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            if self._narration_resume_replay(run, idem, fingerprint):
                return self.public(run, current=self._matches(run, project, db))
            name, index, intent, item, child, _, evidence = self._narration_resume_target(
                db, run, project, expected_revision)
            require(digest(dict(run=run, child=child)) == source,
                    'production_run_narration_resume_changed', 409)
            key = 'production-run:' + run_id + ':' + name + ':resume:' + uuid4().hex
            run.setdefault('narration_resumes', []).append(dict(request_id=idem, request_sha256=fingerprint,
                scene_id=item['scene_id'], failed_operation_id=child['id'], failed_error=child['error'],
                previous_provider_input_sha256=child['provider_input_sha256'], previous_intent_key=intent['key'],
                provider_input_sha256=provider_input_sha256, provider_speed=speed, replacement_intent_key=key,
                stop_evidence=deepcopy(evidence),
                previous_finished_at=run['finished_at'], created_at=time.time()))
            run['intents'][name] = dict(phase='audio', index=index, key=key, request=None, active=False,
                provider_speed=speed, provider_input_sha256=provider_input_sha256)
            item.update(status='queued', audio_operation_id=None, error=None)
            run.update(status='queued', error=None, blocked_reason=None, finished_at=None)
            self._write(db, run)
            return self.public(run, current=True)

    def _require_unstarted_resource_plan(self, run):
        registration = run.get('resource_plan_registration') or {}
        plan = run.get('resource_plan')
        require(self.resource_stage is not None and type(plan) is dict
                and registration.get('status') == 'pending'
                and registration.get('operation_id') == run['id']
                and registration.get('request_sha256') == digest(plan)
                and not (run.get('resource_progress') or run.get('prepared_resource_references')),
                'production_run_resources_already_started', 409)
        try:
            self.resource_stage.ledger.get(run['owner'], run['id'])
        except ServiceError as error:
            if error.code == 'resource_plan_not_found' and error.status == 404:
                return
            raise
        raise ServiceError('production_run_resources_already_started', 409)

    def resume_resources(self, owner, run_id, expected_revision, idem):
        """Admit a fresh time window for a resource plan with no admitted work."""
        require(type(expected_revision) is int and expected_revision >= 1)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem), 'idempotency_key_required')
        with self.store.lock, self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            for receipt in run.get('resource_deadline_resumes', []):
                if receipt['request_id'] == idem:
                    require(receipt['expected_revision'] == expected_revision, 'idempotency_conflict', 409)
                    return self.public(run, current=self._matches(run, project, db))

            self.store._revision(project, expected_revision)
            require(self._matches(run, project, db), 'production_run_inputs_changed', 409)
            require(run['status'] == 'failed' and run['phase'] == 'audio'
                    and run['error'] == 'resource_plan_deadline_expired'
                    and self._uses_film(run) and run.get('audio_mode', 'narration') == 'narration'
                    and not (run.get('cancel_requested') or run.get('blocked_reason') or run.get('draft_render_id'))
                    and all(intent['phase'] == 'audio' and not intent.get('active')
                            for intent in run['intents'].values()),
                    'production_run_resource_resume_unavailable', 409)
            self._require_unstarted_resource_plan(run)
            self._require_idle_project_children(db, run['project_id'])
            self._require_recovery_recordings(db, run)
            self._freeze_film(run)

            plan, registration = run['resource_plan'], run['resource_plan_registration']
            now = time.time()
            previous_deadline = plan['deadline_at']
            require(previous_deadline <= now, 'production_run_resource_resume_unavailable', 409)
            previous_sha256 = registration['request_sha256']
            plan['deadline_at'] = now + _resource_seconds(plan, run.get('image_budget'))
            registration['request_sha256'] = digest(plan)
            run.setdefault('resource_deadline_resumes', []).append(dict(
                request_id=idem, expected_revision=expected_revision, created_at=now,
                previous_deadline_at=previous_deadline, deadline_at=plan['deadline_at'],
                previous_request_sha256=previous_sha256, request_sha256=registration['request_sha256'],
                previous_finished_at=run['finished_at']))
            run.update(status='queued', error=None, draining=False, finished_at=None)
            self._write(db, run)
            return self.public(run, current=True)

    @staticmethod
    def _require_recovery_recordings(db, run):
        require(len(run['items']) == len(run['frozen']['scenes'])
                and all(item.get('audio_version_id') for item in run['items']),
                'production_run_resource_resume_unavailable', 409)
        for index, (item, scene) in enumerate(zip(run['items'], run['frozen']['scenes'])):
            audio = db.execute('SELECT document,data,scene_id,project_id,operation_id FROM audio_versions WHERE id=?',
                               (item['audio_version_id'],)).fetchone()
            intent = run['intents'].get('audio:' + str(index))
            require(audio is not None and intent is not None, 'production_run_audio_binding_mismatch', 409)
            child = db.execute('SELECT document FROM audio_operations WHERE owner=? AND idem=?',
                               (run['owner'], intent['key'])).fetchone()
            require(child is not None, 'production_run_audio_binding_mismatch', 409)
            child = json.loads(child[0])
            metadata, data = json.loads(audio['document']), audio['data']
            require(child['status'] == 'completed' and child['upstream_stop_confirmed'] is True
                    and child['id'] == audio['operation_id'] == item['audio_operation_id']
                    and child['candidate_id'] == metadata['id'] == item['audio_version_id']
                    and child['input_sha256'] == metadata['input_sha256'] == narration_binding(scene['audio_input'])
                    and child['project_id'] == audio['project_id'] == run['project_id']
                    and child['scene_id'] == audio['scene_id'] == scene['id'] == item['scene_id']
                    and hashlib.sha256(data).hexdigest() == metadata['sha256'] == item['audio_sha256']
                    and inspect_wav(data).duration_seconds == metadata['duration_seconds'] == item['audio_seconds'],
                    'production_run_audio_binding_mismatch', 409)

    def upgrade_character(self, owner, run_id, request, idem):
        from .canvas_continuity import upgrade
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem), 'idempotency_key_required')
        return upgrade(self, owner, run_id, request, idem)

    def review_character_continuity(self, owner, run_id, request):
        from .canvas_continuity import review
        return review(self, owner, run_id, request)

    def retry_module(self, owner, run_id, expected_revision, idem):
        """Retry stopped deadline work or one narrowly verified module failure."""
        from .production_module_reuse import _child
        from . import recorded_preparation_retry as recorded
        from . import production_correction_retry as correction
        from . import production_terminal_dispatch as dispatch

        require(type(expected_revision) is int and expected_revision >= 1)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem), 'idempotency_key_required')
        with self.store.lock, self.store.transaction() as db:
            candidate = self._read(db, run_id, owner)
            if existing := recorded.replay(self, db, candidate, expected_revision, idem):
                return existing
            if existing := dispatch.replay(self, db, candidate, expected_revision, idem):
                return existing
            if existing := correction.replay(self, db, candidate, expected_revision, idem):
                return existing
            terminal = candidate.get('error') == 'agent_failed' and candidate.get('phase') == 'module'
            from .production_module_completion import is_late_collection
            recover = is_late_collection(candidate) or any(r['request_id'] == idem
                for r in candidate.get('module_completion_recoveries', []))
        if recover:
            from .production_module_completion import resume
            return resume(self, owner, run_id, expected_revision, idem)
        if terminal:
            from .production_terminal_module_retry import resume
            return resume(self, owner, run_id, expected_revision, idem)
        with self.store.lock, self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            retries = run.get('module_retries', [])
            if existing := recorded.replay(self, db, run, expected_revision, idem):
                return existing
            if existing := dispatch.replay(self, db, run, expected_revision, idem):
                return existing
            if existing := correction.replay(self, db, run, expected_revision, idem):
                return existing
            for receipt in retries:
                if receipt['request_id'] == idem:
                    require(receipt['expected_revision'] == expected_revision, 'idempotency_conflict', 409)
                    return self.public(run, current=self._matches(run, project, db))

            self.store._revision(project, expected_revision)
            require(self._matches(run, project, db), 'production_run_inputs_changed', 409)
            if run.get('error') == dispatch.ERROR:
                return dispatch.resume(self, db, run, project, expected_revision, idem)
            if run.get('error') in recorded.ERRORS:
                return recorded.resume(self, db, run, project, expected_revision, idem)
            if run.get('error') == correction.ERROR:
                return correction.resume(self, db, run, project, expected_revision, idem)
            from .production_recording_reuse import PREPARATION_ERRORS, SCHEMA, resume_preparation, verify_before_admission
            if run.get('error') in PREPARATION_ERRORS:
                return resume_preparation(self, db, run, project, expected_revision, idem)
            require(run['status'] == 'failed' and run['phase'] == 'module'
                    and run['error'] == 'production_run_child_cancelled'
                    and self._uses_film(run) and run.get('audio_mode', 'narration') == 'narration'
                    and not (run.get('cancel_requested') or run.get('draining')
                             or run.get('blocked_reason') or run.get('draft_render_id'))
                    and all(intent['phase'] in {'audio', 'module'} and not intent.get('active')
                            for intent in run['intents'].values())
                    and digest(run['film']) == run['film_sha256'],
                    'production_run_module_retry_unavailable', 409)
            for row in db.execute('SELECT document FROM production_runs WHERE owner=? AND project_id=? AND id<>?',
                                  (owner, run['project_id'], run_id)):
                require(not self._unfinished(json.loads(row[0])), 'production_run_in_progress', 409)
            self._require_idle_project_children(db, run['project_id'])
            adopted_recordings = (run['frozen'].get('joint_plan') or {}).get('recording_adoption')
            if adopted_recordings:
                from .production_recording_reuse import _recordings, _prefix
                _recordings(self, db, run)
            else:
                self._require_recovery_recordings(db, run)
            verify_before_admission(self, db, run)

            index = next((i for i, item in enumerate(run['items']) if not item.get('module_version_id')), None)
            require(index is not None, 'production_run_module_retry_unavailable', 409)
            name = 'module:' + str(index)
            intent = run['intents'].get(name)
            item = run['items'][index]
            require(intent is not None and intent['index'] == index
                    and all(not later.get('module_operation_id') and not later.get('module_version_id')
                            for later in run['items'][index + 1:]),
                    'production_run_module_retry_unavailable', 409)
            require(not any(receipt.get('schema') != SCHEMA and receipt['scene_id'] == item['scene_id']
                            for receipt in retries),
                    'production_run_module_retry_exhausted', 409)
            child = _child(db, run, intent)
            require(child['id'] == item.get('module_operation_id')
                    and child['kind'] == 'module' and child['status'] == 'cancelled'
                    and child.get('submit_attempted') is True and child.get('job_id')
                    and child.get('cancel_requested') is False and not child.get('version_id')
                    and child.get('cancel_attempts', 0) > 0
                    and child['created_at'] < child['deadline_at'] <= child['finished_at']
                    and child['next_cancel_at'] > child['deadline_at'],
                    'production_run_module_deadline_stop_unverified', 409)
            if adopted_recordings:
                _prefix(self, db, run, index)
            else:
                for previous in range(index):
                    prior_item = run['items'][previous]
                    prior_child = _child(db, run, run['intents'].get('module:' + str(previous)))
                    require(prior_child['status'] == 'completed' and prior_child['id'] == prior_item['module_operation_id']
                            and prior_child['version_id'] == prior_item['module_version_id']
                            and prior_child['input_sha256'] == prior_item['module_input_sha256'],
                            'production_run_module_binding_mismatch', 409)

            immutable_request = {key: value for key, value in child['request'].items() if key != 'expected_revision'}
            key = 'production-run:' + run_id + ':' + name + ':retry:' + uuid4().hex
            run.setdefault('module_retries', []).append(dict(request_id=idem, expected_revision=expected_revision,
                scene_id=item['scene_id'], previous_operation_id=child['id'], previous_job_id=child['job_id'],
                previous_intent_key=intent['key'], previous_request_sha256=child['request_sha256'],
                previous_input_sha256=child['input_sha256'], previous_deadline_at=child['deadline_at'],
                previous_finished_at=child['finished_at'], previous_cancel_attempts=child['cancel_attempts'],
                stop_proven=True, replacement_intent_key=key, created_at=time.time()))
            run['intents'][name] = dict(phase='module', index=index, key=key, request=None, active=False,
                previous_content_sha256=digest(immutable_request))
            item.update(status='queued', module_status='queued', module_operation_id=None, error=None)
            run.update(status='queued', error=None, finished_at=None)
            self._write(db, run)
            return self.public(run, current=True)

    def module_retry_preflight(self, owner, run_id):
        """Read local recovery custody without initialization, migration or admission."""
        from . import recorded_preparation_retry as recorded
        from . import production_correction_retry as correction
        from . import production_terminal_dispatch as dispatch
        from contextlib import closing
        from pathlib import Path
        from .production_recording_reuse import inspect_preparation
        path=Path(self.store.path).resolve(strict=True)
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=15)) as db:
            db.row_factory=sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            run=self._read(db,run_id,owner)
            from .production_module_completion import is_late_collection
            if is_late_collection(run):
                db.rollback()
                from .production_module_completion import preflight
                return preflight(self, owner, run_id)
            terminal = run.get('error') == 'agent_failed' and run.get('phase') == 'module'
            if terminal:
                db.rollback()
                from .production_terminal_module_retry import preflight
                return preflight(self, owner, run_id)
            project=self.store._project(db,owner,run['project_id'])
            result=dict(schema='video.production-module-retry-preflight.v1',run_id=run_id,
                project_id=run['project_id'],expected_revision=project['revision'],run_sha256=digest(run),
                admission_readiness_checked=False,submissions=0,new_recordings=0,eligible=False)
            try:
                if run.get('error') == dispatch.ERROR:
                    inspect = dispatch.inspect
                elif run.get('error') == correction.ERROR:
                    inspect = correction.inspect
                else:
                    inspect = recorded.inspect if run.get('error') in recorded.ERRORS else inspect_preparation
                material=inspect(self,db,run,project)
            except ServiceError as error:
                if error.status==404:raise
                result['reason']=error.code
                return result
            result.update(eligible=True,reason=None,prefix_count=material['index'],
                film_sha256=run['film_sha256'],binding_sha256=run['binding_sha256'],
                library_binding=deepcopy(run.get('library_binding')),recordings=material['recordings'],
                modules=material['prefix'],source_configuration_sha256=material['source_configuration']['sha256'],
                target_configuration_sha256=material['target_configuration']['sha256'],
                new_scene_modules=len(run['items'])-material['index'],whole_film_renders=1)
            if run.get('error') == correction.ERROR:
                preview = run['items'][material['index']]['shot_preview']
                result.update(new_scene_modules=0, new_correction_modules=1, whole_film_renders=0,
                              previous_operation_id=preview['correction_operation_id'])
                if 'review' in material:
                    result.update(new_correction_modules=0, new_professional_reviews=1,
                                  revised_preview_id=material['review']['id'],
                                  previous_review_id=material['review']['review_progress'].get('review_id'))
                    if material['review']['review_progress'].get('target') == 'baseline':
                        result.update(baseline_only=True, new_shot_previews=0)
                    if material.get('context_plan'):
                        result.update(new_professional_reviews=0, new_context_reviews=1, new_shot_previews=0,
                                      previous_review_id=material['review']['review_progress']['clip']['review_id'],
                                      context_frame_indices=material['context_plan']['frame_indices'])
                        if prior_context := material['review'].get('context_review'):
                            result.update(expanded_context_only=True,
                                          previous_review_id=prior_context['result']['clip']['review_id'])
                        elif oversize := material['review'].get('oversize_context_review'):
                            result.update(compact_context_only=True, previous_review_id=oversize['result']['review_id'])
                    if material.get('selection'):
                        comparison = material['selection']['comparison']
                        result.update(selection_only=True, new_professional_reviews=0, new_strength_reviews=0,
                                      new_shot_previews=0, selection=comparison,
                                      previous_review_id=comparison.get('disputed_review_id') or comparison['followup_review_id'])
                    if material.get('strength_plan'):
                        plan = material['strength_plan']
                        result.update(new_professional_reviews=0, new_strength_reviews=1,
                                      previous_review_id=material['review']['review_progress']['clip']['review_id'],
                                      strength_checks=len(plan.get('disputed', plan)['checks']))
                        if plan.get('disputed'):
                            result.update(disputed_strength_only=True, new_shot_previews=0)
                        if previous := material['review'].get('strength_review'):
                            result.update(full_strength_only=True, new_shot_previews=0,
                                          previous_review_id=previous['result']['clip']['review_id'])
            if preview := material.get('failed_preview'):
                result.update(new_shot_previews=1, previous_preview_id=preview['id'],
                              preview_version_id=preview['version_id'], preview_index=preview['index'])
            if run.get('error') == dispatch.ERROR:
                result.update(recovery_schema=dispatch.SCHEMA, resumed_operation_id=material['failed_child']['id'],
                              new_scene_modules=0, whole_film_renders=0)
            if child := material['failed_child']:
                result.update(previous_operation_id=child['id'], previous_operation_sha256=digest(child))
            return result

    def retry_export(self, owner, run_id, request, idem):
        from .production_export_retry import receipt, resume, validate_request
        validate_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem), 'idempotency_key_required')
        with self.store.lock, self.store.transaction() as db:
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            previous = receipt(run)
            if previous is not None and previous['request_id'] == idem:
                require(previous['request'] == request, 'idempotency_conflict', 409)
                return self.public(run, current=self._matches(run, project, db))
            self.store._revision(project, request['expected_revision'])
            return resume(self, db, run, project, request, idem)

    def export_retry_preflight(self, owner, run_id):
        """Read only original local custody; no readiness, client or work creation."""
        from contextlib import closing
        from pathlib import Path
        from .production_export_retry import inspect
        path = Path(self.store.path).resolve(strict=True)
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            run = self._read(db, run_id, owner)
            project = self.store._project(db, owner, run['project_id'])
            result = dict(schema='video.production-export-retry-preflight.v1', run_id=run_id,
                project_id=run['project_id'], expected_revision=project['revision'], run_sha256=digest(run),
                admission_readiness_checked=False, submissions=0, new_recordings=0, new_scene_modules=0,
                whole_film_renders=1, maximum_timeout_seconds=3600, eligible=False)
            try:
                material = inspect(self, db, run, project)
            except ServiceError as error:
                if error.status == 404:
                    raise
                result['reason'] = error.code
                return result
            result.update(eligible=True, reason=None, film_sha256=run['film_sha256'],
                library_binding=deepcopy(run.get('library_binding')), recordings=material['recordings'],
                modules=material['modules'], previous_render_id=material['previous_operation']['id'],
                previous_snapshot_sha256=material['previous_snapshot']['sha256'])
            return result

    def cancel(self, owner, run_id):
        with self.store.lock:
            with self.store.transaction() as db:
                run = self._read(db, run_id, owner)
                self.store._project(db, owner, run['project_id'])
                if run['status'] in ACTIVE:
                    run['cancel_requested'] = True
                    run['draining'] = True
                    self._write(db, run)
            if run['status'] in ACTIVE or run.get('draining'):
                self._step(run, admit=False)
            return self.get(owner, run_id)

    def _lookup(self, run, intent):
        if self._uses_film(run) and intent['phase'] in {'module', 'draft'}:
            creation = self._film_service()
            lookup = creation.module_by_request_key if intent['phase'] == 'module' else creation.render_by_request_key
            try:
                child = lookup(run['owner'], intent['key'])
            except ServiceError as error:
                if error.code == 'not_found' and error.status == 404:
                    return None
                raise
            if child is None:
                return None
            configuration_sha256 = run['film_creation_configuration']['configuration_sha256']
            from .production_recording_reuse import child_configuration
            configuration_sha256 = child_configuration(run, intent['phase'], intent.get('index'))
            if 'source_runtime_admission_receipt' in run:
                configuration_sha256 = creation.source_runtime_configuration_for_child(
                    run, intent['phase'], intent.get('index'))
            require(child.get('project_id') == run['project_id']
                and child.get('request_key') == intent['key']
                and child.get('request_sha256') == intent['request_sha256']
                and child.get('configuration_sha256') == configuration_sha256
                and child.get('film_sha256') == run['film_sha256']
                and (intent['phase'] == 'draft'
                     or child.get('scene_id') == run['items'][intent['index']]['scene_id']),
                'production_run_child_identity_mismatch', 409)
            return child
        with self.store.transaction() as db:
            row = db.execute('SELECT document FROM ' + TABLES[intent['phase']] + ' WHERE owner=? AND idem=?',
                (run['owner'], intent['key'])).fetchone()
            if row is None:
                return None
            child = json.loads(row[0])
            require(child.get('project_id') == run['project_id'] and (intent['phase'] == 'draft'
                or child.get('scene_id') == run['items'][intent['index']]['scene_id']),
                'production_run_child_identity_mismatch', 409)
            if 'provider_speed' in intent:
                require(child.get('provider_speed') == intent['provider_speed']
                        and child.get('provider_input_sha256') == intent['provider_input_sha256'],
                        'production_run_audio_binding_mismatch', 409)
            if intent['phase'] == 'motion' and run.get('continuity_schema'):
                require(child.get('film_context_sha256') == intent['film_context_sha256'],
                    'production_run_continuity_binding_mismatch', 409)
            return child

    @staticmethod
    def _finish(run, status, error=None, *, stop_all=False):
        run.update(status=status, error=error, finished_at=run.get('finished_at') or time.time())
        if stop_all:
            run['draining'] = True
            run.pop('drain_lookahead_only', None)
        elif pipeline.pending(run) and not run.get('draining'):
            run.update(draining=True, drain_lookahead_only=True)

    def _sync(self, run, intent, child):
        phase, index = intent['phase'], intent.get('index')
        item = run['items'][index] if index is not None else None
        if (phase == 'module' and item.get('shot_preview', {}).get('selected_version_id')
                and child.get('version_id') == item['shot_preview'].get('original_version_id')):
            intent['active'] = False
            return
        if phase == 'draft':
            run['draft_render_id'] = child['id']
        else:
            item[phase + '_operation_id'] = child['id']
        status, error = child['status'], child.get('error')
        if phase == 'module':
            item['module_status'] = status
        uncertain = ('uncertain' in (error or '') or 'unconfirmed' in (error or '')
            or phase == 'audio' and status in CHILD_TERMINAL - {'completed'}
                and child.get('submit_attempted') and child.get('upstream_stop_confirmed') is not True
            or self._uses_film(run) and phase in {'module', 'draft'}
                and status in CHILD_TERMINAL - {'completed'} and child.get('stop_proven') is not True)
        if self._uses_film(run) and phase in {'module', 'draft'} and child.get('stop_proven') is True:
            uncertain = False
        intent['active'] = status in CHILD_ACTIVE
        if phase != 'audio' and intent['active']:
            # Agent/render workflows reconcile their original remote identity.
            # An ambiguous submit is not permission for another child, and is
            # not a terminal failure while that existing child is recoverable.
            if item is not None:
                item.update(status='running', error=error)
            if run['status'] in ACTIVE and not run['cancel_requested'] and not run.get('draining'):
                run['error'] = error
            return
        if uncertain:
            run['blocked_reason'] = error or 'production_run_upstream_stop_unconfirmed'
            run['draining'] = intent['active']
            self._finish(run, 'failed', run['blocked_reason'])
            if item is not None:
                item.update(status='failed', error=run['blocked_reason'])
            return
        if status in CHILD_ACTIVE:
            if item is not None:
                item['status'] = 'running'
            return
        require(status in CHILD_TERMINAL, 'production_run_child_state_unknown', 409)
        if status != 'completed':
            if item is not None:
                item.update(status='cancelled' if run['cancel_requested'] else 'failed', error=error or status)
            if not run['cancel_requested'] and run['status'] in ACTIVE:
                self._finish(run, 'failed', error or 'production_run_child_' + status)
            return
        if run['cancel_requested'] or run['status'] not in ACTIVE:
            return
        if phase == 'draft':
            if self._uses_film(run):
                self._validate_film_draft(run, child)
            if self._wait_for_checkpoint(run, 'draft'):
                return
            self._finish(run, 'completed')
            run['phase'] = 'completed'
        elif phase == 'audio':
            version_id = child.get('candidate_id')
            require(version_id, 'production_run_child_no_result', 409)
            if item['audio_version_id'] == version_id:
                return
            audio = self.store.audio_version(run['owner'], version_id)
            frozen = run['frozen']['scenes'][index]
            info = inspect_wav(audio['data'])
            checksum = hashlib.sha256(audio['data']).hexdigest()
            require(audio['project_id'] == run['project_id'] and audio['scene_id'] == item['scene_id']
                and audio['input_sha256'] == narration_binding(frozen['audio_input'])
                and audio['sha256'] == checksum and audio['duration_seconds'] == info.duration_seconds,
                'production_run_audio_binding_mismatch', 409)
            require(info.duration_seconds + frozen['leading_seconds'] + frozen['trailing_seconds'] <= 60,
                    'motion_scene_duration_exceeded', 422)
            item.update(audio_version_id=version_id, audio_sha256=checksum,
                        audio_seconds=info.duration_seconds, status='queued', error=None)
        elif phase == 'module':
            self._sync_module(run, intent, child)
        else:
            version_id = child.get('version_id')
            require(version_id, 'production_run_child_no_result', 409)
            if item['motion_version_id'] == version_id:
                return
            version = self.motion.candidate_version(run['owner'], version_id, item['audio_version_id'])
            require(version['project_id'] == run['project_id'] and version['scene_id'] == item['scene_id']
                and not version.get('stale'), 'production_run_motion_binding_mismatch', 409)
            if run.get('continuity_schema'):
                require(version.get('film_context_sha256') == intent['film_context_sha256'],
                        'production_run_continuity_binding_mismatch', 409)
            item.update(motion_version_id=version_id, status='completed', error=None)

    def _sync_module(self, run, intent, child):
        from .creative_film_module_contract import validate_module_package
        index = intent['index']
        item = run['items'][index]
        version_id = child.get('version_id')
        require(version_id, 'production_run_child_no_result', 409)
        if item.get('module_version_id'):
            require(item['module_version_id'] == version_id
                and item['module_input_sha256'] == child.get('input_sha256'),
                'production_run_module_package_changed', 409)
            return
        package = validate_module_package(self._film_service().module_package(run['owner'], version_id))
        self._bind_module_result(run, index, child, package, self._film_predecessor(run, index))
        if run.get('art_lock'):
            from .canvas_continuity import bind_calls
            evidence = None
            service = self._film_service()
            creation = getattr(service, 'creation', service)
            client = getattr(getattr(service, 'gateway', None), 'client', None)
            if client is not None and hasattr(client, 'character_views') and child.get('job_id'):
                try:
                    evidence = client.character_views(child['job_id'])
                except ServiceError as exc:
                    if exc.status != 404:
                        raise
            if evidence is not None:
                require(evidence.get('job_id') == child.get('job_id'), 'character_calls_changed', 409)
            bind_calls(run, item, package, evidence)

    def _film_predecessor(self, run, index):
        if index == 0:
            return None
        if placement := run['items'][index - 1].get('cut_placement'):
            from .film_cut_placement import _verified_cut, placed_predecessor
            film = self._film_service()
            creation = getattr(film, 'creation', film)
            with self.store.transaction() as db:
                _, source, projected = _verified_cut(creation, db, run, index - 1, placement)
            return placed_predecessor(source, projected)
        from .creative_film_module_contract import predecessor_from_package
        return predecessor_from_package(self._frozen_module_package(run, index - 1))

    @staticmethod
    def _bind_module_result(run, index, child, package, predecessor):
        from .hyperframes_film_project import module_identity
        item = run['items'][index]
        document, module = package['input_document'], package['result']['module']
        context = document['film_context']
        require(context['film'] == run['film'] and context['film_sha256'] == run['film_sha256']
            and context['current_scene_index'] == index and context['predecessor'] == predecessor
            and document['target'] == run['module_targets'][index]
            and document['scene']['scene_id'] == item['scene_id']
            and document['scene']['audio_sha256'] == item['audio_sha256']
            and child.get('input_sha256') == package['input_sha256'],
            'production_run_module_binding_mismatch', 409)
        checksum = digest(package)
        if index and run.get('image_manifest'):
            boundary = (package['result'].get('incoming_boundary') or {}).get('boundary') or {}
            item['incoming_transition'] = bool(boundary.get('transition'))
        if 'direction' in run:
            from .film_direction import bindings
            item['art_components'] = bindings(run, index, package, child['version_id'])
        item.update(module_version_id=child['version_id'], module_sha256=module_identity(module),
            module_package_sha256=checksum, module_input_sha256=package['input_sha256'],
            module_engine=module['engine'], module_status='completed',
            status='completed', error=None)
        item.pop('cut_placement', None)

    @staticmethod
    def _validate_film_draft(run, child):
        metadata = child.get('result')
        require(type(metadata) is dict, 'production_run_film_result_invalid', 409)
        if run.get('audio_mode') == 'silent':
            require(metadata.get('silent') is True and metadata.get('contains_narration') is False,
                'production_run_film_result_invalid', 409)
        export = metadata.get('film_export')
        frames = round(run['film']['total_seconds'] * 24)
        require(metadata.get('visual_mode') == FILM_RENDERER and metadata.get('quality') == 'draft'
            and metadata.get('subtitles') is False and metadata.get('fps') == 24
            and metadata.get('audio_sample_rate') == 48000 and metadata.get('audio_channels') == 2
            and metadata.get('snapshot_sha256') == child.get('snapshot_sha256')
            and type(child.get('snapshot_sha256')) is str
            and re.fullmatch(r'[0-9a-f]{64}', child['snapshot_sha256'])
            and type(export) is dict and export.get('film_sha256') == run['film_sha256']
            and export.get('concatenated_scene_videos') is False
            and export.get('clock') == dict(fps=24, frame_count=frames, sample_rate=48000, sample_count=frames * 2000),
            'production_run_film_result_invalid', 409)
        if run.get('production_timeline_sha256'):
            require(export.get('production_timeline_sha256')
                == run['production_timeline_sha256'],
                'production_run_timeline_changed', 409)
            run['film_export_timeline_sha256'] = run['production_timeline_sha256']
        run['render_snapshot_sha256'] = child['snapshot_sha256']

    def _stop(self, run):
        pending = pipeline.discard(self, run)
        if self.shot_previews is not None:
            pending = self.shot_previews.cancel(run) or pending
        if self._uses_scene_space(run):
            pending = not self._scene_space_service().cancel(run) or pending
        registration = run.get('resource_plan_registration')
        # No resource intent exists before the manual run starts its clock.
        resources_started = registration and (run.get('workflow_mode') != 'manual'
            or registration['status'] == 'registered' or registration.get('workflow_clock_started'))
        if resources_started:
            self._ensure_resource_plan(run)
            resources = self.resource_stage.cancel(run)
            self._resource_progress(run, resources)
            pending = pending or not resources['stop_proven']
        for intent in run['intents'].values():
            child = self._lookup(run, intent)
            if child is None:
                continue
            if child['status'] in CHILD_ACTIVE:
                if self._uses_film(run) and intent['phase'] in {'module', 'draft'}:
                    creation = self._film_service()
                    cancel = creation.cancel_module if intent['phase'] == 'module' else creation.cancel_render
                else:
                    cancel = {'audio': self.store.cancel_audio, 'motion': self.motion.cancel,
                              'draft': self.production.cancel}[intent['phase']]
                cancel(run['owner'], child['id'])
                child = self._lookup(run, intent)
            self._sync(run, intent, child)
            pending = pending or intent['active']
        run['draining'] = pending
        if pending:
            run['blocked_reason'] = run.get('blocked_reason') or 'production_run_cancellation_pending'
        elif run.get('blocked_reason') == 'production_run_cancellation_pending':
            run['blocked_reason'] = None
        if run['cancel_requested'] and not pending and not run.get('blocked_reason'):
            self._finish(run, 'cancelled')
            for item in run['items']:
                if item['status'] != 'completed':
                    item['status'] = 'cancelled'
        if not pending:
            run.pop('workflow_checkpoint', None)

    def _step(self, run, *, admit=True):
        with self.store.transaction() as db:
            project = self.store._project(db, run['owner'], run['project_id'])
            matches = self._matches(run, project, db)
        if not matches and run['status'] in ACTIVE:
            self._finish(run, 'stale', 'production_run_inputs_changed', stop_all=True)
        if run.get('drain_lookahead_only') and not run['cancel_requested']:
            run['draining'] = pipeline.discard(self, run)
            if not run['draining']:
                run.pop('drain_lookahead_only')
            self._save(run)
            return
        if run['cancel_requested'] or run.get('draining'):
            self._stop(run)
            self._save(run)
            return
        if run['status'] not in ACTIVE:
            return
        if run.get('shot_lookahead'):
            waiting = pipeline.withdraw_if_needed(self, run)
            if waiting or not run.get('shot_lookahead'):
                self._save(run)
                return
        if run.get('image_pause') and run.get('resource_progress', {}).get('stop_proven'):
            return
        staged_audio = 'staged_narration' in run and run['phase'] == 'audio' and self._audio_ready(run)
        if run.get('workflow_checkpoint') and not staged_audio:
            return
        self._require_module_reuse(run)
        self._require_audio_reuse(run)
        if 'recording_adoption' in (run['frozen'].get('joint_plan') or {}):
            from .recording_adoption import verify_adopted_items
            verify_adopted_items(run)
        if 'staged_recording_reuse' in run:
            from .staged_production_reuse import verify_receipt
            verify_receipt(run)
        for intent in run['intents'].values():
            child = self._lookup(run, intent)
            if child:
                self._sync(run, intent, child)
        if (run['status'] not in ACTIVE or run.get('workflow_checkpoint') and not staged_audio
                or any(i.get('active') for i in run['intents'].values())):
            self._save(run)
            return
        scope = run.get('production_scope')
        if scope and (scope.get('paused') or scope.get('awaiting_decision')):
            self._save(run)
            return
        if 'staged_narration' in run and run['phase'] == 'audio' and self._audio_ready(run):
            if self._wait_for_staged_narration(run, project):
                return
        # Reconcile already-paid children before checking admission. Missing
        # sequence metadata must block fresh work, not erase a finished film.
        if admit:
            self._require_sequence_admission(run)
        if self._uses_scene_space(run):
            require(self._audio_ready(run),'scene_space_production_clock_not_ready',409)
            self._freeze_film(run)
            self._scene_space_service().advance(run, admit=admit, persist=self._save)
            return
        if self._uses_film(run):
            self._step_film(run, project, admit=admit)
            return
        if all(item['audio_version_id'] for item in run['items']):
            total = sum(item['audio_seconds'] + frozen['leading_seconds'] + frozen['trailing_seconds']
                        for item, frozen in zip(run['items'], run['frozen']['scenes']))
            require(total <= MAX_PROJECT_SECONDS, 'media_project_too_long', 422)
            self._freeze_film(run)
            if run.get('film'):
                require(run['film']['total_seconds'] <= MAX_PROJECT_SECONDS, 'media_project_too_long', 422)
            if self._wait_for_checkpoint(run, 'audio'):
                self._save(run)
                return
            run['phase'] = 'motion'
        if all(item['motion_version_id'] for item in run['items']):
            if self._wait_for_checkpoint(run, 'shots'):
                self._save(run)
                return
            run['phase'] = 'draft'
        if not admit:
            self._save(run)
            return
        phase = run['phase']
        index = next((i for i, item in enumerate(run['items'])
                      if not item[phase + '_version_id']), None) if phase != 'draft' else None
        name = phase + (':' + str(index) if index is not None else '')
        intent = run['intents'].get(name)
        if intent is None:
            intent = dict(phase=phase, index=index, key='production-run:' + run['id'] + ':' + name,
                          request=None, active=False)
            if phase == 'motion' and run.get('continuity_schema'):
                predecessor = (None if index == 0 else self.motion.continuity_predecessor(
                    run['owner'], run['items'][index - 1]['motion_version_id'],
                    run['items'][index - 1]['audio_version_id']))
                intent['predecessor_motion_version_id'] = predecessor['motion_version_id'] if predecessor else None
                intent['film_context_sha256'] = digest(self._film_context(run, index, predecessor))
            run['intents'][name] = intent
        # A previous local start may have committed before its response was lost.
        child = self._lookup(run, intent)
        if child:
            self._sync(run, intent, child)
            self._save(run)
            return
        request = dict(expected_revision=project['revision'])
        if phase == 'motion':
            request.update(diagram_kind='creative', expected_semantic_binding_sha256=
                           run['frozen']['scenes'][index]['semantic_binding'])
            if 'staged_narration' in run:
                request['instruction'] = self._staged_cue_instruction(run, index)
        elif phase == 'draft':
            request['selections'] = [{key: item[key] for key in
                ('scene_id', 'motion_version_id', 'audio_version_id')} for item in run['items']]
        intent['request'] = request
        run.update(status='running', error=None)
        self._save(run)
        if phase == 'audio':
            self._start_narration_child(run, intent, request)
        elif phase == 'motion':
            self.motion.start_candidate(run['owner'], run['items'][index]['scene_id'], request,
                intent['key'], audio_version_id=run['items'][index]['audio_version_id'],
                **(dict(film_context=self._intent_context(run, intent))
                   if run.get('continuity_schema') else {}))
        else:
            self.production.start_candidate_render(run['owner'], run['project_id'], request, intent['key'])
        self._sync(run, intent, self._lookup(run, intent))
        self._save(run)

    def _require_module_reuse(self, run):
        if not any(key in run for key in ('module_reuse', 'module_reuse_sha256', 'module_work_budget',
                'source_runtime_admission_receipt')):
            return
        from .production_module_reuse import verify
        with self.store.transaction() as db:
            verify(self, db, run)

    def _film_child_request(self, run, phase, index, revision):
        self._require_module_reuse(run)
        from .production_recording_reuse import recovery_receipt, verify_before_admission
        if recovery_receipt(run) is not None:
            with self.store.transaction() as db:
                verify_before_admission(self, db, run)
        from .production_terminal_module_retry import SCHEMA as TERMINAL_RETRY, verify as verify_terminal
        if any(r.get('schema') == TERMINAL_RETRY for r in run.get('module_retries', [])):
            with self.store.transaction() as db:
                verify_terminal(self, db, run)
        from .production_export_retry import verify as verify_export
        with self.store.transaction() as db:
            exported = verify_export(self, db, run)
        require(exported is None or phase == 'draft', 'production_run_export_retry_authoring_forbidden', 409)
        if phase == 'audio':
            return dict(expected_revision=revision)
        if phase == 'module':
            self._refresh_layer_manifests(run, index)
            if index:
                self._frozen_module_package(run, index - 1)
            return self._film_module_request(run, index, revision)
        for module_index in range(len(run['items'])):
            self._frozen_module_package(run, module_index)
        return self._film_render_request(run, revision, exported)

    @staticmethod
    def _batch_continuity(run):
        from agent_service.production_continuity import check_seams
        plan = (run.get('frozen') or {}).get('joint_plan') or {}
        scenes = (plan.get('scene_adaptation') or {}).get('scenes', [])
        ready = {item.get('scene_id') for item in run['items'] if item.get('module_version_id')}
        ordered = [(s.get('project_scene_id'), row) for s in scenes for row in s.get('shot_continuity', [])]
        reports = []
        for (before, left), (after, right) in zip(ordered, ordered[1:]):
            if before not in ready or after not in ready:
                reports.append(dict(from_shot=left['shot_id'], to_shot=right['shot_id'], status='pending'))
                continue
            try:
                reports.extend(check_seams([left, right]))
            except ServiceError:
                reports.append(dict(from_shot=left['shot_id'], to_shot=right['shot_id'], status='pending'))
        return reports

    @staticmethod
    def _scope_preview_blockers(run, authorized):
        blockers = []
        for index in authorized:
            if index not in run.get('shot_preview_indices', []):
                blockers.append(dict(scene_id=run['items'][index]['scene_id'], reason='shot_preview_missing'))
                continue
            item = run['items'][index]
            state = item.get('shot_preview')
            if not state:
                blockers.append(dict(scene_id=item['scene_id'], reason='shot_preview_missing'))
                continue
            if (state.get('staged_review') or {}).get('action') == 'refine_plan':
                blockers.append(dict(scene_id=item['scene_id'], reason='production_visual_replan_required'))
                continue
            revised = state.get('selected_version_id') != state.get('original_version_id')
            ready = state.get('revised_media_ready' if revised else 'preview_media_ready')
            if (not ready or state.get('status') != 'completed' or state.get('error')
                    or state.get('selected_version_id') != item.get('module_version_id')):
                decision = state.get('spatial_review') or {}
                blockers.append(dict(scene_id=item['scene_id'],
                    reason=state.get('error') or decision.get('status') or 'shot_preview_not_selected'))
        return blockers

    @staticmethod
    def _scope_batch_options(run):
        """Describe each possible next batch before the owner authorizes it."""
        scope = run.get('production_scope')
        if type(scope) is not dict or shot_scope.complete(scope, len(run['items'])):
            return []
        authorized = set(scope['authorized_indices'])
        remaining = [index for index in range(len(run['items'])) if index not in authorized]
        if not remaining:
            return []
        resources = {}
        for node in run.get('resource_plan', {}).get('nodes', []):
            if node.get('producer') == 'verified-recording':
                continue
            for scene_id in scene_ids(node):
                resources.setdefault(scene_id, []).append(node)
        frames = {}
        for item, segment in zip(run['items'], (run.get('production_timeline') or {}).get('segments', [])):
            frames[item['scene_id']] = segment['frame_count']
        if not frames:
            for row in (run.get('film') or {}).get('scenes', []):
                frames[row['scene_id']] = round((row['end_seconds'] - row['start_seconds']) * 24)
        def describe(mode, indices, prefix, value):
            nodes = [node for index in indices
                for node in resources.get(run['items'][index]['scene_id'], [])]
            segments = [index + 1 for index in indices]
            labels = ['、'.join(str(value) for value in segments),
                f'{len(indices)} 个镜头']
            if nodes:
                labels.append(f'{len(nodes)} 个预制任务')
                labels.append(f'{sum(node.get("local_timing", {}).get("frame_count", 0) for node in nodes)} 帧预制')
            return dict(mode=mode, value=value,
                indices=indices, segments=segments,
                label=f'{prefix}（' + ' · '.join(labels) + '）',
                module_count=len(indices),
                estimated_frames=sum(frames.get(run['items'][index]['scene_id'], 0) for index in indices),
                resource_jobs=len(nodes),
                resource_frames=sum(node.get('local_timing', {}).get('frame_count', 0) for node in nodes),
                resource_ids=sorted(node['id'] for node in nodes),
                dependencies=sorted({dependency for node in nodes
                    for dependency in node.get('dependencies', [])}))
        options = []
        for count in range(1, min(3, len(remaining)) + 1):
            indices = remaining[:count]
            options.append(describe('count', indices, f'再做 {count} 段', f'count:{count}'))
        max_authorized = max(authorized) if authorized else -1
        for through in range(max_authorized + 2, len(run['items']) + 1):
            indices = [index for index in remaining if index < through]
            if indices:
                options.append(describe('through', indices, f'做到第 {through} 段',
                    f'through:{through}'))
        options.append(describe('all', remaining, f'完成本章剩余 {len(remaining)} 段', 'all'))
        return options

    @staticmethod
    def _staged_cue_instruction(run, index):
        evidence = run['staged_narration']
        require(evidence['status'] == 'ready' and evidence['approved_sha256'] == digest(evidence['scenes']),
                'production_run_narration_evidence_changed', 409)
        row = evidence['scenes'][index]
        item = run['items'][index]
        require(row['scene_id'] == item['scene_id'] and row['audio_version_id'] == item['audio_version_id'],
                'production_run_narration_evidence_changed', 409)
        cues = [dict(shot_id=cue['shot_id'], cue_id=cue['id'], recording_seconds=cue['recording_start_seconds'],
                     film_seconds=cue['production_seconds']) for cue in row['cues']]
        return ('Use these confirmed narration cues to time the matching shot actions. '
                'recording_seconds is relative to the recording and film_seconds is relative to the film.\n'
                + packed(cues))

    @staticmethod
    def _animatic_instruction(run, index):
        handoffs = run.get('animatic_handoffs') or []
        if not handoffs:
            return ''
        scene_id = run['items'][index]['scene_id']
        adaptation = ((run.get('frozen') or {}).get('joint_plan') or {}).get('scene_adaptation') or {}
        mapping = next((row for row in adaptation.get('scenes', ())
            if row.get('project_scene_id') == scene_id), None)
        shot_ids = set(mapping.get('shot_ids', ())) if mapping else set()
        scenes = run['frozen'].get('scenes') or []
        scene = scenes[index] if index < len(scenes) else {}
        segment = (scene.get('joint_plan') or {}).get('segment_id') or scene_id
        selected = [row for row in handoffs if row.get('shot_id') in shot_ids
                    and row.get('segment_id', segment) == segment]
        for row in selected:
            audio = row.get('audio')
            if audio:
                require(audio['audio_sha256'] == run['items'][index].get('audio_sha256'),
                    'production_animatic_audio_changed', 409)
        if not selected:
            return ''
        rows = [dict(shot_id=row.get('shot_id'), selection_id=row.get('selection_id'),
            variant_id=row.get('variant_id'), problem=row.get('problem'),
            beats=[dict(beat_id=beat.get('beat_id'), start_frame=beat.get('start_frame'),
                end_frame=beat.get('end_frame'), description=beat.get('description'),
                pose_id=beat.get('pose_id'))
                for beat in (row.get('selected_beat_details') or ())],
            canvas=row.get('canvas'),
            holds=row.get('holds') or [],
            acceptance_conditions=row.get('acceptance_conditions'),
            review_ref=row.get('review_ref'), review_kind=row.get('review_kind'))
            for row in selected]
        block = ('Use these selected dynamic storyboard beats and acceptance conditions for the matching shot. '
                 'The animatic itself is unreviewed and cannot be used as a formal cross-shot source.\n'
                 + packed(rows))
        require(len(block) <= 6000, 'production_run_animatic_instruction_too_large', 413)
        return block

    @staticmethod
    def _reference_handoffs(run, references):
        adaptation = ((run.get('frozen') or {}).get('joint_plan') or {}).get(
            'scene_adaptation') or {}
        mapping = {row.get('project_scene_id'): set(row.get('shot_ids', ()))
            for row in adaptation.get('scenes', ())}
        by_shot = {}
        for row in references:
            target = row.get('target') or {}
            by_shot.setdefault((target.get('segment_id'), target.get('shot_id')), []).append(row)
        result = {}
        for item, scene in zip(run['items'], run['frozen']['scenes'], strict=True):
            selected = []
            segment = (scene.get('joint_plan') or {}).get('segment_id')
            for shot_id in sorted(mapping.get(item['scene_id'], set())):
                if segment:
                    selected.extend(by_shot.get((segment, shot_id), ()))
                else:
                    matching = [values for (_, key), values in by_shot.items() if key == shot_id]
                    if len(matching) == 1:
                        selected.extend(matching[0])
            selected.sort(key=lambda row: row.get('id') or '')
            require(len(selected) <= 16, 'production_run_reference_limit', 413)
            if selected:
                result[item['scene_id']] = [deepcopy(row) for row in selected]
        return result

    @staticmethod
    def _reference_instruction(run, index):
        references = (run.get('cross_shot_references') or {}).get(
            run['items'][index]['scene_id']) or []
        if not references:
            return ''
        rows = [{key: value for key, value in row.items() if key not in {'created_at', 'owner'}}
                for row in references]
        block = ('Use the reviewed references below. Respect their precise event mappings and '
                 'allowed changes. Never replay source audio.\n' + packed(rows))
        require(len(block) <= 6000, 'production_run_reference_instruction_too_large', 413)
        return block

    def reference_follow_up_plan(self, owner, project_id, follow_up):
        from agent_service.production_continuity import check_seams
        from .production_references import FOLLOW_UP_SCHEMA

        require(type(follow_up) is dict
            and follow_up.get('schema') == FOLLOW_UP_SCHEMA
            and follow_up.get('project_id') == project_id
            and type(follow_up.get('references')) is list
            and type(follow_up.get('seams')) is list,
            'production_reference_reopen_plan_invalid', 409)
        target_shots = {row.get('shot_id') for row in follow_up.get('targets') or ()
            if type(row) is dict}
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = db.execute('SELECT document FROM production_runs '
                'WHERE owner=? AND project_id=? ORDER BY rowid',
                (owner, project_id)).fetchall()
        runs = []
        for row in rows:
            run = json.loads(row['document'])
            adaptation = ((run.get('frozen') or {}).get('joint_plan') or {}).get(
                'scene_adaptation') or {}
            mapping = {scene.get('project_scene_id'): set(scene.get('shot_ids', ()))
                for scene in adaptation.get('scenes') or ()}
            states = {row['shot_id']: row for scene in adaptation.get('scenes', ())
                      for row in scene.get('shot_continuity', ())}
            storyboard = [dict(shot, **states.get(shot['shot_id'], {}))
                          for shot in adaptation.get('storyboard_shots', ())]
            linked = {row['reference_id'] for row in follow_up.get('references', ())}
            frozen = run.get('cross_shot_references') or {}
            affected_scenes = []
            for item in run.get('items') or []:
                used = {ref['target']['shot_id'] for ref in frozen.get(item['scene_id'], ())
                        if ref['id'] in linked}
                hits = sorted(mapping.get(item.get('scene_id'), set()) & target_shots & used)
                if hits:
                    affected_scenes.append(dict(scene_id=item['scene_id'],
                        shot_ids=hits, module_version_id=item.get('module_version_id'),
                        title=item.get('title')))
            if not affected_scenes:
                continue
            affected_shots = {shot for scene in affected_scenes
                for shot in scene['shot_ids']}
            references = [deepcopy(reference) for reference in
                follow_up.get('references') or ()
                if (reference.get('target') or {}).get('shot_id') in affected_shots]
            reference_seams = [deepcopy(seam) for seam in
                follow_up.get('seams') or ()
                if seam.get('shot_id') in affected_shots]
            continuity_seams = []
            if storyboard:
                continuity_seams = [seam for seam in check_seams(storyboard)
                    if seam.get('from_shot') in affected_shots
                    or seam.get('to_shot') in affected_shots]
            runs.append(dict(run_id=run['id'], status=run.get('status'),
                phase=run.get('phase'),
                reopen_allowed=run.get('status') not in ACTIVE
                    and not run.get('cancel_requested') and not run.get('draining'),
                affected_scenes=affected_scenes, references=references,
                reference_seams=reference_seams,
                continuity_seams=continuity_seams))
        return dict(schema=REFERENCE_REOPEN_SCHEMA,
            follow_up_id=follow_up.get('id'), project_id=project_id,
            source=deepcopy(follow_up.get('source')),
            current_input_sha256=follow_up.get('current_input_sha256'),
            new_input_sha256=follow_up.get('new_input_sha256'),
            follow_up_status=follow_up.get('status'), runs=runs,
            reopen_required=bool(runs),
            reopen_allowed=any(row['reopen_allowed'] for row in runs))

    def _refresh_layer_manifests(self, run, index):
        scene_id = run['items'][index]['scene_id']
        version_id = run['items'][index].get('module_version_id')
        manifests = run.get('layer_manifests')
        if self.layer_store is None or not version_id:
            if manifests:
                manifests.pop(scene_id, None)
            return
        graphs = self.layer_store.scene_graphs(run['owner'], run['project_id'],
            run['id'], scene_id, version_id)
        require(len(graphs) <= 32, 'production_run_layer_manifest_limit', 413)
        if graphs:
            run.setdefault('layer_manifests', {})[scene_id] = graphs
        elif manifests:
            manifests.pop(scene_id, None)

    @staticmethod
    def _layer_instruction(run, index):
        manifests = (run.get('layer_manifests') or {}).get(
            run['items'][index]['scene_id']) or []
        if not manifests:
            return ''
        rows = []
        for row in manifests:
            rows.append(dict(shot_id=row['scope']['shot_id'],
                revision_id=row.get('revision_id'), hidden_layer_ids=row.get('hidden_layer_ids', []),
                layers=row['layers'],
                layer_ids=[layer['layer_id'] for layer in row.get('layers', [])],
                layer_edges=row.get('layer_edges', []),
                resource_dependencies=row.get('resource_dependencies', []),
                missing_layer_dependencies=row.get('missing_layer_dependencies', [])))
        block = ('Use these layer manifests for the matching shots. Their geometry, '
                 'coordinate systems, anchors, occlusion, masks and dependencies are in '
                 'layer_manifests.\n' + packed(rows))
        require(len(block) <= 6000, 'production_run_layer_instruction_too_large', 413)
        return block

    @staticmethod
    def _film_module_request(run, index, revision):
        """Pure request bytes shared by admission and read-only recovery checks."""
        result = dict(expected_revision=revision, film=deepcopy(run['film']), film_sha256=run['film_sha256'],
            current_scene_index=index,
            predecessor_version_id=None if index == 0 else run['items'][index - 1]['module_version_id'],
            target=deepcopy(run['module_targets'][index]),
            instruction=('Use the current scene’s communication_objective in film_context to '
                'shape what the viewer should understand and what the frame must show.'
                if 'communication_objective' in run['film']['scenes'][index] else ''),
            configuration_sha256=run['film_creation_configuration']['configuration_sha256'])
        if run.get('production_timeline_sha256'):
            timeline = run.get('production_timeline')
            require(type(timeline) is dict
                and timeline.get('sha256') == run['production_timeline_sha256'],
                'production_run_timeline_changed', 409)
            result['production_timeline_sha256'] = run['production_timeline_sha256']
        if index and (placement := run['items'][index - 1].get('cut_placement')):
            result['predecessor_cut_placement'] = deepcopy(placement)
        if 'staged_narration' in run:
            result['instruction'] = '\n\n'.join(filter(None, (
                result['instruction'], ProductionRunStore._staged_cue_instruction(run, index))))
        from .production_layer_producers import planned_layers
        if team := run['items'][index].get('team_result'):
            result['instruction'] += '\nBase only: ' + team['base'] + '\n' + team['contacts'] + '\n' + team['notes']
        if (index in run.get('shot_preview_indices', ()) and run['items'][index].get('scene_id')
                and (program := planned_layers(run, run['items'][index]))):
            roles = [a['role'] + '/' + a.get('shape', a.get('engine', '')) for a in program]
            result['instruction'] += ('\nThese transparent actors are composited over the module in drawing order. '
                                      'Reserve their space and do not draw duplicates: ' + ', '.join(roles))
        animatic = ProductionRunStore._animatic_instruction(run, index)
        if animatic:
            result['instruction'] = '\n\n'.join(filter(None, (result['instruction'], animatic)))
        reference_instruction = ProductionRunStore._reference_instruction(run, index)
        if reference_instruction:
            result['instruction'] = '\n\n'.join(filter(None, (result['instruction'], reference_instruction)))
        layer_instruction = ProductionRunStore._layer_instruction(run, index)
        if layer_instruction:
            result['instruction'] = '\n\n'.join(filter(None, (result['instruction'], layer_instruction)))
        from .segment_storyboard_revision import event_instruction
        required_events = event_instruction(run, index)
        if required_events:
            result['instruction'] = '\n\n'.join(filter(None, (result['instruction'], required_events)))
        if run.get('rendering_route', {}).get('schema') == 'video.per-shot-rendering-route.v1':
            route = run['rendering_route']['scenes'][index]
            require(route['scene_id'] == run['items'][index]['scene_id'], 'spatial_rendering_choices_changed', 409)
            result['rendering_choices'] = deepcopy(route['choices'])
            result['rendering_qualities'] = deepcopy(route['qualities'])
        elif 'rendering_route' in run:
            result['rendering_intent']=deepcopy(run['rendering_route']['intent'])
            result['rendering_quality']=deepcopy(run['rendering_route']['quality'])
        if 'library_binding' in run:
            result['library_binding'] = deepcopy(run['library_binding'])
        if 'art_lock' in run and (not (run.get('character_candidate_id') or run.get('project_cast')) or 'direction' not in run
                                  or run['direction']['scenes'][index]['actor']):
            result['art_lock'] = deepcopy(run['art_lock'])
            if (index == 0 and run.get('production_scope', {}).get('mode') == 'trial'
                    and any(isinstance(m['interface'], dict)
                            and m['interface'].get('online_character') in ('canvas-rig.v1','canvas-author.v1')
                            for m in run['art_lock']['modules'].values())):
                result['require_online_character'] = True
        if 'direction' in run:
            from .film_direction import direction_for
            result['art_direction'] = direction_for(run, index)
            if run['direction']['scenes'][index]['actor']:
                result['require_online_character'] = True
            elif run.get('visual_cast') in ('auto', 'none'):
                result['instruction'] += ('\nThis frozen shot has no independent performing character. '
                    'Narration/dialogue is audio context, not an instruction to add a host, narrator avatar '
                    'or character performance. Follow the approved visible subjects, sets and props.')
        references = run.get('prepared_resource_references', {}).get(run['items'][index]['scene_id'], [])
        # New runs freeze the actual prose. Never retrofit historical request bytes.
        if (run.get('character_author_guidance') and result.get('require_online_character') is True
                and run.get('visual_cast') != 'none'
                and ('direction' not in run or run['direction']['scenes'][index]['actor'])):
            result['instruction'] = '\n\n'.join(filter(None, (
                result['instruction'], run['character_author_guidance'])))
        if references:
            result['resource_references'] = deepcopy(references)
        cross_shot = (run.get('cross_shot_references') or {}).get(run['items'][index]['scene_id'])
        if cross_shot:
            result['cross_shot_references'] = deepcopy(cross_shot)
        layer_manifests = (run.get('layer_manifests') or {}).get(run['items'][index]['scene_id'])
        if layer_manifests:
            result['layer_manifests'] = deepcopy(layer_manifests)
        from .creative_inheritance import instruction as inheritance_instruction
        # Leave room for the existing host-attached libraries and art guidance.
        inheritance = inheritance_instruction(run, index, available_chars=max(0, 12000 - len(result['instruction'])))
        if inheritance:
            result['instruction'] = '\n\n'.join(filter(None, (result['instruction'], inheritance)))
        if delivery := run.get('whole_film_delivery'):
            from .whole_film_delivery import append_notes, scene_notes
            # Reserve room for the mandatory correction text and up to 6k of preview evidence.
            limit = 1600 if run.get('creative_inheritance') and run.get('art_lock_sha256') else 8000
            result['instruction'] = append_notes(result['instruction'],
                scene_notes(delivery, run['items'][index]['scene_id']), limit)
        return result

    @staticmethod
    def _film_render_request(run, revision, exported=None):
        require(not run.get('character_upgrade') or run['character_upgrade']['status'] == 'reviewed',
                'character_continuity_review_required', 409)
        result = dict(expected_revision=revision, film=deepcopy(run['film']),
            film_sha256=run['film_sha256'],
            module_version_ids=[item['module_version_id'] for item in run['items']],
            module_targets=deepcopy(run['module_targets']),
            production_run_id=run['id'],
            timeout_seconds=ordinary_render_timeout(
                round(run['film']['total_seconds'] * 24),
                run['film_creation_configuration'].get('capture_policy')),
            configuration_sha256=run['film_creation_configuration']['configuration_sha256'])
        if run.get('production_timeline_sha256'):
            timeline = run.get('production_timeline')
            require(type(timeline) is dict
                and timeline.get('sha256') == run['production_timeline_sha256'],
                'production_run_timeline_changed', 409)
            result['production_timeline_sha256'] = run['production_timeline_sha256']
        if 'word_keywords' in run:
            result['word_keywords'] = deepcopy(run['word_keywords'])
        placements = [item['cut_placement'] for item in run['items']
            if 'cut_placement' in item]
        if placements:
            from .film_cut_placement import SCHEMA
            if placements[0]['schema'] == SCHEMA:
                result['final_cut_placement'] = deepcopy(placements[0])
            else:
                result['shot_cut_placements'] = deepcopy(placements)
        if 'source_runtime_admission_receipt' in run:
            result['source_runtime_admission_receipt'] = deepcopy(
                run['source_runtime_admission_receipt'])
        if exported is not None:
            result.update(timeout_seconds=exported['request']['timeout_seconds'],
                execution_mode=exported['request']['execution_mode'],
                configuration_sha256=exported['target_configuration']['sha256'],
                source_runtime_admission_receipt=deepcopy(
                    exported['runtime_admission_receipt']))
        return result

    def _start_narration_child(self, run, intent, request):
        override = ({'provider_speed': intent['provider_speed']} if 'provider_speed' in intent else {})
        self.store.start_audio(run['owner'], run['items'][intent['index']]['scene_id'],
                               request, intent['key'], **override)

    def _try_shot_cut(self, run, request):
        from .film_cut_placement import resolve_shot_cut
        from .hyperframes_film_project import module_identity

        film = self._film_service()
        creation = getattr(film, 'creation', film)
        try:
            with self.store.transaction() as db:
                receipt, version, package, module = resolve_shot_cut(creation, db, run,
                    source_run_id=run['reuse_staged_final_cut_from_run_id'], author_request=request)
        except ServiceError as error:
            if error.code not in {'film_final_cut_placement_invalid',
                                  'production_run_staged_recording_reuse_invalid', 'not_found'}:
                raise
            return False
        run['items'][request['current_scene_index']].update(status='completed', error=None, module_status='completed',
            module_version_id=version['id'], module_package_sha256=version['package_sha256'],
            module_input_sha256=package['input_sha256'], module_sha256=module_identity(module),
            module_engine=module['engine'], cut_placement=receipt)
        self._save(run)
        return True

    def _step_film(self, run, project, *, admit):
        """New runs author native modules and submit exactly one full project.

        The journal keeps only stable child references and request hashes; it
        never duplicates each large film request, package or render snapshot.
        """
        if self._audio_ready(run):
            self._freeze_film(run)
            require(run['film']['total_seconds'] <= run['film_creation_configuration']['max_seconds'],
                'production_run_film_too_long', 422)
            if self._wait_for_checkpoint(run, 'audio'):
                self._save(run)
                return
            if 'resource_plan_registration' in run:
                self._start_resource_clock(run)
                self._ensure_resource_plan(run)
                self.resource_stage.validate_timing(run)
                resources = self.resource_stage.advance(run, admit=admit)
                self._resource_progress(run, resources)
                if resources.get('image_pause'):
                    pause = resources['image_pause']
                    attempts = len(resources['nodes'][pause['node_id']]['attempts'])
                    if pause['retry'] == 'generation' and not can_generate(run, resources, pause['node_id']):
                        pause = dict(pause, retry='budget')
                    checksum = digest(dict(run_id=run['id'], pause=pause, attempts=attempts,
                                           previous=run.get('last_image_retry')))
                    remaining = max(0, resources['deadline_at'] - self.resource_stage.ledger.clock())
                    run.update(status='running', phase='resources',
                               image_pause=dict(pause, attempts=attempts, sha256=checksum,
                                                remaining_seconds=remaining))
                    self._save(run)
                    return
                if resources['status'] in {'blocked', 'cancelled', 'timed_out'}:
                    self._finish(run, 'failed', 'production_run_resource_' + resources['status'])
                    run['draining'] = not resources['stop_proven']
                    self._save(run)
                    return
                if resources['status'] != 'completed':
                    run['phase'] = 'resources'
                    self._save(run)
                    return
                if 'prepared_resource_references' not in run:
                    run['prepared_resource_references'] = self.resource_stage.module_references(run, resources)
                if self._wait_for_checkpoint(run, 'assets'):
                    run['phase'] = 'resources'
                    self._save(run)
                    return
                if 'image_manifest' in run and run.get('adopted_image_manifest_sha256') != run['image_manifest_sha256']:
                    require(run.get('workflow_mode') == 'automatic', 'generated_image_not_adopted', 409)
                    with self.store.transaction() as db:
                        current = self._read(db, run['id'], run['owner'])
                        require(not current['cancel_requested'] and current['status'] in ACTIVE
                                and self._matches(run, self.store._project(db, run['owner'], run['project_id']), db),
                                'production_run_inputs_changed', 409)
                        self._film_service().images.adopt(db, run, run['image_manifest_sha256'], 'automatic')
                        self._write(db, run)
            run['phase'] = 'module'
            scope = run.get('production_scope')
            authorized = list(range(len(run['items']))) if scope is None else list(scope['authorized_indices'])
            authorized_ready = all(run['items'][index]['module_version_id'] for index in authorized)
            all_modules_ready = all(item['module_version_id'] for item in run['items'])
            if all_modules_ready and self._wait_for_checkpoint(run, 'shots'):
                self._save(run)
                return
            if admit and self.shot_previews is not None and self.shot_previews.advance(self, run, project):
                run['phase'] = 'shot_preview'
                run['status'] = 'running'
                pipeline.advance(self, run, project['revision'])
                self._save(run)
                return
            if admit:
                from .production_creative_revision import POLICY_REVISION
                blocked = next((item.get('shot_preview') for item in run['items']
                    if item.get('shot_preview', {}).get('creative_revision_policy') == POLICY_REVISION
                    and item['shot_preview'].get('status') == 'needs_input'
                    and item['shot_preview'].get('selected_version_id') is None), None)
                if blocked:
                    self._finish(run, 'failed', blocked.get('error') or 'creative_revision_required_unresolved')
                    run['phase'] = 'shot_preview'
                    self._save(run)
                    return
            if admit:
                from .production_layer_producers import planned_layers
                for idx in authorized:
                    item = run['items'][idx]
                    preview = item.get('shot_preview') or {}
                    if (item.get('module_version_id') and not item.get('layers_disabled')
                            and not item.get('overlay') and planned_layers(run, item)
                            and preview.get('status') in CHILD_TERMINAL):
                        self._finish(run, 'failed', preview.get('error') or 'production_layer_overlay_missing')
                        run['phase'] = 'shot_preview'
                        self._save(run)
                        return
            if admit and (run.get('staged_review') or {}).get('infeasible'):
                self._finish(run, 'failed', 'production_staged_rendering_selection_infeasible')
                run['phase'] = 'shot_preview'
                self._save(run)
                return
            if admit:
                for scene, item in zip(run['frozen']['scenes'], run['items']):
                    if not scene.get('spatial_review') or not item['module_version_id']:
                        continue
                    state = item.get('shot_preview', {})
                    decision = state.get('spatial_review', {})
                    if (decision.get('status') == 'passed' and item['module_version_id']
                            == state.get('selected_version_id') == decision.get('version_id')):
                        continue
                    self._finish(run, 'failed', 'production_shot_spatial_review_required')
                    run['phase'] = 'shot_preview'
                    self._save(run)
                    return
            if (scope and scope.get('requires_selection') and not run.get('character_upgrade') and authorized_ready
                    and (not shot_scope.complete(scope, len(run['items'])) or any(
                        scope['adopted'].get(item['scene_id'], {}).get('module_version_id')
                        != item['module_version_id'] for item in run['items']))):
                blockers = self._scope_preview_blockers(run, authorized)
                waiting = shot_scope.awaiting(scope, blockers, now=time.time())
                waiting['candidate_versions'] = {item['scene_id']: item['module_version_id']
                    for item in run['items'] if item.get('module_version_id')}
                run['production_scope'] = waiting
                run['phase'] = 'module'
                run['status'] = 'running'
                self._save(run)
                return
            if all_modules_ready:
                from .canvas_continuity import wait_for_review
                if wait_for_review(run):
                    self._save(run)
                    return
                if self._wait_for_checkpoint(run, 'preview'):
                    run['phase'] = 'shot_preview'
                    self._save(run)
                    return
                run['phase'] = 'draft'
        else:
            run['phase'] = 'audio'
        if not admit:
            self._save(run)
            return
        phase = run['phase']
        version_field = 'audio_version_id' if phase == 'audio' else 'module_version_id'
        scope = run.get('production_scope')
        allowed = (range(len(run['items'])) if scope is None else scope['authorized_indices'])
        index = next((i for i in allowed if not run['items'][i][version_field]), None)
        if phase == 'draft':
            index = None
        name = phase + (':' + str(index) if index is not None else '')
        intent = run['intents'].get(name)
        revision = project['revision'] if intent is None or intent['request'] is None else intent['request']['expected_revision']
        if (phase == 'module' and run.get('layer_team_budget') and not intent
                and 'team_result' not in run['items'][index]):
            from .production_layer_team import author
            run['items'][index]['team_result'] = author(self.store, run, index,
                getattr(self._film_service(), 'art_repository', None))
            self._save(run)
            return
        if phase == 'module' and run.get('creative_inheritance'):
            from .creative_inheritance import freeze as freeze_inheritance
            with self.store.transaction() as db:
                freeze_inheritance(db, run, index)
        request = self._film_child_request(run, phase, index, revision)
        if phase == 'module' and not intent and run.get('shot_lookahead'):
            if pipeline.promote(self, run, index, request):
                self._save(run)
                return
            intent = run['intents'].get(name)
        if phase == 'module' and run.get('cancelled_preview_retries'):
            from .recorded_preparation_retry import verify_replacement
            with self.store.transaction() as db:
                verify_replacement(db, run, index, request)
        if (phase == 'module' and intent is None
                and 'reuse_staged_final_cut_from_run_id' in run):
            self._require_film_configuration(run)
            if self._try_shot_cut(run, request):
                return
        if intent and 'previous_content_sha256' in intent:
            require(intent['previous_content_sha256'] == digest(
                {key: value for key, value in request.items() if key != 'expected_revision'}),
                'production_run_module_retry_inputs_changed', 409)
        request_sha256 = digest(dict(request=request, provider_speed=intent['provider_speed'])
                                if intent and 'provider_speed' in intent else request)
        if intent is None:
            intent = dict(phase=phase, index=index, key='production-run:' + run['id'] + ':' + name,
                request=None, active=False)
            run['intents'][name] = intent
        if intent['request'] is None:
            intent.update(request=dict(expected_revision=revision), request_sha256=request_sha256)
        require(intent['request_sha256'] == request_sha256, 'production_run_film_request_changed', 409)
        child = self._lookup(run, intent)
        if child is not None:
            self._sync(run, intent, child)
            self._save(run)
            return
        self._require_film_configuration(run)
        run.update(status='running', error=None)
        self._save(run)  # Intent is durable before any local child admission.
        if phase == 'audio':
            self._start_narration_child(run, intent, request)
        elif phase == 'module':
            self._film_service().start_module(run['owner'], run['project_id'], run['items'][index]['scene_id'],
                request, intent['key'])
        else:
            self._film_service().start_render(run['owner'], run['project_id'], request, intent['key'])
        child = self._lookup(run, intent)
        require(child is not None, 'production_run_child_not_visible', 503)
        self._sync(run, intent, child)
        self._save(run)

    def _start_resource_clock(self, run):
        registration = run['resource_plan_registration']
        if (run.get('workflow_mode') != 'manual' or registration['status'] != 'pending'
                or registration.get('workflow_clock_started')):
            return
        # The human may confirm recordings long after the run was created.
        # Persist the new deadline before registering the first ledger intent.
        plan = run['resource_plan']
        plan['deadline_at'] = time.time() + _resource_seconds(plan, run.get('image_budget'))
        registration.update(request_sha256=digest(plan), workflow_clock_started=True)
        self._save(run)

    def _ensure_resource_plan(self, run):
        self.resource_stage.ensure(run)
        # Persist successful registration before any producer can claim work.
        # Missing registered ledgers fail closed, rather than rebuilding tasks.
        self._save(run)

    @staticmethod
    def _resource_progress(run, view):
        run['resource_progress'] = dict(status=view['status'], stop_proven=view['stop_proven'],
            usage=deepcopy(view['usage']), budget=deepcopy(view['budget']),
            nodes=[dict(id=node_id, kind=row['definition']['kind'], producer=row['definition']['producer'],
                status=row['status'], stop_proven=row['stop_proven'], error=row['error'],
                resource_version_id=(row['output'] or {}).get('resource_version_id'))
                for node_id, row in view['nodes'].items()])

    def tick(self):
        with self.store.lock:
            with self.store.transaction() as db:
                runs = [json.loads(row[0]) for row in db.execute('SELECT document FROM production_runs ORDER BY rowid')]
            for run in runs:
                if run['status'] not in ACTIVE and not run.get('draining'):
                    self._recover_sequence_registration(run)
                    continue
                try:
                    self._step(run)
                except ServiceError as error:
                    self._finish(run, 'failed', error.code, stop_all=True)
                    if error.code == 'production_resource_ledger_missing':
                        run['blocked_reason'] = error.code
                    self._save(run)
                except Exception:
                    # The local child may have committed: recover by stable key
                    # on the next tick rather than constructing another intent.
                    run['error'] = 'production_run_reconciliation_interrupted'
                    self._save(run)
                self._recover_sequence_registration(run)

    def _recover_sequence_registration(self, run):
        """Recover only explicit pending metadata; never replay creation work."""
        if (self.sequence_store is None or not (self._uses_film(run) or self._uses_scene_space(run)) or run['status'] != 'completed'
                or 'sequence_registration' not in run
                or run['sequence_registration']['status'] == 'registered'):
            return
        try:
            with self.store.transaction() as db:
                self.store._project(db, run['owner'], run['project_id'])
            self._register_sequence(run, seen={run['id']})
        except ServiceError as error:
            self._registration_error(run, error.code, blocked=True)
        except (OSError, sqlite3.Error):
            self._registration_error(run, 'production_run_sequence_unavailable', blocked=True)
        except Exception:
            # The ledger may already have committed. Its exact source lookup
            # precedes any repeat write after restart; never refund or reset.
            self._registration_error(run, 'production_run_sequence_registration_interrupted', blocked=False)
