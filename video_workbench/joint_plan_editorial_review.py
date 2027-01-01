"""Reconcile the independent writing and assembled-plan reviews."""
from copy import deepcopy
from functools import partial
from itertools import pairwise
import time

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles.video_joint_plan_editorial import INPUT_MAX_BYTES
from . import joint_plan_editorial_stages as reviews, whole_film_direction
from .joint_plan_editorial_gateway import JointPlanEditorialAgentGateway
from .joint_plan_store import ACTIVE, _require
from .resource_planning_coordinator import stopped


EDITORIAL_TRANSPORT_ERRORS = ('service_', 'http_')

EDITORIAL_SOURCE_CONTEXT_CHARS = 200


def _fact_evidence(planning, review):
    source_text = {('project_script', None): planning['project']['script']}
    source_text.update({('source_scene_narration', row['scene_id']): row['narration']
                        for row in planning['scenes']})
    source_hashes = {identity: digest(text) for identity, text in source_text.items()}
    facts = []
    for fact in review['facts']:
        evidence = deepcopy({key: value for key, value in fact.items() if key != 'confirmation'})
        for origin in evidence['sources']:
            identity = origin['kind'], origin.get('scene_id')
            source = source_text.get(identity)
            start, end = origin['start'], origin['end']
            _require(source is not None and source_hashes[identity] == origin['source_sha256']
                     and 0 <= start < end <= len(source) and source[start:end] == fact['quote'],
                     'joint_plan_editorial_fact_source_changed', 409)
            origin['preceding_context'] = source[max(0, start - EDITORIAL_SOURCE_CONTEXT_CHARS):start]
            origin['following_context'] = source[end:end + EDITORIAL_SOURCE_CONTEXT_CHARS]
        facts.append(evidence)
    return facts


def _creative_evidence(step, result):
    if step == 'script':
        return dict(segments=[{key: value for key, value in row.items() if key != 'source_quotes'}
                              for row in result['segments']])
    if step == 'narration':
        if result.get('status') == 'skipped':
            return deepcopy(result)
        return dict(segments=[dict(segment_id=row['segment_id'], duration_seconds=row['duration_seconds'],
                narration_sha256=digest(row['narration']), pronunciation=row['pronunciation'])
                for row in result['segments']])
    if 'shots' in result:
        return dict(shots=result['shots'])
    return dict(scenes=[{key: row[key] for key in ('segment_id', 'visual_relation', 'narration_excerpt')}
                        for row in result['scenes']])


def _read_animation_evidence(version):
    decisions = version.get('silent_skill_decisions', version['result'].get('skill_decisions', ()))
    decision_by_package = {row['package_sha256']: row for row in decisions
                           if row['action'] in {'apply', 'adapt'}}
    events = (version.get('skill_tool_evidence') or {}).get('events', ())
    reads = {}
    for event in events:
        if event.get('tool_name') != 'skill_read':
            continue
        receipt = event['receipt']
        package = receipt['package_sha256']
        if package in decision_by_package:
            reads.setdefault(package, {})[receipt['path']] = receipt['file_sha256']
    return [dict(decision, read_files=reads.get(package, {})) for package, decision in decision_by_package.items()]


def _review_direction(document, staged):
    """Add only this editor's frozen criteria and a playback-order index into the full draft."""
    draft = document['draft']
    if draft.get('review_kind') not in ('script', 'storyboard') or not whole_film_direction.enabled(staged or {}):
        return document
    frozen = staged['binding']['whole_film_direction']
    writing = draft['review_kind'] == 'script'
    key = 'writing_review' if writing else 'visual_review'
    _require(type(frozen.get(key)) is str and frozen[key].strip(), 'joint_plan_editorial_input_invalid', 422)
    criteria = {'schema': frozen['schema'], key: frozen[key]}
    # Use approved segment text, even when adaptation grouped several shots into one
    # production scene or split a silent segment across different scene IDs.
    outputs = draft if writing else {row['step']: row['result'] for row in staged['creative_result']['stages']}
    narrated = (outputs['narration'] or {}).get('segments')
    segments = narrated or outputs['script']['segments']
    field = 'narration' if narrated else 'understanding'
    shots = {}
    for shot in outputs.get('storyboard', {}).get('shots', ()):
        shots.setdefault(shot['segment_id'], []).append(shot['shot_id'])

    def edge(segment, previous, limit):
        segment_id = segment['segment_id']
        text = segment[field]
        item = dict(segment_id=segment_id, excerpt=text[-limit:] if previous else text[:limit])
        if segment_id in shots:
            item['storyboard_shot_id'] = shots[segment_id][-1 if previous else 0]
        return item

    # The gateway sends the skill separately. Count the exact UTF-8 input on the
    # wire and trim duplicate excerpts equally at all cuts before omitting them.
    model_input = JointPlanEditorialAgentGateway._model_input(document)
    brief = model_input['brief']
    brief_budget = INPUT_MAX_BYTES - len(canonical_bytes(model_input)) + len(canonical_bytes(brief))
    for limit in (240, 64, 0):
        context = criteria
        if limit:
            context = dict(criteria, excerpt_source=field, transitions=[
                dict(previous=edge(a, True, limit), next=edge(b, False, limit))
                for a, b in pairwise(segments)])
        candidate = dict(brief, whole_film_direction=context)
        if len(canonical_bytes(candidate)) <= brief_budget:
            return dict(document, brief=candidate)
    return document


