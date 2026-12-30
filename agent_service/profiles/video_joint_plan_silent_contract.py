"""Shared validation for visual beats and frame clocks in silent planning."""

from decimal import Decimal, ROUND_CEILING
from itertools import groupby
import re

from ..video_shot_objective import validate_spatial_review
from . import video_python2d_contract as python2d
from .video_explanation_contract import _fields, _require, _strings, _text
from .video_joint_plan_staged_scenes import (
    MAX_PRODUCTION_SCENES, MAX_STORYBOARD_SHOTS, _scene_options, _shot_selections,
    _validate_visual_transition, visual_setting_sha256,
)

FPS = 24
MAX_FRAMES = 300 * FPS
SILENT_TECHNICAL_RESULT_SCHEMA = 'video-joint-plan-silent-technical-result.v1'
SILENT_PREFAB_RESULT_SCHEMA = 'video-joint-plan-silent-technical-result.v2'
SKIPPED_NARRATION = dict(status='skipped', reason='silent_brief')
SILENT_IMPLEMENTATION_MAX_CHARS = 800
_ID = re.compile('[a-z][a-z0-9_-]{0,39}')
_SHOT_PROSE = ('visual_description', 'visual_relation', 'expression', 'delivery_note')
_SHOT_FIELDS = {*_SHOT_PROSE, 'segment_id', 'shot_id', 'start_frame', 'end_frame', 'visual_steps',
    'spatial_review', 'technique_priority', 'technique_reason', 'entry_state', 'exit_state',
    'change_reason', 'visual_beats', 'cues'}


def _identify(value, seen, code):
    _require(type(value) is str and _ID.fullmatch(value) and value not in seen, code)
    seen.add(value)


def _frame_range(start, end, ceiling, code):
    _require(type(start) is int and type(end) is int and 0 <= start < end <= ceiling, code)


def _validate_visual_beats(shot, cue_ids):
    code = 'joint_plan_silent_beat_invalid'
    duration = shot['end_frame'] - shot['start_frame']
    beats = shot['visual_beats']
    _require(type(beats) is list and 1 <= len(beats) <= 16, code)
    by_id, seen, previous = {}, set(), 0
    for beat in beats:
        _fields(beat, {'id', 'start_frame', 'end_frame', 'description'})
        _identify(beat['id'], seen, code)
        _frame_range(beat['start_frame'], beat['end_frame'], duration, code)
        _require(beat['start_frame'] >= previous, code)
        _text(beat['description'], 360, prose=True)
        by_id[beat['id']] = beat
        previous = beat['end_frame']
    cues = shot['cues']
    code = 'joint_plan_silent_cue_invalid'
    _require(type(cues) is list and 1 <= len(cues) <= 16, code)
    for cue in cues:
        _fields(cue, {'id', 'beat_id', 'frame'})
        _identify(cue['id'], cue_ids, code)
        beat = by_id.get(cue['beat_id']) if type(cue['beat_id']) is str else None
        _require(beat is not None and type(cue['frame']) is int
                 and beat['start_frame'] <= cue['frame'] < beat['end_frame'], code)


def validate_silent_storyboard(board, script, source):
    required = {'visual_setting_sha256', 'shots'}
    _require(type(board) is dict and required <= set(board) <= required | {'wikiskill_uses','direction'},
             'joint_plan_silent_storyboard_invalid')
    _require(board['visual_setting_sha256'] == visual_setting_sha256(source, script),
             'joint_plan_storyboard_visual_setting_mismatch')
    shots = board['shots']
    _require(type(shots) is list and 1 <= len(shots) <= MAX_STORYBOARD_SHOTS, 'joint_plan_storyboard_shot_count_invalid')
    for shot in shots:
        _fields(shot, _SHOT_FIELDS)
    segments = script['segments']
    groups = [(segment_id, list(group)) for segment_id, group in groupby(shots, key=lambda shot: shot['segment_id'])]
    _require([segment_id for segment_id, _ in groups] == [segment['segment_id'] for segment in segments],
             'joint_plan_storyboard_segment_order')
    shot_ids, cue_ids, previous_exit = set(), set(), None
    for (_, group), segment in zip(groups, segments, strict=True):
        frames = int((Decimal(str(segment['duration_seconds'])) * FPS).to_integral_value(rounding=ROUND_CEILING))
        end = 0
        for shot in group:
            _identify(shot['shot_id'], shot_ids, 'joint_plan_storyboard_shot_id_invalid')
            _frame_range(shot['start_frame'], shot['end_frame'], frames, 'joint_plan_silent_shot_clock_invalid')
            _require(shot['start_frame'] == end, 'joint_plan_silent_shot_clock_invalid')
            end = shot['end_frame']
            for key, limit in zip(_SHOT_PROSE, (8000, 800, 2000, 400), strict=True):
                _text(shot[key], limit, empty=key == 'delivery_note', prose=True)
            _strings(shot['visual_steps'], 1, 10, 500, prose=True)
            if shot['spatial_review'] is not None:
                validate_spatial_review(shot['spatial_review'])
            _require(shot['technique_priority'] in ('ordinary', 'key'), 'joint_plan_storyboard_technique_priority_invalid')
            _text(shot['technique_reason'], 400, empty=shot['technique_priority'] == 'ordinary', prose=True)
            _validate_visual_transition(shot, previous_exit)
            previous_exit = shot['exit_state']
            _validate_visual_beats(shot, cue_ids)
        _require(end == frames, 'joint_plan_silent_shot_clock_invalid')
    if 'direction' in board:
        from .video_joint_plan_direction import validate_direction
        validate_direction(board, source)
    return board


