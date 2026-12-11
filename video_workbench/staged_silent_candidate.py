"""Validate explicit no-narration candidates and project their production clock."""
from copy import deepcopy
from decimal import Decimal, ROUND_CEILING
from itertools import groupby
import argparse
from pathlib import Path
import re

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles.video import decode_video_json
from agent_service.profiles.video_animation_film_module_mixed_contract import FILM_CLOCK_SCHEMA, validate_author_film
from agent_service.profiles.video_explanation_contract import _fields, _require, _strings, _text
from agent_service.profiles.video_joint_plan_mixed_contract import (
    INPUT_MAX_BYTES, OUTPUT_MAX_BYTES, validate_joint_plan_input,
)
from agent_service.profiles.video_joint_plan_staged_contract import (
    _validate_stage_wikiskill_uses, validate_creative_stage,
)
from agent_service.profiles.video_joint_plan_staged_scenes import (
    MAX_PRODUCTION_SCENES, MAX_STORYBOARD_SHOTS, _scene_options, _shot_selections, _validate_visual_transition,
    visual_setting_sha256,
)
from agent_service.profiles.video_references import reference_urls
from agent_service.video_shot_objective import validate_spatial_review

from .hyperframes_film_limits import FPS, MAX_FRAMES
from .production_resource_stage import production_plan
from .spatial_rendering_route import planning_admission
from .staged_plan_facts import build_staged_fact_review


INPUT_SCHEMA = 'video.joint-plan-silent-input.v1'
CANDIDATE_SCHEMA = 'video.joint-plan-silent-candidate.v1'
HANDOFF_SCHEMA = 'video.joint-plan-silent-handoff.v1'
VIEW_SCHEMA = 'video.joint-plan-silent-view.v1'
STAGES = ('script', 'narration', 'storyboard', 'technical')
SKIPPED_NARRATION = dict(status='skipped', reason='silent_brief')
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


def _input(value):
    _fields(value, {'schema_version', 'project_id', 'candidate_id', 'planning_input', 'brief', 'rendering_capabilities'})
    _require(value['schema_version'] == INPUT_SCHEMA, 'joint_plan_silent_input_invalid')
    _text(value['project_id'], 100)
    _text(value['candidate_id'], 100)
    validate_joint_plan_input(value['planning_input'])
    brief = value['brief']
    _require(type(brief) is dict and {'audio_mode', 'duration_range_frames'} <= set(brief)
             <= {'audio_mode', 'duration_range_frames', 'locked_facts'}
             and brief['audio_mode'] == 'silent', 'joint_plan_silent_brief_required')
    limits = brief['duration_range_frames']
    _require(type(limits) is list and len(limits) == 2 and all(type(bound) is int for bound in limits)
             and 1 <= limits[0] <= limits[1] <= MAX_FRAMES, 'joint_plan_silent_duration_range_invalid')
    capabilities = value['rendering_capabilities']
    _require(type(capabilities) is dict and type(capabilities.get('available_engines')) is list
             and type(capabilities.get('routes')) is list and len(capabilities['routes']) <= 12,
             'joint_plan_silent_rendering_unavailable')
    for route in capabilities['routes']:
        _require(type(route) is dict and route.get('engine') in capabilities['available_engines']
                 and route.get('route') in ('hyperframes-film', 'scene-space')
                 and type(route.get('features')) is list and type(route.get('audio_modes')) is list,
                 'joint_plan_silent_rendering_unavailable')
    _require(len(canonical_bytes(value)) <= INPUT_MAX_BYTES + 64 * 1024, 'joint_plan_input_too_large')
    return value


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


