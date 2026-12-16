"""Durable joint_plan jobs, with one paid submit and bounded cancellation."""
from __future__ import annotations

import logging
import threading
import time

from agent_service.contracts import ServiceError
from agent_service.profiles.video_joint_plan_staged_contract import CREATIVE_PARTIAL_REASONS
from .joint_plan_store import ACTIVE, stage_dispatch_id
from .joint_plan_editorial_review import JointPlanEditorialReview, EDITORIAL_TRANSPORT_ERRORS


LOG = logging.getLogger(__name__)
CANCEL_RETRY_DELAYS = (2.0, 5.0, 15.0, 30.0)


class JointPlanWorkflow:
    def __init__(self, store, gateway=None, *, enabled=False, method_adapter=None, resource_planner=None,
                 editorial_gateway=None, staged_creative_gateway=None, staged_technical_gateway=None,
                 staged_independent_gateway=None):
        if type(enabled) is not bool:
            raise ValueError('An explicit boolean joint_plan feature gate is required')
        self.store, self.gateway, self.enabled = store, gateway, enabled
        self.method_adapter = method_adapter
        self.resource_planner = resource_planner
        self.staged_gateways = {'creative': staged_creative_gateway, 'technical': staged_technical_gateway}
        self.staged_independent_gateway = staged_independent_gateway
        self.editorial_review = (JointPlanEditorialReview(store, editorial_gateway)
                                 if editorial_gateway is not None else None)
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.thread = None

    @property
    def configured(self):
        return (self.gateway is not None and (not self.store.staged_enabled or all(self.staged_gateways.values()))
                and (not self.store.staged_independent_enabled or self.staged_independent_gateway is not None))

    def require_gateway(self, *, legacy=False):
        if not self.enabled:
            raise ServiceError('joint_plan_disabled', 503)
        if self.store.staged_enabled and not legacy and not all(self.staged_gateways.values()):
            raise ServiceError('staged_joint_plan_agent_not_configured', 503)
        if self.store.staged_independent_enabled and not legacy and self.staged_independent_gateway is None:
            raise ServiceError('staged_joint_plan_agent_not_configured', 503)
        if self.gateway is None:
            raise ServiceError('agent_not_configured', 503)
        return self.gateway

    def freeze_editorial_skill(self):
        if self.editorial_review is None:
            raise ServiceError('joint_plan_editorial_unavailable', 503)
        return self.editorial_review.gateway.freeze_skill()

    def start(self):
        # Disabling new admission must still drain already admitted jobs.
        if (self.gateway is not None or any(self.staged_gateways.values())) and self.thread is None:
            self.thread = threading.Thread(target=self._run, name='video-joint-plan-reconcile', daemon=True)
            self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=12)

    def _run(self):
        while not self.stopping.is_set():
            self.tick()
            self.stopping.wait(2)

    def tick(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            for op in self.store.active_operations():
                try:
                    self._step(op)
                except ServiceError as exc:
                    current = self.store.operation(op['id'])
                    expected_stage = op.get('staged', {}).get('phase')
                    expected_dispatch = stage_dispatch_id(op)
                    if (expected_stage != current.get('staged', {}).get('phase')
                            or expected_dispatch != stage_dispatch_id(current)):
                        continue
                    resource = current.get('resource_planning')
                    editorial = current.get('editorial_review')
                    if editorial and resource is None:
                        if editorial['operation_id'] != op.get('editorial_review', {}).get('operation_id'):
                            continue
                        transient = exc.status >= 500 and exc.code.startswith(EDITORIAL_TRANSPORT_ERRORS)
                        self.store.update_editorial(op['id'], dict(error=exc.code),
                            review_operation_id=editorial['operation_id'],
                            terminal=None if editorial['submit_attempted'] or transient else 'failed')
                    elif resource and resource.get('submit_attempted') and not resource.get('stop_proven'):
                        self.store.update_operation(op['id'], expected_stage=expected_stage,
                                                    expected_dispatch_id=expected_dispatch, error=exc.code)
                    elif resource and self.resource_planner is not None:
                        self.resource_planner._update(op['id'], dict(stop_proven=True, error=exc.code), terminal='failed')
                    elif exc.status >= 500 and exc.code.startswith(('service_', 'http_')):
                        self.store.update_operation(op['id'], expected_stage=expected_stage,
                                                    expected_dispatch_id=expected_dispatch, error=exc.code)
                    else:
                        self.store.update_operation(op['id'], expected_stage=expected_stage,
                                                    expected_dispatch_id=expected_dispatch, status='failed', error=exc.code)
                except Exception:
                    LOG.exception('JointPlan reconciliation failed: %s', op['id'])
                    self.store.update_operation(op['id'], expected_stage=op.get('staged', {}).get('phase'),
                                                expected_dispatch_id=stage_dispatch_id(op), error='reconciliation_failed')
        finally:
            self.lock.release()

    def _step(self, op):
        op = self.store.operation(op['id'])
        if op['status'] not in ACTIVE:
            return
        if op.get('resource_planning') is not None:
            if self.resource_planner is None:
                self.store.update_operation(op['id'], error='resource_planning_unavailable')
                return
            self.resource_planner.advance(op['id'], enabled=self.enabled)
            return
        if 'editorial_review' in op:
            if self.editorial_review is None:
                self.store.update_editorial(op['id'], dict(error='joint_plan_editorial_unavailable'),
                    review_operation_id=op['editorial_review']['operation_id'],
                    terminal=None if op['editorial_review']['submit_attempted'] else 'failed')
            else:
                self.editorial_review.advance(op, enabled=self.enabled)
            return
        staged = op.get('staged', {})
        stage = staged.get('phase')
        independent = staged.get('independent') if stage == 'creative' else None
        dispatch_id = stage_dispatch_id(op)
        gateway = (self.staged_independent_gateway if independent else
                   self.staged_gateways[stage] if stage else self.gateway)
        if gateway is None:
            self.store.update_operation(op['id'], expected_stage=stage, expected_dispatch_id=dispatch_id,
                                        error='joint_plan_agent_unavailable')
            return

        def update(**fields):
            return self.store.update_operation(
                op['id'], expected_stage=stage, expected_dispatch_id=dispatch_id, **fields)

        if independent and independent.get('awaiting_step'):
            if op['cancel_requested'] or not self.enabled:
                update(status='cancelled', error=None)
            elif time.time() >= op['deadline_at'] and 'gpu_wait_seconds' not in op:
                update(status='timed_out', error='joint_plan_creative_review_expired')
            elif independent['awaiting_step'] == 'recording_first' and staged['recording_first']['status'] == 'recording':
                from .candidate_recording import advance
                advance(self.store, op['id'])
            return

        if not self.enabled and not op['submit_attempted'] and not op['job_id']:
            update(status='cancelled', error='joint_plan_disabled')
            return
        if not op['job_id']:
            if not op['submit_attempted']:
                if op['cancel_requested'] or time.time() >= op['deadline_at']:
                    update(status='cancelled' if op['cancel_requested'] else 'timed_out', error=None)
                    return
                if op['input_ref'] is None:
                    op = self.store.prepare(op['id'], self.method_adapter)
                    if op['cancel_requested'] or op['status'] not in ACTIVE:
                        return
                    if stage:
                        staged = op['staged']
                        if staged['phase'] != stage:
                            return
                        if 'creative_input_sha256' not in staged:
                            if not all(self.staged_gateways.values()):
                                raise ServiceError('staged_joint_plan_agent_not_configured', 503)
                            route_gateways = dict(self.staged_gateways, creative=gateway)
                            routes = {phase: planner.binding(op['deadline_at'])
                                      for phase, planner in route_gateways.items()}
                            op = self.store.freeze_staged(op['id'], routes)
                            if 'editorial_review' in op:
                                return
                            if op['cancel_requested'] or op['status'] not in ACTIVE or op['staged']['phase'] != stage:
                                return
                        document, _ = self.store.staged_input(op)
                    else:
                        document = op['document']
                    op = update(input_ref=gateway.upload(document))
                admit = None
                if stage:
                    if op['staged']['phase'] != stage:
                        return
                    document, _ = self.store.staged_input(op)
                    frozen = op['staged']['binding']['agent_routes'][stage]
                    prepare_submission = getattr(gateway, 'prepare_submission', None)
                    if callable(prepare_submission):
                        admit = prepare_submission(dispatch_id or op['id'], document, op['deadline_at'],
                                                   input_ref=op['input_ref'],
                                                   expected_binding=frozen)
                    elif gateway.binding(op['deadline_at']) != frozen:
                        raise ServiceError('joint_plan_staged_route_changed', 409)
                else:
                    document = op['document']
                op = self.store.claim_submission(op['id'], expected_stage=stage, expected_dispatch_id=dispatch_id)
                if op is None:
                    return
                try:
                    job = (admit() if admit is not None else
                           gateway.submit(dispatch_id or op['id'], document, op['deadline_at'], input_ref=op['input_ref']))
                except ServiceError as exc:
                    if stage and exc.code in {'joint_plan_deadline_expired', 'skill_production_deadline_expired'}:
                        update(status='timed_out', error=None)
                        return
                    if exc.status >= 500 and exc.code.startswith(('service_', 'http_')):
                        update(error='submission_uncertain')
                        return
                    raise
            else:
                try:
                    job = gateway.lookup(dispatch_id or op['id'])
                except ServiceError as exc:
                    if exc.status == 404:
                        if time.time() >= op['deadline_at']:
                            update(status='cancelled' if op['cancel_requested'] else 'timed_out', error='submission_unconfirmed')
                        return
                    raise
            op = update(job_id=job['job_id'], error=None)
        if (op['status'] not in ACTIVE or stage != op.get('staged', {}).get('phase')
                or dispatch_id != stage_dispatch_id(op)):
            return
        job = gateway.poll(op['job_id'])
        op = self.store.operation(op['id'])
        if (op['status'] not in ACTIVE or stage != op.get('staged', {}).get('phase')
                or dispatch_id != stage_dispatch_id(op)):
            return
        state = job['state']
        if state == 'completed':
            # No artifact fetch is needed for results the user discarded, or
            # whose local deadline has passed. complete() records the race.
            result = None
            if not op['cancel_requested'] and time.time() < op['deadline_at']:
                if stage and callable(getattr(gateway, 'verify_binding', None)):
                    gateway.verify_binding(job, op['staged']['binding']['agent_routes'][stage])
                document, checksum = self.store.staged_input(op) if stage else (op['document'], op['input_sha256'])
                result = gateway.collect(op['job_id'], checksum, document)
            if stage == 'creative':
                self.store.complete_creative(op['id'], op['job_id'], result)
            else:
                self.store.complete(op['id'], result, resource_planning=self.resource_planner is not None,
                                    expected_stage=stage, expected_job_id=op['job_id'])
        elif state == 'needs_input' and stage == 'creative' and job.get('error_code') in CREATIVE_PARTIAL_REASONS:
            result = receipt = None
            if not op['cancel_requested'] and time.time() < op['deadline_at']:
                gateway.verify_binding(job, op['staged']['binding']['agent_routes'][stage])
                document, checksum = self.store.staged_input(op)
                result, receipt = gateway.collect_partial(job, checksum, document)
            self.store.complete_creative_partial(op['id'], op['job_id'], result, receipt)
        elif state in {'failed', 'needs_input', 'cancelled', 'timed_out', 'quarantined'}:
            update(status='failed' if state == 'quarantined' else state,
                   error=None if state == 'cancelled' else 'agent_' + state)
        elif state == 'cancelling':
            update(status='cancelling')
        elif state in {'queued', 'starting', 'running'} and (op['cancel_requested'] or time.time() >= op['deadline_at']):
            claimed = self.store.claim_cancellation(op['id'], now=time.time(), retry_delays=CANCEL_RETRY_DELAYS,
                                                    expected_stage=stage, expected_dispatch_id=dispatch_id)
            if claimed is not None:
                try:
                    gateway.cancel(op['job_id'])
                except ServiceError as exc:
                    if exc.status >= 500:
                        update(error='cancellation_uncertain')
                        return
                    raise
        else:
            update(status='running', error=None)
