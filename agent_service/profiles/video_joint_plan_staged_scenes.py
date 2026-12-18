"""Validate a frozen storyboard and adapt its shots to v2 production scenes."""
from copy import deepcopy
from decimal import Decimal
from itertools import groupby
import re

from ..contracts import digest
from ..mixed_rendering_contract import COMPOSITION_ENGINES, validate_rendering_choices
from ..production_continuity import check_cut
from ..video_shot_objective import validate_communication_objective, validate_spatial_review
from .video_explanation_contract import _fields, _number, _require, _strings, _text
from .video_joint_plan_recording_contract import spoken_substitutions, validate_recording_timeline


ADAPTATION_SCHEMA = 'video-joint-plan-scene-adaptation.v1'
MAX_STORYBOARD_SHOTS = 48
MAX_PRODUCTION_SCENES = 24
_ID = re.compile('[a-z][a-z0-9_-]{0,39}')
_SPACE_LEVEL = {'planar': 0, 'layered': 1, 'geometric': 2}
_SHOT_FIELDS = {'segment_id', 'shot_id', 'start_seconds', 'end_seconds', 'narration_start',
    'narration_end', 'cue', 'visual_description', 'visual_steps', 'visual_relation',
    'spatial_review', 'expression', 'delivery_note', 'technique_priority', 'technique_reason'}
_CONTINUITY_FIELDS = ('entry_state', 'exit_state', 'change_reason')
_VISUAL_STATE_FIELDS = ('objects', 'lighting', 'palette', 'typography')
_SELECTION_FIELDS = {'shot_id', 'rendering_choices', 'layers', 'resource_needs', 'implementation'}
_GROUP_FIELDS = {'shot_ids', 'narration_start', 'narration_end', 'recording_mode', 'rendering_choices', 'options'}


def _narration_range(narration, start, end):
    _require(type(start) is int and type(end) is int and 0 <= start < end <= len(narration),
             'joint_plan_scene_narration_range_invalid')
    return narration[start:end]


def visual_setting_sha256(planning_input, script):
    return digest(dict(project_style=planning_input['project']['style'],
                       visual_style=script['visual_style'], continuity=script['continuity']))


def _validate_visual_transition(shot, previous_exit):
    for key in ('entry_state', 'exit_state'):
        state = shot[key]
        _fields(state, _VISUAL_STATE_FIELDS)
        for description in state.values():
            _text(description, 160, prose=True)
    reason = shot['change_reason']
    _text(reason, 240, empty=True, prose=True)
    if previous_exit is None:
        _require(reason == '', 'joint_plan_storyboard_visual_transition_invalid')
    else:
        result = check_cut(previous_exit, shot['entry_state'], change_reason=reason)
        _require(result['status'] in {'passed', 'declared'},
            'joint_plan_storyboard_visual_transition_invalid')


def pin_storyboard_cue_offsets(storyboard, narration):
    # The model supplies the exact excerpt and its intended shot. Resolve a
    # unique match within that window using the frozen Unicode text.
    if type(storyboard) is not dict or type(storyboard.get('shots')) is not list:
        return storyboard
    text_by_segment = {row['segment_id']: row['narration'] for row in narration['segments']}
    for shot in storyboard['shots']:
        if type(shot) is not dict or type(shot.get('segment_id')) is not str:
            continue
        cue = shot.get('cue')
        text = text_by_segment.get(shot['segment_id'])
        start, end = shot.get('narration_start'), shot.get('narration_end')
        if (text is None or type(cue) is not dict or type(start) is not int or type(end) is not int
                or not 0 <= start < end <= len(text) or not {'start', 'end', 'excerpt'} <= set(cue)):
            continue
        excerpt = cue['excerpt']
        if type(excerpt) is not str or not excerpt:
            continue
        match = text.find(excerpt, start, end)
        if match >= 0 and text.find(excerpt, match + 1, end) == -1:
            cue.update(start=match, end=match + len(excerpt))
    return storyboard