def _storyboard(board, script, source):
    required = {'visual_setting_sha256', 'shots'}
    _require(type(board) is dict and required <= set(board) <= required | {'wikiskill_uses'},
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
    if 'wikiskill_uses' in board:
        _validate_stage_wikiskill_uses('storyboard', board, source, {})


def _frame_placements(requests, shot_clock):
    code = 'joint_plan_silent_resource_placement_invalid'
    _require(type(requests) is list and len(requests) <= 96, code)
    placements, seen = [], set()
    for row in requests:
        _fields(row, {'resource_id', 'shot_id', 'start_frame', 'frame_count'})
        _identify(row['resource_id'], seen, code)
        clock = shot_clock.get(row['shot_id']) if type(row['shot_id']) is str else None
        start, count = row['start_frame'], row['frame_count']
        _require(clock is not None and type(start) is int and type(count) is int, code)
        _frame_range(start, start + count, clock['frame_count'], code)
        placements.append(dict(row, scene_id=clock['scene_id'],
            scene_start_frame=clock['scene_start_frame'] + start, global_start_frame=clock['start_frame'] + start))
    return placements


def _project(content, outputs, read_package_sha256s):
    planning, capabilities = content['planning_input'], content['rendering_capabilities']
    script, board, technical = (outputs[name] for name in ('script', 'storyboard', 'technical'))
    _fields(technical, {'shot_selections', 'scene_groups', 'resource_placements'})
    resources = technical['resource_placements']
    _require(type(resources) is list and len(resources) <= 96 and all(type(row) is dict for row in resources),
             'joint_plan_silent_resource_placement_invalid')
    allowed = set(planning['allowed_engines'])
    shots = board['shots']
    selections = _shot_selections(technical['shot_selections'], shots, allowed)
    segments = {row['segment_id']: row for row in script['segments']}
    groups = technical['scene_groups']
    _require(type(groups) is list and 1 <= len(groups) <= MAX_PRODUCTION_SCENES,
             'joint_plan_production_scene_count_invalid')
    scenes, mapping, shot_clock, offset, cursor = [], [], {}, 0, 0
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
                                           allowed, read_package_sha256s)
        has_resources = any(row.get('shot_id') in shot_ids for row in resources)
        for option in choices['options']:
            admission = planning_admission(option, capabilities, has_resources=has_resources)
            _require(admission['compatible'] and 'silent' in admission['audio_modes'],
                     'joint_plan_silent_rendering_unavailable')
        segment = segments[segment_id]
        scene_id = 'shot-' + digest(dict(segment_id=segment_id, shot_ids=shot_ids))[:32]
        frame_count = rows[-1]['end_frame'] - rows[0]['start_frame']
        descriptions = []
        for shot in rows:
            selection = selections[shot['shot_id']]
            layers = [f"{row['engine']} · {row['purpose']}" for row in selection['layers']]
            descriptions.extend(filter(None, (shot['visual_description'], shot['visual_relation'],
                *shot['visual_steps'], shot['expression'], shot['change_reason'], selection['implementation'],
                *layers, *selection['resource_needs'], *(beat['description'] for beat in shot['visual_beats']))))
        visual_intent = '\n'.join(descriptions)
        _text(visual_intent, 16000, prose=True)
        scenes.append(dict(scene_id=scene_id, title=segment['title'], narration='', visual_intent=visual_intent,
            clock_source='silent', audio_version_id=None, audio_sha256=None, audio_seconds=0,
            start_seconds=cursor / FPS, end_seconds=(cursor + frame_count) / FPS,
            leading_silence_seconds=0, trailing_silence_seconds=frame_count / FPS))
        mapping.append(dict(scene_segment_id=scene_id, segment_id=segment_id, order=len(mapping), shot_ids=shot_ids,
            start_frame=cursor, end_frame=cursor + frame_count, rendering_choices=choices, options=evidence))
        for shot in rows:
            local = shot['start_frame'] - rows[0]['start_frame']
            shot_clock[shot['shot_id']] = dict(scene_id=scene_id, scene_start_frame=local, start_frame=cursor + local,
                frame_count=shot['end_frame'] - shot['start_frame'], visual_beats=shot['visual_beats'], cues=shot['cues'])
        cursor += frame_count
    _require(offset == len(shots), 'joint_plan_scene_shot_coverage')
    low, high = content['brief']['duration_range_frames']
    _require(low <= cursor <= high, 'joint_plan_silent_duration_outside_brief')
    film = dict(schema=FILM_CLOCK_SCHEMA, project_id=content['project_id'], joint_plan_version_id=content['candidate_id'],
        content_binding_sha256=digest(content), title=planning['project']['title'], script=planning['project']['script'],
        understanding_goal=script['understanding_goal'], style=script['visual_style'], scenes=scenes,
        total_seconds=cursor / FPS)
    film_sha256 = digest(film)
    validate_author_film(film, film_sha256, explicit=True)
    fact_scenes = [dict(segment_id=group['scene_segment_id'], title=scene['title'],
        source_scene_ids=segments[group['segment_id']]['source_scene_ids'],
        source_quotes=segments[group['segment_id']]['source_quotes'], visual_description=scene['visual_intent'])
        for scene, group in zip(scenes, mapping, strict=True)]
    source_urls = {url for text in (planning['project']['script'], planning['instruction'],
        *(scene['narration'] for scene in planning['scenes']), *(scene['visual_description'] for scene in planning['scenes']))
        for url in reference_urls(text)}
    _require(set(reference_urls(*(scene['visual_intent'] for scene in scenes))) <= source_urls,
             'video_reference_not_in_input')
    facts = build_staged_fact_review(planning, dict(stages=[dict(step='script', result=script)]),
        dict(scenes=fact_scenes), scene_adaptation=dict(scenes=mapping), locked_facts=content['brief'].get('locked_facts'))
    return dict(schema_version=HANDOFF_SCHEMA, film=film, film_sha256=film_sha256, fps=FPS, frame_count=cursor,
        scene_mapping=mapping, shot_clock=shot_clock,
        resource_placements=_frame_placements(resources, shot_clock), fact_review=facts)


