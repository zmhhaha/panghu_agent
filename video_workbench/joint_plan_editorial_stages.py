"""Independent writing and storyboard checkpoints for a staged planning operation."""
from copy import deepcopy
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from agent_service.evaluation_skills import (
    SCRIPT_SKILL_ID, STORYBOARD_SKILL_ID, validate_binding,
)
from . import whole_film_direction


def bind(op, bindings):
    if bindings is None:
        return
    if 'skill_id' in bindings:
        # Old, non-independent planner jobs have one assembled-draft review.
        if 'independent' in op.get('staged', {}):
            raise ServiceError('joint_plan_split_editorial_unavailable', 503)
        op['editorial_skill'] = bindings
        return
    if 'independent' not in op.get('staged', {}):
        raise ServiceError('joint_plan_independent_editorial_required', 409)
    script = validate_binding(bindings['script'], expected_skill_id=SCRIPT_SKILL_ID)
    board = validate_binding(bindings['storyboard'], expected_skill_id=STORYBOARD_SKILL_ID)
    if script['catalog_sha256'] != board['catalog_sha256'] or script['source_commit'] != board['source_commit']:
        raise ServiceError('joint_plan_editorial_release_changed', 409)
    op.update(script_editorial_skill=script, editorial_skill=board)


def writing_step(staged):
    return 'script' if 'silent_brief' in staged['binding'] else 'narration'


def writing_draft(op):
    staged = op['staged']
    independent = staged['independent']
    silent = writing_step(staged) == 'script'
    stages = independent['steps']
    completed = {row['step']: row for row in staged.get('creative_result', {}).get('stages', ())}
    draft = dict(review_kind='script', shots=[], narration=None, audio_mode='silent' if silent else 'narrated',
        source=op['document']['project']['script'], source_scenes=[
            dict(scene_id=row['scene_id'], narration=row['narration']) for row in op['document']['scenes']],
        locked_facts=staged['binding'].get('locked_facts', []),
        duration_range_seconds=staged['binding'].get('duration_range_seconds'),
        duration_range_mode=staged['binding'].get('duration_range_mode', 'hard'),
        duration_policy=staged.get('recording_first', {}).get('duration_policy'))
    for step in (('script',) if silent else ('script', 'narration')):
        row = stages[step]['stage']
        output = completed.get(step, row)['result']
        if row['output_sha256'] != digest(output):
            raise ServiceError('joint_plan_editorial_draft_changed', 409)
        draft[step] = output
    source = op.get('reviewed_writing')
    if source:
        # Reconstruct the *original* signed draft. Only the stage-four style
        # may differ. All text, narration, facts and duration inputs are still
        # read from this candidate and covered by the original review digest.
        draft['script'] = dict(draft['script'], visual_style=source['visual_style'])
    identity = dict(operation_id=source['operation_id'] if source else op['id'],
        input_sha256=source['input_sha256'] if source else op['input_binding_sha256'],
        planning_input_sha256=source['planning_input_sha256'] if source else digest(op['document']), draft=draft)
    if whole_film_direction.enabled(staged):
        identity['whole_film_direction_sha256'] = digest(staged['binding']['whole_film_direction'])
    draft['sha256'] = digest(identity)
    return draft


def pending(kind, *, resources=False):
    return dict(operation_id=str(uuid4()), status='pending', review_kind=kind,
        resource_after_approval=resources, input_ref=None, job_id=None,
        submit_attempted=False, cancel_attempts=0, next_cancel_at=0, error=None)


def queue_writing(op, *, reused=False):
    op['editorial_review'] = dict(pending('script'), draft_sha256=writing_draft(op)['sha256'],
        reused=reused)
    op['status'] = 'running'


def clear_writing(op):
    op.pop('reviewed_writing', None)
    review = op.pop('script_review', None)
    if review:
        op.setdefault('script_review_history', []).append(review)


def require_writing(op):
    if 'script_editorial_skill' not in op:
        return
    review = op.get('script_review', {})
    if (review.get('status') != 'approved'
            or review.get('draft_sha256') != writing_draft(op)['sha256']
            or review['skill']['sha256'] != op['script_editorial_skill']['sha256']
            or review['report_sha256'] != digest(review.get('report'))
            or review['report']['verdict'] != 'approve'):
        raise ServiceError('joint_plan_script_review_required', 409)


def approval(op):
    require_writing(op)
    return {key: deepcopy(op['script_review'][key]) for key in
            ('operation_id', 'draft_sha256', 'input_sha256', 'report_sha256', 'skill')}
