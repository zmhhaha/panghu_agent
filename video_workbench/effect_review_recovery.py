"""Same-media review decisions. Only the executor can create recovery bindings."""
from copy import deepcopy
import hashlib
import os

from agent_service.contracts import ServiceError, digest
from .animation_method_commissions import OP_TERMINAL, TERMINAL

EXTRA = 'supplement-'
MAX_REVIEW_RECOVERIES = 2


def require(condition, code='effect_review_parent_changed'):
    if not condition:
        raise ServiceError(code, 409)


def enabled():
    return os.getenv('VIDEO_EFFECT_EVIDENCE_RECHECK', '1') == '1'


def in_scope(frozen):
    return (not frozen.get('picture_origin') and frozen.get('role', 'reference') == 'reference'
            and not frozen.get('constraints', {}).get('classified_review'))


def pure_gap(selection):
    return bool((selection.get('insufficient_criterion_ids') or selection.get('unobserved_criterion_ids'))
        and not selection.get('failed_criterion_ids')
        and not any(code.startswith('developer_') or code == 'selected_candidate_not_technically_verified'
                    for code in selection.get('reason_codes', [])))


def last_gap(run):
    if run.get('reviews') and in_scope(run['frozen']):
        last = run['reviews'][-1]
        if pure_gap(last.get('evidence', {}).get('selection_policy', {})):
            return last
    return None


def supplemental(op):
    return op.get('idempotency_key', '').startswith(EXTRA)


def failed_review(run):
    if run['state'] != 'failed' or not in_scope(run['frozen']):
        return None
    return next((op for op in reversed(run.get('operations', []))
                 if op.get('stage') == 'review' and op['status'] == 'failed'), None)


def view(run):
    origin = run['frozen'].get('review_origin')
    gap = last_gap(run)
    failure = failed_review(run)
    if run['state'] not in TERMINAL:
        if origin or run.get('agent_wait', {}).get('idempotency_key', '').startswith(EXTRA) or any(
                supplemental(op) for op in run.get('operations', [])):
            return dict(evidence_state='supplementing')
        return {}
    if run['stop_reason'] == 'needs_evidence':
        return dict(evidence_state='needs_evidence', evidence_reason=run['summary']['code'])
    if gap or (origin and not run['reviews']) or (failure and supplemental(failure)):
        return dict(evidence_state='needs_evidence', evidence_reason=(
            'review_error' if failure else 'recheck_used' if origin else 'first_insufficient'))
    if failure and run['candidates']:
        return dict(evidence_state='waiting_for_review', evidence_reason=(
            'review_timeout' if failure.get('error') == 'animation_method_review_timeout' else 'review_error'))
    return {}


def interrupted_delivery(run):
    """No retry for a real verdict, an active job or an unknown delivery state."""
    ops = run.get('operations', [])
    if not (run['state'] == 'completed' and run.get('stop_reason') == 'needs_evidence'
            and run['frozen'].get('review_origin') and not run.get('reviews') and len(ops) == 1):
        return False
    op = ops[0]
    agent = op.get('agent_observation') or {}
    return bool(op.get('stage') == 'review' and op.get('status') == 'failed'
        and op.get('error') == 'animation_method_agent_failed' and not op.get('sampling_delivery')
        and agent.get('state') == 'failed' and agent.get('error_code') == 'engine_error'
        and agent.get('model_request_count') == 1 and agent.get('terminal_at')
        and agent.get('retrieved_at') and op.get('sampling_ref'))


def can_recheck(run):
    gap = last_gap(run)
    return bool(gap and enabled() and run['state'] in TERMINAL and not run['frozen'].get('review_origin')
                and gap.get('evidence', {}).get('gap_reason') in (None, 'budget_exhausted')
                and all(op['status'] in OP_TERMINAL and not supplemental(op) for op in run['operations'])
                and not failed_review(run)
                and any(c['id'] == gap['candidate_id'] and c['technical']['status'] == 'passed'
                        for c in run['candidates']))