def make_silent_candidate(content, outputs, *, read_package_sha256s=()):
    """Bind a versioned four-step candidate, including the explicit skipped step."""
    content = _input(content)
    _fields(outputs, STAGES)
    source = content['planning_input']
    script = validate_creative_stage('script', outputs['script'], source, {})
    _require(outputs['narration'] == SKIPPED_NARRATION, 'joint_plan_silent_narration_must_skip')
    _storyboard(outputs['storyboard'], script, source)
    input_sha256 = digest(content)
    stages, prior = [], {}
    for step in STAGES:
        result = outputs[step]
        input_binding = digest(dict(input_sha256=input_sha256, step=step, prior=prior))
        output_sha256 = digest(result)
        stages.append(dict(step=step, input_sha256=input_binding, output_sha256=output_sha256, result=result))
        prior[step] = output_sha256
    candidate = dict(schema_version=CANDIDATE_SCHEMA, input_sha256=input_sha256, stages=stages,
        handoff=_project(content, outputs, set(read_package_sha256s)))
    _require(len(canonical_bytes(candidate)) <= OUTPUT_MAX_BYTES, 'joint_plan_output_too_large')
    return deepcopy(candidate)


def validate_silent_candidate(candidate, content, *, read_package_sha256s=()):
    _fields(candidate, {'schema_version', 'input_sha256', 'stages', 'handoff'})
    stages = candidate['stages']
    _require(type(stages) is list and len(stages) == len(STAGES), 'joint_plan_silent_stage_chain_invalid')
    outputs = {}
    for step, row in zip(STAGES, stages, strict=True):
        _fields(row, {'step', 'input_sha256', 'output_sha256', 'result'})
        _require(row['step'] == step, 'joint_plan_silent_stage_chain_invalid')
        outputs[step] = row['result']
    checked = make_silent_candidate(content, outputs, read_package_sha256s=read_package_sha256s)
    _require(checked == candidate, 'joint_plan_silent_stage_chain_invalid')
    return checked


def silent_candidate_view(candidate):
    """Project a checked candidate into the Workbench's common presentation fields."""
    handoff = candidate['handoff']
    script = candidate['stages'][0]['result']
    segments = {row['segment_id']: row for row in script['segments']}
    shots = {row['shot_id']: row for row in candidate['stages'][2]['result']['shots']}
    scenes = []
    for row, clock in zip(handoff['scene_mapping'], handoff['film']['scenes'], strict=True):
        segment = segments[row['segment_id']]
        relevant = [shots[shot_id] for shot_id in row['shot_ids']]
        cues = []
        checks = {}
        for shot in relevant:
            timing = handoff['shot_clock'][shot['shot_id']]
            local = timing['scene_start_frame']
            for beat in timing['visual_beats']:
                start, end = local + beat['start_frame'], local + beat['end_frame']
                cues.append(f"{shot['shot_id']} / {beat['id']} — scene frames [{start}, {end})")
            for cue in timing['cues']:
                cues.append(f"{shot['shot_id']} / {cue['beat_id']} / {cue['id']} — scene frame {local + cue['frame']}")
            for check in shot['spatial_review'] or ():
                descriptions = checks.setdefault(check['id'], [])
                if check['description'] not in descriptions:
                    descriptions.append(check['description'])
        description = clock['visual_intent'] + '\n\n24 fps visual cues\n' + '\n'.join(cues)
        _text(description, 16000, prose=True)
        view = dict(segment_id=clock['scene_id'], title=clock['title'], narration='', visual_description=description,
            duration_seconds=(row['end_frame'] - row['start_frame']) / handoff['fps'],
            source_scene_ids=segment['source_scene_ids'], source_quotes=segment['source_quotes'],
            key_points=segment['key_points'], expression='\n'.join(shot['expression'] for shot in relevant),
            visual_steps=[step for shot in relevant for step in shot['visual_steps']], delivery_note='',
            rendering_choices=row['rendering_choices'])
        if checks:
            view['spatial_review'] = validate_spatial_review([
                dict(id=identity, description='\n'.join(notes)) for identity, notes in checks.items()])
        scenes.append(view)
    return dict(schema_version=VIEW_SCHEMA, scenes=scenes, method_decision=None,
        **{key: script[key] for key in ('summary', 'understanding_goal', 'visual_style', 'continuity')})