def validate_storyboard_shots(shots, script, narration, *, visual_continuity=False, recording_timeline=None):
    if recording_timeline is not None:
        validate_recording_timeline(recording_timeline, narration)
    _require(type(shots) is list and 1 <= len(shots) <= MAX_STORYBOARD_SHOTS,
             'joint_plan_storyboard_shot_count_invalid')
    shot_fields = _SHOT_FIELDS.union(_CONTINUITY_FIELDS) if visual_continuity else _SHOT_FIELDS
    for shot in shots:
        _fields(shot, shot_fields)
    groups = [(key, list(group)) for key, group in groupby(shots, key=lambda shot: shot['segment_id'])]
    _require([segment_id for segment_id, _ in groups] == [row['segment_id'] for row in script['segments']],
             'joint_plan_storyboard_segment_order')
    shot_ids, cue_ids = set(), set()
    previous_exit = None
    for index, ((_, rows), segment, recording) in enumerate(zip(groups, script['segments'], narration['segments'])):
        text = recording['narration']
        if recording_timeline is None:
            duration = recording['duration_seconds']
        else:
            clock = recording_timeline['segments'][index]
            duration = clock['duration_seconds']
            starts = {word['start']: word['start_seconds'] for word in clock['anchors']}
            ends = {word['end'] for word in clock['anchors']}
        previous_time = previous_start = previous_end = 0
        for shot in rows:
            shot_id = shot['shot_id']
            _require(type(shot_id) is str and _ID.fullmatch(shot_id) and shot_id not in shot_ids,
                     'joint_plan_storyboard_shot_id_invalid')
            shot_ids.add(shot_id)
            start_time, end_time = shot['start_seconds'], shot['end_seconds']
            _number(start_time, 0, duration)
            _number(end_time, 0, duration)
            _require(start_time == previous_time and start_time < end_time,
                     'joint_plan_storyboard_shot_time_invalid')
            previous_time = end_time
            start, end = shot['narration_start'], shot['narration_end']
            _narration_range(text, start, end)
            _require(previous_start <= start and previous_end <= end, 'joint_plan_storyboard_narration_order')
            previous_start, previous_end = start, end

            cue = shot['cue']
            _fields(cue, {'id', 'start', 'end', 'excerpt', 'at_seconds'})
            cue_id = cue['id']
            _require(type(cue_id) is str and _ID.fullmatch(cue_id) and cue_id not in cue_ids,
                     'joint_plan_storyboard_cue_id_invalid')
            cue_ids.add(cue_id)
            excerpt = _narration_range(text, cue['start'], cue['end'])
            _number(cue['at_seconds'], start_time, end_time)
            _require(start <= cue['start'] and cue['end'] <= end and cue['excerpt'] == excerpt
                     and cue['at_seconds'] < end_time, 'joint_plan_storyboard_cue_binding_mismatch')
            if recording_timeline is not None:
                _require(starts.get(cue['start']) == cue['at_seconds'] and cue['end'] in ends,
                         'joint_plan_recording_cue_mismatch')
            validate_communication_objective(dict(understanding=segment['understanding'],
                narration_excerpt=excerpt, visual_relation=shot['visual_relation']), text)
            _text(shot['visual_description'], 8000, prose=True)
            _strings(shot['visual_steps'], 1, 10, 500, prose=True)
            _text(shot['expression'], 2000, prose=True)
            _text(shot['delivery_note'], 400, empty=True, prose=True)
            priority = shot['technique_priority']
            _require(priority in ('key', 'ordinary'), 'joint_plan_storyboard_technique_priority_invalid')
            _text(shot['technique_reason'], 400, empty=priority == 'ordinary', prose=True)
            if shot['spatial_review'] is not None:
                validate_spatial_review(shot['spatial_review'])
            if visual_continuity:
                _validate_visual_transition(shot, previous_exit)
                previous_exit = shot['exit_state']
        _require(previous_time == duration, 'joint_plan_storyboard_shot_time_invalid')


def _shot_selections(rows, shots, allowed_engines, *, implementation_max_chars=500):
    _require(type(rows) is list and len(rows) == len(shots), 'joint_plan_technical_shot_coverage')
    selections = {}
    for row, shot in zip(rows, shots):
        _fields(row, _SELECTION_FIELDS)
        shot_id = shot['shot_id']
        _require(row['shot_id'] == shot_id, 'joint_plan_technical_shot_coverage')
        choices = validate_rendering_choices(row['rendering_choices'], allowed_engines=allowed_engines)
        layers = row['layers']
        _require(type(layers) is list and len(layers) <= 3, 'joint_plan_technical_layer_invalid')
        layer_engines = set()
        for layer in layers:
            _fields(layer, {'engine', 'purpose'})
            engine = layer['engine']
            _require(type(engine) is str and engine in allowed_engines and engine not in layer_engines,
                     'joint_plan_technical_layer_invalid')
            _text(layer['purpose'], 240, prose=True)
            layer_engines.add(engine)
        _require(all(layer_engines <= COMPOSITION_ENGINES[option['engine']] for option in choices['options']),
                 'joint_plan_technical_layer_invalid')
        _strings(row['resource_needs'], 0, 4, 240, prose=True)
        _text(row['implementation'], implementation_max_chars, prose=True)
        selections[shot_id] = row
    return selections


