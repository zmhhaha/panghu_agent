"""Reconcile one independent editorial review per joint-plan draft."""
from copy import deepcopy
import time

from agent_service.contracts import ServiceError, digest
from .joint_plan_store import ACTIVE, _require
from .resource_planning_coordinator import stopped


EDITORIAL_TRANSPORT_ERRORS = ('service_', 'http_')


class JointPlanEditorialReview:
    def __init__(self, store, gateway):
        self.store = store
        self.gateway = gateway

    def _document(self, op):
        version = self.store.version(op['owner'], op['version_id'])
        draft = version['result']
        _require(digest(draft) == version['editorial_review']['draft_sha256'],
                 'joint_plan_editorial_draft_changed', 409)
        shots = [dict(id=scene['segment_id'], **{key: deepcopy(scene[key]) for key in (
            'title', 'narration', 'duration_seconds', 'visual_description', 'visual_steps',
            'expression', 'delivery_note', 'communication_objective', 'spatial_review') if key in scene})
            for scene in draft['scenes']]
        rules = op['document']
        brief = dict(**rules['brief'], title=rules['project']['title'],
                     instruction=op.get('user_instruction', rules['instruction']))
        if 'refinement' in op:
            brief['refinement_notes'] = op['refinement']['notes']
        draft = dict(sha256=version['editorial_review']['draft_sha256'], summary=draft['summary'],
                     understanding_goal=draft['understanding_goal'], continuity=draft['continuity'],
                     visual_style=draft['visual_style'], shots=shots)
        skill_decisions = version['result'].get('skill_decisions')
        if skill_decisions:
            draft['reference_techniques'] = [
                {key: decision[key] for key in ('action', 'reason', 'segment_ids')}
                for decision in skill_decisions if decision['action'] in {'apply', 'adapt'}
            ]
        return self.gateway.document(brief, draft, op['editorial_skill'])

    def advance(self, op, *, enabled=True):
        operation_id = op['id']
        stage = op['editorial_review']
        deadline = op['deadline_at']
        stopping = op['cancel_requested'] or time.time() >= deadline
        if not stage['submit_attempted'] and (stopping or not enabled):
            self.store.update_editorial(operation_id, dict(error=None),
                terminal='cancelled' if op['cancel_requested'] or not enabled else 'timed_out')
            return
        if not stage['job_id']:
            if stage['submit_attempted']:
                try:
                    job = self.gateway.lookup(stage['operation_id'])
                except ServiceError as error:
                    if error.status != 404:
                        raise
                    self.store.update_editorial(operation_id, dict(status='submission_unknown',
                        error='joint_plan_editorial_submission_unconfirmed'),
                        terminal='timed_out' if time.time() >= deadline else None)
                    return
            else:
                document = self._document(op)
                if stage['input_ref'] is None:
                    receipt = self.gateway.upload(document)
                    op = self.store.update_editorial(operation_id,
                        dict(input_ref=receipt, input_sha256=receipt['sha256']))
                    if op is None:
                        return
                    stage = op['editorial_review']
                op = self.store.update_editorial(operation_id,
                    dict(submit_attempted=True, status='submitting', error=None), claim='submit')
                if op is None:
                    return
                stage = op['editorial_review']
                try:
                    job = self.gateway.submit(stage['operation_id'], document, deadline, input_ref=stage['input_ref'])
                except ServiceError as error:
                    uncertain = error.status >= 500 and error.code.startswith(EDITORIAL_TRANSPORT_ERRORS)
                    self.store.update_editorial(operation_id, dict(
                        status='submission_unknown', error=error.code), terminal=None if uncertain else 'failed')
                    return
            op = self.store.update_editorial(operation_id, dict(job_id=job['job_id'], status='running', error=None))
            if op is None:
                return
            stage = op['editorial_review']
        job = self.gateway.poll(stage['job_id'])
        state = job['state']
        op = self.store.operation(operation_id)
        if op['status'] not in ACTIVE or 'resource_planning' in op:
            return
        stopping = op['cancel_requested'] or time.time() >= deadline
        if state in {'completed', 'failed', 'needs_input', 'cancelled', 'timed_out', 'quarantined'}:
            if not stopped(job, self.gateway.profile, self.gateway.profile_revision):
                self.store.update_editorial(operation_id, dict(error='joint_plan_editorial_stop_unproven'))
            elif stopping:
                self.store.update_editorial(operation_id, dict(error=None),
                    terminal='cancelled' if op['cancel_requested'] else 'timed_out')
            elif state == 'completed':
                try:
                    report = self.gateway.collect(stage['job_id'], stage['input_sha256'], self._document(op))
                except ServiceError as error:
                    transient = error.status >= 500 and error.code.startswith(EDITORIAL_TRANSPORT_ERRORS)
                    self.store.update_editorial(operation_id, dict(error=error.code), terminal=None if transient else 'failed')
                    return
                approved = report['verdict'] == 'approve'
                self.store.update_editorial(operation_id,
                    dict(error=None if approved else 'joint_plan_editorial_revision_required'),
                    terminal='approved' if approved else 'revision_required', report=report)
            else:
                self.store.update_editorial(operation_id,
                    dict(error='joint_plan_editorial_agent_' + state), terminal='failed')
        elif stopping and self.store.update_editorial(operation_id,
                dict(status='cancelling'), claim='cancel') is not None:
            self.gateway.cancel(stage['job_id'])
