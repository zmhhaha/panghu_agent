"""Advance projects whose owners selected the fully automatic workflow."""

import json
import logging
import threading

from agent_service.contracts import ServiceError
from .joint_plan_store import ACTIVE as PLAN_ACTIVE
from .production_sequence_store import TERMINAL as REVIEW_TERMINAL
from .staged_draft_evidence import require_delivery_beats


LOG = logging.getLogger(__name__)
RUN_ACTIVE = frozenset({'queued', 'running', 'cancelling'})
CAPACITY_ERRORS = frozenset({'joint_plan_queue_limit', 'production_run_queue_limit'})


class FormalWorkflow:
    def __init__(self, store, plans, runs, sequences, *, joint_plan_workflow,
                 production_run_workflow, refinement_workflow, editorial_gate):
        self.store = store
        self.plans = plans
        self.runs = runs
        self.sequences = sequences
        self.joint_plan_workflow = joint_plan_workflow
        self.production_run_workflow = production_run_workflow
        self.refinement_workflow = refinement_workflow
        self.editorial_gate = editorial_gate
        self.stopping = threading.Event()
        self.thread = None
        self._tick_lock = threading.Lock()

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self.stopping.clear()
        self.thread = threading.Thread(target=self._run, name='video-formal-workflow', daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join(timeout=2)

    def _run(self):
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception:
                LOG.exception('Could not reconcile automatic video projects')
            self.stopping.wait(1)

    def tick(self):
        with self._tick_lock:
            with self.store.transaction() as db:
                projects = db.execute('''SELECT p.owner, p.id FROM projects p
                    LEFT JOIN project_lifecycle l ON l.project_id=p.id
                    WHERE l.deleted_at IS NULL
                      AND json_extract(p.document, '$.workflow_mode')='automatic'
                      AND json_type(p.document, '$.workflow_brief_confirmed')='true'
                      AND COALESCE(json_extract(p.document, '$.workflow_automation.state'), 'running')
                          NOT IN ('completed', 'failed')
                    ORDER BY p.rowid''').fetchall()
            for owner, project_id in projects:
                if self.stopping.is_set():
                    break
                try:
                    self._advance(owner, project_id)
                except ServiceError as error:
                    if error.code not in CAPACITY_ERRORS:
                        self._fail(owner, project_id, error.code)
                except Exception:
                    # A child may have committed before interruption. Look it up
                    # by its original key on the next tick.
                    LOG.exception('Could not reconcile automatic video project %s', project_id)

    @staticmethod
    def _selected(project):
        return project.get('workflow_mode') == 'automatic' and project.get('workflow_brief_confirmed') is True

    def _status(self, owner, project_id, *, state='running', phase=None, error=None, version_id=None):
        with self.store.transaction() as db:
            try:
                project = self.store._project(db, owner, project_id)
            except ServiceError as missing:
                if missing.status == 404:
                    return
                raise
            if not self._selected(project):
                return
            previous = project.get('workflow_automation') or {}
            if previous.get('state') in {'completed', 'failed'}:
                return
            update = dict(state=state, phase=phase or previous.get('phase', 'plan'))
            if error:
                update['error'] = error
            if version_id:
                update['version_id'] = version_id
            if update != previous:
                project['workflow_automation'] = update
                # Progress is independent of the revision of production inputs.
                db.execute('UPDATE projects SET document=? WHERE id=? AND owner=?',
                           (json.dumps(project), project_id, owner))

    def _fail(self, owner, project_id, error, *, phase=None):
        self._status(owner, project_id, state='failed', phase=phase, error=error)

    def _advance(self, owner, project_id):
        plan_key = f'formal-workflow-plan:{project_id}'
        run_key = f'formal-workflow-run:{project_id}'
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            if not self._selected(project):
                return
            plan = db.execute('SELECT document FROM joint_plan_operations '
                              'WHERE owner=? AND project_id=? AND idem=?', (owner, project_id, plan_key)).fetchone()
            automation = project.get('workflow_automation') or {}
            if automation.get('state') == 'waiting' and automation.get('version_id'):
                # Follow a user-submitted revision or explicit resource recovery of
                # the paused candidate, keeping the same automatic production intent.
                paused_id = automation['version_id']
                revision = db.execute(
                    "SELECT document FROM joint_plan_operations WHERE owner=? AND project_id=? AND "
                    "(json_extract(document,'$.refinement.version_id')=? OR "
                    "json_extract(document,'$.resource_recovery.source_version_id')=?) ORDER BY rowid DESC LIMIT 1",
                    (owner, project_id, paused_id, paused_id)).fetchone()
                paused = db.execute(
                    "SELECT document FROM joint_plan_operations WHERE owner=? AND project_id=? AND "
                    "json_extract(document,'$.version_id')=? ORDER BY rowid DESC LIMIT 1",
                    (owner, project_id, paused_id)).fetchone()
                plan = revision or paused or plan
            run = db.execute('SELECT document FROM production_runs '
                             'WHERE owner=? AND project_id=? AND idem=?', (owner, project_id, run_key)).fetchone()
        if run:
            self._advance_run(owner, project_id, json.loads(run[0]))
        else:
            self._advance_plan(owner, project_id, project, json.loads(plan[0]) if plan else None, plan_key, run_key)

    def _advance_plan(self, owner, project_id, project, plan, plan_key, run_key):
        adopted = (project.get('joint_plan') or {}).get('version_id')
        if plan is None:
            self._status(owner, project_id, phase='plan')
            if adopted:
                raise ServiceError('formal_workflow_plan_changed', 409)
            self.joint_plan_workflow.require_gateway()
            self.plans.start(owner, project_id, dict(expected_revision=project['revision'],
                brief=dict(audience='', goal='', tone='conversational'), instruction=''), plan_key,
                freeze_editorial_skill=self.joint_plan_workflow.freeze_editorial_skill if self.editorial_gate else None)
            return
        if plan['status'] in PLAN_ACTIVE:
            return
        if plan['status'] != 'completed' or not plan.get('version_id'):
            self._fail(owner, project_id, plan.get('error') or 'formal_workflow_plan_failed', phase='plan')
            return
        version_id = plan['version_id']
        if adopted != version_id:
            if adopted is not None:
                raise ServiceError('formal_workflow_plan_changed', 409)
            version = self.plans.version(owner, version_id)
            if not self.plans._production_adapted(version):
                self._status(owner, project_id, state='waiting', phase='plan', version_id=version_id,
                             error='joint_plan_production_adaptation_pending')
                return
            if not self.plans._fact_review_passed(version):
                self._status(owner, project_id, state='waiting', phase='plan', version_id=version_id,
                             error='joint_plan_fact_confirmation_pending')
                return
            admission = version.get('rendering_admission')
            resources = version.get('resource_planning') or {}
            if (admission and not admission['compatible']) or resources.get('status') == 'blocked':
                self._status(owner, project_id, state='waiting', phase='plan', version_id=version_id,
                             error='joint_plan_rendering_admission_pending')
                return
            self.plans.adopt(owner, project_id, dict(expected_revision=project['revision'],
                version_id=version_id, expected_head_version_id=None))
            return
        body = dict(expected_revision=project['revision'], joint_plan_version_id=version_id)
        direction = (project.get('joint_plan') or {}).get('direction')
        if direction and direction.get('lead'):
            job = self.runs.directions.create(owner, project_id,
                dict(publish_cast=project.get('auto_publish_cast',False), expected_revision=project['revision']),
                'formal-direction:' + project_id + ':' + version_id)
            if not job['current'] or job['status'] == 'failed':
                self._fail(owner, project_id, job.get('error') or 'direction_changed', phase='production')
                return
            if job['status'] != 'ready':
                if job['phase']=='publication' and not job['intent']['publish_cast']:
                    self._status(owner,project_id,state='waiting',phase='production',error='direction_cast_required')
                else:
                    self._status(owner, project_id, phase='production')
                return
            body['direction_id'] = job['id']
        if direction:
            body['production_scope'] = {'mode':'automatic'}
        if project.get('workflow_brief_audio_mode') == 'silent':
            body['audio_mode'] = 'silent'
        self._status(owner, project_id, phase='production')
        self.production_run_workflow.require_enabled()
        self.runs.start(owner, project_id, body, run_key)

    def _advance_run(self, owner, project_id, run):
        if run['status'] in RUN_ACTIVE or run.get('draining'):
            return
        if run['status'] != 'completed':
            self._fail(owner, project_id, run.get('error') or 'formal_workflow_production_failed', phase='production')
            return
        if not self.runs.get(owner, run['id'])['current']:
            raise ServiceError('production_run_inputs_changed', 409)
        registration = run.get('sequence_registration')
        if registration is None:
            if run.get('staged_review'):
                self._status(owner, project_id, state='waiting', phase='review',
                             error='production_staged_beat_evidence_pending')
                return
            self._status(owner, project_id, state='completed', phase='delivery', version_id=run['draft_render_id'])
            return
        if registration['status'] == 'blocked':
            raise ServiceError(registration.get('error') or 'formal_workflow_registration_failed', 409)
        if registration['status'] != 'registered':
            return
        source = registration['source']
        if self.refinement_workflow.enabled and run.get('renderer_mode') == 'hyperframes-film':
            source = self._review(owner, project_id, registration)
            if source is None:
                return
        self._deliver(owner, project_id, run, source)

    def _review(self, owner, project_id, registration):
        service = self.refinement_workflow.service
        # The default refinement scheduler shares exactly this request identity.
        request_id = 'film-default-refinement:' + registration['sequence_id']
        operation = next((row for row in service.list(owner, project_id)
                          if row['request_id'] == request_id), None)
        if operation is None:
            self._status(owner, project_id, phase='review')
            service.start(owner, project_id, registration['source'], kind='automatic', request_id=request_id)
            return None
        if operation['status'] not in REVIEW_TERMINAL:
            self._status(owner, project_id, phase='review')
            return None
        if operation['status'] != 'completed':
            self._fail(owner, project_id, operation.get('error') or 'formal_workflow_review_failed', phase='review')
            return None
        return operation['result']['source']

    def _deliver(self, owner, project_id, run, source):
        version_id = source['version_id']
        try:
            with self.store.transaction() as db:
                project = self.store._project(db, owner, project_id)
                if not self._selected(project):
                    return
                if not self.runs._matches(run, project, db):
                    raise ServiceError('production_run_inputs_changed', 409)
                chosen = self.sequences.production_selection(owner, project_id)
                adopted = (chosen['adopted'] or {}).get('version_id')
                if adopted is not None and adopted != version_id:
                    raise ServiceError('formal_workflow_delivery_selection_changed', 409)
                if adopted is None:
                    require_delivery_beats(db, run, source, self.refinement_workflow.service)
                    self.sequences.select_production_version(owner, project_id, version_id, chosen['revision'],
                        f'formal-workflow-select:{project_id}')
        except ServiceError as error:
            if error.code not in {'production_staged_beat_evidence_pending', 'production_staged_rendering_selection_infeasible'}:
                raise
            self._status(owner, project_id, state='waiting', phase='review', error=error.code,
                         version_id=version_id)
            return
        self._status(owner, project_id, state='completed', phase='delivery', version_id=version_id)