def _option_covers_shot(option, selection):
    composition = COMPOSITION_ENGINES[option['engine']]
    if any(layer['engine'] not in composition for layer in selection['layers']):
        return False
    group_features = set(option['required_features'])
    if option['quality']['optional_degradation'] == 'forbid':
        group_features.update(option['optional_features'])
    for shot_option in selection['rendering_choices']['options']:
        required = set(shot_option['required_features'])
        if shot_option['quality']['optional_degradation'] == 'forbid':
            required.update(shot_option['optional_features'])
        if (shot_option['engine'] in composition and required <= group_features
                and _SPACE_LEVEL[shot_option['space_mode']] <= _SPACE_LEVEL[option['space_mode']]
                and (shot_option['camera_mode'] == 'static' or option['camera_mode'] == 'animated')
                and (shot_option.get('light') is None or shot_option['light'] == option.get('light'))):
            return True
    return False


def _scene_options(group, selections, allowed_engines, read_package_sha256s):
    choices = validate_rendering_choices(group['rendering_choices'], allowed_engines=allowed_engines)
    evidence = group['options']
    _require(type(evidence) is list and len(evidence) == len(choices['options']),
             'joint_plan_scene_option_evidence_invalid')
    verified = []
    for option, record in zip(choices['options'], evidence):
        _fields(record, {'engine', 'reason', 'case_package_sha256'})
        package = record['case_package_sha256']
        _require(record['engine'] == option['engine']
                 and (package is None or type(package) is str and package in read_package_sha256s),
                 'joint_plan_scene_option_evidence_invalid')
        _text(record['reason'], 500, prose=True)
        _require(all(_option_covers_shot(option, selection) for selection in selections),
                 'joint_plan_scene_option_does_not_cover_shots')
        verified.append(dict(record, preview_status='pending'))
    return choices, verified


def _project_scene(scene_id, segment, recording, shots, selections, start, end, choices):
    narration = recording['narration'][start:end]
    duration = float(Decimal(str(shots[-1]['end_seconds'])) - Decimal(str(shots[0]['start_seconds'])))
    _number(duration, 1, 60)
    steps = [step for shot in shots for step in shot['visual_steps']]
    if len(steps) > 10:
        steps = [' '.join(shot['visual_steps']) for shot in shots]
    description = '\n'.join(shot['visual_description'] for shot in shots)
    relation = '\n'.join(shot['visual_relation'] for shot in shots)
    expressions = []
    for shot, selection in zip(shots, selections):
        layers = [f"{layer['engine']} — {layer['purpose']}" for layer in selection['layers']]
        expression_parts = [shot['expression']]
        transition = shot.get('change_reason')
        if transition:
            expression_parts.append(f"{shot['shot_id']} · {transition}")
        expression_parts.extend([selection['implementation'], *layers, *selection['resource_needs']])
        expressions.append('\n'.join(expression_parts))
    expression = '\n'.join(expressions)
    delivery = '\n'.join(shot['delivery_note'] for shot in shots if shot['delivery_note'])
    for text, maximum in ((description, 8000), (relation, 800), (expression, 2000), (delivery, 400)):
        _require(len(text) <= maximum, 'joint_plan_scene_projection_too_large')
    _require(len(steps) <= 10 and all(len(step) <= 500 for step in steps),
             'joint_plan_scene_projection_too_large')
    spatial = {}
    for shot in shots:
        for check in shot['spatial_review'] or ():
            spatial.setdefault(check['id'], []).append(check['description'])
    review = [dict(id=key, description='\n'.join(dict.fromkeys(values))) for key, values in spatial.items()]
    if review:
        validate_spatial_review(review)
    return dict(segment_id=scene_id, source_scene_ids=segment['source_scene_ids'], title=segment['title'],
        key_points=segment['key_points'], source_quotes=segment['source_quotes'],
        narration=narration, pronunciation={key: reading for key, reading in recording['pronunciation'].items()
                                             if key in narration}, duration_seconds=duration,
        visual_description=description, visual_steps=steps, expression=expression, delivery_note=delivery,
        spatial_review=review or None, rendering_choices=choices,
        communication_objective=dict(understanding=segment['understanding'], visual_relation=relation,
            narration_excerpt=shots[0]['cue']['excerpt']))


