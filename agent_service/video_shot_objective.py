"""Business contract for one shot’s frozen expression goal."""
from .contracts import ServiceError


def validate_communication_objective(value, narration):
    code = 'joint_plan_shot_objective_invalid'
    limits = {'understanding': 500, 'narration_excerpt': 1000, 'visual_relation': 800}
    require(type(value) is dict and set(value) == set(limits), code)
    for name, limit in limits.items():
        text = value[name]
        require(type(text) is str and 0 < len(text) <= limit and bool(text.strip())
                 and all(ch.isprintable() or ch in '\n\r\t' for ch in text), code)
    require(narration is None or value['narration_excerpt'] in narration, code)


def require(condition, code):
    if not condition:
        raise ServiceError(code, 422)
