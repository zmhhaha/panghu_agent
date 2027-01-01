"""Project joint_plan candidates; explicit adoption changes content atomically.

Agent jobs never select media or a voice. Input bindings describe actual content
and speech settings, rather than project revision counters or unrelated jobs.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import OrderedDict
from copy import deepcopy
from math import ceil, floor
from threading import Lock
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from agent_service.evaluation_skills import receipt as evaluation_skill_receipt
from agent_service.profiles.video_joint_plan_mixed import JOINT_PLAN_TIMEOUT_PROFILE_REVISION
from agent_service.profiles.video_joint_plan_mixed_contract import PLAN_CONTENT_FIELDS, validate_refinement_request
from agent_service.profiles.video_explanation_contract import INPUT_MAX_BYTES
from .mixed_rendering import (
    validate_joint_plan_input, validate_joint_plan_result, planning_method_task,
)
from .audio_store import speech_options
from .explanation_store import scene_visual_binding, visual_generation_description
from .narrative_production import attach_whole_script_references, narrative_attribution_sources
from agent_service.video_shot_objective import validate_communication_objective
from .animation_runtime_capabilities import validate_runtime_capabilities
from .agent import _finite_number, _sha, _uuid
from .spatial_rendering_route import planning_admission
from .hyperframes_film_limits import FPS, MAX_SECONDS, SILENT_MAX_SECONDS
from . import candidate_recording, joint_plan_editorial_stages as reviews, production_timeline, visual_planning
from . import whole_film_direction
from .staged_plan_facts import (
    build_staged_fact_review, confirm_staged_facts, staged_facts_confirmed, validate_staged_fact_locks,
)
from .staged_plan_reuse import rebuild_creative_prefix
from .staged_silent_candidate import (
    INPUT_SCHEMA as SILENT_INPUT_SCHEMA, VIEW_SCHEMA as SILENT_VIEW_SCHEMA, SKIPPED_NARRATION,
    make_silent_candidate, plan_silent_resources, silent_candidate_view, validate_silent_candidate,
)


ACTIVE = frozenset({'queued', 'submitting', 'running', 'cancelling'})
TERMINAL = frozenset({'completed', 'failed', 'needs_input', 'cancelled', 'timed_out'})
# One workbench operation spans multiple independent Agent jobs and review
# checkpoints. Individual job limits still come from their execution profiles.
JOINT_PLAN_BUDGET_SECONDS = 60 * 60
PREVIOUS_PLAN_BUDGETS = (600, 1800)
MAX_PROJECT_CANDIDATES = 64
MAX_PROJECT_OPERATIONS = 256
MAX_PROJECT_JSON_BYTES = 32 * 1024 * 1024
MAX_TOTAL_JSON_BYTES = 128 * 1024 * 1024
# Reserve the complete bounded result and coordinator metadata before admission.
# These limits measure stored JSON, not SQLite/WAL disk usage.
OUTPUT_RESERVE_BYTES = 1024 * 1024 + 16384
SKILL_OUTPUT_RESERVE_BYTES = OUTPUT_RESERVE_BYTES + 2 * 1024 * 1024
STAGED_CREATIVE_RESERVE_BYTES = 1024 * 1024 + 16384
INDEPENDENT_CREATIVE_JOB_LIMIT = 4
RENDERING_CAPABILITIES_CACHE_SECONDS = 15
RENDERING_CAPABILITIES_CACHE_SIZE = 64
PLANNING_WIKISKILL_GUIDANCE = (
    'WikiSkill 选用。以用户的明确要求和原稿保留条件为准。核对技法的适用条件、失效边界、代价和案例的证据范围。'
    '条件满足且有相应证据时采用，需要调整时写明改法和待验证点，关键条件不符时跳过。'
    '原片观察或抽帧只支持记载的范围。超出该范围的用法需在本片验证。'
)
PLANNING_CONTINUITY_GUIDANCE = (
    '制作参考。实际对象、数量和动作足以说明关系时，'
    '在主场景内完成推导。独立算例用于说明主场景仍难讲清的关系，或满足用户明确的要求。'
    '为例子写清它新增的理解，并尽量保留主问题的参照。'
    '在画面描述或视觉步骤中写明跨镜承接的源段编号、主体、路径、方向和动作进度。'
    '回到较早的场景时，标出原镜号和可复用的布置、地标与光向。需要改变时间、视角或尺度时，'
    '写明变化及帮助观众重新定位的线索。'
)


def _require(value, code='invalid_joint_plan_request', status=422):
    if not value:
        raise ServiceError(code, status)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _size(value):
    return len(_json(value).encode('utf-8'))


def stage_dispatch_id(op):
    staged = op.get('staged', {})
    if staged.get('phase') == 'technical':
        # The first technical submit used the candidate ID. Retries have their
        # own dispatch ID, independent of the last creative step's receipt.
        return staged.get('technical_dispatch_id', op['id'])
    return staged.get('independent', {}).get('dispatch_id')


def stage_route(op, stage):
    """Resolve only the current dispatch. The original routes are part of the signed input."""
    staged = op['staged']
    if stage == 'technical' and op.get('technical_retry_history') and staged.get('technical_dispatch_id'):
        retry = op['technical_retry_history'][-1]
        if retry.get('next_dispatch_id') == staged['technical_dispatch_id']:
            _require(retry['technical_input_sha256'] == staged['technical_input_sha256'],
                     'joint_plan_staged_input_changed', 409)
            return retry['next_route']
    return staged['binding']['agent_routes'][stage]


def _read_package_sha256s(evidence):
    return {event['receipt']['package_sha256'] for event in evidence.get('events', ())
            if event['tool_name'] == 'skill_read' and event['receipt']['path'] == 'SKILL.md'}


def _read_skill_references(version, segment_id):
    """Find exact published files read by the planner for suggested shot use."""
    binding = version.get('library_binding') or {}
    if not binding.get('use_wikiskill', True) or not binding.get('release_id'):
        return []
    package_ids = {row['package_sha256'] for row in version.get('silent_skill_decisions', version['result'].get('skill_decisions', []))
                   if row['action'] in {'apply', 'adapt'} and segment_id in row['segment_ids']}
    evidence = version.get('skill_tool_evidence') or {}
    references = {}
    for event in evidence.get('events', []):
        if event['tool_name'] != 'skill_read':
            continue
        receipt = event['receipt']
        package, path = receipt['package_sha256'], receipt['path']
        if package in package_ids and path.startswith('references/'):
            references[(package, path)] = dict(package_sha256=package, path=path)
    return list(references.values())[:4]


class JointPlanStore:
    def __init__(self, store, *, runtime_capabilities=None, skill_adapter=None, rendering_foundation=False,
                 narrative_attribution=False, staged_enabled=False, staged_sound_references=None,
                 staged_independent_enabled=False, staged_silent_enabled=False,
                 recording_first_enabled=False, recording_speech=None, recording_aligner=None):
        self.store = store
        self.skill_adapter = skill_adapter
        _require(type(rendering_foundation) is bool)
        self.rendering_foundation = rendering_foundation
        self.narrative_attribution = narrative_attribution
        _require(type(staged_enabled) is bool)
        self.staged_enabled = staged_enabled
        _require(type(staged_independent_enabled) is bool and (staged_enabled or not staged_independent_enabled))
        self.staged_independent_enabled = staged_independent_enabled
        _require(type(staged_silent_enabled) is bool and (staged_independent_enabled or not staged_silent_enabled))
        self.staged_silent_enabled = staged_silent_enabled
        self.recording_first_enabled = recording_first_enabled
        self.recording_speech = recording_speech
        self.recording_aligner = recording_aligner
        self.staged_sound_references = staged_sound_references
        self.rendering_capabilities = None
        self.resource_producer_catalog = None
        self._rendering_capabilities_cache = OrderedDict()
        self._rendering_capabilities_lock = Lock()
        self.allowed_engines = (['html-svg'] if runtime_capabilities is None else
                                validate_runtime_capabilities(runtime_capabilities)['allowed_engines'])
        with store.transaction() as db:
            candidate_recording.init_schema(db)
            db.executescript('''
                CREATE TABLE IF NOT EXISTS joint_plan_operations (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    idem TEXT NOT NULL, request_hash TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE(owner, idem));
                CREATE TABLE IF NOT EXISTS joint_plan_versions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    operation_id TEXT NOT NULL UNIQUE, document TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS joint_plan_heads (
                    owner TEXT NOT NULL, project_id TEXT NOT NULL, version_id TEXT NOT NULL,
                    applied_binding_sha256 TEXT NOT NULL, PRIMARY KEY(owner, project_id));
                CREATE INDEX IF NOT EXISTS joint_plan_operations_project ON joint_plan_operations(project_id);
                CREATE INDEX IF NOT EXISTS joint_plan_versions_project ON joint_plan_versions(project_id);
                CREATE TABLE IF NOT EXISTS joint_plan_execution_archive (
                    operation_id TEXT PRIMARY KEY, document TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS joint_plan_adoptions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    version_id TEXT NOT NULL, document TEXT NOT NULL);
            ''')
        with store.transaction() as db:
            self._remove_retired_script_mode(db)

    def _remove_retired_script_mode(self, db):
        rows = db.execute("SELECT id FROM joint_plan_operations "
                          "WHERE json_type(document, '$.document.preserve_script') IS NOT NULL").fetchall()
        for row in rows:
            original = db.execute('SELECT document FROM joint_plan_operations WHERE id=?',
                                  (row['id'],)).fetchone()['document']
            operation = json.loads(original)
            document = operation['document']
            if operation['status'] in ACTIVE:
                # Once a remote submit is possible, its exact input is needed to drain on the old runtime.
                _require(not (operation.get('submit_attempted') or operation.get('job_id')
                              or operation.get('version_id')),
                         'joint_plan_legacy_execution_active', 409)
                document.pop('preserve_script')
                document.pop('skill_catalog', None)
                document['method_delivery'] = None
                operation.update(input_ref=None, method_prepared=False,
                                 planning_consumer_id='video-joint-plan:' + operation['id'] + ':topic-reference',
                                 input_sha256=digest(validate_joint_plan_input(document)))
            else:
                db.execute('INSERT INTO joint_plan_execution_archive VALUES (?, ?)',
                           (operation['id'], original))
                document.pop('preserve_script')
                resource_input = (operation.get('resource_planning') or {}).get('document')
                if resource_input is not None:
                    resource_input['joint_input'].pop('preserve_script', None)
            self._write_op(db, operation)

    def _content(self, project):
        return dict(project=dict(title=project['title'], script=project['script'], style=project.get('style', ''),
                    voice=self.store._project_speech_provider(project)['voice']),
            scenes=[dict(scene_id=scene['id'], **{key: scene[key] for key in
                ('title', 'narration', 'duration_seconds', 'format')},
                visual_description=visual_generation_description(scene),
                speech=speech_options(**{key: scene.get('speech_settings', {}).get(key, default)
                    for key, default in [('speed', 1.0), ('pronunciation', {})]}))
                for scene in project['scenes']])

    def _binding(self, project):
        content = dict(schema='video-joint-plan-content-binding.v1',
                       allowed_engines=self.allowed_engines, **self._content(project))
        if 'workflow_brief_generation' in project:
            # Restoring old wording still starts a new production cycle.
            content['workflow_brief_generation'] = project['workflow_brief_generation']
        for key in ('workflow_brief_locked_facts', 'workflow_brief_duration_range_seconds',
                'workflow_brief_duration_mode', 'workflow_brief_audio_mode', 'workflow_brief_visual_cast'):
            if key in project:
                content[key] = project[key]
        return digest(content)

    @staticmethod
    def _usage(db, project_id=None):
        clause, args = (' WHERE project_id=?', (project_id,)) if project_id is not None else ('', ())
        op = db.execute('SELECT COALESCE(SUM(length(CAST(document AS BLOB))),0), '
            "COALESCE(SUM(CASE WHEN json_extract(document,'$.status') IN "
            "('queued','submitting','running','cancelling') THEN COALESCE("
            "json_extract(document,'$.output_reserve_bytes')," + str(OUTPUT_RESERVE_BYTES) + ") ELSE 0 END),0) "
            'FROM joint_plan_operations' + clause, args).fetchone()
        versions = db.execute('SELECT COALESCE(SUM(length(CAST(document AS BLOB))),0) '
                              'FROM joint_plan_versions' + clause, args).fetchone()[0]
        adoptions = db.execute('SELECT COALESCE(SUM(length(CAST(document AS BLOB))),0) '
                              'FROM joint_plan_adoptions' + clause, args).fetchone()[0]
        archives = db.execute('SELECT COALESCE(SUM(length(CAST(archive.document AS BLOB))),0) '
                              'FROM joint_plan_execution_archive archive JOIN joint_plan_operations op '
                              'ON op.id=archive.operation_id' + clause, args).fetchone()[0]
        return op[0] + versions + adoptions + archives + op[1]

    def _capacity(self, db, project_id, *, extra_bytes=0, active_delta=0, reserve_bytes=OUTPUT_RESERVE_BYTES):
        extra = extra_bytes + active_delta * reserve_bytes
        _require(self._usage(db, project_id) + extra <= MAX_PROJECT_JSON_BYTES
                 and self._usage(db) + extra <= MAX_TOTAL_JSON_BYTES, 'joint_plan_storage_limit', 413)

    @staticmethod
    def _public(op):
        value = {key: op.get(key) for key in ('id', 'kind', 'status', 'error', 'job_id', 'version_id', 'created_at', 'library_binding')}
        if 'retry_started_at' in op:
            value['retry_started_at'] = op['retry_started_at']
        if 'refinement' in op:
            value['refinement'] = op['refinement']
        if 'staged_revision' in op:
            value['staged_revision'] = op['staged_revision']
        if 'whole_script_references' in op:
            value['whole_script_references'] = op['whole_script_references']
        if 'editorial_review' in op:
            value['editorial_review'] = {key: op['editorial_review'].get(key)
                for key in ('status', 'error', 'job_id', 'review_kind') if key in op['editorial_review']}
        if 'script_review' in op:
            value['script_review'] = deepcopy(op['script_review'])
        if 'staged' in op:
            value['staged'] = JointPlanStore._public_staged(op['staged'], operation=op)
        return value

    @staticmethod
    def _pending_narration_check(staged):
        independent = staged.get('independent', {})
        if staged.get('phase') != 'creative' or independent.get('current_step') != 'narration':
            return None
        record = independent.get('steps', {}).get('narration', {})
        if record.get('status') != 'validated':
            return None
        return candidate_recording.narration_preflight(staged.get('recording_first'), record['stage']['result'])

    @staticmethod
    def _waiting_for_narration(op, check):
        staged = op.get('staged', {})
        independent = staged.get('independent', {})
        return bool(check
            and independent.get('manual') and independent.get('awaiting_step') == 'narration'
            and staged['recording_first']['status'] == 'writing'
            and not op.get('cancel_requested') and not op.get('editorial_review') and not op.get('version_id')
            and (op['status'] == 'running' or op['status'] == 'timed_out'
                 and op.get('error') == 'joint_plan_creative_review_expired'))

    @staticmethod
    def _can_repair_narration(op, check):
        return JointPlanStore._waiting_for_narration(op, check) and check['status'] == 'blocked'

    @staticmethod
    def _reviewed_narration_pending(op, check):
        return (JointPlanStore._waiting_for_narration(op, check) and check['status'] == 'ready'
                and op.get('script_review', {}).get('status') == 'approved')

    @staticmethod
    def _can_resume_narration(op, check):
        # A change to the worker limit can make an already-reviewed draft
        # recordable. Only an explicit decision may resume a timed-out review.
        return (JointPlanStore._reviewed_narration_pending(op, check)
                and (op['status'] == 'timed_out' or time.time() >= op['deadline_at']))

    @staticmethod
    def _can_revise_reviewed_narration(op, check):
        # Allow the first manual narration edit even when a script edit
        # already consumed the shared revision slot. Keep one job for the board.
        if not JointPlanStore._reviewed_narration_pending(op, check) or op.get('narration_revision'):
            return False
        jobs = op['staged']['independent']['jobs']
        limit = JointPlanStore._creative_limit(op)
        return jobs + 2 <= limit or (jobs + 1 == limit and not op.get('script_review_history'))

    @staticmethod
    def _manual_recording_review(op):
        staged = op.get('staged', {})
        independent = staged.get('independent', {})
        state = staged.get('recording_first', {})
        steps = independent.get('steps', {})
        return (staged.get('phase') == 'creative' and independent.get('manual')
                and independent.get('current_step') == 'narration'
                and independent.get('awaiting_step') == 'recording_first'
                and all(steps.get(step, {}).get('status') == 'confirmed' for step in ('script', 'narration'))
                and state.get('narration_sha256') == digest(steps['narration']['stage']['result'])
                and state.get('status') in ('ready', 'awaiting_confirmation', 'duration_exceeded',
                                            'failed', 'alignment_required')
                and not staged.get('recording_timeline') and not op.get('cancel_requested')
                and not op.get('version_id') and not op.get('editorial_review') and not op.get('job_id')
                and (op['status'] == 'running' or op['status'] == 'timed_out'
                     and op.get('error') == 'joint_plan_creative_review_expired'))

    @staticmethod
    def _public_staged(staged, *, operation=None):
        value = {key: staged[key] for key in ('phase', 'creative_job_id', 'creative_input_sha256',
            'creative_result_sha256', 'technical_input_sha256', 'technical_result_sha256', 'technical_job_id',
            'technical_binding') if key in staged}
        direction = whole_film_direction.enabled(staged)
        if direction:
            value['whole_film_direction'] = dict(schema=whole_film_direction.SCHEMA)
        if 'recording_first' in staged:
            value['recording_first'] = candidate_recording.public(staged['recording_first'],
                operation_id=operation['id'] if operation else None, direction=direction)
        independent = staged.get('independent')
        if independent is not None:
            value['mode'] = 'independent'
            if operation is not None:
                from agent_service.profiles.video_joint_plan_staged_contract import CREATIVE_STAGES
                steps = []
                for step in CREATIVE_STAGES:
                    record = independent['steps'].get(step)
                    if record:
                        result = record['stage'].get('result')
                        if result is None:
                            result = staged['creative_result']['stages'][CREATIVE_STAGES.index(step)]['result']
                        entry = dict(step=step, status=record['status'], job_id=record['job_id'],
                            result=result, output_sha256=record['stage']['output_sha256'])
                        if 'reuse' in record:
                            entry['reuse'] = record['reuse']
                        steps.append(entry)
                    elif (step == independent['current_step'] and staged['phase'] == 'creative'
                          and independent.get('awaiting_step') != 'visual_planning'):
                        # An unfinished step can still be in the local queue or waiting
                        # for admission. Only the dispatcher knows its actual state.
                        steps.append(dict(step=step, status=operation['status'], job_id=operation['job_id']))
                value['creative_steps'] = steps
                if JointPlanStore._manual_recording_review(operation):
                    if operation['status'] == 'timed_out':
                        value['recording_resume_available'] = True
                    if staged['recording_first']['status'] in ('awaiting_confirmation', 'duration_exceeded'):
                        value['recorded_revision_available'] = not operation.get('recorded_revision')
                for entry in steps:
                    if entry['step'] == 'narration' and entry.get('result'):
                        mentions = candidate_recording.duration_mentions(entry['result'])
                        if mentions:
                            value['narration_duration_mentions'] = mentions
                check = JointPlanStore._pending_narration_check(staged)
                if check:
                    value['narration_preflight'] = check
                    if JointPlanStore._can_repair_narration(operation, check):
                        value.update(narration_repair_available=True, awaiting_step='narration')
                    elif JointPlanStore._can_resume_narration(operation, check):
                        value.update(narration_resume_available=True, awaiting_step='narration')
                    if JointPlanStore._reviewed_narration_pending(operation, check):
                        value['narration_revision_available'] = JointPlanStore._can_revise_reviewed_narration(
                            operation, check)
                if (independent.get('awaiting_step') in (*CREATIVE_STAGES, 'visual_planning')
                        and operation['status'] in ACTIVE):
                    value['awaiting_step'] = independent['awaiting_step']
        if 'creative_partial' in staged:
            partial = staged['creative_partial']
            result = partial['result']
            value['creative_partial'] = dict(blocked_step=result['blocked_step'], reason=result['reason'],
                completed_steps=[row['step'] for row in result['stages']],
                result_sha256=partial['result_sha256'], receipt=partial['receipt'])
        return value

    @staticmethod
    def _op(db, operation_id, owner=None):
        row = db.execute('SELECT owner,document FROM joint_plan_operations WHERE id=?', (operation_id,)).fetchone()
        if row is None or owner is not None and row['owner'] != owner:
            raise ServiceError('not_found', 404)
        return json.loads(row['document'])

    @staticmethod
    def _write_op(db, op):
        db.execute('UPDATE joint_plan_operations SET document=? WHERE id=?', (_json(op), op['id']))

    @staticmethod
    def _head(db, owner, project_id):
        row = db.execute('SELECT version_id,applied_binding_sha256 FROM joint_plan_heads '
                         'WHERE owner=? AND project_id=?', (owner, project_id)).fetchone()
        return dict(row) if row else dict(version_id=None, applied_binding_sha256=None)

    @staticmethod
    def _version(db, owner, version_id):
        _require(type(version_id) is str and 1 <= len(version_id) <= 100)
        row = db.execute('SELECT v.document FROM joint_plan_versions v JOIN projects p ON p.id=v.project_id '
                         'WHERE v.id=? AND v.owner=? AND p.owner=?', (version_id, owner, owner)).fetchone()
        if row is None:
            raise ServiceError('not_found', 404)
        return json.loads(row['document'])

    @staticmethod
    def _stale(version, binding, head):
        # The adopted plan writes new content itself. Bind its head to that exact
        # result, so adoption does not immediately mark its own head as stale.
        expected = (head['applied_binding_sha256'] if version['id'] == head['version_id']
                    else version['input_binding_sha256'])
        return expected != binding

    def _refinement_base(self, db, owner, project, version_id):
        version = self._version(db, owner, version_id)
        _require(version['project_id'] == project['id'], 'not_found', 404)
        _require(version['result'].get('schema_version') != SILENT_VIEW_SCHEMA,
                 'joint_plan_silent_refinement_unsupported', 409)
        head = self._head(db, owner, project['id'])
        _require(not self._stale(version, self._binding(project), head), 'joint_plan_stale', 409)
        operation = self._op(db, version.get('source_operation_id', version['operation_id']), owner)
        return version, operation

    def _rendering_capabilities(self, owner, project_id, *, cached=False):
        if self.rendering_capabilities is None:
            return None
        self.store.project(owner, project_id)
        if not cached:
            return self.rendering_capabilities(owner, project_id)
        key = (owner, project_id)
        with self._rendering_capabilities_lock:
            entry = self._rendering_capabilities_cache.pop(key, None)
            if entry is not None and time.monotonic() < entry[0]:
                self._rendering_capabilities_cache[key] = entry
                return deepcopy(entry[1])
        capabilities = self.rendering_capabilities(owner, project_id)
        with self._rendering_capabilities_lock:
            expires = time.monotonic() + RENDERING_CAPABILITIES_CACHE_SECONDS
            self._rendering_capabilities_cache[key] = (expires, deepcopy(capabilities))
            self._rendering_capabilities_cache.move_to_end(key)
            if len(self._rendering_capabilities_cache) > RENDERING_CAPABILITIES_CACHE_SIZE:
                self._rendering_capabilities_cache.popitem(last=False)
        return capabilities

    @staticmethod
    def _rendering_admission(version, capabilities):
        schema = version['result'].get('schema_version')
        silent = schema == SILENT_VIEW_SCHEMA
        if silent and capabilities is None:
            return dict(compatible=False, error='joint_plan_silent_rendering_unavailable',
                        missing_features=[], compatible_engines=[], audio_modes=[])
        if schema in {'video-joint-plan-result.v2', SILENT_VIEW_SCHEMA} and capabilities is not None:
            from .mixed_rendering import resolve_rendering_offer
            engine_features = {route['engine']: route['features'] for route in capabilities['routes']
                               if route['route'] == 'hyperframes-film'
                               and (not silent or 'silent' in route['audio_modes'])}
            scene_choices, compatible_engines = {}, set()
            for scene in version['result']['scenes']:
                try:
                    offer = resolve_rendering_offer(scene['rendering_choices'], engine_features)
                except ServiceError as error:
                    return dict(compatible=False, error=error.code,
                        missing_features=getattr(error, 'details', {}).get('missing_features', []),
                        compatible_engines=[])
                scene_choices[scene['segment_id']] = offer['choices']
                compatible_engines.update(offer['qualities'])
            result = dict(compatible=True, error=None, missing_features=[],
                compatible_engines=sorted(compatible_engines), scene_choices=scene_choices)
            if silent:
                result['audio_modes'] = ['silent']
            return result
        intent = version['result'].get('rendering_intent')
        if intent is not None and capabilities is not None:
            resources = version.get('resource_plan')
            return planning_admission(intent, capabilities,
                has_resources=resources is not None and (type(resources) is not dict or resources.get('nodes') != []))
        return None

    def _version_status(self, version, binding, head, capabilities):
        version['stale'] = self._stale(version, binding, head)
        if (self.staged_independent_enabled and not version['stale'] and 'staged_adaptation' in version
                and not version.get('source_operation_id')):
            version['staged_revision_available'] = True
            version['segment_restructure_available'] = bool(version.get('staged', {}).get('recording_first', {}).get('status') == 'confirmed')
        admission = self._rendering_admission(version, capabilities)
        if admission is not None:
            version['rendering_admission'] = admission
        version['adoptable'] = (not version['stale'] and (admission is None or admission['compatible'])
            and self._editorial_approved(version)
            and self._production_adapted(version)
            and self._fact_review_passed(version)
            and version.get('resource_planning', {}).get('status', 'completed') == 'completed')

    @staticmethod
    def _fact_review_passed(version):
        return 'fact_review' not in version or staged_facts_confirmed(version['fact_review'])

    @staticmethod
    def _production_adapted(version):
        adaptation = version.get('staged_adaptation')
        return adaptation is None or adaptation['mapping']['status'] == 'ready'

    @staticmethod
    def _editorial_approved(version):
        review = version.get('editorial_review')
        return review is None or (review['status'] == 'approved'
            and review.get('human_edited_result_sha256', review['draft_sha256']) == digest(version['result']))

    @staticmethod
    def _latest_operation(db, owner, project_id, *, offset=0):
        # A resumed operation retains its identity and original creation time.
        row = db.execute("""SELECT document FROM joint_plan_operations WHERE owner=? AND project_id=?
            ORDER BY coalesce(json_extract(document,'$.retry_started_at'),
                              json_extract(document,'$.created_at')) DESC, rowid DESC LIMIT 1 OFFSET ?""",
            (owner, project_id, offset)).fetchone()
        return json.loads(row[0]) if row else None

    def _narration_review_enabled(self, project):
        return (self.recording_first_enabled and self.staged_independent_enabled
                and project.get('workflow_mode') == 'manual' and project.get('workflow_brief_confirmed'))

    def _resume_storyboard_allowed(self, db, project, op):
        """An expired review can only confirm the original, still-authorized recording and board."""
        staged = op.get('staged', {})
        independent = staged.get('independent', {})
        steps = independent.get('steps', {})
        board = steps.get('storyboard', {})
        record = board.get('stage', {})
        if (op['status'] != 'timed_out' or op.get('error') != 'joint_plan_creative_review_expired'
                or op.get('cancel_requested') or op.get('version_id') or op.get('resource_planning')
                or op.get('editorial_review') or op.get('storyboard_review_resumed')
                or not self._narration_review_enabled(project) or not independent.get('manual')
                or staged.get('phase') != 'creative' or independent.get('current_step') != 'storyboard'
                or independent.get('awaiting_step') != 'storyboard' or board.get('status') != 'validated'
                or not record.get('result') or digest(record['result']) != record.get('output_sha256')
                or any(steps.get(k, {}).get('status') != 'confirmed' for k in ('script', 'narration'))
                or staged.get('recording_first', {}).get('status') != 'confirmed'
                or self._binding(project) != op.get('input_binding_sha256')
                or self._latest_operation(db, op['owner'], op['project_id'])['id'] != op['id']
                or db.execute('SELECT 1 FROM joint_plan_versions WHERE operation_id=?', (op['id'],)).fetchone()):
            return False
        try:
            visual_planning.check_source(db, op)
            reviews.require_writing(op)
        except (ServiceError, KeyError, TypeError, ValueError):
            return False
        return True

    def _public_for_project(self, db, owner, project, op, *, latest=None, binding=None):
        value = self._public(op)
        staged = value.get('staged', {})
        if self._resume_storyboard_allowed(db, project, op):
            staged.update(storyboard_resume_available=True, awaiting_step='storyboard')
        if (staged.get('narration_resume_available') or staged.get('narration_repair_available')
                or 'narration_revision_available' in staged or staged.get('recording_resume_available')
                or 'recorded_revision_available' in staged):
            latest = latest or self._latest_operation(db, owner, op['project_id'])
            if (not self._narration_review_enabled(project) or latest['id'] != op['id']
                    or op.get('input_binding_sha256') != (binding or self._binding(project))):
                # Keep the previous draft readable without offering an invalid review.
                for key in ('narration_resume_available', 'narration_repair_available',
                            'narration_revision_available', 'recording_resume_available',
                            'recorded_revision_available', 'awaiting_step'):
                    staged.pop(key, None)
        return value

    def project(self, owner, project_id):
        capabilities = self._rendering_capabilities(owner, project_id, cached=True)
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            binding, head = self._binding(project), self._head(db, owner, project_id)
            versions = [json.loads(row['document']) for row in db.execute(
                'SELECT document FROM joint_plan_versions WHERE owner=? AND project_id=? ORDER BY rowid',
                (owner, project_id))]
            for version in versions:
                self._version_status(version, binding, head, capabilities)
            latest_op = self._latest_operation(db, owner, project_id)
            adopted = next((v for v in versions if v['id'] == head['version_id']), None)
            result = dict(project_revision=project['revision'], planning_timeout_seconds=JOINT_PLAN_BUDGET_SECONDS,
                operation=self._public_for_project(db, owner, project, latest_op,
                    latest=latest_op, binding=binding) if latest_op else None,
                brief=latest_op.get('user_brief', latest_op['document']['brief']) if latest_op else None,
                instruction=(latest_op.get('user_instruction', latest_op['document'].get('instruction', ''))
                             if latest_op else ''),
                head_version_id=head['version_id'], head_stale=bool(head['version_id'] and
                    (adopted is None or adopted['stale'])), versions=versions)
            if (self.recording_first_enabled and self.recording_speech and self.staged_independent_enabled
                    and project.get('workflow_mode') == 'manual' and project.get('production_mode') == 'motion'
                    and project.get('workflow_brief_audio_mode') != 'silent'):
                result['recording_models'] = candidate_recording.planning_models(self.recording_speech)
            if latest_op and latest_op.get('input_binding_sha256') == binding:
                token = self._creative_retry_token(project, latest_op)
                if token:
                    result['operation']['creative_retry_token'] = token
                token = self._technical_retry_token(db, project, latest_op)
                if token:
                    result['operation']['technical_retry_token'] = token
            if latest_op:
                visual = self._visual_planning(db, project, latest_op, binding, head)
                if visual:
                    result['operation']['visual_planning'] = visual
            if capabilities is not None:
                result['rendering_capabilities'] = capabilities
        library = self.store.narrative_library
        result['planning_narrative_releases'] = (library.planning_release_metadata(self.store.narrative_publisher or owner)
                                                 if library is not None else None)
        return result

    def version(self, owner, version_id):
        with self.store.transaction() as db:
            project_id = self._version(db, owner, version_id)['project_id']
        capabilities = self._rendering_capabilities(owner, project_id, cached=True)
        with self.store.transaction() as db:
            version = self._version(db, owner, version_id)
            project = self.store._project(db, owner, version['project_id'])
            head = self._head(db, owner, project['id'])
            self._version_status(version, self._binding(project), head, capabilities)
            return version

    def register_silent_candidate(self, owner, content, candidate, *, expected_revision, definitions=None):
        """Record an operator-supplied result against the confirmed, unchanged project."""
        checked = validate_silent_candidate(candidate, content)
        project_id, identity = content['project_id'], content['candidate_id']
        handoff = checked['handoff']
        view = silent_candidate_view(checked)
        has_resources = bool(handoff['resource_placements'])
        _require(has_resources == (definitions is not None), 'joint_plan_silent_resource_plan_mismatch')
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            self.store._revision(project, expected_revision)
            _require(self.staged_enabled and project.get('production_mode') == 'motion'
                     and project.get('workflow_brief_confirmed') is True,
                     'production_workflow_brief_unconfirmed', 409)
            source = self._content(project)
            _require(all(content['planning_input'][key] == source[key] for key in ('project', 'scenes'))
                     and content['brief'].get('locked_facts', []) == project.get('workflow_brief_locked_facts', []),
                     'joint_plan_silent_source_changed', 409)
            duration = project.get('workflow_brief_duration_range_seconds')
            if duration is not None:
                low, high = content['brief']['duration_range_frames']
                _require(duration[0] <= low / FPS <= high / FPS <= duration[1],
                         'joint_plan_silent_duration_outside_brief', 409)
            self._require_idle(db, project_id)
            saved = db.execute('SELECT owner,project_id,document FROM joint_plan_versions WHERE id=?',
                               (identity,)).fetchone()
            if saved:
                version = json.loads(saved['document'])
                _require(saved['owner'] == owner and saved['project_id'] == project_id
                         and version.get('silent_candidate') == checked and version.get('silent_input') == content
                         and version.get('silent_resource_definitions') == definitions,
                         'joint_plan_silent_candidate_conflict', 409)
                return version
            _require(db.execute('SELECT count(*) FROM joint_plan_versions WHERE project_id=?', (project_id,))
                     .fetchone()[0] < MAX_PROJECT_CANDIDATES, 'joint_plan_candidate_limit', 409)
            version = dict(id=identity, project_id=project_id, operation_id='silent-import:' + identity,
                created_at=time.time(), input_sha256=digest(content), input_binding_sha256=self._binding(project),
                result=view, silent_candidate=checked, silent_input=deepcopy(content),
                silent_resource_definitions=deepcopy(definitions), fact_review=deepcopy(handoff['fact_review']),
                library_binding=dict(batch_id='video-joint-plan-silent:' + digest(
                    dict(owner=owner, project_id=project_id, candidate_id=identity)), use_wikiskill=False,
                    release_id=None, release_sha256=None, publisher_owner=None, release_sequence=None),
                resource_planning=dict(status='waiting_facts' if has_resources else 'completed'))
            if 'direction' in handoff:
                version['direction'] = deepcopy(handoff['direction'])
            self._capacity(db, project_id, extra_bytes=_size(version))
            db.execute('INSERT INTO joint_plan_versions VALUES (?,?,?,?,?)',
                       (identity, owner, project_id, version['operation_id'], _json(version)))
            return version

    def _planning_producers(self, owner):
        if self.resource_producer_catalog is None:
            return []
        from agent_service.profiles.video_resource_plan_mixed_contract import catalogue
        try:
            return catalogue(self.resource_producer_catalog(owner))
        except ServiceError:
            return []

    @staticmethod
    def _manim_planning_note(producers, engines):
        for row in producers:
            if (row['id'] == 'manim' and row['kind'] == 'animation'
                    and {'manim', 'transparent-png-sequence', 'local-frame-clock'} <= set(row['capabilities'])):
                return ('Manim can supply a short pre-rendered transparent PNG layer for a shot using '
                        + ', '.join(engines) + '. Describe the intended visual if useful. '
                        'The resource planner decides availability, duration and placement.')
        return ''

    def start(self, owner, project_id, request, idem, *, timeout=None, freeze_editorial_skill=None):
        _require(type(request) is dict and {'expected_revision', 'brief'} <= set(request)
                 and set(request) <= {'expected_revision', 'brief', 'instruction',
                     'library_release_id', 'use_wikiskill', 'rendering_engine', 'refinement', 'staged_revision',
                     'recording_first', 'recording_model', 'duration_policy'}
                 and type(request['expected_revision']) is int and request['expected_revision'] >= 1)
        use_wikiskill = request.get('use_wikiskill', True)
        _require(type(use_wikiskill) is bool, 'production_skill_loading_policy_invalid')
        _require(use_wikiskill or request.get('library_release_id') is None,
                 'production_skill_loading_policy_conflict')
        # Explicit true and omission have identical meaning, and older HTTP
        # requests retain their original fingerprint when replayed after deploy.
        request = dict(request)
        refinement = validate_refinement_request(request['refinement']) if 'refinement' in request else None
        if refinement is not None:
            request['refinement'] = refinement
        if 'staged_revision' in request:
            self._validate_staged_revision_request(request)
        if use_wikiskill:
            request.pop('use_wikiskill', None)
        _require(type(idem) is str and 1 <= len(idem) <= 128 and all(33 <= ord(c) <= 126 for c in idem))
        uses_default_timeout = timeout is None
        if uses_default_timeout:
            timeout = JOINT_PLAN_BUDGET_SECONDS
        _require(type(timeout) in (int, float) and 1 <= timeout <= JOINT_PLAN_BUDGET_SECONDS)
        fingerprint = digest(dict(project_id=project_id, request=request, timeout=timeout))
        replay_fingerprints = {fingerprint}
        if uses_default_timeout:
            # Replays must return the original operation without resetting its
            # deadline, including an in-flight GPU wait or a technical retry.
            replay_fingerprints.update(digest(dict(project_id=project_id, request=request, timeout=old))
                                       for old in PREVIOUS_PLAN_BUDGETS)
        with self.store.transaction() as db:
            replay = db.execute('SELECT request_hash,document FROM joint_plan_operations WHERE owner=? AND idem=?',
                                (owner, idem)).fetchone()
            if replay is None:
                project = self.store._project(db, owner, project_id)
                self.store._revision(project, request['expected_revision'])
                if refinement is not None:
                    base_version, base_operation = self._refinement_base(db, owner, project, refinement['version_id'])
        if replay is not None:
            _require(replay['request_hash'] in replay_fingerprints, 'idempotency_conflict', 409)
            return self._public(json.loads(replay['document']))
        silent = project.get('workflow_brief_audio_mode') == 'silent'
        required = self.recording_first_enabled and project.get('production_mode') == 'motion' and not silent
        recording = request.get('recording_first', required)
        _require('recording_model' not in request or (recording and not silent and refinement is None
                 and 'staged_revision' not in request), 'candidate_recording_unavailable', 409)
        _require(type(recording) is bool and ('duration_policy' not in request or recording))
        _require(not required or recording, 'candidate_recording_required', 409)
        segment_restructure = request.get('staged_revision', {}).get('restructure_segment') is True
        if recording and not segment_restructure:
            _require(self.recording_first_enabled and self.staged_independent_enabled
                     and self.recording_speech and self.recording_aligner and not refinement
                     and 'staged_revision' not in request and project.get('workflow_mode') == 'manual'
                     and project.get('workflow_brief_confirmed')
                     and project.get('workflow_brief_audio_mode') != 'silent',
                     'candidate_recording_unavailable', 409)
        if segment_restructure:
            _require(self.recording_first_enabled and recording and project.get('workflow_mode') == 'manual'
                     and project.get('workflow_brief_confirmed') and 'duration_policy' not in request,
                     'joint_plan_segment_recording_required', 409)
        editorial_skill = freeze_editorial_skill() if freeze_editorial_skill is not None else None
        if 'staged_revision' in request:
            return self._start_staged_revision(owner, project_id, request, idem, timeout, fingerprint,
                                               base_version, base_operation, editorial_skill)
        if silent:
            _require(self.staged_silent_enabled, 'joint_plan_silent_planning_unavailable', 409)
            _require(project.get('workflow_brief_confirmed') is True,
                     'production_workflow_brief_unconfirmed', 409)
        capabilities = self._rendering_capabilities(owner, project_id)
        if silent:
            _require(capabilities is not None, 'joint_plan_silent_rendering_unavailable', 503)
            capabilities = dict(capabilities, routes=[row for row in capabilities['routes']
                if row['route'] == 'hyperframes-film' and 'silent' in row['audio_modes']])
            _require(bool(capabilities['routes']), 'joint_plan_silent_rendering_unavailable', 503)
        engines = list(self.allowed_engines if capabilities is None else sorted({
            row['engine'] for row in capabilities['routes'] if row['route'] == 'hyperframes-film'}))
        _require(bool(engines), 'spatial_rendering_route_unavailable', 503)
        if 'rendering_engine' in request:
            _require(request['rendering_engine'] in engines, 'spatial_rendering_engine_unavailable', 409)
            engines = [request['rendering_engine']]
        brief, user_instruction = request['brief'], request.get('instruction', '')
        if refinement is not None:
            brief = base_operation['document']['brief']
            user_instruction = base_operation.get('user_instruction', base_operation['document']['instruction'])
        instruction = user_instruction
        producers = self._planning_producers(owner) if capabilities is not None else []
        manim_note = self._manim_planning_note(producers, engines)
        python2d_offer = next((row for row in producers if row['id'] == 'python2d'), None)
        if capabilities is not None and type(instruction) is str:
            lines = [f"{row['engine']} ({row['route']}, {'/'.join(row['audio_modes'])}): {', '.join(row['features'])}"
                     for row in capabilities['routes'] if row['engine'] in engines]
            note = ('Admitted renderer choices. Use only listed features for each route. '
                    'Choose separately per scene; each module can combine the admitted supporting drawing APIs.\n'
                    + '\n'.join(lines))
            joined = '\n\n'.join(filter(None, (instruction, note)))
            if len(joined) <= 2000:
                instruction = joined
                if manim_note and len(instruction) + 1 + len(manim_note) <= 2000:
                    instruction += '\n' + manim_note
            if python2d_offer:
                prefab_note = ('Python2D can supply a short transparent layer for evolving silhouettes, '
                    'masks and particles. Describe the intended change and its timing. '
                    'The resource planner chooses the backend and placement.')
                if len(instruction) + 1 + len(prefab_note) <= 2000:
                    instruction += '\n' + prefab_note
            if motion_tools := capabilities.get('motion_tools'):
                motion_note = ('Use ' + ' or '.join(motion_tools)
                    + ' where useful for browser motion. Keep it synchronized to the HyperFrames timeline.')
                with_motion_note = '\n\n'.join(filter(None, (instruction, motion_note)))
                if len(with_motion_note) <= 2000:
                    instruction = with_motion_note
        library_binding = None
        if callable(getattr(self.skill_adapter, 'pin', None)):
            # The creative batch starts here. A request replay never refreshes
            # active; the adapter also survives a crash before this row commits.
            library_binding = self.skill_adapter.pin(owner,
                'video-joint-plan-request:' + digest(dict(owner=owner, project_id=project_id, idem=idem)),
                request.get('library_release_id'), use_wikiskill=use_wikiskill)
        else:
            _require(request.get('library_release_id') is None, 'production_skill_library_unavailable', 503)
            if not use_wikiskill:
                # An explicitly disabled batch needs no publication service,
                # but still carries a policy into every later consumer.
                library_binding = dict(batch_id='video-joint-plan-request:' + digest(
                    dict(owner=owner, project_id=project_id, idem=idem)), use_wikiskill=False,
                    release_id=None, release_sha256=None, publisher_owner=None, release_sequence=None)
        with self.store.transaction() as db:
            existing = db.execute('SELECT request_hash,document FROM joint_plan_operations WHERE owner=? AND idem=?',
                                  (owner, idem)).fetchone()
            if existing:
                _require(existing['request_hash'] in replay_fingerprints, 'idempotency_conflict', 409)
                return self._public(json.loads(existing['document']))
            project = self.store._project(db, owner, project_id)
            self.store._revision(project, request['expected_revision'])
            self._check_operation_capacity(db, owner, project_id)
            content = self._content(project)
            recording_state = None
            guidance = ''
            if recording:
                previous = self._latest_operation(db, owner, project_id)
                recording_state = candidate_recording.initial(
                    self.recording_speech, request.get('duration_policy'), model=request.get('recording_model'),
                    previous=(previous or {}).get('staged', {}).get('recording_first'))
                guidance = candidate_recording.writing_guidance(recording_state)
            if guidance:
                # Reserve room before optional renderer / WikiSkill hints. Never
                # truncate the original brief or change older signed documents.
                guided = '\n\n'.join(filter(None, (user_instruction, guidance)))
                if len(guided) <= 2000:
                    instruction = '\n\n'.join(filter(None, (instruction, guidance)))
                    if len(instruction) > 2000:
                        instruction = guided
                else:
                    goal = '\n\n'.join(filter(None, (brief.get('goal'), guidance)))
                    _require(len(goal) <= 1200, 'candidate_recording_guidance_too_long', 422)
                    brief = dict(brief, goal=goal)
            if (project.get('joint_plan') or {}).get('silent_handoff'):
                # Silent generated scenes are not original line-bearing source scenes.
                content['scenes'] = [scene for scene in content['scenes'] if scene['narration']]
            document = dict(schema_version='video-joint-plan-input.v2', **content,
                            brief=brief, instruction=instruction,
                            method_delivery=None, allowed_engines=engines,
                            require_communication_objectives=True)
            from agent_service.profiles.video_joint_plan_direction import VISUAL_CAST_GUIDANCE
            # Freeze only on newly created tasks; historical operations retain exact input bytes.
            document['visual_cast'] = project.get('workflow_brief_visual_cast', 'auto')
            document['visual_cast_guidance'] = VISUAL_CAST_GUIDANCE
            if refinement is not None:
                document['refinement'] = dict(refinement,
                    previous_plan={key: base_version['result'][key] for key in PLAN_CONTENT_FIELDS})
            staged = self.staged_enabled and (refinement is None or 'staged_adaptation' in base_version)
            domains = ('script', 'storyboard')
            library = self.store.narrative_library
            snapshots = (library.narrative_snapshots(self.store.narrative_publisher or owner, domains)
                         if use_wikiskill and library is not None else None)
            narrative_options = {'input_mode': 'structured'} if staged else {}
            offered = (self.store.add_narrative_references(document, owner, domains, snapshots=snapshots,
                                                            **narrative_options)
                       if use_wikiskill else [])
            document = validate_joint_plan_input(document)
            direct_film = staged and (recording or silent)
            if direct_film:
                guided = '\n\n'.join(filter(None, (document['instruction'], whole_film_direction.POINTER)))
                if len(guided) <= 2000 and _size(dict(document, instruction=guided)) <= INPUT_MAX_BYTES:
                    document['instruction'] = guided
            has_wikiskill_guidance = False
            if use_wikiskill:
                # Reserve space before adding optional case locators. Those locators
                # still match the original user instruction passed below.
                for guidance in (PLANNING_WIKISKILL_GUIDANCE, PLANNING_CONTINUITY_GUIDANCE):
                    guided_instruction = '\n\n'.join(filter(None, (document['instruction'], guidance)))
                    guided = dict(document, instruction=guided_instruction)
                    if len(guided_instruction) <= 2000 and _size(guided) <= INPUT_MAX_BYTES:
                        document = guided
                        has_wikiskill_guidance = True
            whole_script_references = None
            whole_script_guidance = ''
            if snapshots:
                previous_instruction = document['instruction']
                whole_script_references = attach_whole_script_references(document, snapshots['script'][0],
                    user_instruction=user_instruction)
                if whole_script_references:
                    if staged:
                        whole_script_guidance = document['instruction'][len(previous_instruction):].strip()
                        document['instruction'] = previous_instruction
                    document = validate_joint_plan_input(document)
            if self.narrative_attribution or staged:
                sources = narrative_attribution_sources(offered, whole_script_references)
                with_sources = dict(document, narrative_wikiskill_sources=sources)
                if sources and _size(with_sources) <= INPUT_MAX_BYTES:
                    document = validate_joint_plan_input(with_sources)
            target_hints = getattr(self.skill_adapter, 'append_planning_target_hints', None)
            has_target_hints = False
            if use_wikiskill and library_binding is not None and callable(target_hints):
                hinted = dict(document)
                if (target_hints(owner, library_binding, hinted, user_instruction)
                        and _size(hinted) <= INPUT_MAX_BYTES):
                    document = validate_joint_plan_input(hinted)
                    has_target_hints = True
            now = time.time()
            op = dict(id=str(uuid4()), owner=owner, project_id=project_id, kind='joint-plan',
                document=document, input_sha256=digest(document), input_binding_sha256=self._binding(project),
                status='queued', error=None, job_id=None, input_ref=None, submit_attempted=False,
                method_prepared=False,
                cancel_requested=False, cancel_attempts=0, next_cancel_at=0.0,
                deadline_at=now + timeout, created_at=now, version_id=None)
            if refinement is not None:
                op['refinement'] = refinement
            if offered and 'narrative_wikiskills' not in document:
                op['offered_narrative_wikiskills'] = offered
            if whole_script_references:
                op['whole_script_references'] = whole_script_references
            if recording_state and brief != request['brief']:
                op['user_brief'] = request['brief']
            if direct_film or has_wikiskill_guidance or has_target_hints or capabilities is not None or whole_script_references:
                op['user_instruction'] = user_instruction
            if capabilities is not None:
                op['rendering_capabilities'] = capabilities
            if library_binding is not None:
                op['library_binding'] = library_binding
                op['output_reserve_bytes'] = SKILL_OUTPUT_RESERVE_BYTES
            if staged:
                locked_facts = project.get('workflow_brief_locked_facts')
                duration_range = project.get('workflow_brief_duration_range_seconds')
                if locked_facts or duration_range:
                    _require(project.get('workflow_brief_confirmed') is True,
                             'production_workflow_brief_unconfirmed', 409)
                if locked_facts:
                    validate_staged_fact_locks(document, locked_facts)
                reference_versions = []
                for skill in document.get('narrative_wikiskills', ()):
                    receipt = dict(id=skill['id'], library=skill['library'],
                        sha256=skill.get('skill_md_sha256', skill['sha256']))
                    release = snapshots[skill['library']][0] if snapshots else None
                    if release is not None:
                        receipt.update(release_id=release['id'], release_sha256=release['sha256'])
                    reference_versions.append(receipt)
                if whole_script_references:
                    reference_versions.extend(
                        dict(id=case['analysis_id'], library='whole_script', sha256=case['analysis_sha256'],
                             release_id=whole_script_references['release_id'],
                             release_sha256=whole_script_references['release_sha256'])
                        for case in whole_script_references['cases'])
                op['staged'] = dict(phase='creative', binding=dict(project_id=project_id,
                    project_revision=request['expected_revision'], project_input_sha256=op['input_binding_sha256'],
                    workflow_brief_generation=project.get('workflow_brief_generation'),
                    rendering_capabilities=capabilities, library_binding=library_binding,
                    use_wikiskill=use_wikiskill, whole_script_guidance=whole_script_guidance,
                    narrative_reference_versions=reference_versions))
                if direct_film:
                    op['staged']['binding']['whole_film_direction'] = whole_film_direction.guidance(silent=silent)
                if document.get('visual_cast') != 'none':
                    from agent_service.profiles.video_joint_plan_direction import ACTOR_STAGING_GUIDANCE
                    op['staged']['binding']['actor_staging_guidance'] = ACTOR_STAGING_GUIDANCE
                if locked_facts:
                    op['staged']['binding']['locked_facts'] = deepcopy(locked_facts)
                if duration_range:
                    op['staged']['binding']['duration_range_seconds'] = deepcopy(duration_range)
                    op['staged']['binding']['duration_range_mode'] = project.get(
                        'workflow_brief_duration_mode', 'hard')
                if silent:
                    limits = duration_range or (1 / FPS, SILENT_MAX_SECONDS)
                    silent_brief = dict(audio_mode='silent',
                        duration_range_frames=[max(1, ceil(limits[0] * FPS)), floor(limits[1] * FPS)])
                    if locked_facts:
                        silent_brief['locked_facts'] = deepcopy(locked_facts)
                    op['staged']['binding'].update(silent_brief=silent_brief, silent_manim_available=bool(manim_note))
                    if python2d_offer:
                        from agent_service.profiles.video_python2d_contract import description
                        op['staged']['binding']['silent_python2d'] = dict(python2d_offer,
                            description=description(python2d_offer['limits'], silent=True))
                    op['staged']['silent_version_id'] = str(uuid4())
                    op['output_reserve_bytes'] = SKILL_OUTPUT_RESERVE_BYTES
                if self.staged_independent_enabled:
                    op['staged']['independent'] = dict(
                        current_step='script', dispatch_id=str(uuid4()), jobs=1, steps={}, reviews=[],
                        manual=project.get('workflow_mode') != 'automatic')
                op['output_reserve_bytes'] = op.get('output_reserve_bytes', OUTPUT_RESERVE_BYTES) + STAGED_CREATIVE_RESERVE_BYTES
            if recording:
                from agent_service.profiles.video_joint_plan_staged import CONFIRMED_RECORDING, RECORDING_PROMPT_SHA256S
                _require('independent' in op.get('staged', {}), 'candidate_recording_unavailable', 409)
                op['staged']['binding'].update(timing_source=CONFIRMED_RECORDING,
                    recording_prompt_sha256s=deepcopy(RECORDING_PROMPT_SHA256S))
                op['staged']['recording_first'] = recording_state
            reviews.bind(op, editorial_skill)
            self._capacity(db, project_id, extra_bytes=_size(op), active_delta=1,
                reserve_bytes=op.get('output_reserve_bytes', OUTPUT_RESERVE_BYTES))
            db.execute('INSERT INTO joint_plan_operations VALUES (?, ?, ?, ?, ?, ?)',
                       (op['id'], owner, project_id, idem, fingerprint, _json(op)))
            self.store._save(db, project)
            return self._public(op)

    @staticmethod
    def _validate_staged_revision_request(request):
        revision = request['staged_revision']
        code = 'joint_plan_staged_revision_invalid'
        _require('refinement' in request and not {'library_release_id', 'rendering_engine'} & set(request)
                 and type(revision) is dict
                 and {'restart_step'} <= set(revision) <= {'restart_step', 'segment_id', 'shot_id', 'restructure_segment'}
                 and revision['restart_step'] in ('script', 'narration', 'storyboard', 'technical'), code)
        for key in ('segment_id', 'shot_id'):
            if key in revision:
                _require(type(revision[key]) is str and re.fullmatch('[a-z][a-z0-9_-]{0,39}', revision[key]), code)
        _require('shot_id' not in revision or revision['restart_step'] in ('storyboard', 'technical'), code)
        if 'restructure_segment' in revision:
            _require(revision['restructure_segment'] is True and revision['restart_step'] == 'storyboard'
                     and 'segment_id' in revision and 'shot_id' not in revision, code)

    @staticmethod
    def _stage_revision_feedback(parent_staged, revision, notes):
        step = revision['restart_step']
        source_step = 'storyboard' if step == 'technical' else step
        previous = next(row['result'] for row in parent_staged['creative_result']['stages']
                        if row['step'] == source_step)
        fields = {key: revision[key] for key in ('segment_id', 'shot_id') if key in revision}
        if fields:
            rows = previous['shots' if source_step == 'storyboard' else 'segments']
            _require(any(all(row.get(key) == value for key, value in fields.items()) for row in rows),
                     'joint_plan_staged_revision_target_unknown', 422)
        return dict(notes=notes, previous_result=previous, **fields,
                    **({'restructure_segment': True} if revision.get('restructure_segment') else {}))

    def _start_staged_revision(self, owner, project_id, request, idem, timeout, fingerprint,
                               base_version, base_operation, editorial_skill):
        from agent_service.profiles.video_joint_plan_staged_contract import MULTI_SHOT_INSTRUCTION_REVISIONS

        _require(self.staged_enabled and self.staged_independent_enabled,
                 'joint_plan_staged_revision_unavailable', 409)
        refinement, revision = request['refinement'], request['staged_revision']
        parent = base_operation.get('staged')
        _require(type(parent) is dict and parent.get('phase') == 'technical'
                 and parent.get('binding', {}).get('instruction_revision') in MULTI_SHOT_INSTRUCTION_REVISIONS
                 and type(parent.get('creative_result')) is dict
                 and type(base_version.get('staged_adaptation')) is dict
                 and base_operation.get('version_id') == base_version['id']
                 and base_version['operation_id'] == base_operation['id'],
                 'joint_plan_creative_reuse_source_invalid', 409)
        _require(request.get('use_wikiskill', True) or not parent['binding'].get('use_wikiskill', True),
                 'joint_plan_creative_reuse_dependencies_changed', 409)
        feedback = self._stage_revision_feedback(parent, revision, refinement['notes'])
        document = deepcopy(base_operation['document'])
        document.pop('skill_catalog', None)
        document['refinement'] = dict(refinement,
            previous_plan={key: deepcopy(base_version['result'][key]) for key in PLAN_CONTENT_FIELDS})
        document = validate_joint_plan_input(document)
        with self.store.transaction() as db:
            replay = db.execute('SELECT request_hash,document FROM joint_plan_operations WHERE owner=? AND idem=?',
                                (owner, idem)).fetchone()
            if replay is not None:
                _require(replay['request_hash'] == fingerprint, 'idempotency_conflict', 409)
                return self._public(json.loads(replay['document']))
            project = self.store._project(db, owner, project_id)
            self.store._revision(project, request['expected_revision'])
            current_version, current_parent = self._refinement_base(db, owner, project, refinement['version_id'])
            _require(current_version['result'] == base_version['result'] and current_parent['id'] == base_operation['id']
                     and current_parent.get('staged', {}).get('creative_result_sha256') == parent['creative_result_sha256'],
                     'joint_plan_creative_reuse_parent_changed', 409)
            _require(parent['binding'].get('workflow_brief_generation') == project.get('workflow_brief_generation'),
                     'joint_plan_creative_reuse_dependencies_changed', 409)
            self._check_operation_capacity(db, owner, project_id)
            now = time.time()
            step = revision['restart_step']
            binding = dict(deepcopy(parent['binding']), project_revision=request['expected_revision'],
                           staged_revision=deepcopy(revision))
            independent = dict(current_step=step if step != 'technical' else None, dispatch_id=str(uuid4()),
                jobs=0 if step == 'technical' else 1, steps={}, reviews=[], manual=project.get('workflow_mode') != 'automatic')
            if step != 'technical':
                independent['feedback'] = feedback
            reserve = (SKILL_OUTPUT_RESERVE_BYTES if 'skill_catalog' in base_operation['document']
                       else OUTPUT_RESERVE_BYTES)
            op = dict(id=str(uuid4()), owner=owner, project_id=project_id, kind='joint-plan',
                document=document, input_sha256=digest(document), input_binding_sha256=self._binding(project),
                status='queued', error=None, job_id=None, input_ref=None, submit_attempted=False,
                method_prepared='skill_catalog' not in base_operation['document'],
                cancel_requested=False, cancel_attempts=0, next_cancel_at=0.0,
                deadline_at=now + timeout, created_at=now, version_id=None, refinement=refinement,
                staged_revision=revision, output_reserve_bytes=reserve + STAGED_CREATIVE_RESERVE_BYTES,
                staged=dict(phase='creative', binding=binding, independent=independent,
                    parent_operation_id=base_operation['id'], parent_result_sha256=digest(base_version['result']),
                    parent_draft_sha256=base_version['staged_adaptation']['draft_sha256']))
            for key in ('library_binding', 'rendering_capabilities', 'offered_narrative_wikiskills',
                        'whole_script_references', 'user_instruction'):
                if key in base_operation:
                    op[key] = deepcopy(base_operation[key])
            reviews.bind(op, editorial_skill)
            if revision.get('restructure_segment'):
                from .segment_storyboard_revision import prepare
                prepare(db, self, op, current_parent, current_version)
            self._capacity(db, project_id, extra_bytes=_size(op), active_delta=1,
                           reserve_bytes=op['output_reserve_bytes'])
            db.execute('INSERT INTO joint_plan_operations VALUES (?, ?, ?, ?, ?, ?)',
                       (op['id'], owner, project_id, idem, fingerprint, _json(op)))
            return self._public(op)

    @staticmethod
    def _check_operation_capacity(db, owner, project_id, *, new_operation=True):
        active = [op for row in db.execute('SELECT document FROM joint_plan_operations WHERE owner=?', (owner,))
                  if (op := json.loads(row['document']))['status'] in ACTIVE]
        _require(not any(op['project_id'] == project_id for op in active), 'joint_plan_operation_in_progress', 409)
        _require(len(active) < 12, 'joint_plan_queue_limit', 409)
        if new_operation:
            _require(db.execute('SELECT COUNT(*) FROM joint_plan_operations WHERE project_id=?', (project_id,))
                     .fetchone()[0] < MAX_PROJECT_OPERATIONS, 'joint_plan_operation_limit', 409)
        _require(db.execute('SELECT COUNT(*) FROM joint_plan_versions WHERE project_id=?', (project_id,))
                 .fetchone()[0] < MAX_PROJECT_CANDIDATES, 'joint_plan_candidate_limit', 409)

    @staticmethod
    def _resource_recovery_fingerprint(project_id, operation_id, request, idem):
        fields = {'expected_revision', 'source_version_id', 'expected_head_version_id',
            'expected_joint_input_sha256', 'expected_joint_result_sha256',
            'timeout_seconds', 'execution_deadline_at'}
        _require(type(request) is dict)
        if request.get('recovery_mode') == 'blocked_rendering_admission':
            fields.add('recovery_mode')
        else:
            fields.update({'expected_resource_input_sha256', 'expected_producer_catalog_sha256'})
        _require(set(request) == fields
            and type(request['expected_revision']) is int and request['expected_revision'] >= 1
            and _uuid(request['source_version_id'])
            and (request['expected_head_version_id'] is None or _uuid(request['expected_head_version_id']))
            and all(_sha(request[key]) for key in fields if key.startswith('expected_') and key.endswith('_sha256')))
        _require(type(request['timeout_seconds']) is int and 1 <= request['timeout_seconds'] <= 600
            and _finite_number(request['execution_deadline_at']) and request['execution_deadline_at'] > 0,
            'joint_plan_resource_recovery_deadline_invalid')
        _require(type(idem) is str and 1 <= len(idem) <= 128 and all(33 <= ord(c) <= 126 for c in idem))
        return digest(dict(kind='joint-plan-resource-recovery', project_id=project_id,
            source_operation_id=operation_id, request=request))

    def _resource_recovery_replay(self, db, owner, project_id, operation_id, fingerprint, idem):
        self.store._project(db, owner, project_id)
        source = self._op(db, operation_id, owner)
        _require(source['project_id'] == project_id, 'not_found', 404)
        row = db.execute('SELECT request_hash,document FROM joint_plan_operations WHERE owner=? AND idem=?',
                         (owner, idem)).fetchone()
        if row:
            _require(row['request_hash'] == fingerprint, 'idempotency_conflict', 409)
            return self._public(json.loads(row['document']))
        return None

    def _resource_recovery_source(self, db, owner, project_id, operation_id, request, *, capabilities=None):
        from .mixed_rendering import resource_contract
        def validate_input(document):
            return resource_contract(document).validate_input(document)
        project = self.store._project(db, owner, project_id)
        source = self._op(db, operation_id, owner)
        _require(source['project_id'] == project_id, 'not_found', 404)
        _require(db.execute('SELECT 1 FROM joint_plan_execution_archive WHERE operation_id=?',
                            (operation_id,)).fetchone() is None,
                 'joint_plan_topic_replan_required', 409)
        _require(not source.get('resource_recovery'), 'joint_plan_resource_recovery_recursive', 409)
        previous = db.execute('SELECT id FROM joint_plan_operations WHERE owner=? AND project_id=? '
            "AND json_extract(document,'$.resource_recovery.source_operation_id')=? LIMIT 1",
            (owner, project_id, operation_id)).fetchone()
        _require(previous is None, 'joint_plan_resource_recovery_already_exists', 409)
        self.store._revision(project, request['expected_revision'])
        head = self._head(db, owner, project_id)
        _require(head['version_id'] == request['expected_head_version_id'], 'joint_plan_head_conflict', 409)
        version = self._version(db, owner, request['source_version_id'])
        _require(version['project_id'] == project_id and version['operation_id'] == operation_id
            and source.get('version_id') == version['id'], 'joint_plan_resource_recovery_source_changed', 409)
        latest = db.execute('SELECT id FROM joint_plan_versions WHERE owner=? AND project_id=? ORDER BY rowid DESC LIMIT 1',
                            (owner, project_id)).fetchone()
        _require(latest is not None and latest['id'] == version['id']
            and not self._stale(version, self._binding(project), head), 'joint_plan_stale', 409)
        _require(self._production_adapted(version), 'joint_plan_production_adaptation_pending', 409)
        _require(self._fact_review_passed(version), 'joint_plan_fact_confirmation_pending', 409)
        _require(self._editorial_approved(version), 'joint_plan_editorial_review_required', 409)
        stage = source.get('resource_planning')
        _require(request['expected_joint_input_sha256'] == source['input_sha256']
            and request['expected_joint_result_sha256'] == digest(version['result']),
            'joint_plan_resource_recovery_hash_conflict', 409)
        if request.get('recovery_mode') == 'blocked_rendering_admission':
            _require(source['status'] == 'completed' and not source.get('cancel_requested') and stage is None
                and source['document'].get('schema_version') == 'video-joint-plan-input.v2'
                and _uuid(source.get('job_id')) and 'resource_plan' not in version
                and version.get('resource_planning', {}).get('status') == 'blocked'
                and version['resource_planning'].get('error') in {
                    'spatial_rendering_engine_unavailable', 'spatial_rendering_required_features_unavailable'},
                'joint_plan_resource_recovery_source_not_blocked', 409)
            _require(source['input_sha256'] == version['input_sha256'] == digest(source['document']),
                'joint_plan_resource_recovery_input_changed', 409)
            admission = self._rendering_admission(version, capabilities)
            _require(admission is not None and admission['compatible'],
                'joint_plan_resource_recovery_rendering_still_blocked', 409)
        else:
            _require(source['status'] == 'failed' and not source.get('cancel_requested')
                and type(stage) is dict and stage.get('status') == 'failed' and stage.get('stop_proven') is True
                and _uuid(stage.get('job_id')) and _uuid(source.get('job_id'))
                and 'resource_plan' not in version, 'joint_plan_resource_recovery_source_not_stopped', 409)
            document = validate_input(stage.get('document'))
            _require(document['joint_input'] == source['document'] and document['joint_result'] == version['result']
                and source['input_sha256'] == version['input_sha256'] == document['joint_input_sha256']
                and stage['input_sha256'] == digest(document)
                and stage['joint_input_sha256'] == document['joint_input_sha256']
                and stage['joint_result_sha256'] == document['joint_result_sha256']
                and stage['producer_catalog_sha256'] == document['producer_catalog_sha256']
                and version['resource_planning']['operation_id'] == stage['operation_id'],
                'joint_plan_resource_recovery_input_changed', 409)
            _require(request['expected_resource_input_sha256'] == stage['input_sha256']
                and request['expected_producer_catalog_sha256'] == stage['producer_catalog_sha256'],
                'joint_plan_resource_recovery_hash_conflict', 409)
        _require(request['execution_deadline_at'] > time.time(), 'joint_plan_resource_recovery_deadline_expired', 409)
        active = [json.loads(row['document']) for row in db.execute('SELECT document FROM joint_plan_operations WHERE owner=?', (owner,))]
        active = [op for op in active if op['status'] in ACTIVE]
        _require(not any(op['project_id'] == project_id for op in active), 'joint_plan_operation_in_progress', 409)
        _require(len(active) < 12, 'joint_plan_queue_limit', 409)
        _require(db.execute('SELECT COUNT(*) FROM joint_plan_operations WHERE project_id=?', (project_id,)).fetchone()[0] < MAX_PROJECT_OPERATIONS,
            'joint_plan_operation_limit', 409)
        _require(db.execute('SELECT COUNT(*) FROM joint_plan_versions WHERE project_id=?', (project_id,)).fetchone()[0] < MAX_PROJECT_CANDIDATES,
            'joint_plan_candidate_limit', 409)
        return deepcopy(source), deepcopy(version), deepcopy(stage)

    def resource_recovery_source(self, owner, project_id, operation_id, request, idem):
        fingerprint = self._resource_recovery_fingerprint(project_id, operation_id, request, idem)
        with self.store.transaction() as db:
            replay = self._resource_recovery_replay(db, owner, project_id, operation_id, fingerprint, idem)
            if replay is not None:
                return dict(replay=replay)
        capabilities = (self._rendering_capabilities(owner, project_id)
                        if request.get('recovery_mode') == 'blocked_rendering_admission' else None)
        with self.store.transaction() as db:
            replay = self._resource_recovery_replay(db, owner, project_id, operation_id, fingerprint, idem)
            if replay is not None:
                return dict(replay=replay)
            source, _, _ = self._resource_recovery_source(
                db, owner, project_id, operation_id, request, capabilities=capabilities)
            return dict(source=source, capabilities=capabilities)

    def recover_resources(self, owner, project_id, operation_id, request, idem, source_job, *, capabilities=None):
        """Append one recovery child/version; the failed source is never rewritten."""
        from .resource_planning_coordinator import stopped, stage_profile
        fingerprint = self._resource_recovery_fingerprint(project_id, operation_id, request, idem)
        with self.store.transaction() as db:
            replay = self._resource_recovery_replay(db, owner, project_id, operation_id, fingerprint, idem)
            if replay is not None:
                return replay
            source, version, stage = self._resource_recovery_source(
                db, owner, project_id, operation_id, request, capabilities=capabilities)
            _require(type(source_job) is dict, 'joint_plan_resource_recovery_stop_unproven', 409)
            now = time.time()
            lineage = dict(schema='video.joint-plan-resource-recovery.v1', source_operation_id=operation_id,
                source_version_id=version['id'], source_operation_sha256=digest(source),
                source_version_sha256=digest(version), source_planner_job_id=source['job_id'],
                source_deadline_at=source['deadline_at'], joint_input_sha256=source['input_sha256'],
                joint_result_sha256=digest(version['result']), extra_resource_job_budget=1, maximum_recoveries=1)
            proof_fields = ('job_id', 'state', 'pins', 'attempt', 'stop_proof', 'stop_proven')
            if stage is None:
                planner_profiles = [('video.joint-plan.v3', revision) for revision in ('1', JOINT_PLAN_TIMEOUT_PROFILE_REVISION)]
                planner_ref = 'video-joint-plan:' + operation_id
                staged = source.get('staged')
                if staged is not None:
                    planner_route = stage_route(source, 'technical')
                    planner_profiles = [(planner_route['profile'], planner_route['profile_revision'])]
                    planner_ref = 'video-joint-plan-technical:' + stage_dispatch_id(source)
                    _require(source_job.get('pins', {}).get('execution_binding') == planner_route['execution_binding'],
                        'joint_plan_resource_recovery_stop_unproven', 409)
                _require(source_job.get('job_id') == source['job_id']
                    and source_job.get('business_ref') == planner_ref
                    and source_job.get('state') == 'completed'
                    and any(stopped(source_job, profile, revision) for profile, revision in planner_profiles),
                    'joint_plan_resource_recovery_stop_unproven', 409)
                observed = {key: deepcopy(source_job[key]) for key in proof_fields}
                lineage.update(mode='blocked_rendering_admission', source_planner_stop=observed,
                               source_planner_stop_sha256=digest(observed))
                profile = 'video.resource-plan.v2'
                new_stage = dict(document=None, input_ref=None, profile=profile)
            else:
                _require(source_job.get('job_id') == stage['job_id']
                    and source_job.get('state') in {'completed', 'failed', 'needs_input', 'timed_out', 'quarantined'}
                    and stopped(source_job, stage_profile(stage)), 'joint_plan_resource_recovery_stop_unproven', 409)
                observed = {key: deepcopy(source_job[key]) for key in proof_fields}
                lineage.update(source_resource_operation_id=stage['operation_id'], source_resource_job_id=stage['job_id'],
                    source_resource_stop=observed, source_resource_stop_sha256=digest(observed),
                    resource_input_sha256=stage['input_sha256'], producer_catalog_sha256=stage['producer_catalog_sha256'])
                new_stage = {key: deepcopy(stage[key]) for key in ('document', 'input_sha256', 'input_ref',
                    'joint_input_sha256', 'joint_result_sha256', 'producer_catalog_sha256')}
                profile = stage_profile(new_stage)
            new_op = deepcopy(source)
            new_op.update(id=str(uuid4()), kind='joint-plan-resource-recovery', status='running', error=None,
                created_at=now, deadline_at=min(now + request['timeout_seconds'], request['execution_deadline_at']),
                version_id=str(uuid4()), cancel_requested=False, cancel_attempts=0, next_cancel_at=0.0,
                phase='resource-plan', resource_recovery=lineage)
            new_stage.update(operation_id=str(uuid4()), status='pending', job_id=None, submit_attempted=False,
                stop_proven=True, cancel_attempts=0, next_cancel_at=0, error=None)
            new_op['resource_planning'] = new_stage
            new_version = deepcopy(version)
            new_version.update(id=new_op['version_id'], operation_id=new_op['id'], created_at=now, resource_recovery=lineage,
                resource_planning=dict(status='pending', profile=profile, origin='agent_resource_planner',
                    operation_id=new_stage['operation_id']))
            self._capacity(db, project_id, extra_bytes=_size(new_op) + _size(new_version), active_delta=1,
                reserve_bytes=new_op.get('output_reserve_bytes', OUTPUT_RESERVE_BYTES))
            db.execute('INSERT INTO joint_plan_operations VALUES (?, ?, ?, ?, ?, ?)',
                (new_op['id'], owner, project_id, idem, fingerprint, _json(new_op)))
            db.execute('INSERT INTO joint_plan_versions VALUES (?, ?, ?, ?, ?)',
                (new_version['id'], owner, project_id, new_op['id'], _json(new_version)))
            project = self.store._project(db, owner, project_id)
            self.store._save(db, project)
            return self._public(new_op)

    def prepare(self, operation_id, adapter=None):
        """Freeze optional published methods before the one paid Agent submit.

        The adapter's durable ledger reuses the same intent across crashes.
        No HTTP request runs while holding the project database transaction.
        """
        op = self.operation(operation_id)
        if op['status'] not in ACTIVE or op['method_prepared'] or op['cancel_requested']:
            return op
        content = self._content_from_document(op['document'])
        snapshot = None
        if adapter is not None and (op.get('library_binding', {}).get('use_wikiskill', True)
                or callable(getattr(adapter, 'pin', None))):
            task = planning_method_task(content)
            consumer_id = op.get('planning_consumer_id', 'video-joint-plan:' + op['id'])
            snapshot = adapter.freeze(op['owner'], consumer_id, task,
                content['allowed_engines'], **(dict(library_binding=op['library_binding'], discovery_only=True)
                    if 'library_binding' in op else {}))
        with self.store.transaction() as db:
            current = self._op(db, operation_id)
            if current['status'] not in ACTIVE or current['method_prepared'] or current['cancel_requested']:
                return current
            old_size = _size(current)
            updates = (dict(skill_catalog=snapshot['catalog'], method_delivery=None)
                if snapshot is not None and 'catalog' in snapshot else dict(method_delivery=snapshot))
            current['document'] = validate_joint_plan_input(dict(current['document'], **updates))
            current.update(method_prepared=True, input_sha256=digest(current['document']))
            self._capacity(db, current['project_id'], extra_bytes=_size(current) - old_size)
            self._write_op(db, current)
            return current

    @staticmethod
    def _content_from_document(document):
        return {key: value for key, value in document.items() if key not in {'method_delivery', 'skill_catalog'}}

    def freeze_staged(self, operation_id, route_bindings):
        from agent_service.profiles.video_joint_plan_staged import (
            STAGED_INSTRUCTION_REVISION, PROMPT_SHA256S, SILENT_PROMPT_SHA256S, SILENT_PREFAB_PROMPT_SHA256S,
        )
        from agent_service.profiles.video_joint_plan_staged_contract import make_creative_input

        source = self.operation(operation_id)
        sound_references = []
        if (self.staged_sound_references is not None and source['status'] in ACTIVE
                and not source['cancel_requested']
                and 'staged_revision' not in source
                and 'visual_replan' not in source
                and 'creative_input_sha256' not in source['staged']
                and 'silent_brief' not in source['staged']['binding']
                and source['staged']['binding'].get('use_wikiskill', True)):
            sound_references = self.staged_sound_references(source['owner'], source['document'])
        with self.store.transaction() as db:
            op = self._op(db, operation_id)
            staged = op['staged']
            if op['status'] not in ACTIVE or op['cancel_requested'] or 'creative_input_sha256' in staged:
                return op
            _require(op['method_prepared'] and staged['phase'] == 'creative', 'joint_plan_staged_input_not_ready', 409)
            old_size = _size(op)
            old_reserve = op['output_reserve_bytes']
            if 'recording_first' in staged or 'silent_brief' in staged['binding']:
                from agent_service.profiles.video_joint_plan_direction import DIRECTION_PROMPT_SHA256S
                staged['binding']['direction_prompt_sha256s'] = deepcopy(DIRECTION_PROMPT_SHA256S)
                from agent_service.profiles.video_storyboard_narrative import STORYBOARD_NARRATIVE_REVISION
                staged['binding']['storyboard_narrative_revision'] = STORYBOARD_NARRATIVE_REVISION
                if 'staged_revision' not in op and 'visual_replan' not in op:
                    from agent_service.profiles.video_director_framing import freeze_director_framing
                    freeze_director_framing(staged['binding'])
            if 'staged_revision' in op:
                self._freeze_staged_revision(db, op, route_bindings)
            elif 'visual_replan' in op:
                project = self.store._project(db, op['owner'], op['project_id'])
                _require(self._binding(project) == op['input_binding_sha256'], 'joint_plan_stale', 409)
                staged['binding']['agent_routes'] = deepcopy(route_bindings)
                visual_planning.bind_storyboard(op)
                if op['visual_replan']['recheck_writing']:
                    reviews.queue_writing(op, reused=True)
                else:
                    reviews.require_writing(op)
            else:
                staged['binding'].update(agent_routes=deepcopy(route_bindings),
                    instruction_revision=STAGED_INSTRUCTION_REVISION, prompt_sha256s=deepcopy(PROMPT_SHA256S),
                    sound_references=sound_references)
                if 'silent_brief' in staged['binding']:
                    prompts = SILENT_PREFAB_PROMPT_SHA256S if 'silent_python2d' in staged['binding'] else SILENT_PROMPT_SHA256S
                    staged['binding']['silent_prompt_sha256s'] = deepcopy(prompts)
                if whole_film_direction.enabled(staged):
                    whole_film_direction.fit_references(staged['binding'])
                creative_input = make_creative_input(op['document'], staged['binding'])
                staged['creative_input_sha256'] = digest(creative_input)
            self._capacity(db, op['project_id'], extra_bytes=_size(op) - old_size
                           + op['output_reserve_bytes'] - old_reserve)
            self._write_op(db, op)
            return op

    def _staged_revision_parent(self, db, op):
        version = self._version(db, op['owner'], op['refinement']['version_id'])
        staged = op['staged']
        _require(version['operation_id'] == staged['parent_operation_id']
                 and digest(version['result']) == staged['parent_result_sha256']
                 and version.get('staged_adaptation', {}).get('draft_sha256') == staged['parent_draft_sha256'],
                 'joint_plan_creative_reuse_parent_changed', 409)
        return version, self._op(db, staged['parent_operation_id'], op['owner'])

    def _freeze_staged_revision(self, db, op, route_bindings):
        from agent_service.profiles.video_joint_plan_staged_contract import make_creative_input, make_creative_result

        project = self.store._project(db, op['owner'], op['project_id'])
        _require(self._binding(project) == op['input_binding_sha256'], 'joint_plan_stale', 409)
        staged = op['staged']
        _require(staged['binding']['agent_routes'] == route_bindings, 'joint_plan_staged_route_changed', 409)
        version, parent = self._staged_revision_parent(db, op)
        creative_input = make_creative_input(op['document'], staged['binding'],
            recording_timeline=staged.get('recording_timeline'))
        step = op['staged_revision']['restart_step']
        records = rebuild_creative_prefix(parent, version, creative_input, restart_step=step)
        if op['staged_revision'].get('restructure_segment'):
            from .segment_storyboard_revision import technical_source
            staged['technical_revision_source'] = technical_source(self, version, op['staged_revision']['segment_id'])
        staged['independent']['steps'] = records
        staged['creative_input_sha256'] = digest(creative_input)
        if 'script_editorial_skill' in op and step in ('storyboard', 'technical'):
            reviews.queue_writing(op, reused=True)
        if step == 'technical':
            output = make_creative_result(creative_input, {
                name: record['stage']['result'] for name, record in records.items()})
            if {'segment_id', 'shot_id'} & set(op['staged_revision']):
                staged['technical_revision_source'] = self._technical_revision_source(version)
            self._finish_staged_creation(db, op, creative_input, output)
            for record in records.values():
                record['stage'].pop('result')

    @staticmethod
    def _technical_revision_source(version, *, affected_segments=None):
        from agent_service.profiles.video_joint_plan_staged_contract import TECHNICAL_REVISION_SOURCE_SCHEMA

        mapping = version['staged_adaptation']['mapping']
        groups = []
        fields = ('shot_ids', 'narration_start', 'narration_end', 'recording_mode')
        for group, scene in zip(mapping['scenes'], version['result']['scenes'], strict=True):
            if affected_segments is not None and group['segment_id'] in affected_segments:
                continue
            groups.append(dict({key: group[key] for key in fields}, rendering_choices=scene['rendering_choices'],
                options=[{key: value for key, value in option.items() if key != 'preview_status'}
                         for option in group['options']]))
            if 'layer_program' in group:
                groups[-1]['layer_program'] = deepcopy(group['layer_program'])
        source = dict(schema_version=TECHNICAL_REVISION_SOURCE_SCHEMA,
                      shot_selections=mapping['shot_selections'], scene_groups=groups)
        if affected_segments is not None:
            preserved = {shot_id for group in groups for shot_id in group['shot_ids']}
            source.update(affected_segment_ids=affected_segments,
                shot_selections=[row for row in mapping['shot_selections'] if row['shot_id'] in preserved])
        return source

    @staticmethod
    def staged_input(op):
        from agent_service.profiles.video_joint_plan_staged_contract import make_creative_input, make_technical_input

        staged = op['staged']
        creative_input = make_creative_input(op['document'], staged['binding'],
                                             recording_timeline=staged.get('recording_timeline'))
        creative_sha = staged['creative_input_sha256']
        _require(digest(creative_input) == creative_sha, 'joint_plan_staged_input_changed', 409)
        if staged['phase'] == 'creative':
            independent = staged.get('independent')
            if independent is None:
                return creative_input, creative_sha
            from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_input

            prior = {step: record['stage']['result'] for step, record in independent['steps'].items()
                     if record['status'] in ('confirmed', 'skipped') and step != independent['current_step']}
            step_input = make_creative_step_input(creative_input, independent['current_step'], prior,
                                                   feedback=independent.get('feedback'))
            return step_input, digest(step_input)
        creative_result = staged['creative_result']
        _require(digest(creative_result) == staged['creative_result_sha256'], 'joint_plan_staged_result_changed', 409)
        technical_input = make_technical_input(creative_input, creative_result,
            revision_source=staged.get('technical_revision_source'), animatic=staged.get('animatic'),
            technical_binding=staged.get('technical_binding'))
        technical_sha = staged['technical_input_sha256']
        _require(digest(technical_input) == technical_sha, 'joint_plan_staged_input_changed', 409)
        return technical_input, technical_sha

    @staticmethod
    def _reset_staged_job(op):
        op.update(status='queued', error=None, job_id=None, input_ref=None, submit_attempted=False,
                  cancel_attempts=0, next_cancel_at=0.0)

    def _visual_planning(self, db, project, op, binding, head):
        """Expose the confirmed clock independently of the last visual job's status."""
        staged = op.get('staged', {})
        independent = staged.get('independent', {})
        state = staged.get('recording_first', {})
        adopted = bool(op.get('version_id') and op['version_id'] == head['version_id'])
        expected = head['applied_binding_sha256'] if adopted else op.get('input_binding_sha256')
        if (not self.recording_first_enabled or not self.staged_independent_enabled
                or not project.get('workflow_brief_confirmed') or project.get('workflow_mode') != 'manual'
                or binding != expected or state.get('status') != 'confirmed' or not state.get('timeline_sha256')
                or not independent.get('manual') or not staged.get('recording_timeline')):
            return None
        try:
            outputs = visual_planning.check_source(db, op)
        except ServiceError:
            return None
        fork = op['status'] in TERMINAL
        ready = (op['status'] == 'running' and not op['cancel_requested'] and time.time() < op['deadline_at']
                 and independent.get('awaiting_step') == 'visual_planning')
        token = None
        if ready or (fork and op.get('error') != 'submission_unconfirmed'):
            token = digest(dict(operation_id=op['id'], status=op['status'], revision=project['revision'],
                binding=binding, head=head['version_id'], timeline=state['timeline_sha256'],
                writing=digest(outputs), dispatch=stage_dispatch_id(op)))
        return dict(token=token, style=outputs['script']['visual_style'], pending=not adopted, requires_grant=fork)

    def start_visual_planning(self, owner, operation_id, token, style, *, confirmed_holds=None,
                              visual_cast=None, transaction=None):
        style = style.strip()
        _require(0 < len(style) <= 1200, 'joint_plan_visual_style_invalid')
        _require(visual_cast in (None, 'auto', 'none'), 'joint_plan_visual_cast_invalid')
        from contextlib import nullcontext
        with (self.store.transaction() if transaction is None else nullcontext(transaction)) as db:
            source = self._op(db, operation_id, owner)
            pid = source['project_id']
            project = self.store._project(db, owner, pid)
            binding = self._binding(project)
            latest = self._latest_operation(db, owner, pid)
            visual = self._visual_planning(db, project, source, binding, self._head(db, owner, pid))
            _require(latest['id'] == operation_id and visual and token and token == visual['token'],
                     'joint_plan_visual_planning_unavailable', 409)
            fork = visual['requires_grant']
            if fork:
                self._check_operation_capacity(db, owner, pid)
                self.store._project_delete_busy(db, pid)
                # Keep the old head intact until explicit adoption. Block starting
                # new production from that head while a replacement is pending.
                if project.get('joint_plan') and not project.get('workflow_needs_plan'):
                    project['workflow_needs_plan'] = True
                    self.store._save(db, project)
            if visual_cast is not None and project.get('workflow_brief_visual_cast', 'auto') != visual_cast:
                self.store._project_delete_busy(db, pid, allow_paused_production=True,
                    exclude_joint_plan_operation=operation_id)
                project['workflow_brief_visual_cast'] = visual_cast
                if visual_cast == 'none':
                    project.pop('auto_publish_cast', None)
                self.store._save(db, project)
                binding = self._binding(project)
            op = visual_planning.revise(db, source, project, binding, style, fork=fork, confirmed_holds=confirmed_holds)
            self._reset_staged_job(op)
            if fork:
                now = time.time()
                op.update(created_at=now, deadline_at=now + JOINT_PLAN_BUDGET_SECONDS,
                          output_reserve_bytes=SKILL_OUTPUT_RESERVE_BYTES + STAGED_CREATIVE_RESERVE_BYTES)
                self._capacity(db, pid, extra_bytes=_size(op), active_delta=1, reserve_bytes=op['output_reserve_bytes'])
                db.execute('INSERT INTO joint_plan_operations VALUES(?,?,?,?,?,?)',
                    (op['id'], owner, pid, 'visual-planning-' + token, digest(dict(token=token, style=style)), _json(op)))
            else:
                self._capacity(db, pid, extra_bytes=_size(op) - _size(source))
                self._write_op(db, op)
            return self._public(op)

    def _creative_retry_token(self, project, op):
        """Only retry an acknowledged stop. A missing submit response is ambiguous."""
        from agent_service.profiles.video_joint_plan_staged_contract import CREATIVE_PARTIAL_REASONS

        staged = op.get('staged', {})
        independent = staged.get('independent', {})
        partial = staged.get('creative_partial', {})
        result = partial.get('result', {})
        receipt = partial.get('receipt', {})
        if (not self.staged_independent_enabled or not independent.get('manual')
                or project.get('workflow_mode') != 'manual' or not project.get('workflow_brief_confirmed')
                or op['status'] != 'needs_input' or op.get('cancel_requested') or op.get('version_id')
                or op.get('editorial_review') or op.get('resource_planning')
                or staged.get('phase') != 'creative' or independent.get('awaiting_step')
                or not op.get('job_id') or receipt.get('job_id') != op['job_id']
                or staged.get('creative_job_id') != op['job_id']
                or result.get('blocked_step') != independent.get('current_step')
                or result.get('reason') not in CREATIVE_PARTIAL_REASONS or result['reason'] != op['error']
                or partial.get('result_sha256') != digest(result)):
            return None
        return digest(dict(operation_id=op['id'], dispatch=stage_dispatch_id(op), job_id=op['job_id'],
            project_binding=op['input_binding_sha256'], step=independent['current_step'],
            partial=partial['result_sha256'], feedback=independent.get('feedback'), receipt=receipt))

    def _creative_retry_source(self, db, owner, operation_id):
        op = self._op(db, operation_id, owner)
        pid = op['project_id']
        project = self.store._project(db, owner, pid)
        _require(self._binding(project) == op['input_binding_sha256'], 'joint_plan_stale', 409)
        unavailable = 'joint_plan_creative_retry_unavailable'
        token = self._creative_retry_token(project, op)
        _require(token, unavailable, 409)
        latest = self._latest_operation(db, owner, pid)
        if latest['id'] == operation_id:
            return op, None, dict(creative_retry_token=token)

        # A replacement draft may have been requested before step retry existed.
        # Require explicit consent for the exact, untouched, unconfirmed draft.
        pending = latest.get('staged', {}).get('independent', {})
        script = pending.get('steps', {}).get('script', {})
        previous = self._latest_operation(db, owner, pid, offset=1)
        _require(previous and previous['id'] == operation_id
                 and op['staged']['independent']['current_step'] == 'script'
                 and latest.get('input_binding_sha256') == op['input_binding_sha256']
                 and latest['status'] in ('running', 'timed_out') and not latest.get('cancel_requested')
                 and not latest.get('version_id') and not latest.get('editorial_review')
                 and pending.get('manual') and pending.get('awaiting_step') == 'script'
                 and pending.get('jobs') == 1 and script.get('status') == 'validated'
                 and not latest['staged'].get('recording_first', {}).get('calls'), unavailable, 409)
        checksum = script['stage']['output_sha256']
        return op, latest, dict(creative_retry_token=digest([token, latest['id'], checksum]),
                                shelve_script_sha256=checksum)

    def creative_retry_options(self, owner, operation_id):
        with self.store.transaction() as db:
            return self._creative_retry_source(db, owner, operation_id)[2]

    def retry_creative(self, owner, operation_id, request, *, gateway):
        from agent_service.profiles.video_joint_plan_staged_contract import validate_creative_partial_result

        def source(db):
            op, pending, expected = self._creative_retry_source(db, owner, operation_id)
            _require(request == expected, 'joint_plan_creative_retry_unavailable', 409)
            return op, pending

        # Route discovery can involve network I/O. Recheck both drafts after it.
        with self.store.transaction() as db:
            source(db)
        route = gateway.binding(time.time() + JOINT_PLAN_BUDGET_SECONDS)
        with self.store.transaction() as db:
            op, pending = source(db)
            _require(route == stage_route(op, 'creative'), 'joint_plan_staged_route_changed', 409)
            staged = op['staged']
            independent = staged['independent']
            document, checksum = self.staged_input(op)
            _require((op.get('input_ref') or {}).get('sha256') == checksum,
                     'joint_plan_staged_input_changed', 409)
            partial = staged['creative_partial']
            checked = validate_creative_partial_result(partial['result'], document['creative_input'])
            _require(checked['stages'] == document['prior'] and checked['blocked_step'] == document['step'],
                     'joint_plan_creative_result_binding_mismatch', 409)
            if staged.get('recording_timeline'):
                candidate_recording.for_adoption(db, op, owner, op['project_id'])
            if pending:
                pending.update(status='cancelled', superseded_by=op['id'])
                self._write_op(db, pending)
            self._check_operation_capacity(db, owner, op['project_id'], new_operation=False)
            old_size = _size(op)
            # A transport attempt is not a new user revision. Keep jobs and the
            # remaining narration/storyboard slots unchanged. Retain the receipt
            # without duplicating the already stored prior stages.
            attempt = dict(step=document['step'], dispatch_id=stage_dispatch_id(op), job_id=op['job_id'],
                deadline_at=op['deadline_at'], error=op['error'], input_sha256=checksum,
                result_sha256=partial['result_sha256'], receipt=partial['receipt'])
            if pending:
                attempt.update(shelved_operation_id=pending['id'], shelved_sha256=request['shelve_script_sha256'])
            op.setdefault('creative_retry_history', []).append(attempt)
            staged.pop('creative_job_id')
            staged.pop('creative_partial')
            independent['dispatch_id'] = str(uuid4())
            self._reset_staged_job(op)
            op['retry_started_at'] = time.time()
            op['deadline_at'] = op['retry_started_at'] + JOINT_PLAN_BUDGET_SECONDS
            self._capacity(db, op['project_id'], extra_bytes=_size(op) - old_size, active_delta=1,
                           reserve_bytes=op['output_reserve_bytes'])
            self._write_op(db, op)
            return self._public(op)

    def _technical_retry_token(self, db, project, op):
        """Offer a single retry for this dispatch of a confirmed, recorded storyboard."""
        staged = op.get('staged', {})
        independent = staged.get('independent', {})
        recording = staged.get('recording_first', {})
        if (op['status'] not in ('timed_out', 'failed') or op.get('cancel_requested') or op.get('version_id')
                or op.get('editorial_review') or op.get('resource_planning')
                or op.get('error') == 'submission_unconfirmed'
                or not self.recording_first_enabled or not self.staged_independent_enabled
                or project.get('workflow_mode') != 'manual' or not project.get('workflow_brief_confirmed')
                or staged.get('phase') != 'technical' or not staged.get('technical_input_sha256')
                or independent.get('awaiting_step') or recording.get('status') != 'confirmed'
                or not recording.get('timeline_sha256') or not recording.get('units')
                or any(independent.get('steps', {}).get(step, {}).get('status') != 'confirmed'
                       for step in ('script', 'narration', 'storyboard'))):
            return None
        try:
            reviews.require_writing(op)
            proof = candidate_recording.require_active_timeline(
                db, op['owner'], op['project_id'], recording['timeline_sha256'])
        except ServiceError:
            return None
        if (proof['operation_id'] != op['id'] or proof['units'] != recording['units']
                or proof['timeline'] != staged.get('recording_timeline')):
            return None
        return digest(dict(operation_id=op['id'], dispatch_id=stage_dispatch_id(op),
                           technical_input_sha256=staged['technical_input_sha256'],
                           timeline_sha256=recording['timeline_sha256']))

    def _technical_retry_source(self, db, owner, operation_id, token):
        op = self._op(db, operation_id, owner)
        project = self.store._project(db, owner, op['project_id'])
        _require(self._binding(project) == op['input_binding_sha256'], 'joint_plan_stale', 409)
        latest = self._latest_operation(db, owner, op['project_id'])
        _require(latest['id'] == operation_id and token and token == self._technical_retry_token(db, project, op),
                 'joint_plan_technical_retry_unavailable', 409)
        return op

    def retry_technical(self, owner, operation_id, token, *, technical_gateway):
        from .joint_plan_gateway import require_technical_retry_route

        # Never hold a database transaction over a network preflight. Recheck
        # the single-use token and project after the gateway returns.
        with self.store.transaction() as db:
            self._technical_retry_source(db, owner, operation_id, token)
        route = technical_gateway.binding(time.time() + JOINT_PLAN_BUDGET_SECONDS)
        with self.store.transaction() as db:
            op = self._technical_retry_source(db, owner, operation_id, token)
            project_id = op['project_id']
            previous = stage_route(op, 'technical')
            require_technical_retry_route(previous, route)
            self._check_operation_capacity(db, owner, project_id, new_operation=False)
            # Verify the actual audio, alignment, and exact frozen inputs before
            # allowing another paid submit. GET only checks the stored proof.
            candidate_recording.for_adoption(db, op, owner, project_id)
            self.staged_input(op)
            old_size = _size(op)
            attempt = {key: op.get(key) for key in ('job_id', 'status', 'deadline_at', 'error', 'input_sha256')}
            attempt.update(dispatch_id=stage_dispatch_id(op), technical_input_sha256=op['staged']['technical_input_sha256'],
                           route=previous, next_dispatch_id=str(uuid4()), next_route=route)
            op.setdefault('technical_retry_history', []).append(attempt)
            op['staged']['technical_dispatch_id'] = attempt['next_dispatch_id']
            self._reset_staged_job(op)
            op['retry_started_at'] = time.time()
            op['deadline_at'] = op['retry_started_at'] + JOINT_PLAN_BUDGET_SECONDS
            self._capacity(db, project_id, extra_bytes=_size(op) - old_size, active_delta=1,
                           reserve_bytes=op['output_reserve_bytes'])
            self._write_op(db, op)
            return self._public(op)

    def _finish_staged_creation(self, db, op, creative_input, result):
        from agent_service.profiles.video_joint_plan_staged_contract import make_technical_input

        _require(_size(result) <= STAGED_CREATIVE_RESERVE_BYTES - 8192, 'joint_plan_creative_result_too_large', 413)
        store = getattr(self, 'animatic_store', None)
        timeline = creative_input.get('recording_timeline')
        op['staged'].pop('animatic', None)
        if store and timeline:
            board = next(s['result'] for s in result['stages'] if s['step'] == 'storyboard')
            pairs = {(s['segment_id'], s['shot_id']) for s in board.get('shots', [])}
            selected = [row for row in store.selected_with_db(db, op['owner'], op['project_id'])
                        if (row['segment_id'], row['shot_id']) in pairs]
            if selected:
                op['staged']['animatic'] = [dict(segment_id=r['segment_id'], shot_id=r['shot_id'],
                    recording_sha256=r['audio']['audio_sha256'], selection_id=r['selection_id'],
                    beats=r['selected_beat_details'], acceptance_conditions=r['acceptance_conditions'])
                    for r in selected]
        # Reopened storyboards already have a frozen technical choice. For older
        # jobs this is the absence of a binding, even after a configuration change.
        if (not op.get('returned_storyboards') and 'technical_input_sha256' not in op['staged']
                and 'direction_prompt_sha256s' in creative_input['binding']
                and os.environ.get('VIDEO_WORKBENCH_TECHNICAL_VISIBILITY') == '1'):
            from agent_service.profiles.video_technical_visibility import TECHNICAL_VISIBILITY_REVISION
            op['staged']['technical_binding'] = dict(technical_visibility_revision=TECHNICAL_VISIBILITY_REVISION)
        technical_input = make_technical_input(creative_input, result,
            revision_source=op['staged'].get('technical_revision_source'), animatic=op['staged'].get('animatic'),
            technical_binding=op['staged'].get('technical_binding'))
        op['staged'].update(phase='technical', creative_job_id=op['job_id'], creative_result=deepcopy(result),
            creative_result_sha256=digest(result), technical_input_sha256=digest(technical_input))
        if op.get('returned_storyboards'):
            # The first technical job used the candidate ID. Subsequent drafts
            # need separate idempotency keys, while the recording owner stays stable.
            dispatch = str(uuid4())
            op['staged']['independent']['dispatch_id'] = dispatch
            op['staged']['technical_dispatch_id'] = dispatch
        op['output_reserve_bytes'] -= STAGED_CREATIVE_RESERVE_BYTES
        JointPlanStore._reset_staged_job(op)

    def _advance_independent_step(self, db, op, creative_input):
        from agent_service.profiles.video_joint_plan_staged_contract import (
            CREATIVE_STAGES, changed_narration_segments, make_creative_result,
        )

        independent = op['staged']['independent']
        step = independent['current_step']
        index = CREATIVE_STAGES.index(step)
        if step == 'narration':
            check = self._pending_narration_check(op['staged'])
            if check and check['status'] == 'blocked':
                raise ServiceError(next(row['error'] for row in check['segments'] if row['error']), 422)
        if step == reviews.writing_step(op['staged']) or step == 'storyboard':
            reviews.require_writing(op)
        independent['steps'][step]['status'] = 'confirmed'
        independent.pop('awaiting_step', None)
        independent.pop('feedback', None)
        if step == 'narration' and 'recording_first' in op['staged'] and 'recording_timeline' not in op['staged']:
            candidate_recording.prepare(op)
            candidate_recording.offer_reuse(db, op)
            return
        if step == 'script' and 'silent_brief' in creative_input['binding']:
            from agent_service.profiles.video_joint_plan_staged_contract import creative_stage_input_sha256

            script = independent['steps']['script']['stage']['result']
            skipped = dict(step='narration', result=deepcopy(SKIPPED_NARRATION),
                input_sha256=creative_stage_input_sha256(creative_input, 'narration', {'script': script}),
                output_sha256=digest(SKIPPED_NARRATION))
            independent['steps']['narration'] = dict(status='skipped', job_id=None, stage=skipped)
            index += 1
        if index + 1 == len(CREATIVE_STAGES):
            outputs = {name: independent['steps'][name]['stage']['result'] for name in CREATIVE_STAGES}
            result = make_creative_result(creative_input, outputs)
            self._finish_staged_creation(db, op, creative_input, result)
            # The final creative receipt holds the same results.
            for record in independent['steps'].values():
                record['stage'].pop('result')
        else:
            # A recording-stage script restart needs script + narration + storyboard
            # after the two original writing jobs. Reserve the extra slot for that board.
            limit = self._creative_limit(op) + int(independent.get('recording_script_restart', False))
            _require(independent['jobs'] < limit, 'joint_plan_creative_job_budget_exhausted', 409)
            if step == 'narration' and op.get('staged_revision', {}).get('restart_step') == 'narration':
                version, parent = self._staged_revision_parent(db, op)
                previous = {row['step']: row['result'] for row in parent['staged']['creative_result']['stages']}
                narration = independent['steps']['narration']['stage']['result']
                affected = changed_narration_segments(previous['narration'], narration)
                independent['feedback'] = dict(notes=op['refinement']['notes'],
                    previous_result=previous['storyboard'], previous_narration=previous['narration'])
                op['staged']['technical_revision_source'] = self._technical_revision_source(version,
                    affected_segments=affected)
            independent.update(current_step=CREATIVE_STAGES[index + 1], dispatch_id=str(uuid4()),
                               jobs=independent['jobs'] + 1)
            self._reset_staged_job(op)

    def _complete_independent_step(self, db, op, result):
        from agent_service.profiles.video_joint_plan_staged_contract import (
            validate_creative_step_result, validate_narration_storyboard_scope,
        )

        independent = op['staged']['independent']
        step_input, _ = self.staged_input(op)
        checked = validate_creative_step_result(result, step_input)
        step = independent['current_step']
        output = checked['stage']['result']
        if 'feedback' in independent:
            feedback = independent['feedback']
            if step == 'script' and 'staged_revision' in op:
                original = feedback['previous_result']
                _require([row['segment_id'] for row in original['segments']]
                         == [row['segment_id'] for row in output['segments']]
                         and original['visual_style'] == output['visual_style'],
                         'joint_plan_staged_revision_brief_change_required', 409)
            self._validate_targeted_step_revision(step, output, feedback)
            if feedback.get('restructure_segment'):
                from agent_service.profiles.video_joint_plan_segment_revision import validate_segment_storyboard
                validate_segment_storyboard(feedback['previous_result'], output, feedback['segment_id'],
                    events=op['staged']['binding']['segment_revision']['required_events'])
        revision_source = op['staged'].get('technical_revision_source', {})
        if step == 'storyboard' and 'affected_segment_ids' in revision_source and not op.get('staged_revision', {}).get('restructure_segment'):
            _, parent = self._staged_revision_parent(db, op)
            previous = parent['staged']['creative_result']['stages'][2]['result']
            validate_narration_storyboard_scope(previous, output, revision_source['affected_segment_ids'])
        independent['steps'][step] = dict(status='validated', job_id=op['job_id'], stage=checked['stage'])
        if 'script_editorial_skill' in op and step == reviews.writing_step(op['staged']):
            reviews.queue_writing(op)
        elif independent['manual']:
            independent['awaiting_step'] = step
            op['status'] = 'running'
        else:
            self._advance_independent_step(db, op, step_input['creative_input'])

    @staticmethod
    def _validate_targeted_step_revision(step, result, feedback):
        target = feedback.get('shot_id') or feedback.get('segment_id')
        if target is None:
            return
        previous = feedback['previous_result']
        if feedback.get('restructure_segment'):
            from agent_service.profiles.video_joint_plan_segment_revision import validate_segment_storyboard
            _require(step == 'storyboard' and feedback.get('segment_id') and not feedback.get('shot_id'))
            validate_segment_storyboard(previous, result, feedback['segment_id'])
            return
        rows_key = 'shots' if step == 'storyboard' else 'segments'
        id_key = 'shot_id' if feedback.get('shot_id') else 'segment_id'
        # Freeze rows outside the selected segment or shot and preserve ordered identities.
        identity = 'shot_id' if step == 'storyboard' else 'segment_id'
        before, after = previous[rows_key], result[rows_key]
        _require([row[identity] for row in before] == [row[identity] for row in after]
            and all(old.get(id_key) == new.get(id_key) and (old[id_key] == target or old == new)
                    for old, new in zip(before, after, strict=True)), 'joint_plan_refinement_outside_target', 409)
        other_fields = set(previous) | set(result)
        if step == 'storyboard':
            from agent_service.profiles.video_joint_plan_direction import unchanged_direction_outside
            editable = {row['shot_id'] for row in before if row[id_key] == target}
            _require(unchanged_direction_outside(previous, result, editable),
                     'joint_plan_refinement_outside_target', 409)
            other_fields.discard('direction')
        _require(all(previous.get(key) == result.get(key) for key in other_fields - {rows_key, 'wikiskill_uses'}),
                 'joint_plan_refinement_outside_target', 409)
        segment = feedback.get('segment_id')
        if segment is None:
            segment = next(row['segment_id'] for row in before if row['shot_id'] == target)
        _require([row for row in previous.get('wikiskill_uses', ()) if row['segment_id'] != segment]
            == [row for row in result.get('wikiskill_uses', ()) if row['segment_id'] != segment],
            'joint_plan_refinement_outside_target', 409)

    @staticmethod
    def _reserve_narration_repair(op, check):
        previous = op['staged']['independent']['steps']['narration']
        op.setdefault('narration_repairs', []).append(dict(job_id=previous['job_id'],
            output_sha256=previous['stage']['output_sha256'], deadline_at=op['deadline_at'],
            blocked=[row['segment_id'] for row in check['segments'] if row['error']]))
        op['retry_started_at'] = time.time()
        op['deadline_at'] = op['retry_started_at'] + JOINT_PLAN_BUDGET_SECONDS

    def review_creative_step(self, owner, operation_id, step, request):
        from agent_service.profiles.video_joint_plan_staged_contract import CREATIVE_STAGES

        with self.store.transaction() as db:
            op = self._op(db, operation_id, owner)
            project = self.store._project(db, owner, op['project_id'])
            independent = op.get('staged', {}).get('independent')
            _require(independent is not None, 'joint_plan_creative_step_not_available', 409)
            fingerprint = digest(dict(step=step, request=request))
            if fingerprint in independent['reviews']:
                return self._public(op)
            check = self._pending_narration_check(op['staged']) if step == 'narration' else None
            repair = (request['action'] == 'revise' and self._can_repair_narration(op, check)
                and any(row['error'] and request.get('segment_id', row['segment_id']) == row['segment_id']
                        for row in check['segments']))
            resume = request['action'] == 'confirm' and self._can_resume_narration(op, check)
            board_resume = (step == 'storyboard' and request['action'] == 'confirm'
                            and self._resume_storyboard_allowed(db, project, op))
            revise = request['action'] == 'revise' and self._can_revise_reviewed_narration(op, check)
            _require((board_resume or repair or resume or revise or op['status'] in ACTIVE and time.time() < op['deadline_at'])
                and not op['cancel_requested']
                and independent.get('awaiting_step') == step, 'joint_plan_creative_step_not_available', 409)
            _require(self._binding(project) == op['input_binding_sha256'], 'joint_plan_stale', 409)
            record = independent['steps'][step]['stage']
            _require(record['output_sha256'] == request['expected_output_sha256'],
                     'joint_plan_creative_step_conflict', 409)
            previous_size = _size(op) + (op['output_reserve_bytes'] if op['status'] in ACTIVE else 0)
            if board_resume or repair or resume or revise:
                # Reopening a review always requires the latest matching candidate.
                _require(self._narration_review_enabled(project)
                         and self._latest_operation(db, owner, op['project_id'])['id'] == operation_id,
                         'joint_plan_creative_step_not_available', 409)
                if op['status'] not in ACTIVE:
                    self._check_operation_capacity(db, owner, op['project_id'], new_operation=False)
                if repair:
                    self._reserve_narration_repair(op, check)
                if revise:
                    reviews.require_writing(op)
                    previous = independent['steps']['narration']
                    op['narration_revision'] = dict(job_id=previous['job_id'], stage=record,
                        deadline_at=op['deadline_at'], notes=request.get('notes'),
                        extra_job=independent['jobs'] + 2 > self._creative_limit(op))
                if board_resume:
                    op['storyboard_review_resumed'] = dict(deadline_at=op['deadline_at'],
                        output_sha256=record['output_sha256'])
                if board_resume or resume or (revise and (op['status'] == 'timed_out' or time.time() >= op['deadline_at'])):
                    now = time.time()
                    op.update(status='running', error=None, retry_started_at=now,
                              deadline_at=now + JOINT_PLAN_BUDGET_SECONDS)
            if request['action'] == 'confirm':
                _require(set(request) == {'action', 'expected_output_sha256'},
                         'joint_plan_creative_step_feedback_invalid')
                document, _ = self.staged_input(op)
                self._advance_independent_step(db, op, document['creative_input'])
            else:
                _require(request['action'] == 'revise' and request.get('notes'),
                         'joint_plan_creative_step_feedback_invalid')
                remaining = len(CREATIVE_STAGES) - CREATIVE_STAGES.index(step)
                if step == 'script' and 'silent_brief' in op['staged']['binding']:
                    remaining -= 1
                _require(independent['jobs'] + remaining <= self._creative_limit(op),
                         'joint_plan_creative_job_budget_exhausted', 409)
                feedback = {key: request[key] for key in ('notes', 'segment_id', 'shot_id') if key in request}
                segment = feedback.get('segment_id')
                shot = feedback.get('shot_id')
                result = record['result']
                rows = result['shots' if step == 'storyboard' else 'segments']
                _require(any((segment is None or row['segment_id'] == segment)
                             and (shot is None or row.get('shot_id') == shot) for row in rows),
                         'joint_plan_creative_step_feedback_invalid')
                feedback['previous_result'] = result
                if check:
                    feedback['notes'] = candidate_recording.revision_notes(feedback['notes'], check, segment)
                if step in ('script', 'narration'):
                    reviews.clear_writing(op)
                independent.pop('awaiting_step', None)
                independent['steps'].pop(step)
                independent.update(feedback=feedback, dispatch_id=str(uuid4()), jobs=independent['jobs'] + 1)
                self._reset_staged_job(op)
            independent['reviews'].append(fingerprint)
            self._capacity(db, op['project_id'], extra_bytes=_size(op) + op['output_reserve_bytes'] - previous_size)
            self._write_op(db, op)
            return self._public(op)

    @staticmethod
    def _creative_limit(op):
        # Each explicit return from a rejected assembly authorizes narration
        # and storyboard again. It never extends the deadline or speech budget.
        return (INDEPENDENT_CREATIVE_JOB_LIMIT + 2 * len(op.get('returned_storyboards', ()))
                + len(op.get('narration_repairs', ())) + int(op.get('narration_revision', {}).get('extra_job', False))
                + int(op.get('recorded_revision', {}).get('extra_job', False)))

    def _reopen_narration(self, db, op):
        from agent_service.profiles.video_joint_plan_staged_contract import make_creative_input

        owner, project_id = op['owner'], op['project_id']
        staged = op['staged']
        state = staged['recording_first']
        independent = staged['independent']
        review = op.get('editorial_review', {})
        _require('script_editorial_skill' in op and staged['phase'] == 'technical'
                 and review.get('status') == 'revision_required' and review.get('review_kind') == 'storyboard'
                 and state['status'] == 'confirmed' and 'resource_planning' not in op
                 and not op['cancel_requested'] and time.time() < op['deadline_at'],
                 'candidate_revision_unavailable', 409)
        latest = self._latest_operation(db, owner, project_id)
        _require(latest['id'] == op['id'], 'joint_plan_stale', 409)
        self._check_operation_capacity(db, owner, project_id)
        version = self._version(db, owner, op['version_id'])
        _require(version['operation_id'] == op['id']
                 and version['editorial_review']['operation_id'] == review['operation_id']
                 and version['editorial_review']['status'] == 'revision_required',
                 'joint_plan_editorial_draft_changed', 409)
        reviews.require_writing(op)
        candidate_recording.require_active_timeline(db, owner, project_id, state['timeline_sha256'])
        # Only one current version can own an operation. Anchor the rejected
        # draft to its immutable review job and retain the original source link.
        version.update(source_operation_id=op['id'], operation_id='editorial-return:' + review['operation_id'])
        db.execute('UPDATE joint_plan_versions SET operation_id=?, document=? WHERE id=?',
                   (version['operation_id'], _json(version), version['id']))
        # Preserve the rejected version and its original audio evidence. Only
        # unchanged speech inputs may keep an aligned take on the next prepare.
        op.setdefault('returned_storyboards', []).append(dict(version_id=op['version_id'],
            editorial_review=op.pop('editorial_review'), timeline_sha256=state.pop('timeline_sha256'),
            stages={key: staged.pop(key) for key in ('creative_result', 'creative_result_sha256',
                'creative_input_sha256', 'creative_job_id', 'technical_input_sha256', 'technical_result_sha256',
                'technical_job_id', 'technical_dispatch_id') if key in staged}))
        prior = op['returned_storyboards'][-1]['stages']['creative_result']['stages']
        for row in prior[:2]:
            independent['steps'][row['step']]['stage'] = deepcopy(row)
        independent['steps'].pop('storyboard')
        independent['awaiting_step'] = 'recording_first'
        for unit in state['units']:
            unit['status'] = 'aligned'
        state.pop('total_seconds', None)
        state.pop('narration_sha256', None)
        staged.pop('recording_timeline')
        staged.update(phase='creative', creative_input_sha256=digest(make_creative_input(op['document'], staged['binding'])))
        op.update(status='running', version_id=None,
                  output_reserve_bytes=op['output_reserve_bytes'] + STAGED_CREATIVE_RESERVE_BYTES)

    def recording_action(self, owner, operation_id, request):
        from agent_service.profiles.video_joint_plan_staged_contract import make_creative_input

        with self.store.transaction() as db:
            op = self._op(db, operation_id, owner)
            staged = op.get('staged', {})
            state = staged.get('recording_first')
            _require(state is not None, 'candidate_recording_unavailable', 409)
            fingerprint = digest(request)
            history = staged.setdefault('recording_requests', [])
            if fingerprint in history:
                return self._public(op)
            if request['action'] == 'revoke':
                _require(digest(state) == request['expected_sha256'], 'candidate_recording_conflict', 409)
                candidate_recording.revoke(db, op, request)
                history.append(fingerprint)
                self._write_op(db, op)
                return self._public(op)
            independent = staged['independent']
            old_size = _size(op)
            was_active = op['status'] in ACTIVE
            action = request['action']
            project = self.store._project(db, owner, op['project_id'])
            _require(self._binding(project) == op['input_binding_sha256'], 'joint_plan_stale', 409)
            _require(digest(state) == request['expected_sha256'], 'candidate_recording_conflict', 409)
            returned = op['status'] == 'needs_input' and request['action'] == 'revise_narration'
            expired = not returned and (op['status'] == 'timed_out' or time.time() >= op['deadline_at'])
            targeted = 'segment_id' in request
            if expired or targeted:
                _require(action in ('start', 'confirm_timeline', 'revise_narration')
                         and (not targeted or action == 'revise_narration')
                         and self._manual_recording_review(op) and self._narration_review_enabled(project)
                         and self._latest_operation(db, owner, op['project_id'])['id'] == op['id'],
                         'candidate_recording_conflict', 409)
                reviews.require_writing(op)
            if expired:
                if not was_active:
                    self._check_operation_capacity(db, owner, op['project_id'], new_operation=False)
                now = time.time()
                op.update(status='running', error=None, retry_started_at=now,
                          deadline_at=now + JOINT_PLAN_BUDGET_SECONDS)
            if returned:
                self._reopen_narration(db, op)
            _require(op['status'] in ACTIVE and not op['cancel_requested'] and time.time() < op['deadline_at']
                     and independent.get('awaiting_step') == 'recording_first', 'candidate_recording_conflict', 409)
            _require('await_visuals' not in request or action == 'confirm_timeline',
                     'candidate_recording_action_invalid')
            if action in ('revise_script', 'revise_narration'):
                step = action.removeprefix('revise_')
                selecting = 'model' in request and step == 'narration' and not returned
                fields = {'action', 'expected_sha256', 'notes'} | ({'model', 'voice'} if selecting else set())
                if targeted:
                    fields.add('segment_id')
                _require(set(request) == fields and request.get('notes') and state['status'] != 'recording',
                         'candidate_revision_unavailable', 409)
                steps = independent['steps']
                feedback = dict(notes=request['notes'], previous_result=steps[step]['stage']['result'])
                if targeted:
                    # A post-listening edit may consume one additional narration job.
                    # Never borrow the last job reserved for the storyboard.
                    remaining = self._creative_limit(op) - independent['jobs']
                    _require(not selecting and not op.get('recorded_revision') and remaining >= 1
                             and state['status'] in ('awaiting_confirmation', 'duration_exceeded')
                             and any(u['segment_id'] == request['segment_id'] and u['status'] == 'aligned'
                                     for u in state['units']), 'candidate_revision_unavailable', 409)
                    feedback['segment_id'] = request['segment_id']
                    op['recorded_revision'] = dict(segment_id=request['segment_id'], notes=request['notes'],
                        job_id=steps[step]['job_id'], output_sha256=state['narration_sha256'],
                        recording_sha256=request['expected_sha256'], extra_job=remaining == 1)
                if step == 'narration':
                    result = feedback['previous_result']
                    check = (candidate_recording.select_gpu_for_revision(state, request, result) if selecting
                             else candidate_recording.narration_preflight(state, result))
                    if check and check['status'] == 'blocked' and not returned:
                        self._reserve_narration_repair(op, check)
                    feedback['notes'] = candidate_recording.revision_notes(request['notes'], check, request.get('segment_id'))
                _require(independent['jobs'] + 2 <= self._creative_limit(op), 'candidate_revision_unavailable', 409)
                reviews.clear_writing(op)
                steps.pop('narration')
                if step == 'script':
                    independent['recording_script_restart'] = True
                    steps.pop('script')
                independent.pop('awaiting_step')
                independent.update(current_step=step, feedback=feedback, jobs=independent['jobs'] + 1,
                                   dispatch_id=str(uuid4()), reviews=[])
                state.update(status='writing', revision=state['revision'] + 1)
                self._reset_staged_job(op)
            else:
                reviews.require_writing(op)
                candidate_recording.request_action(db, op, {k: v for k, v in request.items() if k != 'await_visuals'})
                if action == 'confirm_timeline':
                    creative = make_creative_input(op['document'], staged['binding'],
                                                   recording_timeline=staged['recording_timeline'])
                    staged['creative_input_sha256'] = digest(creative)
                    self._advance_independent_step(db, op, creative)
                    if request.get('await_visuals'):
                        independent['awaiting_step'] = 'visual_planning'
                        op['status'] = 'running'
            history.append(fingerprint)
            self._capacity(db, op['project_id'], extra_bytes=_size(op) - old_size,
                active_delta=int(not was_active), reserve_bytes=op['output_reserve_bytes'])
            self._write_op(db, op)
            return self._public(op)

    def candidate_preview(self, owner, operation_id, checksum):
        with self.store.transaction() as db:
            op = self._op(db, operation_id, owner)
            self.store._project(db, owner, op['project_id'])
            return candidate_recording.preview(db, op, checksum)

    def candidate_audio(self, owner, operation_id, unit_id):
        with self.store.transaction() as db:
            op = self._op(db, operation_id, owner)
            state = op.get('staged', {}).get('recording_first', {})
            _require(any(u['recording_unit_id'] == unit_id for key in ('units', 'samples')
                         for u in state.get(key, [])), 'not_found', 404)
            row = db.execute('SELECT wav FROM candidate_recordings WHERE owner=? AND operation_id=? AND unit_id=?',
                             (owner, operation_id, unit_id)).fetchone()
            _require(row is not None, 'not_found', 404)
            return row['wav']

    def complete_creative(self, operation_id, job_id, result):
        from agent_service.profiles.video_joint_plan_staged_contract import validate_creative_result

        with self.store.transaction() as db:
            op = self._op(db, operation_id)
            staged = op['staged']
            if (op['status'] not in ACTIVE or staged['phase'] != 'creative' or op['job_id'] != job_id
                    or 'editorial_review' in op):
                return self._public(op)
            old_size = _size(op)
            if op['cancel_requested']:
                op.update(status='cancelled', error=None)
            elif time.time() >= op['deadline_at']:
                op.update(status='timed_out', error='joint_plan_result_after_deadline')
            else:
                reserve = op['output_reserve_bytes']
                independent = staged.get('independent')
                if independent is not None:
                    if independent.get('awaiting_step'):
                        return self._public(op)
                    self._complete_independent_step(db, op, result)
                else:
                    document, _ = self.staged_input(op)
                    validate_creative_result(result, document)
                    self._finish_staged_creation(db, op, document, result)
                self._capacity(db, op['project_id'],
                    extra_bytes=_size(op) - old_size + op['output_reserve_bytes'] - reserve)
            self._write_op(db, op)
            return self._public(op)

    def complete_creative_partial(self, operation_id, job_id, result, receipt):
        from agent_service.profiles.video_joint_plan_staged_contract import validate_creative_partial_result

        with self.store.transaction() as db:
            op = self._op(db, operation_id)
            staged = op['staged']
            if op['status'] not in ACTIVE or staged['phase'] != 'creative' or op['job_id'] != job_id:
                return self._public(op)
            if op['cancel_requested']:
                op.update(status='cancelled', error=None)
            elif time.time() >= op['deadline_at']:
                op.update(status='timed_out', error='joint_plan_result_after_deadline')
            else:
                old_size = _size(op)
                document, _ = self.staged_input(op)
                creative_input = document.get('creative_input', document)
                checked = validate_creative_partial_result(result, creative_input)
                if document is not creative_input:
                    _require(checked['blocked_step'] == document['step'] and checked['stages'] == document['prior'],
                             'joint_plan_creative_result_binding_mismatch', 409)
                _require(type(receipt) is dict and set(receipt) == {
                    'job_id', 'attempt_id', 'manifest_sha256', 'artifact_sha256'}
                    and receipt['job_id'] == job_id and _uuid(receipt['attempt_id'])
                    and _sha(receipt['manifest_sha256']) and _sha(receipt['artifact_sha256']),
                    'joint_plan_agent_protocol_invalid', 502)
                _require(_size(checked) <= STAGED_CREATIVE_RESERVE_BYTES - 8192,
                         'joint_plan_creative_result_too_large', 413)
                staged.update(creative_job_id=job_id, creative_partial=dict(
                    result=checked, result_sha256=digest(checked), receipt=deepcopy(receipt)))
                op.update(status='needs_input', error=checked['reason'])
                self._capacity(db, op['project_id'], extra_bytes=_size(op) - old_size - op['output_reserve_bytes'])
            self._write_op(db, op)
            return self._public(op)

    def operation(self, operation_id, owner=None):
        with self.store.transaction() as db:
            op = self._op(db, operation_id, owner)
            if owner is not None:
                self.store._project(db, owner, op['project_id'])
            return op

    def public_operation(self, owner, operation_id):
        with self.store.transaction() as db:
            op = self._op(db, operation_id, owner)
            project = self.store._project(db, owner, op['project_id'])
            return self._public_for_project(db, owner, project, op)

    def active_operations(self):
        with self.store.transaction() as db:
            return [op for row in db.execute('SELECT document FROM joint_plan_operations')
                    if (op := json.loads(row['document']))['status'] in ACTIVE]

    def update_operation(self, operation_id, *, expected_stage=None, expected_dispatch_id=None, **fields):
        _require(set(fields) <= {'status', 'error', 'job_id', 'input_ref'})
        if 'status' in fields:
            _require(type(fields['status']) is str and fields['status'] in ACTIVE | TERMINAL)
        with self.store.transaction() as db:
            op = self._op(db, operation_id)
            if (op['status'] in TERMINAL or expected_stage is not None and op['staged']['phase'] != expected_stage
                    or expected_dispatch_id is not None
                    and stage_dispatch_id(op) != expected_dispatch_id):
                return op
            op.update(fields)
            self._write_op(db, op)
            return op

    def claim_submission(self, operation_id, *, expected_stage=None, expected_dispatch_id=None):
        with self.store.transaction() as db:
            op = self._op(db, operation_id)
            if (op['status'] not in ACTIVE or op['submit_attempted']
                    or expected_stage is not None and op['staged']['phase'] != expected_stage
                    or expected_dispatch_id is not None
                    and stage_dispatch_id(op) != expected_dispatch_id):
                return None
            if op['cancel_requested'] or time.time() >= op['deadline_at']:
                op.update(status='cancelled' if op['cancel_requested'] else 'timed_out', error=None)
                claimed = None
            else:
                if ('staged_revision' in op or 'visual_replan' in op or op.get('creative_retry_history')
                        or op.get('narration_repairs') or op.get('narration_revision')):
                    project = self.store._project(db, op['owner'], op['project_id'])
                    _require(self._binding(project) == op['input_binding_sha256'], 'joint_plan_stale', 409)
                op.update(submit_attempted=True, status='submitting', error=None)
                claimed = op
            self._write_op(db, op)
            return claimed

    def claim_cancellation(self, operation_id, *, now, retry_delays, expected_stage=None, expected_dispatch_id=None):
        _require(type(now) in (int, float) and 0 <= now <= 10 ** 12
                 and type(retry_delays) in (tuple, list) and 1 <= len(retry_delays) <= 4
                 and all(type(delay) in (int, float) and 1 <= delay <= 60 for delay in retry_delays))
        with self.store.transaction() as db:
            op = self._op(db, operation_id)
            if (op['status'] not in ACTIVE or not (op['cancel_requested'] or now >= op['deadline_at'])
                    or expected_stage is not None and op['staged']['phase'] != expected_stage
                    or expected_dispatch_id is not None
                    and stage_dispatch_id(op) != expected_dispatch_id):
                return None
            attempts = op['cancel_attempts']
            if attempts >= len(retry_delays):
                op.update(status='cancelling', error='cancellation_retry_exhausted')
                self._write_op(db, op)
                return None
            if now < op['next_cancel_at']:
                return None
            op.update(status='cancelling', error=None, cancel_attempts=attempts + 1,
                      next_cancel_at=now + retry_delays[attempts])
            self._write_op(db, op)
            return op

    def cancel(self, owner, operation_id):
        with self.store.transaction() as db:
            op = self._op(db, operation_id, owner)
            self.store._project(db, owner, op['project_id'])
            if op['status'] in ACTIVE:
                op.update(cancel_requested=True, status='cancelling')
                self._write_op(db, op)
            return self._public(op)

    def _validate_targeted_technical_revision(self, db, op, result, adaptation):
        revision = op['staged_revision']
        if revision.get('restructure_segment'):
            version, _ = self._staged_revision_parent(db, op)
            segment = revision['segment_id']
            original = version['staged_adaptation']['mapping']
            frozen_ids = {s['shot_id'] for s in original['storyboard_shots'] if s['segment_id'] != segment}
            _require([s for s in original['shot_selections'] if s['shot_id'] in frozen_ids]
                     == [s for s in adaptation['shot_selections'] if s['shot_id'] in frozen_ids]
                     and [s for s in version['result']['scenes'] if s['segment_id'] != segment]
                     == [s for s in result['scenes'] if s['segment_id'] != segment],
                     'joint_plan_refinement_outside_target', 409)
            return
        if revision['restart_step'] != 'technical' or not {'segment_id', 'shot_id'} & set(revision):
            return
        parent_version, parent = self._staged_revision_parent(db, op)
        original = parent_version['staged_adaptation']['mapping']
        storyboard = parent['staged']['creative_result']['stages'][2]['result']['shots']
        ids = {row['shot_id'] for row in storyboard
               if ('shot_id' not in revision or revision['shot_id'] == row['shot_id'])
               and ('segment_id' not in revision or revision['segment_id'] == row['segment_id'])}
        code = 'joint_plan_refinement_outside_target'
        _require(ids and [row for row in original['shot_selections'] if row['shot_id'] not in ids]
                 == [row for row in adaptation['shot_selections'] if row['shot_id'] not in ids], code, 409)
        affected = {shot_id for group in original['scenes'] if ids.intersection(group['shot_ids'])
                    for shot_id in group['shot_ids']}

        def unaffected(mapping, scenes):
            return [({key: value for key, value in group.items() if key != 'order'}, scene)
                    for group, scene in zip(mapping['scenes'], scenes, strict=True)
                    if not affected.intersection(group['shot_ids'])]

        _require(unaffected(original, parent_version['result']['scenes'])
                 == unaffected(adaptation, result['scenes']), code, 409)

    def complete(self, operation_id, result, *, resource_planning=False, expected_stage=None, expected_job_id=None):
        with self.store.transaction() as db:
            op = self._op(db, operation_id)
            if (op['status'] not in ACTIVE or op['version_id'] is not None
                    or expected_job_id is not None and op['job_id'] != expected_job_id
                    or expected_stage is not None and op['staged']['phase'] != expected_stage):
                return self._public(op)
            old_size = _size(op)
            project = self.store._project(db, op['owner'], op['project_id'])
            if op['cancel_requested']:
                op.update(status='completed', error='cancel_arrived_after_completion')
            elif time.time() >= op['deadline_at']:
                op.update(status='timed_out', error='joint_plan_result_after_deadline')
            else:
                delivered = result if type(result) is dict and 'skill_delivery' in result else None
                evidence_options = {}
                staged = op.get('staged')
                evidence_input_sha256 = staged['technical_input_sha256'] if staged else op['input_sha256']
                if op['document'].get('skill_catalog') is not None:
                    from .animation_skill_production import validate_delivery
                    from agent_service.skill_tool_evidence import validate_tool_evidence
                    _require(delivered is not None, 'joint_plan_host_evidence_required', 409)
                    delivery = validate_delivery(delivered['skill_delivery'])
                    _require(delivery['catalog'] == op['document']['skill_catalog'],
                        'joint_plan_skill_catalog_mismatch', 409)
                    evidence = validate_tool_evidence(delivered['evidence'], delivery['catalog'], delivery['packages'],
                        attempt_id=delivered['evidence']['attempt_id'], input_sha256=evidence_input_sha256)
                    evidence_options = dict(tool_evidence_sha256=evidence['sha256'],
                                            read_package_sha256s=_read_package_sha256s(evidence))
                if delivered is not None:
                    result = delivered.get('technical_result', delivered['result'])
                if staged and 'silent_brief' in staged['binding'] and type(result) is dict:
                    result = result.get('silent_technical_result', result)
                adaptation = None
                silent_fields = {}
                if staged:
                    reviews.require_writing(op)
                    from agent_service.profiles.video_joint_plan_staged_contract import (
                        creative_wikiskill_uses, validate_technical_result,
                    )
                    technical_input, _ = self.staged_input(op)
                    checked = validate_technical_result(result, technical_input, **evidence_options)
                    if 'scene_adaptation' in checked:
                        adaptation = checked['scene_adaptation']
                        result = checked['result']
                        if 'staged_revision' in op:
                            _require(self._binding(project) == op['input_binding_sha256'], 'joint_plan_stale', 409)
                            self._validate_targeted_technical_revision(db, op, result, adaptation)
                        planned_seconds = sum(scene['duration_seconds'] for scene in result['scenes'])
                        low, high = staged['binding'].get('duration_range_seconds', (0, MAX_SECONDS))
                        policy = (staged.get('recording_first') or {}).get('duration_policy')
                        hard = staged['binding'].get('duration_range_mode', 'hard') != 'reference'
                        limit = policy['seconds'] if policy and policy['mode'] == 'maximum' else MAX_SECONDS
                        if (hard and not low - 1e-6 <= planned_seconds <= high + 1e-6
                                or planned_seconds > limit + 1e-6):
                            error = ServiceError('joint_plan_staged_duration_outside_brief', 422)
                            error.details = dict(step='storyboard', planned_seconds=planned_seconds,
                                                 duration_range_seconds=[low, high])
                            raise error
                        if delivered is not None:
                            _require(delivered.get('scene_adaptation') == adaptation and delivered['result'] == result,
                                'joint_plan_staged_adaptation_changed', 409)
                        staged['technical_result_sha256'] = digest(checked['technical_result'])
                    elif 'silent_technical_result' in checked:
                        if delivered is not None:
                            _require(delivered['result'] == checked, 'joint_plan_staged_adaptation_changed', 409)
                        silent_fields = self._assemble_silent_candidate(op, checked, evidence_options)
                        result = silent_candidate_view(silent_fields['silent_candidate'])
                    else:
                        result = checked
                    staged['technical_job_id'] = op['job_id']
                else:
                    result = validate_joint_plan_result(result, op['input_sha256'], op['document'], **evidence_options)
                version = dict(id=staged['silent_version_id'] if silent_fields else str(uuid4()),
                    project_id=op['project_id'], operation_id=op['id'],
                    created_at=time.time(), input_sha256=op['input_sha256'],
                    input_binding_sha256=op['input_binding_sha256'], result=result, **silent_fields)
                if silent_fields:
                    resource_planning = version['silent_resource_definitions'] is not None
                    if not resource_planning:
                        version['resource_planning'] = dict(status='completed')
                if 'refinement' in op:
                    version['refinement'] = op['refinement']
                if 'staged_revision' in op:
                    version['staged_revision'] = op['staged_revision']
                if op.get('visual_replan', {}).get('trailing_seconds_by_segment'):
                    version['trailing_seconds_by_segment'] = op['visual_replan']['trailing_seconds_by_segment']
                if op.get('visual_replan', {}).get('holds'):
                    version['holds'] = deepcopy(op['visual_replan']['holds'])
                if staged:
                    version['staged'] = self._public_staged(staged)
                    narrative = whole_film_direction.from_staged(staged)
                    if narrative:
                        version['whole_film_direction'] = narrative
                    if staged['binding'].get('segment_revision'):
                        version['segment_revision'] = deepcopy(staged['binding']['segment_revision'])
                    if 'direction' in checked:
                        version['direction'] = deepcopy(checked['direction'])
                    if staged.get('animatic'):
                        version['animatic_selection_ids'] = [row['selection_id'] for row in staged['animatic']]
                    if adaptation is not None:
                        version['staged_adaptation'] = dict(mapping=adaptation,
                            draft_sha256=digest(dict(result=result, mapping=adaptation,
                                technical_result_sha256=staged['technical_result_sha256'])))
                    sound_references = staged['binding'].get('sound_references')
                    if sound_references:
                        version['offered_staged_sound_references'] = sound_references
                    uses = creative_wikiskill_uses(technical_input['creative_input'],
                                                  technical_input['creative_result'])
                    if uses:
                        stage_digests = {stage['step']: stage['output_sha256']
                                         for stage in technical_input['creative_result']['stages']}
                        version['staged_wikiskill_uses'] = [
                            dict(use, title=use['source']['title'],
                                 stage_output_sha256=stage_digests[use['step']]) for use in uses
                        ]
                if adaptation is not None:
                    previous = (self._version(db, op['owner'], op['refinement']['version_id']).get('fact_review')
                                if 'refinement' in op else None)
                    version['fact_review'] = build_staged_fact_review(
                        op['document'], staged['creative_result'], result, previous=previous,
                        locked_facts=staged['binding'].get('locked_facts'), scene_adaptation=adaptation)
                if 'library_binding' in op:
                    version['library_binding'] = op['library_binding']
                offered = op.get('offered_narrative_wikiskills') or op['document'].get('narrative_wikiskills')
                if offered:
                    version['offered_narrative_wikiskills'] = offered
                if 'whole_script_references' in op:
                    version['whole_script_references'] = op['whole_script_references']
                if delivered is not None:
                    version['skill_tool_evidence'] = delivered['evidence']
                admission = self._rendering_admission(version, op.get('rendering_capabilities'))
                if resource_planning and not self._production_adapted(version):
                    resource_planning = False
                    version['resource_planning'] = dict(status='blocked', error='joint_plan_production_adaptation_pending')
                if resource_planning and admission is not None and not admission['compatible']:
                    resource_planning = False
                    version['resource_planning'] = dict(status='blocked', error=admission['error'])
                _require(_size(version) <= op.get('output_reserve_bytes', OUTPUT_RESERVE_BYTES) - 8192,
                    'joint_plan_candidate_too_large', 413)
                editorial_pending = 'editorial_skill' in op
                op.update(status='running' if editorial_pending or resource_planning else 'completed',
                          error=None, version_id=version['id'])
                if editorial_pending:
                    op['editorial_review'] = reviews.pending('storyboard', resources=resource_planning)
                    version['editorial_review'] = dict(status='pending', operation_id=op['editorial_review']['operation_id'],
                        draft_sha256=digest(result))
                    if 'script_editorial_skill' in op:
                        version['script_review'] = deepcopy(op['script_review'])
                elif resource_planning:
                    self._queue_or_wait_for_facts(op, version)
                self._capacity(db, project['id'], extra_bytes=_size(version) + _size(op) - old_size,
                    active_delta=0 if op['status'] in ACTIVE else -1,
                    reserve_bytes=op.get('output_reserve_bytes', OUTPUT_RESERVE_BYTES))
                db.execute('INSERT INTO joint_plan_versions VALUES (?, ?, ?, ?, ?)',
                           (version['id'], op['owner'], project['id'], op['id'], _json(version)))
            self._write_op(db, op)
            self.store._save(db, project)
            return self._public(op)

    @staticmethod
    def _assemble_silent_candidate(op, checked, evidence):
        from agent_service.profiles.video_joint_plan_silent_contract import silent_resource_node
        staged = op['staged']
        technical = checked['silent_technical_result']
        content = dict(schema_version=SILENT_INPUT_SCHEMA, project_id=op['project_id'],
            candidate_id=staged['silent_version_id'], planning_input=op['document'],
            brief=staged['binding']['silent_brief'], rendering_capabilities=op['rendering_capabilities'])
        outputs = {row['step']: row['result'] for row in staged['creative_result']['stages']}
        outputs['technical'] = {key: technical[key]
                                for key in ('shot_selections', 'scene_groups', 'resource_placements')}
        if 'direction_work' in technical:
            outputs['technical']['direction_work'] = deepcopy(technical['direction_work'])
        candidate = make_silent_candidate(content, outputs,
            read_package_sha256s=evidence.get('read_package_sha256s', ()))
        staged['technical_result_sha256'] = digest(technical)
        nodes = [silent_resource_node(row, technical['resource_goals'][row['resource_id']])
                 for row in technical['resource_placements']]
        definitions = (dict(nodes=nodes, budget=dict(max_attempts=len(nodes), max_attempts_per_node=1))
                       if nodes else None)
        return dict(silent_candidate=candidate, silent_input=content, silent_resource_definitions=definitions,
                    silent_skill_decisions=checked['skill_decisions'], silent_warnings=technical['warnings'],
                    fact_review=deepcopy(candidate['handoff']['fact_review']))

    def _queue_or_wait_for_facts(self, op, version):
        if self._fact_review_passed(version):
            if 'silent_candidate' in version:
                self._plan_silent_candidate_resources(version)
                op.update(status='completed', error=None)
            else:
                self._queue_resources(op, version)
        else:
            op.update(status='completed', error=None)
            op['resource_wait_seconds'] = max(1, op['deadline_at'] - time.time())
            version['resource_planning'] = dict(status='waiting_facts')

    @staticmethod
    def _queue_resources(op, version):
        op['phase'] = 'resource-plan'
        op['resource_planning'] = dict(operation_id=str(uuid4()), status='pending', document=None,
            input_ref=None, job_id=None, submit_attempted=False, stop_proven=True,
            cancel_attempts=0, next_cancel_at=0, error=None)
        version['resource_planning'] = dict(status='pending', profile=('video.resource-plan.v2'
            if op['document']['schema_version'] == 'video-joint-plan-input.v2' else 'video-resource-plan.v1'),
            origin='agent_resource_planner', operation_id=op['resource_planning']['operation_id'])

    def _finish_writing_review(self, db, op, stage, terminal, report):
        independent = op['staged']['independent']
        op.pop('editorial_review')
        review = dict(status=terminal, operation_id=stage['operation_id'], error=stage['error'],
            job_id=stage['job_id'], input_sha256=stage.get('input_sha256'),
            draft_sha256=stage['draft_sha256'], skill=evaluation_skill_receipt(op['script_editorial_skill']))
        op['script_review'] = review
        if report is not None:
            review.update(report=deepcopy(report), report_sha256=digest(report))
        if terminal not in ('approved', 'revision_required'):
            op.update(status=terminal, error=stage['error'])
            return
        if terminal == 'approved':
            reviews.require_writing(op)
        if stage.get('reused'):
            if terminal != 'approved':
                op.update(status='needs_input', error=stage['error'])
            return
        if terminal == 'revision_required' or independent['manual']:
            independent['awaiting_step'] = independent['current_step']
            op.update(status='running', error=stage['error'])
        else:
            document, _ = self.staged_input(op)
            self._advance_independent_step(db, op, document['creative_input'])

    def update_editorial(self, operation_id, changes, *, claim=None, terminal=None, report=None,
                         review_operation_id=None):
        with self.store.transaction() as db:
            op = self._op(db, operation_id)
            stage = op.get('editorial_review')
            if (not stage or op['status'] not in ACTIVE or 'resource_planning' in op
                    or review_operation_id is not None and stage['operation_id'] != review_operation_id):
                return None
            now = time.time()
            stopping = op['cancel_requested'] or now >= op['deadline_at']
            if claim == 'submit' and (stage['submit_attempted'] or stopping):
                return None
            if claim == 'cancel':
                attempt = stage['cancel_attempts']
                delays = (2, 5, 15, 30)
                if now < stage['next_cancel_at'] or attempt >= len(delays):
                    return None
                changes = dict(changes, cancel_attempts=attempt + 1, next_cancel_at=now + delays[attempt])
            if 'input_ref' in changes and stage['input_ref'] is not None:
                return op
            if stage.get('review_kind') == 'script':
                previous_size = _size(op)
                stage.update(deepcopy(changes))
                if terminal is not None:
                    if stopping:
                        terminal, report = ('cancelled' if op['cancel_requested'] else 'timed_out'), None
                    self._finish_writing_review(db, op, stage, terminal, report)
                self._capacity(db, op['project_id'], extra_bytes=_size(op) - previous_size,
                    active_delta=0 if op['status'] in ACTIVE else -1, reserve_bytes=op['output_reserve_bytes'])
                self._write_op(db, op)
                return op
            version = self._version(db, op['owner'], op['version_id'])
            previous_size = _size(op) + _size(version)
            stage.update(deepcopy(changes))
            if terminal is not None:
                review = version['editorial_review']
                if stopping:
                    terminal, report = ('cancelled' if op['cancel_requested'] else 'timed_out'), None
                stage['status'] = terminal
                review.update(status=terminal, error=stage['error'], job_id=stage['job_id'],
                    skill=evaluation_skill_receipt(op['editorial_skill']), input_sha256=stage.get('input_sha256'))
                if report is not None:
                    review.update(report=deepcopy(report), report_sha256=digest(report))
                if terminal == 'approved' and report is not None and report.get('fact_confirmations'):
                    facts = version['fact_review']
                    bindings = {fact['id']: fact['binding_sha256'] for fact in facts['facts']}
                    confirmations = report['fact_confirmations']
                    _require(all(bindings.get(row['id']) == row['binding_sha256'] for row in confirmations),
                             'joint_plan_fact_review_conflict', 409)
                    version['fact_review'] = confirm_staged_facts(facts, facts['review_sha256'],
                        [row['id'] for row in confirmations], basis='editorial', confirmed_at=now)
                if terminal == 'approved' and stage['resource_after_approval']:
                    self._queue_or_wait_for_facts(op, version)
                else:
                    state = {'approved': 'completed', 'revision_required': 'needs_input'}.get(terminal, terminal)
                    op.update(status=state, error=stage['error'])
            self._capacity(db, op['project_id'], extra_bytes=_size(op) + _size(version) - previous_size,
                active_delta=0 if op['status'] in ACTIVE else -1,
                reserve_bytes=op.get('output_reserve_bytes', OUTPUT_RESERVE_BYTES))
            self._write_op(db, op)
            if terminal is not None:
                db.execute('UPDATE joint_plan_versions SET document=? WHERE id=?', (_json(version), version['id']))
            return op

    @staticmethod
    def _require_idle(db, project_id):
        # Optional subsystems may not have initialized their tables yet. Check
        # all scenes, including visual operations outside the currently viewed
        # scene; the adoption is one project-wide write.
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, code in [('operations', 'operation_in_progress'), ('motion_operations', 'motion_operation_in_progress'),
                            ('audio_operations', 'audio_operation_in_progress'), ('video_renders', 'render_in_progress')]:
            if table in tables:
                for row in db.execute('SELECT document FROM ' + table + ' WHERE project_id=?', (project_id,)):
                    _require(json.loads(row[0])['status'] not in ACTIVE, code, 409)

    def _with_edited_objectives(self, db, owner, project_id, version, edits):
        edited = deepcopy(version)
        scenes = {scene['segment_id']: scene for scene in edited['result']['scenes']}
        _require(set(edits) <= scenes.keys(), 'joint_plan_shot_objective_invalid')
        for segment_id, objective in edits.items():
            scene = scenes[segment_id]
            validate_communication_objective(objective, scene['narration'])
            scene['communication_objective'] = deepcopy(objective)
        if edited['result'] == version['result']:
            return version
        if 'editorial_review' in edited:
            _require('script_review' not in edited, 'joint_plan_editorial_recheck_required', 409)
            edited['editorial_review']['human_edited_result_sha256'] = digest(edited['result'])
        _require(db.execute('SELECT COUNT(*) FROM joint_plan_versions WHERE project_id=?', (project_id,))
                 .fetchone()[0] < MAX_PROJECT_CANDIDATES, 'joint_plan_candidate_limit', 409)
        version_id = str(uuid4())
        edited.update(id=version_id, created_at=time.time(), source_version_id=version['id'],
                      source_operation_id=version.get('source_operation_id', version['operation_id']),
                      operation_id='objective-edit:' + version_id)
        encoded = _json(edited)
        self._capacity(db, project_id, extra_bytes=len(encoded.encode('utf-8')))
        db.execute('INSERT INTO joint_plan_versions VALUES (?, ?, ?, ?, ?)',
                   (edited['id'], owner, project_id, edited['operation_id'], encoded))
        return edited

    def confirm_staged_candidate_facts(self, owner, project_id, version_id, request):
        capabilities = self._rendering_capabilities(owner, project_id)
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            self.store._revision(project, request['expected_revision'])
            version = self._version(db, owner, version_id)
            _require(version['project_id'] == project_id, 'not_found', 404)
            head = self._head(db, owner, project_id)
            _require(not self._stale(version, self._binding(project), head), 'joint_plan_stale', 409)
            _require(self._editorial_approved(version), 'joint_plan_editorial_review_required', 409)
            previous_size = _size(version)
            confirmed = confirm_staged_facts(version.get('fact_review'), request['review_sha256'],
                request['fact_ids'], basis='human', confirmed_at=time.time())
            version['fact_review'] = confirmed
            if (confirmed['status'] == 'confirmed'
                    and version.get('resource_planning', {}).get('status') == 'waiting_facts'):
                if 'silent_candidate' in version:
                    self._plan_silent_candidate_resources(version)
                    self._capacity(db, project_id, extra_bytes=_size(version) - previous_size)
                    db.execute('UPDATE joint_plan_versions SET document=? WHERE id=?', (_json(version), version_id))
                    return confirmed
                op = self._op(db, version['operation_id'], owner)
                _require(op['status'] == 'completed' and not op['cancel_requested']
                    and op['version_id'] == version_id and 'resource_wait_seconds' in op,
                    'joint_plan_fact_review_conflict', 409)
                admission = self._rendering_admission(version, capabilities)
                if admission is not None and not admission['compatible']:
                    version['resource_planning'] = dict(status='blocked', error=admission['error'])
                else:
                    active = [json.loads(row['document']) for row in db.execute(
                        'SELECT document FROM joint_plan_operations WHERE owner=?', (owner,))]
                    active = [operation for operation in active if operation['status'] in ACTIVE]
                    _require(not any(operation['project_id'] == project_id for operation in active),
                             'joint_plan_operation_in_progress', 409)
                    _require(len(active) < 12, 'joint_plan_queue_limit', 409)
                    previous_size += _size(op)
                    op.update(status='running', error=None, deadline_at=time.time() + op.pop('resource_wait_seconds'))
                    self._queue_resources(op, version)
                    self._capacity(db, project_id, extra_bytes=_size(op) + _size(version) - previous_size,
                        active_delta=1, reserve_bytes=op.get('output_reserve_bytes', OUTPUT_RESERVE_BYTES))
                    self._write_op(db, op)
                    previous_size = _size(version)
            self._capacity(db, project_id, extra_bytes=_size(version) - previous_size)
            db.execute('UPDATE joint_plan_versions SET document=? WHERE id=?', (_json(version), version_id))
            return confirmed

    @staticmethod
    def _plan_silent_candidate_resources(version):
        definitions = version['silent_resource_definitions']
        graph = plan_silent_resources(version['silent_candidate'], version['silent_input'],
            definitions, deadline_at=time.time() + 300,
            read_package_sha256s=_read_package_sha256s(version.get('skill_tool_evidence') or {}))
        nodes = deepcopy(graph['nodes'])
        for node in nodes:
            placement = node['placement']
            node['placement'] = dict(segment_id=placement['scene_id'], start_frame=placement['start_frame'])
        plan = dict(nodes=nodes, budget=graph['budget'])
        version['resource_plan'] = plan
        version['resource_planning'] = dict(status='completed', input_sha256=digest(definitions),
                                            result_sha256=digest(plan))

    def confirm_staged_draft(self, owner, project_id, version_id, expected_revision, draft_sha256):
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            self.store._revision(project, expected_revision)
            version = self._version(db, owner, version_id)
            _require(version['project_id'] == project_id, 'not_found', 404)
            head = self._head(db, owner, project_id)
            _require(not self._stale(version, self._binding(project), head), 'joint_plan_stale', 409)
            adaptation = version.get('staged_adaptation')
            _require(adaptation is not None and adaptation['draft_sha256'] == draft_sha256,
                'joint_plan_staged_draft_changed', 409)
            _require(not self._production_adapted(version), 'joint_plan_staged_draft_already_adapted', 409)
            if 'confirmation' not in adaptation:
                previous_size = _size(version)
                adaptation['confirmation'] = dict(draft_sha256=draft_sha256, confirmed_at=time.time())
                self._capacity(db, project_id, extra_bytes=_size(version) - previous_size)
                db.execute('UPDATE joint_plan_versions SET document=? WHERE id=?', (_json(version), version_id))
            return adaptation['confirmation']

    @staticmethod
    def _apply_recording_tails(staged, recordings, tails, *, holds=None):
        """Add production-only holds to the verified handoff, keeping the WAV clock intact."""
        segment_ids = {row['segment_id'] for row in recordings}
        _require(tails.keys() <= segment_ids, 'joint_plan_trailing_invalid')
        holds = [] if holds is None else holds
        _require(type(holds) is list and len(holds) <= 96, 'joint_plan_holds_invalid')
        by_segment = {}
        for hold in holds:
            _require(type(hold) is dict
                and set(hold) == {'segment_id', 'event_id', 'position', 'seconds'}
                and type(hold['segment_id']) is str and hold['segment_id'] in segment_ids
                and type(hold['event_id']) is str and 0 < len(hold['event_id']) <= 100
                and hold['position'] in {'before', 'after'}
                and _finite_number(hold['seconds']) and 0 <= hold['seconds'] <= 60,
                'joint_plan_holds_invalid')
            by_segment.setdefault(hold['segment_id'], []).append(dict(
                event_id=hold['event_id'], position=hold['position'], seconds=hold['seconds']))
        frames = 0
        for row in recordings:
            candidates = list(row.get('holds') or ())
            candidates.extend(by_segment.get(row['segment_id'], ()))
            if tails.get(row['segment_id']):
                candidates.append(dict(event_id='trailing', position='after',
                    seconds=tails[row['segment_id']]))
            if not any(hold['position'] == 'before' for hold in candidates) and row.get('leading_seconds'):
                candidates.append(dict(event_id='leading', position='before',
                    seconds=row['leading_seconds']))
            if not any(hold['position'] == 'after' for hold in candidates) and row.get('trailing_seconds'):
                candidates.append(dict(event_id='trailing', position='after',
                    seconds=row['trailing_seconds']))
            canonical = production_timeline.normalize_holds(dict(holds=candidates))
            row['leading_seconds'] = sum(hold['seconds'] for hold in canonical
                if hold['position'] == 'before')
            row['trailing_seconds'] = sum(hold['seconds'] for hold in canonical
                if hold['position'] == 'after')
            row['holds'] = canonical
            seconds = row['alignment']['audio_seconds'] + row['leading_seconds'] + row['trailing_seconds']
            _require(seconds <= 60, 'joint_plan_trailing_duration_exceeded', 409)
            frames += ceil(seconds * FPS)
        low, high = staged['binding'].get('duration_range_seconds', (0, MAX_SECONDS))
        policy = staged['recording_first']['duration_policy']
        limit = policy['seconds'] if policy and policy['mode'] == 'maximum' else MAX_SECONDS
        hard = staged['binding'].get('duration_range_mode', 'hard') != 'reference'
        _require(frames / FPS <= limit and (not hard or low <= frames / FPS <= high),
            'joint_plan_trailing_duration_exceeded', 409)

    def adopt(self, owner, project_id, request):
        fields = {'expected_revision', 'version_id', 'expected_head_version_id'}
        optional = {'communication_objectives', 'trailing_seconds_by_segment', 'holds'}
        _require(type(request) is dict and fields <= set(request) <= fields | optional
                 and type(request['expected_revision']) is int and request['expected_revision'] >= 1
                 and (request['expected_head_version_id'] is None or
                      type(request['expected_head_version_id']) is str))
        tails = request.get('trailing_seconds_by_segment', {})
        _require(type(tails) is dict and len(tails) <= 24
                 and all(type(key) is str and _finite_number(value) and 0 <= value <= 10
                         for key, value in tails.items()), 'joint_plan_trailing_invalid')
        holds = request.get('holds', [])
        _require(type(holds) is list and len(holds) <= 96, 'joint_plan_holds_invalid')
        capabilities = self._rendering_capabilities(owner, project_id)
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            self.store._revision(project, request['expected_revision'])
            version = self._version(db, owner, request['version_id'])
            _require(version['project_id'] == project_id, 'not_found', 404)
            if 'trailing_seconds_by_segment' not in request:
                tails = version.get('trailing_seconds_by_segment', {})
            if 'holds' not in request and version.get('holds'):
                holds = deepcopy(version['holds'])
                if 'trailing_seconds_by_segment' not in request:
                    tails = {}
            if self.recording_first_enabled and project.get('production_mode') == 'motion':
                _require(version['result'].get('schema_version') == SILENT_VIEW_SCHEMA
                         or 'recording_first' in version.get('staged', {}),
                         'candidate_recording_required', 409)
            head = self._head(db, owner, project_id)
            _require(head['version_id'] == request['expected_head_version_id'], 'joint_plan_head_conflict', 409)
            _require(not self._stale(version, self._binding(project), head), 'joint_plan_stale', 409)
            _require(self._production_adapted(version), 'joint_plan_production_adaptation_pending', 409)
            _require(self._fact_review_passed(version), 'joint_plan_fact_confirmation_pending', 409)
            _require(self._editorial_approved(version), 'joint_plan_editorial_review_required', 409)
            admission = self._rendering_admission(version, capabilities)
            if version['id'] != head['version_id'] and admission is not None and not admission['compatible']:
                error = ServiceError(admission['error'], 409)
                error.details = {key: admission[key] for key in ('missing_features', 'compatible_engines')}
                raise error
            _require(version.get('resource_planning', {}).get('status', 'completed') == 'completed',
                'joint_plan_resources_not_ready', 409)
            self._require_idle(db, project_id)
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ('joint_plan_operations', 'explanation_operations'):
                if table in tables:
                    for row in db.execute('SELECT document FROM ' + table + ' WHERE project_id=?', (project_id,)):
                        _require(json.loads(row[0])['status'] not in ACTIVE, 'joint_plan_operation_in_progress', 409)
            if 'video_batches' in tables:
                for row in db.execute('SELECT document FROM video_batches WHERE project_id=?', (project_id,)):
                    _require(json.loads(row[0])['status'] in {'completed', 'partial_failed', 'cancelled'},
                             'batch_project_busy', 409)
            edits = request.get('communication_objectives', {})
            _require(type(edits) is dict, 'joint_plan_shot_objective_invalid')
            silent = version['result'].get('schema_version') == SILENT_VIEW_SCHEMA
            if silent:
                checked = validate_silent_candidate(version['silent_candidate'], version['silent_input'],
                    read_package_sha256s=_read_package_sha256s(version.get('skill_tool_evidence') or {}))
                _require(not edits and silent_candidate_view(checked) == version['result']
                         and checked['handoff'].get('direction') == version.get('direction')
                         and checked['handoff']['film']['joint_plan_version_id'] == version['id'],
                         'joint_plan_silent_stage_chain_invalid', 409)
            editing_adopted = version['id'] == head['version_id']
            if tails or holds:
                _require(not editing_adopted and 'recording_first' in version.get('staged', {}),
                         'joint_plan_trailing_unavailable', 409)
            if edits:
                _require('staged_adaptation' not in version, 'joint_plan_staged_objective_refinement_required', 409)
                version = self._with_edited_objectives(db, owner, project_id, version, edits)
            if version['id'] != head['version_id']:
                result = version['result']
                prior = dict(scenes=project['scenes'], joint_plan=project.get('joint_plan'),
                             revision=project['revision'], adopted_at=time.time())
                self._capacity(db, project_id, extra_bytes=_size(prior))
                db.execute('INSERT INTO joint_plan_adoptions VALUES (?, ?, ?, ?, ?)',
                           (str(uuid4()), owner, project_id, version['id'], _json(prior)))
                scenes = []
                existing = {(scene.get('joint_plan') or {}).get('segment_id'): scene
                            for scene in project['scenes']} if editing_adopted else {}
                for proposed in result['scenes']:
                    if editing_adopted:
                        _require(proposed['segment_id'] in existing, 'joint_plan_stale', 409)
                        scene = deepcopy(existing[proposed['segment_id']])
                    else:
                        scene = dict(id=str(uuid4()), production_mode=project.get('production_mode', 'static'),
                            format='html', head_version_id=None, versions=[], head_audio_version_id=None,
                            **{key: proposed[key] for key in
                               ('title', 'narration', 'visual_description', 'duration_seconds')},
                            speech_settings=speech_options(1.0, proposed.get('pronunciation', {}) if silent
                                                           else proposed['pronunciation']))
                    scene['joint_plan'] = dict(version_id=version['id'],
                        **{key: proposed[key] for key in ('segment_id', 'source_scene_ids', 'key_points',
                            'expression', 'visual_steps', 'delivery_note', 'source_quotes')},
                        visual_style=result['visual_style'], continuity=result['continuity'],
                        visual_binding_sha256=scene_visual_binding(scene))
                    for key in ('rendering_choices', 'communication_objective', 'spatial_review'):
                        if key in proposed:
                            scene['joint_plan'][key] = deepcopy(proposed[key])
                    references = _read_skill_references(version, proposed['segment_id'])
                    if references:
                        scene['joint_plan']['skill_references'] = references
                    if not silent:
                        visual_generation_description(scene, enforce_limit=True)
                    scenes.append(scene)
                project['scenes'] = scenes
                project['joint_plan'] = dict(version_id=version['id'],
                    **{key: result[key] for key in ('summary', 'understanding_goal', 'visual_style',
                                                  'continuity', 'method_decision')})
                if 'whole_film_direction' in version or 'whole_film_direction' in version.get('staged', {}):
                    plan = whole_film_direction.checked_plan(version)
                    origin = self._op(db, version['operation_id'], owner)
                    _require(plan and plan == whole_film_direction.from_staged(origin['staged']),
                             'direction_changed', 409)
                    project['joint_plan']['whole_film_direction'] = deepcopy(plan)
                if 'direction' in version:
                    direction = version['direction']
                    _require(direction['sha256'] == digest({key:value for key,value in direction.items()
                                                            if key != 'sha256'})
                             and len(direction['plan']['scenes']) == len(scenes), 'direction_changed',409)
                    project['joint_plan']['direction'] = deepcopy(direction)
                if silent:
                    handoff = checked['handoff']
                    project['joint_plan']['silent_handoff'] = dict(schema_version=handoff['schema_version'],
                        candidate_sha256=digest(checked), fps=handoff['fps'], frame_count=handoff['frame_count'],
                        scenes=[dict(row, project_scene_id=scene['id'], visual_binding_sha256=scene_visual_binding(scene))
                                for row, scene in zip(handoff['scene_mapping'], scenes, strict=True)],
                        shot_clock=deepcopy(handoff['shot_clock']))
                if version.get('animatic_selection_ids'):
                    project['joint_plan']['animatic_selection_ids'] = version['animatic_selection_ids']
                if 'staged_adaptation' in version:
                    mapping = version['staged_adaptation']['mapping']
                    scene_ids = {scene['joint_plan']['segment_id']: scene['id'] for scene in scenes}
                    project['joint_plan']['scene_adaptation'] = dict(mapping, scenes=[
                        dict(row, project_scene_id=scene_ids[row['scene_segment_id']]) for row in mapping['scenes']
                    ])
                if 'segment_revision' in version:
                    project['joint_plan']['segment_revision'] = deepcopy(version['segment_revision'])
                project.pop('workflow_needs_plan', None)
                if 'rendering_intent' in result:
                    project['joint_plan']['rendering_intent'] = deepcopy(result['rendering_intent'])
                if 'library_binding' in version:
                    project['joint_plan']['library_binding'] = version['library_binding']
                if 'resource_plan' in version:
                    mapped = deepcopy(version['resource_plan'])
                    segments = {scene['joint_plan']['segment_id']: scene['id'] for scene in scenes}
                    for node in mapped['nodes']:
                        placement = node['placement']
                        if node['producer'] == 'generated-image':
                            for use in placement['placements']:
                                use.update(scene_id=segments[use.pop('scene_segment_id')], timing='whole-shot')
                            continue
                        node['placement'] = dict(scene_id=segments[placement['segment_id']],
                            start_frame=placement['start_frame'])
                    project['joint_plan'].update(resource_plan=mapped,
                        resource_plan_source=dict(version_id=version['id'],
                            candidate_resource_plan_sha256=digest(version['resource_plan']),
                            requirements_sha256=digest(mapped),
                            resource_planning_input_sha256=version['resource_planning']['input_sha256'],
                            resource_planning_result_sha256=version['resource_planning']['result_sha256']))
                if 'recording_first' in version.get('staged', {}):
                    from .recording_adoption import adopt_recordings
                    source = self._op(db, version['operation_id'], owner)
                    key, records = candidate_recording.for_adoption(db, source, owner, project_id)
                    _require(version['staged']['recording_first']['timeline_sha256'] == key,
                             'candidate_timeline_changed', 409)
                    if tails or holds:
                        before = [(r.get('leading_seconds', 0), r.get('trailing_seconds', 0), r.get('holds', []))
                                  for r in records]
                        self._apply_recording_tails(source['staged'], records, tails, holds=holds)
                        _require(before == [(r['leading_seconds'], r['trailing_seconds'], r['holds'])
                                            for r in records],
                                 'production_timeline_reconfirmation_required', 409)
                    adopt_recordings(self.store, db, owner, project, version, key, records)
                    project['joint_plan']['recording_first'] = True
                applied_binding = self._binding(project)
                db.execute('INSERT INTO joint_plan_heads VALUES (?, ?, ?, ?) ON CONFLICT(owner,project_id) '
                           'DO UPDATE SET version_id=excluded.version_id,applied_binding_sha256=excluded.applied_binding_sha256',
                           (owner, project_id, version['id'], applied_binding))
                self.store._save(db, project)
        return self.store.project(owner, project_id)
