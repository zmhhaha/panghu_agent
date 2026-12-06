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


SPATIAL_REVIEW_IDS = frozenset({'spatial_structure', 'lighting', 'visual_readability'})


def validate_spatial_review(value):
    """Validate observable geometry and lighting checks deferred to shot review."""
    code = 'joint_plan_spatial_review_invalid'
    require(type(value) is list and 1 <= len(value) <= len(SPATIAL_REVIEW_IDS), code)
    seen = set()
    for row in value:
        require(type(row) is dict and set(row) == {'id', 'description'}, code)
        identity, description = row['id'], row['description']
        require(type(identity) is str and identity in SPATIAL_REVIEW_IDS and identity not in seen, code)
        require(type(description) is str and 0 < len(description) <= 400 and bool(description.strip())
                 and all(ch.isprintable() or ch in '\n\r\t' for ch in description), code)
        seen.add(identity)


def require(condition, code):
    if not condition:
        raise ServiceError(code, 422)
