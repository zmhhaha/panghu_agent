"""Application dispatch for immutable historical and current film contracts.

New plans use per-shot choices. Schema dispatch only reads frozen historical
work; it never silently falls back when a current contract is invalid.
"""
from agent_service.contracts import ServiceError, digest
from agent_service.mixed_rendering_contract import (
    CHOICES_SCHEMA, OFFER_SCHEMA, choice_engines, make_rendering_offer,
    validate_rendering_choices,
)
from agent_service.spatial_rendering_contract import resolve_quality


def module_contract(document):
    value = document if type(document) is dict else {}
    bounds = value.get('constraints') if type(value.get('constraints')) is dict else {}
    offer = bounds.get('spatial_rendering')
    if value.get('schema') == 'video.animation-film-module-input.v2' or (type(offer) is dict and offer.get('schema') == OFFER_SCHEMA):
        from agent_service.profiles import video_animation_film_module_mixed_contract
        return video_animation_film_module_mixed_contract
    from agent_service.profiles import video_animation_film_module_contract
    return video_animation_film_module_contract


def validate_core_task(document):
    return module_contract(document).validate_core_task(document)


def joint_contract(document):
    if type(document) is dict and document.get('schema_version') == 'video-joint-plan-input.v2':
        from agent_service.profiles import video_joint_plan_mixed_contract
        return video_joint_plan_mixed_contract
    from agent_service.profiles import video_joint_plan_contract
    return video_joint_plan_contract


def validate_joint_plan_input(document):
    return joint_contract(document).validate_joint_plan_input(document)


def validate_joint_plan_result(result, checksum, document, **kwargs):
    return joint_contract(document).validate_joint_plan_result(result, checksum, document, **kwargs)


def planning_method_task(document):
    return joint_contract(document).planning_method_task(document)


def resource_contract(document):
    if type(document) is dict and document.get('schema_version') == 'video-resource-plan-input.v2':
        from agent_service.profiles import video_resource_plan_mixed_contract
        return video_resource_plan_mixed_contract
    from agent_service.profiles import video_resource_plan_contract
    return video_resource_plan_contract


def default_choices(engines):
    """Neutral native-authoring choice when no scene-specific plan was offered."""
    return validate_rendering_choices(dict(schema=CHOICES_SCHEMA, preferred_engine=engines[0],
        options=[dict(schema='video.spatial-rendering-intent.v1',
            space_mode='geometric' if engine == 'three' else 'planar', engine=engine,
            camera_mode='animated', required_features=['scale', 'coverage'], optional_features=[],
            quality=dict(structural_errors='block', optional_degradation='declared')) for engine in engines]))


def rendering_offer(choices, capabilities, *, frozen=False):
    from .spatial_rendering_route import film_features
    return resolve_rendering_offer(choices, {
        engine: film_features(capabilities, engine, frozen=frozen) for engine in capabilities['allowed_engines']
    })


def resolve_rendering_offer(choices, engine_features):
    """Project the authored alternatives onto the capabilities of this film host."""
    choices = validate_rendering_choices(choices)
    eligible, qualities, unavailable = [], {}, {}
    for option in choices['options']:
        engine = option['engine']
        if engine not in engine_features:
            unavailable[engine] = ServiceError('spatial_rendering_engine_unavailable', 409)
            continue
        try:
            qualities[engine] = resolve_quality(option, engine_features[engine])
        except ServiceError as error:
            if error.code not in {'spatial_rendering_required_features_unavailable',
                                  'spatial_rendering_optional_downgrade_forbidden'}:
                raise
            unavailable[engine] = error
            continue
        eligible.append(option)
    preferred = choices['preferred_engine']
    if not eligible:
        raise unavailable[preferred]
    choices['options'] = eligible
    choices['preferred_engine'] = preferred if preferred in qualities else eligible[0]['engine']
    return make_rendering_offer(choices, qualities)


def admit_scene_choices(project, configuration, capabilities):
    """Freeze every candidate separately against the actual film host."""
    rows = []
    for scene in project['scenes']:
        choices = (scene.get('joint_plan') or {}).get('rendering_choices')
        if choices is None:
            return None
        offer = rendering_offer(choices, capabilities)
        rows.append(dict(scene_id=scene['id'], choices=offer['choices'],
            choices_sha256=offer['choices_sha256'], qualities=offer['qualities']))
    body = dict(schema='video.per-shot-rendering-route.v1', route='hyperframes-film',
        configuration_sha256=configuration['configuration_sha256'], scenes=rows,
        evidence_scope='host_frozen_choices_not_pixel_or_artistic_proof', visual_acceptance=False)
    return dict(body, sha256=digest(body))
