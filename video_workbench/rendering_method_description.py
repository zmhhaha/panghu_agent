"""Passive, source-bound descriptions shared by laboratory knowledge capture.

These records separate an authored visual method from its implementation. They
do not infer the original video's backend, admit dependencies, or certify pixels.
Frozen source records remain verbatim; this is a separately identified view.
"""
from copy import deepcopy

from agent_service.contracts import digest


SCHEMA = 'video.rendering-method-description.v1'


def rendering_method_guidance():
    return dict(schema='video.rendering-method-guidance.v1', instructions=[
        'Describe the visual goal and reusable mechanism separately from the backend used by your source. '
        'Explain spatial structure, layers, coverage, lighting and absolute-time camera motion when relevant.',
        'Record the actual primary engine in source.engine. Explain supporting techniques and their roles in '
        'the method text when used; a declaration does not establish their visible contribution.',
        'Separate observed reference facts, implementation hypotheses and the behavior actually reproduced. '
        'Reference pixels do not reveal whether their original author used Canvas, SVG, Three.js or another tool.',
        'State applicability, concrete dependencies, cost, failure modes and alternatives. A mechanism may '
        'transfer across backends; its source code and libraries require separate compatibility checks.',
        'Use only the frozen admitted capabilities. Canvas library availability does not admit that library '
        'in a Three host or grant a new context. Keep shared-depth geometry with its depth owner.',
        'Choose or combine techniques to satisfy the visual goal within the same budget. Neither multiple '
        'engines nor WikiSkill use is mandatory or rewarded. A better original implementation is welcome.',
        'Reuse valid source, assets and spatial planning when making an authorized local repair. Do not '
        'generate extra content, transfer tasks or candidates merely to demonstrate a different backend.',
    ])


def describe_rendering_method(candidate, *, goal, criteria, evidence_scope):
    """Derive only facts already present in the captured candidate.

    Missing declarations remain missing. Source identity and method references
    are preserved without making guessed component or library compatibility
    claims, including for historical candidates with no method carrier.
    """
    source = candidate.get('source')
    if type(source) is not dict:
        return None
    method = candidate.get('method')
    strategy = source.get('strategy')
    declaration = (method.get('technique') if type(method) is dict else None)
    if declaration is None and type(strategy) is dict:
        declaration = strategy.get('description')
    return dict(schema=SCHEMA,
        visual_goal=dict(goal=deepcopy(goal), criteria=deepcopy(criteria)),
        mechanism=dict(declaration=deepcopy(declaration),
            method_sha256=digest(method) if method is not None else None,
            method_version_ids=deepcopy(candidate.get('method_versions', [])),
            evidence_scope='authored_declaration_not_observed_original_implementation'),
        implementation=dict(primary_engine=source.get('engine'),
            source_object_sha256=digest(source), declared_source_sha256=source.get('source_sha256'),
            strategy=deepcopy(strategy),
            component_techniques=None,
            evidence_scope='bound_source_declaration_not_pixel_contribution_or_runtime_admission'),
        runtime_requirements=deepcopy(method.get('runtime_requirements', {})) if type(method) is dict else {},
        evidence=dict(scope=evidence_scope, candidate_id=candidate.get('id'),
            candidate_status=candidate.get('status'),
            review_sha256=digest(candidate['review']) if candidate.get('review') is not None else None,
            artistic_acceptance='not_established_by_this_description',
            original_backend='unknown'),
        extraction_guidance=rendering_method_guidance())