def plan_silent_resources(candidate, content, definitions, *, deadline_at, read_package_sha256s=()):
    """Bind resource definitions to the validated shot clock before scheduling."""
    checked = validate_silent_candidate(candidate, content, read_package_sha256s=read_package_sha256s)
    handoff = checked['handoff']
    placements = {row['resource_id']: row for row in handoff['resource_placements']}
    code = 'joint_plan_silent_resource_plan_mismatch'
    _fields(definitions, {'nodes', 'budget'})
    nodes = definitions['nodes']
    _require(type(nodes) is list and len(nodes) == len(placements), code)
    bound_nodes, seen = [], set()
    for node in nodes:
        _require(type(node) is dict and type(node.get('id')) is str, code)
        node_id = node['id']
        placement = placements.get(node_id)
        _require(placement is not None and node_id not in seen, code)
        seen.add(node_id)
        location = dict(scene_id=placement['scene_id'], start_frame=placement['scene_start_frame'])
        timing = dict(fps=handoff['fps'], frame_count=placement['frame_count'])
        _require(node.get('placement', location) == location
                 and node.get('local_timing', timing) == timing, code)
        bound_nodes.append(dict(node, placement=location, local_timing=timing))
    frozen = dict(scenes=[dict(id=row['scene_segment_id']) for row in handoff['scene_mapping']])
    return production_plan(dict(nodes=bound_nodes, budget=definitions['budget']), frozen,
                           deadline_at=deadline_at, audio_mode='silent')


def main():
    parser = argparse.ArgumentParser(description='Validate an explicit silent candidate and emit its 24 fps handoff.')
    parser.add_argument('input', type=Path, help='Frozen silent candidate input JSON')
    parser.add_argument('outputs', type=Path, help='The four silent candidate stage outputs as JSON')
    parser.add_argument('--resources', type=Path, help='Resource definitions to bind to the silent shot clock')
    parser.add_argument('--deadline-at', type=float, help='Resource plan deadline in Unix seconds')
    parser.add_argument('--register-db', type=Path, help='Register to an existing local Workbench database')
    parser.add_argument('--owner', help='Exact owner of the existing project')
    parser.add_argument('--expected-revision', type=int, help='Current confirmed Workbench project revision')
    args = parser.parse_args()
    registration = (args.register_db, args.owner, args.expected_revision)
    if any(item is not None for item in registration) and not all(registration):
        parser.error('--register-db, --owner and --expected-revision must be supplied together')
    if args.register_db is not None and args.deadline_at is not None:
        parser.error('--deadline-at only applies when validating outside a Workbench database')
    if args.register_db is None and (args.resources is None) != (args.deadline_at is None):
        parser.error('--resources and --deadline-at must be supplied together')
    try:
        content = decode_video_json(args.input.read_bytes())
        outputs = decode_video_json(args.outputs.read_bytes())
        candidate = make_silent_candidate(content, outputs)
        definitions = decode_video_json(args.resources.read_bytes()) if args.resources is not None else None
        if args.register_db is not None:
            from .joint_plan_store import JointPlanStore
            from .store import Store
            if not args.register_db.is_file():
                parser.error('the Workbench database must already exist')
            joint = JointPlanStore(Store(args.register_db), staged_enabled=True)
            candidate = joint.register_silent_candidate(args.owner, content, candidate,
                expected_revision=args.expected_revision, definitions=definitions)
        elif definitions is not None:
            resources = plan_silent_resources(candidate, content, definitions, deadline_at=args.deadline_at)
            candidate = dict(candidate=candidate, resource_plan=resources)
    except (ServiceError, ValueError, OSError) as error:
        parser.exit(2, str(error) + '\n')
    print(canonical_bytes(candidate).decode('utf-8'))


if __name__ == '__main__':
    main()