def validate_silent_brief(brief):
    _require(type(brief) is dict and {'audio_mode', 'duration_range_frames'} <= set(brief)
             <= {'audio_mode', 'duration_range_frames', 'locked_facts'}
             and brief['audio_mode'] == 'silent', 'joint_plan_silent_brief_required')
    limits = brief['duration_range_frames']
    _require(type(limits) is list and len(limits) == 2 and all(type(bound) is int for bound in limits)
             and 1 <= limits[0] <= limits[1] <= MAX_FRAMES, 'joint_plan_silent_duration_range_invalid')


def silent_production_groups(technical, board, planning, read_packages):
    """Resolve the full shot partition and independently read case bindings."""
    allowed = set(planning['allowed_engines'])
    shots = board['shots']
    selections = _shot_selections(technical['shot_selections'], shots, allowed,
                                  implementation_max_chars=SILENT_IMPLEMENTATION_MAX_CHARS)
    groups = technical['scene_groups']
    _require(type(groups) is list and 1 <= len(groups) <= MAX_PRODUCTION_SCENES,
             'joint_plan_production_scene_count_invalid')
    projected, offset = [], 0
    for group in groups:
        _fields(group, {'shot_ids', 'rendering_choices', 'options'})
        shot_ids = group['shot_ids']
        _require(type(shot_ids) is list and bool(shot_ids), 'joint_plan_scene_shot_coverage')
        rows = shots[offset:offset + len(shot_ids)]
        _require(shot_ids == [shot['shot_id'] for shot in rows], 'joint_plan_scene_shot_coverage')
        segment_id = rows[0]['segment_id']
        _require(all(shot['segment_id'] == segment_id for shot in rows), 'joint_plan_scene_shot_coverage')
        offset += len(shot_ids)
        choices, evidence = _scene_options(group, [selections[shot_id] for shot_id in shot_ids],
                                           allowed, read_packages)
        projected.append((segment_id, shot_ids, rows, choices, evidence))
    _require(offset == len(shots), 'joint_plan_scene_shot_coverage')
    return selections, projected


def silent_resource_node(row, goal):
    """Project a validated goal into a definition. The handoff owns its scene and clock."""
    # Legacy v1 goals were strings and described only Manim.
    if type(goal) is str:
        goal = dict(producer='manim', objective=goal)
    producer = goal['producer']
    if producer == python2d.PRODUCER:
        inputs = dict(recipe=goal['recipe'])
        capabilities = list(python2d.CAPABILITIES)
    else:
        inputs = dict(resource_authoring=dict(kind='manim', width=640, height=360,
            frame_count=row['frame_count'], global_start_frame=0, seed=0))
        capabilities = ['manim']
    return dict(id=row['resource_id'], kind='animation', producer=producer,
                objective=goal['objective'], inputs=inputs, dependencies=[],
                required_capabilities=capabilities, key_effects=[])


def validate_silent_technical_resources(placements, goals, board, groups, *, manim, python2d_offer=None):
    """Bind every proposed resource to an admitted producer and a shot interval."""
    code = 'joint_plan_silent_resource_placement_invalid'
    prefabs = python2d_offer is not None
    _require(type(placements) is list and len(placements) <= (16 if prefabs else 32)
             and (manim or prefabs or not placements)
             and type(goals) is dict and len(goals) == len(placements), code)
    lengths = {row['shot_id']: row['end_frame'] - row['start_frame'] for row in board['shots']}
    seen, assets = set(), []
    for row in placements:
        _fields(row, {'resource_id', 'shot_id', 'start_frame', 'frame_count'})
        resource_id = row['resource_id']
        _identify(resource_id, seen, code)
        _require(resource_id in goals and type(row['shot_id']) is str and row['shot_id'] in lengths, code)
        start, count = row['start_frame'], row['frame_count']
        _require(type(start) is int and type(count) is int and count >= 1, code)
        _frame_range(start, start + count, lengths[row['shot_id']], code)
        goal = goals[resource_id]
        if prefabs:
            _require(type(goal) is dict and goal.get('producer') in ('manim', python2d.PRODUCER)
                     and not resource_id.startswith('audio_'), code)
            is_python2d = goal['producer'] == python2d.PRODUCER
            _fields(goal, {'producer', 'objective'} | ({'recipe'} if is_python2d else set()))
            _text(goal['objective'], 500, prose=True)
        else:
            is_python2d = False
            _text(goal, 500, prose=True)
        if is_python2d:
            node = silent_resource_node(row, goal)
            node['local_timing'] = dict(fps=FPS, frame_count=count)
            python2d.validate_node(node, python2d_offer)
            assets.append((row['shot_id'], python2d.PRODUCER, (count - 1) // python2d.FRAME_CHUNK + 2))
        else:
            _require(manim and count <= 60, code)
            assets.append((row['shot_id'], 'manim', count + 1))
    if prefabs:
        _require(sum(row['frame_count'] for row in placements) <= 96, 'production_run_resource_budget_exceeded')
    else:
        _require(sum(n for _, _, n in assets) <= 126, 'production_run_resource_budget_exceeded')
    for _, shot_ids, _, _, _ in groups:
        slots = sum(n for shot, _, n in assets if shot in shot_ids)
        if prefabs:
            producers = {kind for shot, kind, _ in assets if shot in shot_ids}
            slots += 2 * ('manim' in producers) + (python2d.PRODUCER in producers)
        _require(slots <= (60 if prefabs else 63), 'production_run_resource_module_budget_exceeded')
