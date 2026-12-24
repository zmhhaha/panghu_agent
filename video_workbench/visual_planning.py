"""Stage four edits use a verified recording timeline and the existing writing approval."""
from copy import deepcopy
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_staged_contract import make_creative_input, make_creative_step_input
from . import candidate_recording, joint_plan_editorial_stages as reviews
from .mixed_rendering import validate_joint_plan_input


def writing_outputs(staged):
    completed = {row['step']: row for row in staged.get('creative_result', {}).get('stages', ())}
    outputs = {}
    for step in ('script', 'narration'):
        record = staged['independent']['steps'][step]
        row = completed.get(step, record['stage'])
        if record['status'] != 'confirmed' or record['stage']['output_sha256'] != digest(row['result']):
            raise ServiceError('joint_plan_editorial_draft_changed', 409)
        outputs[step] = row['result']
    return outputs


def check_source(db, op):
    staged = op['staged']
    state = staged['recording_first']
    proof = candidate_recording.require_active_timeline(
        db, op['owner'], op['project_id'], state['timeline_sha256'])
    if (proof['operation_id'] != op['id'] or proof['units'] != state['units']
            or proof['timeline'] != staged.get('recording_timeline')
            or proof['timeline']['narration_sha256'] != staged['independent']['steps']['narration']['stage']['output_sha256']):
        raise ServiceError('candidate_timeline_changed', 409)
    # An interrupted writing recheck has no approval to inherit. Resume the
    # recheck on explicit submission, without generating text or audio.
    if not needs_recheck(op):
        reviews.require_writing(op)
    return writing_outputs(staged)


def needs_recheck(op):
    return ('visual_replan' in op and 'script_editorial_skill' in op
            and op.get('script_review', {}).get('status') in ('cancelled', 'failed', 'timed_out'))


def bind_storyboard(op):
    """Rebuild the two prior receipts after freezing the new visual task's skill catalog."""
    staged = op['staged']
    creative = make_creative_input(op['document'], staged['binding'], recording_timeline=staged['recording_timeline'])
    step = make_creative_step_input(creative, 'storyboard', writing_outputs(staged))
    for row in step['prior']:
        staged['independent']['steps'][row['step']]['stage'] = row
    staged['creative_input_sha256'] = digest(creative)


def revise(db, source, project, binding, style, *, fork, confirmed_holds=None):
    original = source['staged']
    outputs = check_source(db, source)
    timeline, _ = candidate_recording.for_adoption(db, source, source['owner'], project['id'])
    # Keep provenance and budgets, but never inherit downstream jobs, decisions
    # or results from a completed/cancelled operation.
    if fork:
        op = {k: deepcopy(source[k]) for k in (
            'owner', 'project_id', 'kind', 'library_binding', 'rendering_capabilities', 'user_instruction',
            'offered_narrative_wikiskills', 'whole_script_references', 'editorial_skill', 'script_editorial_skill'
        ) if k in source}
        op.update(id=str(uuid4()), version_id=None, cancel_requested=False)
        independent = dict(manual=True, jobs=1, reviews=[], steps={})
    else:
        op = deepcopy(source)
        independent = op['staged']['independent']
        independent.pop('awaiting_step')
        independent.pop('feedback', None)
    independent.update(current_step='storyboard', dispatch_id=str(uuid4()))
    document = deepcopy(source['document'])
    document['project']['style'] = style
    if 'workflow_brief_visual_cast' in project:
        from agent_service.profiles.video_joint_plan_direction import VISUAL_CAST_GUIDANCE
        document['visual_cast'] = project['workflow_brief_visual_cast']
        document['visual_cast_guidance'] = VISUAL_CAST_GUIDANCE
    document.pop('skill_catalog', None)
    document['method_delivery'] = None
    # The skill ledger keys each freeze by consumer. A changed style is a
    # different method task even when we stay on the same operation.
    op.update(document=validate_joint_plan_input(document), method_prepared=False,
              planning_consumer_id='video-joint-plan:' + independent['dispatch_id'],
              input_sha256=digest(document), input_binding_sha256=binding)
    bound = dict(deepcopy(original['binding']), project_revision=project['revision'],
                 project_input_sha256=binding, workflow_brief_generation=project.get('workflow_brief_generation'))
    # Only the new task changes; the source binding remains frozen.
    # bind_storyboard validates this copy before the worker freezes its routes.
    # A previous release's director must never sign the new visual request.
    from agent_service.profiles.video_joint_plan_direction import DIRECTION_PROMPT_SHA256S
    from agent_service.profiles.video_storyboard_narrative import STORYBOARD_NARRATIVE_REVISION
    bound['direction_prompt_sha256s'] = deepcopy(DIRECTION_PROMPT_SHA256S)
    bound['storyboard_narrative_revision'] = STORYBOARD_NARRATIVE_REVISION
    from agent_service.profiles.video_director_framing import freeze_director_framing
    freeze_director_framing(bound)
    bound.pop('actor_staging_guidance', None)
    if document.get('visual_cast') != 'none':
        from agent_service.profiles.video_joint_plan_direction import ACTOR_STAGING_GUIDANCE
        bound['actor_staging_guidance'] = ACTOR_STAGING_GUIDANCE
    staged = op['staged'] = dict(phase='creative', independent=independent, binding=bound,
        recording_first=deepcopy(original['recording_first']), recording_timeline=original['recording_timeline'])
    for step, output in outputs.items():
        prior = original['independent']['steps'][step]
        result = dict(output, visual_style=style) if step == 'script' else output
        independent['steps'][step] = dict(status='confirmed', job_id=prior['job_id'],
            stage=dict(prior['stage'], result=result, output_sha256=digest(result)))
    if 'script_editorial_skill' in source and not needs_recheck(source):
        op['script_review'] = deepcopy(source['script_review'])
        op['reviewed_writing'] = source.get('reviewed_writing') or dict(operation_id=source['id'],
            input_sha256=source['input_binding_sha256'], planning_input_sha256=digest(source['document']),
            visual_style=outputs['script']['visual_style'])
        reviews.require_writing(op)
    adoption = project.get('joint_plan', {}).get('recording_adoption', {})
    tails = source.get('visual_replan', {}).get('trailing_seconds_by_segment', {})
    holds = deepcopy(source.get('visual_replan', {}).get('holds', []))
    if adoption.get('timeline_sha256') == timeline:
        tails = {r['segment_id']: r['trailing_seconds'] for r in adoption['recordings'] if r['trailing_seconds']}
        holds = [dict(segment_id=r['segment_id'], event_id=hold['event_id'],
            position=hold['position'], seconds=hold['seconds'])
            for r in adoption['recordings'] for hold in r.get('holds', [])]
    op['visual_replan'] = dict(parent_operation_id=source['id'], parent_version_id=source['version_id'],
        parent_timeline_sha256=timeline, trailing_seconds_by_segment=tails, style=style,
        holds=holds, recheck_writing=needs_recheck(source))
    if fork:
        candidate_recording.reuse_visual_timeline(db, op, original, confirmed_holds=confirmed_holds)
        if confirmed_holds is not None:
            op['visual_replan'].update(holds=deepcopy(staged['recording_first']['holds']),
                                       trailing_seconds_by_segment={})
    elif confirmed_holds is not None:
        raise ServiceError('joint_plan_visual_planning_unavailable', 409)
    bind_storyboard(op)
    # The worker freezes the new catalog and route before any paid dispatch.
    staged.pop('creative_input_sha256')
    return op