def binding(parent):
    return dict(id=parent['id'], commission_id=parent['commission_id'],
                input_sha256=parent['input_sha256'], result_sha256=parent.get('result_sha256'),
                skill_sha256=digest(parent.get('evaluation_skill_binding')))


def root_review(run, op):
    return run['frozen'].get('review_checkpoint', {}).get('root_id', op['id'])


def retry_available(root_id, runs):
    related = [r for r in runs if r['frozen'].get('review_checkpoint', {}).get('root_id') == root_id]
    return len(related) < MAX_REVIEW_RECOVERIES and all(r['state'] in TERMINAL for r in related)


def verify_parent(service, owner, source, operation_id, *, completed):
    """Re-read trusted records, including original media and authorization, before spending."""
    parent = service.commissions.operation(owner, operation_id)
    require(parent['commission_id'] == source['id'] and parent['stage'] == 'review'
            and parent['status'] == ('completed' if completed else 'failed'))
    document = parent['input']
    require(document.get('mode') == 'review' and document.get('criteria')
            and service._protocol(source) is service.author_protocol)
    service._protocol(source).validate_input(document)
    if completed:
        service._protocol(source).validate_result(parent['result'], parent['input_sha256'], document)
    comparison = document['comparison']
    frames = document['observation']['frames']
    candidates = service.commissions._candidates(source)
    for key in ('candidate_id', 'baseline_candidate_id'):
        identity = comparison.get(key)
        if identity is None and key == 'baseline_candidate_id':
            continue
        candidate = candidates.get(identity)
        require(candidate and candidate['technical']['status'] == 'passed')
        render = service.commissions.operation(owner, candidate['operation_id'])
        require(render['stage'] == 'render' and render['status'] == 'completed'
                and render['result']['technical']['status'] == 'passed'
                and render['result']['media']['sha256'] == candidate['media']['sha256'])
        observed = [f for f in frames if f['candidate_id'] == identity]
        require(observed and all(f['media_sha256'] == candidate['media']['sha256'] for f in observed))
        service.artifact(owner, source['id'], identity, 'media')
    return parent


def reserve(service, owner, run, parent, document, key):
    # The parent's instruction has already been rendered with its exact Skill.
    return service.commissions.reserve(owner, run['id'], 'review', document, key,
        evaluation_skill_binding=parent.get('evaluation_skill_binding'),
        evaluation_skill_policy_receipt=parent.get('evaluation_skill_policy_receipt'))


def supplement(service, owner, run, parent):
    """None means reserved or waiting for admission. A reason means final hold."""
    from .effect_review_sampling import supplemental_review_document
    if run['remaining']['review'] <= 0 or run['deadline_at'] - service.clock() < 30:
        return 'budget_exhausted'
    try:
        verified = service.commissions.operation(owner, parent['id'])
        require(binding(verified) == binding(parent))
        document = supplemental_review_document(service, owner, run, verified)
    except (ServiceError, OSError) as error:
        if getattr(error, 'code', '') == 'effect_review_sampling_deadline':
            return 'budget_exhausted'
        return 'input_unavailable'
    if document is None:
        return 'no_new_frames'
    if run['deadline_at'] - service.clock() < 30:
        return 'budget_exhausted'
    require({k: v for k, v in document.items() if k != 'observation'} ==
            {k: v for k, v in parent['input'].items() if k != 'observation'})
    key = EXTRA + parent['id']
    reserve(service, owner, run, parent, document, key)
    return None


