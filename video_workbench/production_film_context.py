"""Shared exact semantic inputs for audio-first film continuity.

This records authoring intent and speech options only. Candidate insertions,
manual media heads and review flags cannot change the frozen content identity.
"""
from copy import deepcopy

from agent_service.contracts import ServiceError
from .audio_store import narration_document
from .explanation_store import scene_visual_binding, visual_generation_description
from .hyperframes_film_limits import FPS, MAX_FRAMES


def shot_objective(scene):
    return (scene.get('joint_plan') or {}).get('communication_objective')


def frozen_shot_objectives(film, project=None):
    """Pair approved objectives with the corresponding frozen film intervals."""
    by_id = {scene['id']: scene for scene in project['scenes']} if project is not None else {}
    result = []
    for row in film['scenes']:
        objective = shot_objective(by_id.get(row['scene_id'], {}))
        if objective is None:
            objective = row.get('communication_objective')
        if objective is not None:
            result.append(dict(scene_id=row['scene_id'], start_seconds=row['start_seconds'],
                end_seconds=row['end_seconds'], communication_objective=deepcopy(objective)))
    return result


def _film_visual_intent(scene):
    description = visual_generation_description(scene, enforce_limit=True)
    plan = scene.get('joint_plan') or {}
    references = plan.get('skill_references')
    if not references or plan.get('visual_binding_sha256') != scene_visual_binding(scene):
        return description
    heading = '\n\nFrozen WikiSkill reference pointers from planning\n'
    for row in references:
        pointer = f"- {row['package_sha256']} {row['path']}\n"
        if len(description) + len(heading) + len(pointer) <= 10000:
            description += heading + pointer
            heading = ''
    return description


def freeze_production_inputs(store, project, *, film_aware=False):
    from .motion_store import semantic_binding
    provider = store._project_speech_provider(project)
    joint = project.get('joint_plan') or {}
    silent = joint.get('silent_handoff')
    intervals = {}
    if silent is not None:
        from .staged_silent_candidate import HANDOFF_SCHEMA
        if (silent.get('schema_version') != HANDOFF_SCHEMA or silent.get('fps') != FPS
                or len(silent['scenes']) != len(project['scenes'])):
            raise ServiceError('joint_plan_silent_source_changed', 409)
        cursor = 0
        for scene, row in zip(project['scenes'], silent['scenes'], strict=True):
            start, end = row['start_frame'], row['end_frame']
            plan = scene.get('joint_plan') or {}
            if (not (type(start) is int and type(end) is int and start == cursor < end <= MAX_FRAMES)
                    or row['project_scene_id'] != scene['id'] or plan.get('version_id') != joint['version_id']
                    or plan.get('segment_id') != row['scene_segment_id'] or scene['narration'] != ''
                    or scene['duration_seconds'] != (end - start) / FPS
                    or plan.get('rendering_choices') != row['rendering_choices']
                    or row['visual_binding_sha256'] != scene_visual_binding(scene)):
                raise ServiceError('joint_plan_silent_source_changed', 409)
            intervals[scene['id']] = dict(start_frame=start, end_frame=end)
            cursor = end
        if cursor != silent['frame_count']:
            raise ServiceError('joint_plan_silent_source_changed', 409)
    frozen = dict(title=project['title'], script=project['script'], style=project.get('style', ''),
        joint_plan=deepcopy(project.get('joint_plan')), provider=provider,
        scenes=[dict(id=scene['id'], title=scene['title'],
            semantic_binding=semantic_binding(project, scene),
            audio_input=None if silent is not None else narration_document(scene, provider),
            joint_plan=deepcopy(scene.get('joint_plan')),
            duration_seconds=scene['duration_seconds'], format=scene.get('format', 'svg'),
            leading_seconds=scene.get('leading_seconds', 0), trailing_seconds=scene.get('trailing_seconds', 0))
            for scene in project['scenes']])
    if film_aware:
        for item, scene in zip(frozen['scenes'], project['scenes']):
            if silent is not None:
                item['silent_interval'] = intervals[scene['id']]
                item['visual_intent'] = scene['visual_description']
            else:
                item['visual_intent'] = _film_visual_intent(scene)
            objective = shot_objective(item)
            if objective is not None:
                item['communication_objective'] = deepcopy(objective)
            plan = scene.get('joint_plan') or {}
            checks = plan.get('spatial_review')
            if checks is not None and plan.get('visual_binding_sha256') == scene_visual_binding(scene):
                item['spatial_review'] = deepcopy(checks)
    return frozen
