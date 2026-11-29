"""Thin business binding over the shared immutable evaluation Skill service."""
from agent_service.contracts import ServiceError


def configured_repository(value=None):
    if value is not None:
        return value
    from agent_service.evaluation_skills import configured_repository as configured
    return configured()


def freeze_for_operation(service, owner, operation_id, skill_id):
    repository=getattr(service,'evaluation_skills',None)
    if repository is None:
        raise ServiceError('evaluation_skill_repository_unavailable',503)
    snapshots=getattr(service,'evaluation_skill_snapshots',None)
    if snapshots is None:
        from agent_service.evaluation_skills import EvaluationSkillSnapshots
        snapshots=EvaluationSkillSnapshots(service.root/'evaluation-skill-snapshots')
        service.evaluation_skill_snapshots=snapshots
    return snapshots.freeze(owner,operation_id,repository,skill_id)


def submission_options(operation, *, skill_id):
    """Historical operations without a binding retain their exact old request."""
    if 'evaluation_skill_binding' not in operation:
        return {}
    from agent_service.evaluation_skills import validate_binding
    return dict(evaluation_skill_binding=validate_binding(
        operation['evaluation_skill_binding'],expected_skill_id=skill_id))