def start_historical(service, owner, body, submitted):
    require(set(body) == {'request_id', 'review_of_commission_id', 'budget'},
            'effect_review_recheck_unavailable')
    budget = body['budget']
    require(type(budget) is dict and set(budget) == {'max_rounds', 'max_seconds'}
            and type(budget['max_rounds']) is int and budget['max_rounds'] == 1
            and type(budget['max_seconds']) is int and 60 <= budget['max_seconds'] <= 1200,
            'effect_review_recheck_unavailable')
    previous = next((r for r in service.commissions.list_all(owner) if r['request_id'] == body['request_id']), None)
    if previous is not None:
        require(previous.get('submission_snapshot') == submitted and previous['frozen'].get('review_origin'),
                'animation_method_commission_idempotency_conflict')
        return service.get(owner, previous['id'])
    source = service._get_visible_commission(owner, body['review_of_commission_id'])
    require(can_recheck(source), 'effect_review_recheck_unavailable')
    gap = last_gap(source)
    parent = verify_parent(service, owner, source, gap['operation_id'], completed=True)
    require(parent['input_sha256'] == gap['evidence']['input_sha256']
            and parent['input']['comparison']['candidate_id'] == gap['candidate_id']
            and parent['input']['comparison'].get('baseline_candidate_id') == gap.get('compared_candidate_id')
            and parent['result']['review']['criteria_results'] == gap['criteria_results']
            and gap['criteria_version'] == digest(parent['input']['criteria']))
    require(service.reviewer is not None, 'effect_review_recheck_unavailable')
    if callable(getattr(service.reviewer, 'preflight', None)):
        service.reviewer.preflight(service.clock() + budget['max_seconds'])
    data = {k: deepcopy(v) for k, v in source['frozen'].items() if k in (
        'title', 'goal', 'duration_seconds', 'protocol_schema', 'use_wikiskill', 'library_binding',
        'knowledge_snapshot_id', 'constraints')}
    data.update(review_origin=binding(parent), base_commission_id=source['id'],
                base_candidate_id=gap['candidate_id'], criteria=parent['input']['criteria'],
                budget=dict(creator=0, render=0, review=1, seconds=budget['max_seconds']))
    child = service.commissions.create(owner, data, body['request_id'], submission_snapshot=submitted)
    return service.get(owner, child['id'])


def advance_historical(service, owner, run):
    origin = run['frozen']['review_origin']
    try:
        source = service._get_visible_commission(owner, origin['commission_id'])
        parent = verify_parent(service, owner, source, origin['id'], completed=True)
        require(binding(parent) == origin)
        reason = supplement(service, owner, run, parent)
    except (ServiceError, OSError):
        reason = 'input_unavailable'
    if reason:
        hold(service, owner, run, reason)


def hold(service, owner, run, reason):
    service.commissions.stop(owner, run['id'], 'needs_evidence',
        dict(code=reason, message='已有样片，审阅证据不足，等待复核。已停止自动创作。'))


def resume_document(service, owner, run, candidate):
    checkpoint = run['frozen']['review_checkpoint']
    source = service._get_visible_commission(owner, checkpoint['commission_id'])
    parent = verify_parent(service, owner, source, checkpoint['id'], completed=False)
    require(dict(binding(parent), root_id=root_review(source, parent)) == checkpoint)
    document = deepcopy(parent['input'])
    comparison = document['comparison']
    original = comparison['candidate_id']
    prior = service.commissions._candidates(source)[original]
    require(candidate['media'] == prior['media'] and candidate['method_versions'] == prior['method_versions']
            and candidate['source'] == prior['source']
            and service._artifact_operation_id(owner, candidate['operation_id']) ==
                service._artifact_operation_id(owner, prior['operation_id']))
    comparison['candidate_id'] = candidate['id']
    for frame in document['observation']['frames']:
        if frame['candidate_id'] == original:
            frame['candidate_id'] = candidate['id']
        path = service.root / 'frame-inputs' / frame['sha256']
        require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 2 * 1024 * 1024
                and hashlib.sha256(path.read_bytes()).hexdigest() == frame['sha256'],
                'animation_method_frame_changed')
    service._protocol(run).validate_input(document)
    reserve(service, owner, run, parent, document, 'review-' + candidate['id'])
