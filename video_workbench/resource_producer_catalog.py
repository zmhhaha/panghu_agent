"""Offer only production resources whose current producer/consumer passed admission."""
from copy import deepcopy

from agent_service.contracts import ServiceError
from agent_service.profiles.video_resource_plan_contract import catalogue


def admitted_resource_producers(film_creation, owner, *, extra_producers=None):
    rows = []
    if film_creation is not None and film_creation.enabled:
        try:
            film_creation.readiness()
            film_creation.preflight_resources(owner)
        except ServiceError:
            pass
        else:
            row = dict(id='manim', kind='animation', revision='manim-cairo-1',
                admitted=True,
                capabilities=['manim', 'transparent-png-sequence', 'local-frame-clock'],
                description='Agent-authored Manim Cairo animation rendered to transparent PNG frames. '
                    'Use for a short mathematical or geometric demonstration when it helps explain the objective. '
                    'HTML/SVG, Canvas and Three.js remain available during whole-film rendering; '
                    'an empty preproduction graph is valid. No TeX or word-level timing is provided.',
                limits=dict(max_frames=60, max_width=640, max_height=360, renderer='cairo',
                    latex_available=False))
            rows.append(catalogue([row])[0])
    if extra_producers is not None:
        if type(extra_producers) is not dict:
            raise ServiceError('resource_producer_admission_invalid', 422)
        seen = {'manim'}
        for key in sorted(extra_producers):
            provider = extra_producers[key]
            if type(key) is not str or not callable(provider):
                raise ServiceError('resource_producer_admission_invalid', 422)
            try:
                row = provider(owner)
            except ServiceError:
                continue
            if row is None:
                continue
            try:
                checked = catalogue([deepcopy(row)])[0]
            except ServiceError:
                continue
            if checked['id'] != key:
                raise ServiceError('resource_producer_admission_id_mismatch', 409)
            if checked['id'] in seen:
                raise ServiceError('resource_producer_admission_duplicate', 409)
            seen.add(checked['id'])
            rows.append(checked)
    return rows
