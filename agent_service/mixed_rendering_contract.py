"""Bounded choices for new films; historical singleton intents stay unchanged.

Choices express authoring requirements, never runtime or visual acceptance.
The host resolves each backend against its own admitted capabilities.
"""
from copy import deepcopy

from .contracts import ServiceError, digest
from .spatial_rendering_contract import foundation_guidance, resolve_quality, validate_rendering_intent

CHOICES_SCHEMA = 'video.rendering-choices.v1'
GUIDANCE_SCHEMA = 'video.mixed-rendering-guidance.v1'
OFFER_SCHEMA = 'video.film-rendering-offer.v2'
ENGINES = frozenset({'html-svg', 'canvas', 'three'})
COMPOSITION_ENGINES = {
    'html-svg': frozenset({'html-svg'}),
    'canvas': frozenset({'canvas', 'html-svg'}),
    'three': ENGINES,
}


def require(value, code='rendering_choices_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def validate_rendering_choices(value, *, allowed_engines=None):
    require(type(value) is dict and set(value) == {'schema', 'preferred_engine', 'options'}
        and value['schema'] == CHOICES_SCHEMA)
    options = value['options']
    require(type(options) is list and 1 <= len(options) <= 3)
    checked = [validate_rendering_intent(option) for option in options]
    engines = [option['engine'] for option in checked]
    require(len(set(engines)) == len(engines), 'rendering_choices_duplicate_engine')
    require(type(value['preferred_engine']) is str and value['preferred_engine'] in engines,
        'rendering_choices_preference_invalid')
    require(allowed_engines is None or set(engines) <= set(allowed_engines),
        'rendering_choices_engine_not_offered', 409)
    return deepcopy(value)


def choice_engines(value):
    return [option['engine'] for option in validate_rendering_choices(value)['options']]


def mixed_foundation_guidance():
    common = foundation_guidance()
    return dict(schema=GUIDANCE_SCHEMA, choices_schema=CHOICES_SCHEMA,
        option_guidance=common, max_options=3,
        instructions=[
            'Choose rendering choices separately for each scene from its visual objective and admitted capabilities.',
            'preferred_engine is an initial preference, never a singleton restriction. Offer useful alternatives only; one is valid.',
            'An author may change primary backend within these frozen choices and budget when source constraints or supplied review evidence justify it; preserve the same communication objective.',
            'A module can combine admitted drawing techniques. The primary engine declares its strongest runtime requirement; a Three module may own Canvas2D and SVG layers.',
            'Engine names do not broaden library compatibility. Canvas drawing APIs cannot run on a Three renderer; shared visual reasoning may be reimplemented with honest limitations.',
            'Judge the result by its objective and actual visible behavior. Neither multiple engines nor WikiSkill use earns credit or is mandatory.',
        ])


OFFER_INSTRUCTIONS = (
    'Choose the primary backend from the frozen options. Select supporting techniques from the host composition combination for that primary. preferred_engine is not mandatory.',
    'Preserve the scene objective, original clock, resources and budget. Explain a different choice using actual source constraints or supplied evidence; do not invent rendering or observation.',
    'Honor the selected primary backend spatial, camera, feature and quality requirements. Supporting techniques cannot relax the objective. Engine availability is not proof of visual success.',
    'The primary module engine declares its strongest runtime: WebGL requires three; otherwise Canvas2D requires canvas; pure DOM/SVG uses html-svg. Three may include Canvas2D and SVG; canvas may include SVG.',
    'Use only libraries and assets admitted for the actual consuming backend. A Canvas-only ink library is not a Three material, geometry, shading or camera implementation.',
)


def make_rendering_offer(choices, qualities):
    choices = validate_rendering_choices(choices)
    require(type(qualities) is dict and set(qualities) == set(choice_engines(choices)),
        'rendering_offer_qualities_invalid')
    for option in choices['options']:
        quality = qualities[option['engine']]
        require(type(quality) is dict and type(quality.get('enabled_features')) is list,
            'rendering_offer_quality_invalid')
        require(resolve_quality(option, quality['enabled_features']) == quality,
            'rendering_offer_quality_mismatch')
    body = dict(schema=OFFER_SCHEMA, revision=2, choices=choices, choices_sha256=digest(choices),
        qualities=deepcopy(qualities), instructions=list(OFFER_INSTRUCTIONS),
        evidence_scope='host_frozen_choices_and_feature_availability_not_execution_or_visual_acceptance')
    return dict(body, sha256=digest(body))


def validate_rendering_offer(value):
    require(type(value) is dict and set(value) == {'schema', 'revision', 'choices', 'choices_sha256',
        'qualities', 'instructions', 'evidence_scope', 'sha256'}, 'rendering_offer_invalid')
    require(type(value['revision']) is int and value['revision'] == 2, 'rendering_offer_revision_invalid')
    require(value == make_rendering_offer(value['choices'], value['qualities']), 'rendering_offer_binding_mismatch', 409)
    return deepcopy(value)


def validate_rendering_selection(value, offer, module):
    offer = validate_rendering_offer(offer)
    require(type(value) is dict and set(value) == {'primary_engine', 'techniques', 'reason'},
        'rendering_selection_invalid')
    require(value['primary_engine'] == module['engine']
        and value['primary_engine'] in choice_engines(offer['choices']), 'rendering_selection_engine_mismatch', 409)
    require(type(value['reason']) is str and value['reason'].strip() and len(value['reason']) <= 4000,
        'rendering_selection_reason_required')
    techniques = value['techniques']
    require(type(techniques) is list and 1 <= len(techniques) <= 3, 'rendering_selection_techniques_invalid')
    seen = set()
    for row in techniques:
        require(type(row) is dict and set(row) == {'engine', 'purpose'}
            and type(row['engine']) is str and row['engine'] in COMPOSITION_ENGINES[value['primary_engine']]
            and row['engine'] not in seen and type(row['purpose']) is str and row['purpose'].strip()
            and len(row['purpose']) <= 2000, 'rendering_selection_techniques_invalid')
        seen.add(row['engine'])
    require(value['primary_engine'] in seen, 'rendering_selection_primary_technique_missing')
    require(('three' not in seen or module['engine'] == 'three')
        and ('canvas' not in seen or module['engine'] in {'canvas', 'three'}),
        'rendering_selection_primary_runtime_invalid')
    return deepcopy(value)