def adapt_production_scenes(script, narration, storyboard, shot_selections, scene_groups, *,
                            allowed_engines, read_package_sha256s, recording_timeline=None):
    """Project exactly the frozen creative shots and retain their validated mapping."""
    shots = storyboard['shots']
    setting_sha256 = storyboard.get('visual_setting_sha256')
    visual_continuity = 'visual_setting_sha256' in storyboard
    if visual_continuity:
        _require(type(setting_sha256) is str and re.fullmatch('[0-9a-f]{64}', setting_sha256),
                 'joint_plan_storyboard_visual_setting_mismatch')
    validate_storyboard_shots(shots, script, narration, visual_continuity=visual_continuity,
                              recording_timeline=recording_timeline)
    selections = _shot_selections(shot_selections, shots, set(allowed_engines))
    _require(type(scene_groups) is list and 1 <= len(scene_groups) <= MAX_PRODUCTION_SCENES,
             'joint_plan_production_scene_count_invalid')
    offset = 0
    grouped = []
    for group in scene_groups:
        if type(group) is dict and 'layer_program' in group:
            from ..layer_program import validate
            validate(group['layer_program'])
            _fields(group, _GROUP_FIELDS | {'layer_program'})
        else:
            _fields(group, _GROUP_FIELDS)
        identities = group['shot_ids']
        _require(type(identities) is list and bool(identities), 'joint_plan_scene_shot_coverage')
        rows = shots[offset:offset + len(identities)]
        _require(identities == [shot['shot_id'] for shot in rows], 'joint_plan_scene_shot_coverage')
        segment_id = rows[0]['segment_id']
        _require(all(shot['segment_id'] == segment_id for shot in rows), 'joint_plan_scene_shot_coverage')
        offset += len(rows)
        grouped.append((segment_id, group, rows))
    _require(offset == len(shots), 'joint_plan_scene_shot_coverage')

    scenes, mapping = [], []
    pending = False
    seen_scene_ids = set()
    segment_groups = groupby(grouped, key=lambda item: item[0])
    for (segment_id, segment_rows), segment, recording in zip(segment_groups, script['segments'], narration['segments']):
        text = recording['narration']
        narration_sha256 = digest(recording)
        segment_rows = list(segment_rows)
        split = len(segment_rows) > 1
        mode = segment_rows[0][1]['recording_mode']
        _require(mode in ('shared', 'independent'), 'joint_plan_scene_recording_mode_invalid')
        if recording_timeline is not None:
            _require(not split and mode == 'independent', 'joint_plan_recording_scene_mapping_required')
        shared = split and mode == 'shared'
        pending |= shared
        boundaries = () if shared else spoken_substitutions(recording)
        previous_start = previous_end = 0
        for _, group, rows in segment_rows:
            start, end = group['narration_start'], group['narration_end']
            excerpt = _narration_range(text, start, end)
            _require(group['recording_mode'] == mode and bool(excerpt.strip())
                     and all(start <= shot['narration_start'] and shot['narration_end'] <= end for shot in rows),
                     'joint_plan_scene_narration_coverage')
            valid_range = previous_start <= start <= previous_end <= end if shared else start == previous_end
            _require(valid_range and not any(left < end < right for left, right in boundaries),
                     'joint_plan_scene_narration_coverage')
            previous_start, previous_end = start, end
            shot_ids = group['shot_ids']
            scene_id = 'shot-' + digest(dict(segment_id=segment_id, shot_ids=shot_ids))[:32] if split else segment_id
            _require(scene_id not in seen_scene_ids, 'joint_plan_production_scene_id_collision')
            seen_scene_ids.add(scene_id)
            group_selections = [selections[shot_id] for shot_id in shot_ids]
            choices, evidence = _scene_options(group, group_selections, allowed_engines, read_package_sha256s)
            scenes.append(_project_scene(scene_id, segment, recording, rows, group_selections, start, end, choices))
            mapping.append(dict(scene_segment_id=scene_id, segment_id=segment_id, shot_ids=shot_ids,
                narration_sha256=narration_sha256, narration_start=start, narration_end=end,
                start_seconds=rows[0]['start_seconds'], end_seconds=rows[-1]['end_seconds'], order=len(mapping),
                recording_mode=mode, options=evidence))
            if 'layer_program' in group:
                mapping[-1]['layer_program'] = deepcopy(group['layer_program'])
        _require(previous_end == len(text), 'joint_plan_scene_narration_coverage')
    adaptation = dict(schema_version=ADAPTATION_SCHEMA, status='pending_adaptation' if pending else 'ready',
        reason='shared_recording_mapping_required' if pending else None, scenes=mapping,
        shot_selections=shot_selections)
    if visual_continuity:
        adaptation['visual_setting_sha256'] = setting_sha256
        adaptation['storyboard_shots'] = [{key: shot[key] for key in (
            'segment_id', 'shot_id', 'start_seconds', 'end_seconds', 'cue', 'technique_priority')}
            for shot in shots]
        states = {shot['shot_id']: {key: shot[key] for key in _CONTINUITY_FIELDS} for shot in shots}
        for scene in mapping:
            scene['shot_continuity'] = [dict(shot_id=shot_id, **states[shot_id]) for shot_id in scene['shot_ids']]
    return deepcopy(scenes), deepcopy(adaptation)
