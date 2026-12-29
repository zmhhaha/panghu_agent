"""Offer only production resources whose current producer/consumer passed admission."""
from copy import deepcopy
import os

from agent_service.contracts import ServiceError
from agent_service.profiles.video_resource_plan_contract import IMAGE, IMAGE_POSTPROCESS, catalogue


def image_limit():
    """Default per-film count of distinct illustrations, excluding corrections."""
    value = os.environ.get('VIDEO_IMAGE_MAX_IMAGES', '16').strip()
    if value not in {str(n) for n in range(1, 17)}:
        raise ServiceError('generated_image_budget_invalid', 422)
    return int(value)


def with_image_producer(producers, *, revision, shots, max_images=None, postprocess=False):
    """The caller supplies an admitted producer revision and this candidate's trusted shot IDs."""
    rows = [row for row in catalogue(producers) if row['id'] != IMAGE]
    if not revision or not shots:
        return rows
    capabilities = ['generated-image', 'static-png', 'reference-edit']
    if postprocess is True:
        capabilities.extend(IMAGE_POSTPROCESS)
    return catalogue([*rows, dict(id=IMAGE, kind='image', revision=revision, admitted=True,
        capabilities=capabilities,
        description='Generate a static PNG where visual detail or continuity matters. Reuse one node for '
            'unchanged pixels across shots. Only a reviewed image in the same graph can supply an edit. '
            'Prefer crop, zoom and code overlays for close-ups. Reference editing may retain the original '
            'camera angle. Only require a new angle when the storyboard needs it. '
            'Use the exact shot identifiers in limits.shots. The host binds final frame times.',
        limits=dict(max_jobs=image_limit() if max_images is None else max_images, shots=shots))])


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
            if key == IMAGE:
                # Static images require the per-candidate offer built by with_image_producer.
                continue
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
