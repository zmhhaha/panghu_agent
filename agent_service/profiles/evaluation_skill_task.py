"""Frozen evaluation content in the existing task and profile contracts."""
from agent_service.contracts import ServiceError

FIELD='evaluation_skill_binding'


def validate_task_binding(task, skill_id, *, enabled):
    if FIELD not in task:
        return None
    if not enabled:
        raise ServiceError('evaluation_skill_not_allowed_for_role',422)
    from agent_service.evaluation_skills import validate_binding
    return validate_binding(task[FIELD],expected_skill_id=skill_id)


def apply_profile_prompt(prompt, task, skill_id, surface):
    binding=validate_task_binding(task,skill_id,enabled=True)
    if binding is None:
        # Existing persisted jobs retain their original complete procedure.
        return prompt
    from agent_service.evaluation_skills import apply_text
    return apply_text(prompt,binding,surface=surface)
