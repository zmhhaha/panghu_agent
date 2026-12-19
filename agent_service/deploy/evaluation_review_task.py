"""Exact original review input identity plus optional frozen evaluation content.

This does not approve an image, copy acceptance, or loosen custody checks. Only
registered review roles can add a verified evaluation content binding.
"""
from agent_service.evaluation_skills import EDITORIAL_SKILL_ID, EDITORIAL_SKILLS, require
from agent_service.profiles.evaluation_skill_task import FIELD


REVIEW_SKILLS = {
    'video.joint-plan-editorial-review.v1': EDITORIAL_SKILL_ID,
    'video.animation-review.v4': 'production-review',
    'video.animation-method-review.v2': 'effect-review',
    'video.picture-learning-review.v1': 'picture-learning-review',
    'video.reference-learning-review.v1': 'video-learning-review',
}


def review_task_matches(profile, task, expected):
    """Keep all original task fields exact; validate only the allowed addition."""
    if type(task) is not dict or type(expected) is not dict or FIELD in expected:
        return False
    if FIELD not in task:
        return task == expected
    if profile == 'video.art-studio.v1':
        from agent_service.profiles import implementation
        implementation(profile).validate_task(task)
        return {key:value for key,value in task.items() if key != FIELD} == expected
    if profile not in REVIEW_SKILLS or set(task) != set(expected) | {FIELD}:
        return False
    if {key: value for key, value in task.items() if key != FIELD} != expected:
        return False
    from agent_service.evaluation_skills import validate_binding
    from agent_service.profiles import implementation
    expected_skill = REVIEW_SKILLS[profile]
    if expected_skill == EDITORIAL_SKILL_ID:
        require(validate_binding(task[FIELD])['skill_id'] in EDITORIAL_SKILLS, 'evaluation_skill_binding_invalid')
    else:
        validate_binding(task[FIELD], expected_skill_id=expected_skill)
    implementation(profile).validate_task(task)
    return True
