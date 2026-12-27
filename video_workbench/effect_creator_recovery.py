"""Restore the last verified author input on an explicit effect-library retry.

The author profiles emit a single validated result. Model events and unfinished
workspace writes are never usable results. Completed creator operations have
their own durable checkpoint in the commission store.
"""
from copy import deepcopy

from agent_service.contracts import ServiceError, digest


def failed_author(run):
    """Return the failed, submitted stage of ordinary single-author runs only."""
    if run['state'] != 'failed' or run['frozen'].get('collaboration'):
        return None
    failed = next((op for op in reversed(run['operations']) if op['status'] == 'failed'), None)
    if not failed or failed['stage'] != 'creator' or not failed.get('job_id'):
        return None
    if failed['input'].get('mode') not in ('plan', 'create'):
        return None
    return failed


def checkpoint_info(run):
    failed = failed_author(run)
    if not failed:
        return None
    return dict(stage=failed['input']['mode'], operation_id=failed['id'],
                input_sha256=failed['input_sha256'], automatic_retry=False,
                completed_creator_steps=sum(op['stage'] == 'creator' and op['status'] == 'completed'
                                            for op in run['operations']))


def validate_checkpoint(previous, protocol):
    op = failed_author(previous)
    if op is None:
        return
    document = op['input']
    plans = [row for row in previous['operations'] if row['stage'] == 'creator'
             and row['status'] == 'completed' and row['input'].get('mode') == 'plan']
    creates = [row for row in previous['operations'] if row['stage'] == 'creator'
               and row['status'] == 'completed' and row['input'].get('mode') == 'create']
    planning = document['mode'] == 'plan'
    if (op['commission_id'] != previous['id'] or op.get('result') is not None
            or document.get('schema') != protocol.INPUT_SCHEMA or digest(document) != op['input_sha256']
            or document.get('goal') != previous['frozen']['goal']
            or op['idempotency_key'] != ('plan' if planning else f'create-{len(creates)}')
            or (planning and (plans or creates)) or (not planning and len(plans) != 1)):
        raise ServiceError('animation_method_creator_checkpoint_invalid', 409)
    protocol.validate_input(document)
    if not planning:
        plan = plans[0]
        protocol.validate_result(plan['result'], plan['input_sha256'], plan['input'])
        if document['criteria'] != plan['result']['criteria']:
            raise ServiceError('animation_method_creator_checkpoint_invalid', 409)


def restore_input(previous, document, key, protocol):
    """Only the failed operation receives recovery context. Later rounds are fresh."""
    failed = failed_author(previous)
    if not failed or failed['idempotency_key'] != key:
        return document
    validate_checkpoint(previous, protocol)
    saved = failed['input']
    if (saved['mode'] != document['mode'] or saved['criteria'] != document['criteria']
            or saved['methods'] != document['methods']):
        raise ServiceError('animation_method_creator_checkpoint_changed', 409)
    # A later-round failure can have an approved baseline and review guidance
    # unavailable in the new run. Keep them together, using today's validated
    # protocol and framework constraints for the new execution.
    document = deepcopy(document)
    document['base_source'] = deepcopy(saved['base_source'])
    document['feedback'] = saved['feedback']
    stage = saved['mode']
    instruction = (
        'Finish one concise plan. Keep required criteria and method fields complete. '
        'For new criteria give absolute times in seconds. Avoid redundant alternatives.'
        if stage == 'plan' else
        'The validated plan is already supplied. Preserve its criteria and complete one '
        'working source using the supplied baseline and feedback when present.')
    document['constraints']['creator_recovery'] = dict(
        schema='video.effect-creator-recovery.v1', stage=stage,
        previous_input_sha256=failed['input_sha256'],
        instruction=instruction + ' Prioritize the required output file over commentary. '
        'No prior partial output is available. Follow all normal validation requirements.')
    protocol.validate_input(document)
    return document