class JointPlanEditorialReview:
    def __init__(self, store, gateway):
        self.store = store
        self.gateway = gateway

    def _document(self, op):
        rules = op['document']
        brief = dict(**rules['brief'], title=rules['project']['title'],
                     instruction=op.get('user_instruction', rules['instruction']))
        if 'refinement' in op:
            brief['refinement_notes'] = op['refinement']['notes']
        if op.get('editorial_review', {}).get('review_kind') == 'script':
            draft = reviews.writing_draft(op)
            _require(draft['sha256'] == op['editorial_review']['draft_sha256'],
                     'joint_plan_editorial_draft_changed', 409)
            document = self.gateway.document(brief, draft, op['script_editorial_skill'])
            return _review_direction(document, op['staged'])
        from agent_service.profiles.video_joint_plan_direction import ACTOR_STAGING_GUIDANCE
        policy = (op.get('staged') or {}).get('binding', {}).get('actor_staging_guidance')
        if policy == ACTOR_STAGING_GUIDANCE and rules.get('visual_cast') != 'none':
            brief['actor_staging_guidance'] = ACTOR_STAGING_GUIDANCE
        version = self.store.version(op['owner'], op['version_id'])
        draft = version['result']
        _require(digest(draft) == version['editorial_review']['draft_sha256'],
                 'joint_plan_editorial_draft_changed', 409)
        shots = [dict(id=scene['segment_id'], **{key: deepcopy(scene[key]) for key in (
            'title', 'narration', 'duration_seconds', 'visual_description', 'visual_steps',
            'expression', 'delivery_note', 'communication_objective', 'spatial_review') if key in scene})
            for scene in draft['scenes']]
        draft = dict(sha256=version['editorial_review']['draft_sha256'], summary=draft['summary'],
                     understanding_goal=draft['understanding_goal'], continuity=draft['continuity'],
                     visual_style=draft['visual_style'], shots=shots)
        skill_decisions = version.get('silent_skill_decisions', version['result'].get('skill_decisions'))
        if skill_decisions:
            draft['reference_techniques'] = [
                {key: decision[key] for key in ('action', 'reason', 'segment_ids')}
                for decision in skill_decisions if decision['action'] in {'apply', 'adapt'}
            ]
        if 'script_editorial_skill' in op:
            draft['review_kind'] = 'storyboard'
        if op.get('staged') is not None and ('script_editorial_skill' in op or version.get('fact_review') is not None):
            draft['staged_context'] = self._staged_context(op, version, brief)
        document = self.gateway.document(brief, draft, op['editorial_skill'])
        return _review_direction(document, op.get('staged'))

    def _staged_context(self, op, version, brief):
        technical, technical_input_sha256 = self.store.staged_input(op)
        creative_input = technical['creative_input']
        planning = creative_input['planning_input']
        stage_rows = technical['creative_result']['stages']
        stages = [dict(step=row['step'], input_sha256=row['input_sha256'], output_sha256=row['output_sha256'],
                       evidence=_creative_evidence(row['step'], row['result'])) for row in stage_rows]
        result = version['result']
        mapping = (version.get('staged_adaptation') or {}).get('mapping')
        silent = version.get('silent_candidate')
        if silent:
            brief = dict(brief, audio_mode='silent', duration_range_frames=version['silent_input']['brief']['duration_range_frames'])
            mapping = dict(scenes=silent['handoff']['scene_mapping'])
        selections = [dict(scene_id=row['segment_id'], rendering_choices=row['rendering_choices'])
                      for row in result['scenes'] if 'rendering_choices' in row]
        decision = dict(rendering_choices=selections)
        if mapping is not None:
            decision['scene_adaptation'] = mapping
        stages.append(dict(step='technical', input_sha256=technical_input_sha256,
            output_sha256=op['staged'].get('technical_result_sha256') or digest(result), evidence=decision))
        uses = [dict(row) for row in version.get('staged_wikiskill_uses', ())]
        uses.extend(dict(row, step='technical', library='animation') for row in _read_animation_evidence(version))
        # An approval can arrive while the editorial job runs. Reconciliation
        # reconstructs its input from the immutable facts and their evidence.
        context = dict(draft_sha256=version['editorial_review']['draft_sha256'],
            frozen_brief=dict(brief, project_source=planning['project']['script'],
                project_source_sha256=digest(planning['project']['script']),
                visual_style=planning['project']['style'], allowed_engines=planning['allowed_engines'],
                workflow_brief_generation=creative_input['binding'].get('workflow_brief_generation')),
            stages=stages, facts=_fact_evidence(planning, version.get('fact_review', {'facts': []})), wikiskill_uses=uses)
        if 'script_editorial_skill' in op:
            timeline = creative_input.get('recording_timeline')
            _require('recording_first' not in op['staged'] or timeline is not None,
                     'joint_plan_recording_timeline_required', 409)
            context.update(script_approval=reviews.approval(op),
                recording_timeline=timeline, recording_timeline_sha256=digest(timeline) if timeline else None)
        return context

    def advance(self, op, *, enabled=True):
        operation_id = op['id']
        stage = op['editorial_review']
        update = partial(self.store.update_editorial, operation_id, review_operation_id=stage['operation_id'])
        deadline = op['deadline_at']
        stopping = op['cancel_requested'] or time.time() >= deadline
        if not stage['submit_attempted'] and (stopping or not enabled):
            update(dict(error=None),
                terminal='cancelled' if op['cancel_requested'] or not enabled else 'timed_out')
            return
        if not stage['job_id']:
            if stage['submit_attempted']:
                try:
                    job = self.gateway.lookup(stage['operation_id'])
                except ServiceError as error:
                    if error.status != 404:
                        raise
                    update(dict(status='submission_unknown',
                        error='joint_plan_editorial_submission_unconfirmed'),
                        terminal='timed_out' if time.time() >= deadline else None)
                    return
            else:
                document = self._document(op)
                if stage['input_ref'] is None:
                    receipt = self.gateway.upload(document)
                    op = update(
                        dict(input_ref=receipt, input_sha256=receipt['sha256']))
                    if op is None:
                        return
                    stage = op['editorial_review']
                op = update(
                    dict(submit_attempted=True, status='submitting', error=None), claim='submit')
                if op is None:
                    return
                stage = op['editorial_review']
                try:
                    job = self.gateway.submit(stage['operation_id'], document, deadline, input_ref=stage['input_ref'])
                except ServiceError as error:
                    uncertain = error.status >= 500 and error.code.startswith(EDITORIAL_TRANSPORT_ERRORS)
                    update(dict(
                        status='submission_unknown', error=error.code), terminal=None if uncertain else 'failed')
                    return
            op = update(dict(job_id=job['job_id'], status='running', error=None))
            if op is None:
                return
            stage = op['editorial_review']
        job = self.gateway.poll(stage['job_id'])
        state = job['state']
        op = self.store.operation(operation_id)
        if (op['status'] not in ACTIVE or 'resource_planning' in op
                or op.get('editorial_review', {}).get('operation_id') != stage['operation_id']):
            return
        stopping = op['cancel_requested'] or time.time() >= deadline
        if state in {'completed', 'failed', 'needs_input', 'cancelled', 'timed_out', 'quarantined'}:
            if not stopped(job, self.gateway.profile, self.gateway.profile_revision):
                update(dict(error='joint_plan_editorial_stop_unproven'))
            elif stopping:
                update(dict(error=None),
                    terminal='cancelled' if op['cancel_requested'] else 'timed_out')
            elif state == 'completed':
                try:
                    report = self.gateway.collect(stage['job_id'], stage['input_sha256'], self._document(op))
                except ServiceError as error:
                    transient = error.status >= 500 and error.code.startswith(EDITORIAL_TRANSPORT_ERRORS)
                    update(dict(error=error.code), terminal=None if transient else 'failed')
                    return
                approved = report['verdict'] == 'approve'
                update(
                    dict(error=None if approved else 'joint_plan_editorial_revision_required'),
                    terminal='approved' if approved else 'revision_required', report=report)
            else:
                update(
                    dict(error='joint_plan_editorial_agent_' + state), terminal='failed')
        elif stopping and update(dict(status='cancelling'), claim='cancel') is not None:
            self.gateway.cancel(stage['job_id'])
