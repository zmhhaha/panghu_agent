"""First-phase handoff between one creative job and one technical planning job."""
from __future__ import annotations

from copy import deepcopy
import re

from ..contracts import ExecutionControl, canonical_bytes, digest
from ..execution_budget import MODEL_REQUEST_BUDGET_CODES
from ..video_shot_objective import validate_communication_objective, validate_spatial_review
from .video_explanation_contract import _fields, _number, _pronunciation, _require, _strings, _text
from .video_joint_plan_mixed_contract import (
    INPUT_MAX_BYTES, OUTPUT_MAX_BYTES, validate_joint_plan_input, validate_joint_plan_result,
    validate_planning_skill_decisions,
)
from .video_joint_plan_recording_contract import (
    CONFIRMED_RECORDING, validate_recording_hint, validate_recording_timeline,
)
from .video_joint_plan_silent_contract import (
    SILENT_PREFAB_RESULT_SCHEMA, SILENT_TECHNICAL_RESULT_SCHEMA, SKIPPED_NARRATION, silent_production_groups,
    validate_silent_brief, validate_silent_storyboard, validate_silent_technical_resources,
)
from .video_joint_plan_staged_scenes import adapt_production_scenes, validate_storyboard_shots, visual_setting_sha256
from .video_joint_plan_direction import (
    DIRECTION_PROMPT_SHA256S, compile_direction, unchanged_direction_outside, validate_direction,
)
from .video_references import preserve_project_references

CREATIVE_INPUT_SCHEMA = 'video-joint-plan-creative-input.v1'
CREATIVE_RESULT_SCHEMA = 'video-joint-plan-creative-result.v1'
CREATIVE_STEP_INPUT_SCHEMA = 'video-joint-plan-creative-step-input.v1'
CREATIVE_STEP_RESULT_SCHEMA = 'video-joint-plan-creative-step-result.v1'
CREATIVE_PARTIAL_SCHEMA = 'video-joint-plan-creative-partial.v1'
CREATIVE_PARTIAL_REASONS = (*MODEL_REQUEST_BUDGET_CODES, 'creative_step_timed_out')
TECHNICAL_INPUT_SCHEMA = 'video-joint-plan-technical-input.v1'
TECHNICAL_RESULT_SCHEMA = 'video-joint-plan-technical-result.v1'
TECHNICAL_REVISION_SOURCE_SCHEMA = 'video-joint-plan-technical-revision-source.v1'
MAX_TECHNICAL_REVISION_SOURCE_BYTES = 256 * 1024
CREATIVE_STAGES = ('script', 'narration', 'storyboard')
CREATIVE_EVIDENCE_INSTRUCTION_REVISION = 'joint-plan-staged-instructions-2'
MULTI_SHOT_INSTRUCTION_REVISION = 'joint-plan-staged-instructions-3'
VISUAL_CONTINUITY_INSTRUCTION_REVISION = 'joint-plan-staged-instructions-4'
MULTI_SHOT_INSTRUCTION_REVISIONS = (MULTI_SHOT_INSTRUCTION_REVISION, VISUAL_CONTINUITY_INSTRUCTION_REVISION)
EVIDENCE_INSTRUCTION_REVISIONS = (CREATIVE_EVIDENCE_INSTRUCTION_REVISION, *MULTI_SHOT_INSTRUCTION_REVISIONS)
_STAGE_WIKISKILL_LIBRARIES = {
    'script': {'script', 'whole_script'},
    'narration': {'sound_narration'},
    'storyboard': {'storyboard', 'sound_music', 'sound_effects'},
}
_SOUND_WIKISKILL_LIBRARIES = {'sound_narration', 'sound_music', 'sound_effects'}
MAX_CREATIVE_INPUT_BYTES = INPUT_MAX_BYTES + 64 * 1024
CREATIVE_STEP_INPUT_MAX_BYTES = 2 * 1024 * 1024
MAX_TECHNICAL_INPUT_BYTES = 2 * 1024 * 1024
SCRIPT_FIELDS = ('summary', 'understanding_goal', 'visual_style', 'continuity')


def creative_task_steps(task):
    if 'step' not in task:
        return CREATIVE_STAGES
    step = task['step']
    _require(type(step) is str and step in CREATIVE_STAGES, 'joint_plan_creative_step_invalid')
    return (step,)


def creative_execution_steps(envelope):
    if isinstance(envelope, ExecutionControl):
        return envelope.creative_steps
    return creative_task_steps(envelope.task)


def make_creative_input(planning_input, binding, *, recording_timeline=None):
    document = dict(schema_version=CREATIVE_INPUT_SCHEMA, planning_input=planning_input, binding=binding)
    if recording_timeline is not None:
        document['recording_timeline'] = recording_timeline
    return validate_creative_input(document)


def validate_creative_input(document):
    fields = {'schema_version', 'planning_input', 'binding'}
    _require(type(document) is dict and fields <= set(document) <= fields | {'recording_timeline'},
             'joint_plan_creative_input_invalid')
    _require(document['schema_version'] == CREATIVE_INPUT_SCHEMA, 'joint_plan_creative_input_invalid')
    validate_joint_plan_input(document['planning_input'])
    binding = document['binding']
    _require(type(binding) is dict and bool(binding)
             and len(canonical_bytes(binding)) <= 64 * 1024, 'joint_plan_creative_binding_invalid')
    _require(not {'technical_binding', 'technical_visibility_revision'} & set(binding),
             'joint_plan_creative_binding_invalid')
    local_revision = binding.get('staged_revision', {})
    if type(local_revision) is dict and local_revision.get('restructure_segment'):
        from .video_joint_plan_segment_revision import PROMPT_SHA256S
        scope = binding.get('segment_revision')
        _require(type(scope) is dict and scope.get('segment_id') == local_revision.get('segment_id')
                 and scope.get('prompt_sha256s') == PROMPT_SHA256S
                 and type(scope.get('required_events')) is list and bool(scope['required_events']),
                 'joint_plan_segment_revision_binding_invalid')
    if 'actor_staging_guidance' in binding:
        from .video_joint_plan_direction import ACTOR_STAGING_GUIDANCE
        _require(binding['actor_staging_guidance'] == ACTOR_STAGING_GUIDANCE
                 and document['planning_input'].get('visual_cast') != 'none',
                 'joint_plan_actor_staging_invalid')
    _require('recording_timeline' not in binding, 'joint_plan_recording_timing_source_invalid')
    if 'timing_source' in binding or 'recording_timeline' in document or 'recording_prompt_sha256s' in binding:
        _require(binding.get('timing_source') == CONFIRMED_RECORDING
                 and binding.get('instruction_revision') == VISUAL_CONTINUITY_INSTRUCTION_REVISION
                 and 'silent_brief' not in binding,
                 'joint_plan_recording_timing_source_invalid')
        if 'recording_timeline' in document:
            validate_recording_timeline(document['recording_timeline'])
    if 'sound_references' in binding:
        _validate_sound_references(binding['sound_references'])
    if 'narrative_reference_versions' in binding:
        _validate_narrative_reference_versions(binding['narrative_reference_versions'], document['planning_input'])
    if 'whole_script_guidance' in binding:
        _text(binding['whole_script_guidance'], 24000, empty=True)
    if 'use_wikiskill' in binding:
        _require(type(binding['use_wikiskill']) is bool, 'joint_plan_creative_binding_invalid')
    if 'silent_brief' in binding:
        validate_silent_brief(binding['silent_brief'])
        _require(type(binding.get('silent_manim_available')) is bool and not binding.get('sound_references'),
                 'joint_plan_silent_brief_required')
    if 'silent_python2d' in binding:
        from .video_resource_plan_contract import catalogue
        offer, = catalogue([binding['silent_python2d']])
        _require('silent_brief' in binding and offer['id'] == 'python2d', 'joint_plan_creative_binding_invalid')
    if 'direction_prompt_sha256s' in binding:
        _require(binding['direction_prompt_sha256s'] == DIRECTION_PROMPT_SHA256S
                 and binding.get('instruction_revision') == VISUAL_CONTINUITY_INSTRUCTION_REVISION
                 and ('silent_brief' in binding or binding.get('timing_source') == CONFIRMED_RECORDING),
                 'joint_plan_instruction_binding_mismatch')
    if 'storyboard_narrative_revision' in binding:
        from .video_storyboard_narrative import STORYBOARD_NARRATIVE_REVISION
        _require(binding['storyboard_narrative_revision'] == STORYBOARD_NARRATIVE_REVISION
                 and 'direction_prompt_sha256s' in binding, 'joint_plan_instruction_binding_mismatch')
    if 'director_framing_revision' in binding:
        from .video_director_framing import DIRECTOR_FRAMING_REVISION
        _require(binding['director_framing_revision'] == DIRECTOR_FRAMING_REVISION
                 and 'direction_prompt_sha256s' in binding, 'joint_plan_instruction_binding_mismatch')
    maximum = CREATIVE_STEP_INPUT_MAX_BYTES if 'recording_timeline' in document else MAX_CREATIVE_INPUT_BYTES
    _require(len(canonical_bytes(document)) <= maximum, 'joint_plan_input_too_large')
    return deepcopy(document)


def _validate_sound_references(references):
    code = 'joint_plan_sound_references_invalid'
    _require(type(references) is list and len(references) <= 6, code)
    seen = set()
    for reference in references:
        _fields(reference, {'id', 'library', 'title', 'technique', 'sha256', 'evidence'})
        _text(reference['id'], 100)
        _text(reference['title'], 160, prose=True)
        _text(reference['technique'], 1200, prose=True)
        library, version = reference['library'], reference['sha256']
        _require(type(library) is str and library in _SOUND_WIKISKILL_LIBRARIES
                 and type(version) is str and re.fullmatch('[0-9a-f]{64}', version), code)
        _require(type(reference['evidence']) is dict and version == digest({
            key: value for key, value in reference.items() if key != 'sha256'}), code)
        identity = (library, reference['id'])
        _require(identity not in seen, code)
        seen.add(identity)


def _validate_narrative_reference_versions(versions, planning_input):
    code = 'joint_plan_narrative_reference_version_invalid'
    _require(type(versions) is list and len(versions) <= 8, code)
    offered = {(row['library'], row['id']) for row in planning_input.get('narrative_wikiskill_sources', [])}
    seen = set()
    required = {'id', 'library', 'sha256'}
    for row in versions:
        _require(type(row) is dict and required <= set(row) <= required | {'release_id', 'release_sha256'}, code)
        _text(row['id'], 100)
        _text(row['library'], 20)
        identity = (row['library'], row['id'])
        _require(identity in offered and identity not in seen, code)
        seen.add(identity)
        if 'release_id' in row:
            _text(row['release_id'], 100)
        for key in ('sha256', 'release_sha256'):
            if key in row:
                _require(type(row[key]) is str and re.fullmatch('[0-9a-f]{64}', row[key]), code)


def _stage_fields(stage, required):
    _require(type(stage) is dict and required <= set(stage) <= required | {'wikiskill_uses'})


def _validate_script(stage, planning_input):
    _stage_fields(stage, {*SCRIPT_FIELDS, 'segments'})
    for key in SCRIPT_FIELDS:
        _text(stage[key], 4000, prose=True)
    segments = stage['segments']
    _require(type(segments) is list and 1 <= len(segments) <= 24, 'joint_plan_creative_segments_invalid')
    project_ids = {scene['scene_id'] for scene in planning_input['scenes']}
    source_texts = [planning_input['project']['script'], *(scene['narration'] for scene in planning_input['scenes'])]
    seen = set()
    for segment in segments:
        _fields(segment, {'segment_id', 'source_scene_ids', 'title', 'understanding',
                          'key_points', 'source_quotes', 'duration_seconds'})
        identifier = segment['segment_id']
        _require(type(identifier) is str and re.fullmatch('[a-z][a-z0-9_-]{0,39}', identifier)
                 and identifier not in seen, 'joint_plan_creative_segment_id_invalid')
        seen.add(identifier)
        sources = segment['source_scene_ids']
        _strings(sources, 0, 24, 100)
        _require(set(sources) <= project_ids and len(set(sources)) == len(sources),
                 'joint_plan_creative_source_scene_invalid')
        _text(segment['title'], 160, prose=True)
        _text(segment['understanding'], 500, prose=True)
        _strings(segment['key_points'], 1, 6, 240, prose=True)
        _strings(segment['source_quotes'], 1, 8, 4000)
        _require(all(any(quote in source for source in source_texts) for quote in segment['source_quotes']),
                 'joint_plan_source_quote_not_found')
        _number(segment['duration_seconds'], 1, 60)


def _validate_narration(stage, script, *, recording_first=False):
    _stage_fields(stage, {'segments'})
    segments = stage['segments']
    _require(type(segments) is list and len(segments) == len(script['segments']),
             'joint_plan_creative_segment_coverage')
    fields = {'segment_id', 'narration', 'pronunciation', 'duration_seconds'}
    if recording_first:
        fields.add('recording_hint')
    for row, segment in zip(segments, script['segments']):
        _fields(row, fields)
        _require(row['segment_id'] == segment['segment_id'], 'joint_plan_creative_segment_coverage')
        _text(row['narration'], 2000, prose=True)
        _number(row['duration_seconds'], 1, 60)
        _pronunciation(row['pronunciation'], row['narration'], prose=True)
        if recording_first:
            validate_recording_hint(row)
        rules = row['pronunciation']
        spoken = row['narration']
        if rules:
            pattern = '|'.join(re.escape(key) for key in sorted(rules, key=len, reverse=True))
            spoken = re.sub(pattern, lambda match: rules[match.group()], spoken)
        _require(len(spoken) <= 2000 and len(spoken.encode('utf-8')) <= 16 * 1024,
                 'joint_plan_narration_requires_split')


def _validate_storyboard(stage, script, narration):
    _stage_fields(stage, {'scenes'})
    scenes = stage['scenes']
    _require(type(scenes) is list and len(scenes) == len(script['segments']),
             'joint_plan_creative_segment_coverage')
    for scene, segment, recording in zip(scenes, script['segments'], narration['segments']):
        _fields(scene, {'segment_id', 'visual_description', 'visual_steps', 'visual_relation',
                        'narration_excerpt', 'spatial_review', 'expression', 'delivery_note'})
        _require(scene['segment_id'] == segment['segment_id'], 'joint_plan_creative_segment_coverage')
        _text(scene['visual_description'], 8000, prose=True)
        _strings(scene['visual_steps'], 1, 10, 500, prose=True)
        _text(scene['expression'], 2000, prose=True)
        _text(scene['delivery_note'], 400, empty=True, prose=True)
        if scene['spatial_review'] is not None:
            validate_spatial_review(scene['spatial_review'])
        validate_communication_objective(dict(understanding=segment['understanding'],
            narration_excerpt=scene['narration_excerpt'], visual_relation=scene['visual_relation']),
            recording['narration'])


def _wikiskill_sources(planning_input, binding):
    if binding.get('use_wikiskill') is False:
        return {}
    sources = {(source['library'], source['id']): source for source in (
        *planning_input.get('narrative_wikiskill_sources', []), *binding.get('sound_references', []))}
    for version in binding.get('narrative_reference_versions', []):
        identity = (version['library'], version['id'])
        sources[identity] = {**sources[identity], **version}
    return sources


def _stage_source(creative_input, step):
    if step in ('script', 'narration') and 'director_framing_revision' in creative_input['binding']:
        creative_input = {**creative_input, 'binding': {
            key: value for key, value in creative_input['binding'].items()
            if key != 'director_framing_revision'}}
    # Confirming a recording must not change the evidence of the two completed jobs.
    if step in ('script', 'narration') and 'recording_timeline' in creative_input:
        return {key: value for key, value in creative_input.items() if key != 'recording_timeline'}
    return creative_input


def creative_step_input(creative_input, step):
    """Project the frozen brief down to the exact knowledge each model call uses."""
    planning = dict(creative_input['planning_input'])
    binding = dict(creative_input['binding'])
    libraries = _STAGE_WIKISKILL_LIBRARIES.get(step, set()) if binding.get('use_wikiskill') is not False else set()
    for section, key in ((planning, 'narrative_wikiskills'), (planning, 'narrative_wikiskill_sources'),
                         (binding, 'narrative_reference_versions'), (binding, 'sound_references')):
        rows = [row for row in section.pop(key, []) if row['library'] in libraries]
        if rows:
            section[key] = rows
    if 'whole_script' not in libraries:
        binding.pop('whole_script_guidance', None)
    if step not in ('storyboard', 'technical'):
        binding.pop('actor_staging_guidance', None)
    if step != 'storyboard':
        binding.pop('director_framing_revision', None)
    if step != 'technical':
        planning.pop('skill_catalog', None)
        binding.pop('silent_python2d', None)
    return {**_stage_source(creative_input, step), 'planning_input': planning, 'binding': binding}


def _segment_prose(stage, row):
    if stage == 'script':
        return [row['title'], row['understanding'], *row['key_points']]
    if stage == 'narration':
        return [row['narration']]
    return [row['visual_description'], row['visual_relation'], row['expression'],
            row['delivery_note'], *row['visual_steps'],
            *(check['description'] for check in row['spatial_review'] or [])]


def _validate_stage_wikiskill_uses(stage, value, planning_input, binding):
    rows = value['wikiskill_uses']
    _require(type(rows) is list and len(rows) <= 24, 'joint_plan_wikiskill_uses_invalid')
    offered = _wikiskill_sources(planning_input, binding)
    rows_by_segment = {}
    stage_rows = value.get('shots', value.get('scenes')) if stage == 'storyboard' else value['segments']
    for entry in stage_rows:
        rows_by_segment.setdefault(entry['segment_id'], []).extend(_segment_prose(stage, entry))
    seen = set()
    for row in rows:
        _fields(row, {'id', 'library', 'segment_id', 'excerpt', 'reason'})
        for key, limit in [('id', 100), ('library', 20), ('segment_id', 40), ('excerpt', 500), ('reason', 500)]:
            _text(row[key], limit, prose=True)
        library, identity, segment = row['library'], row['id'], row['segment_id']
        key = (library, identity, segment)
        _require(library in _STAGE_WIKISKILL_LIBRARIES[stage] and (library, identity) in offered
                 and segment in rows_by_segment and key not in seen, 'joint_plan_wikiskill_use_unbound')
        seen.add(key)
        _require(any(row['excerpt'] in text for text in rows_by_segment[segment]),
                 'joint_plan_wikiskill_use_excerpt_mismatch')


def validate_creative_stage(stage, value, planning_input, prior, *, binding=None, recording_timeline=None):
    _require(stage in CREATIVE_STAGES, 'joint_plan_creative_step_invalid')
    _require(type(prior) is dict and set(prior) == set(CREATIVE_STAGES[:CREATIVE_STAGES.index(stage)]),
             'joint_plan_creative_step_order')
    silent = 'silent_brief' in (binding or {})
    recording_first = (binding or {}).get('timing_source') == CONFIRMED_RECORDING
    directed = 'direction_prompt_sha256s' in (binding or {})
    if stage == 'storyboard':
        _require(recording_first == (recording_timeline is not None), 'joint_plan_recording_timeline_required')
        _require(type(value) is dict and directed == ('direction' in value), 'joint_plan_direction_required')
    if stage == 'script':
        _validate_script(value, planning_input)
    elif stage == 'narration':
        if silent:
            _require(value == SKIPPED_NARRATION, 'joint_plan_silent_narration_must_skip')
        else:
            _validate_narration(value, prior['script'], recording_first=recording_first)
    elif silent:
        validate_silent_storyboard(value, prior['script'], planning_input)
    elif (binding or {}).get('instruction_revision') in MULTI_SHOT_INSTRUCTION_REVISIONS:
        has_continuity = binding['instruction_revision'] == VISUAL_CONTINUITY_INSTRUCTION_REVISION
        if has_continuity:
            _stage_fields(value, {'shots', 'visual_setting_sha256'} | ({'direction'} if directed else set()))
            _require(value['visual_setting_sha256'] == visual_setting_sha256(planning_input, prior['script']),
                     'joint_plan_storyboard_visual_setting_mismatch')
        else:
            _stage_fields(value, {'shots'})
        validate_storyboard_shots(value['shots'], prior['script'], prior['narration'],
                                  visual_continuity=has_continuity, recording_timeline=recording_timeline)
        if directed:
            validate_direction(value, planning_input)
    else:
        _validate_storyboard(value, prior['script'], prior['narration'])
    if 'wikiskill_uses' in value:
        _validate_stage_wikiskill_uses(stage, value, planning_input, binding or {})
    _require(len(canonical_bytes(value)) <= OUTPUT_MAX_BYTES, 'joint_plan_output_too_large')
    return deepcopy(value)


def creative_stage_input_sha256(creative_input, stage, prior):
    return digest(dict(creative_input_sha256=digest(_stage_source(creative_input, stage)), step=stage,
                       prior={name: digest(value) for name, value in prior.items()}))


def _creative_stage_rows(creative_input, outputs, steps):
    _fields(outputs, steps)
    validated = {}
    rows = []
    for step in steps:
        value = validate_creative_stage(step, outputs[step], creative_input['planning_input'],
            validated, binding=creative_input['binding'], recording_timeline=creative_input.get('recording_timeline'))
        rows.append(dict(step=step, input_sha256=creative_stage_input_sha256(creative_input, step, validated),
                         output_sha256=digest(value), result=value))
        validated[step] = value
    return rows


def make_creative_result(creative_input, outputs):
    creative_input = validate_creative_input(creative_input)
    rows = _creative_stage_rows(creative_input, outputs, CREATIVE_STAGES)
    result = dict(schema_version=CREATIVE_RESULT_SCHEMA, input_sha256=digest(creative_input), stages=rows)
    _require(len(canonical_bytes(result)) <= OUTPUT_MAX_BYTES, 'joint_plan_output_too_large')
    return result


def _creative_outputs_from_rows(rows, steps):
    _require(type(rows) is list and len(rows) == len(steps), 'joint_plan_creative_step_order')
    outputs = {}
    for step, row in zip(steps, rows):
        _fields(row, {'step', 'input_sha256', 'output_sha256', 'result'})
        _require(row['step'] == step, 'joint_plan_creative_step_order')
        outputs[step] = row['result']
    return outputs


def validate_creative_result(result, creative_input):
    _fields(result, {'schema_version', 'input_sha256', 'stages'})
    outputs = _creative_outputs_from_rows(result['stages'], CREATIVE_STAGES)
    checked = make_creative_result(creative_input, outputs)
    _require(checked == result, 'joint_plan_creative_result_binding_mismatch')
    return checked


def changed_narration_segments(previous, current):
    return [old['segment_id'] for old, new in zip(previous['segments'], current['segments'], strict=True)
            if old != new]


def validate_narration_storyboard_scope(previous, revised, affected_segments):
    code = 'joint_plan_refinement_outside_target'
    before, after = previous['shots'], revised['shots']
    _require([(shot['segment_id'], shot['shot_id']) for shot in before]
             == [(shot['segment_id'], shot['shot_id']) for shot in after], code)
    affected_segments = set(affected_segments)
    def outside(rows):
        return [row for row in rows if row['segment_id'] not in affected_segments]

    _require(outside(before) == outside(after)
             and unchanged_direction_outside(previous, revised,
                 {s['shot_id'] for s in before if s['segment_id'] in affected_segments})
             and outside(previous.get('wikiskill_uses', [])) == outside(revised.get('wikiskill_uses', [])), code)
    for index, (old, new) in enumerate(zip(before, after, strict=True)):
        if old['segment_id'] not in affected_segments or 'entry_state' not in old:
            continue
        if index == 0 or before[index - 1]['segment_id'] not in affected_segments:
            _require(old['entry_state'] == new['entry_state'] and old['change_reason'] == new['change_reason'], code)
        if index + 1 == len(before) or before[index + 1]['segment_id'] not in affected_segments:
            _require(old['exit_state'] == new['exit_state'], code)


def _validate_step_feedback(step, feedback, prior, creative_input):
    fields = {'notes', 'previous_result'}
    code = 'joint_plan_creative_step_feedback_invalid'
    _require(type(feedback) is dict and fields <= set(feedback)
             <= fields | {'segment_id', 'shot_id', 'previous_narration', 'restructure_segment'}, code)
    if 'restructure_segment' in feedback:
        _require(feedback['restructure_segment'] is True and step == 'storyboard'
                 and creative_input['binding'].get('staged_revision', {}).get('restructure_segment') is True
                 and feedback.get('segment_id') == creative_input['binding']['staged_revision'].get('segment_id')
                 and 'shot_id' not in feedback, code)
    previous_prior = prior
    if 'previous_narration' in feedback:
        binding = creative_input['binding']
        _require(step == 'storyboard' and not {'segment_id', 'shot_id'} & set(feedback)
                 and binding.get('instruction_revision') in MULTI_SHOT_INSTRUCTION_REVISIONS
                 and binding.get('staged_revision', {}).get('restart_step') == 'narration', code)
        previous_narration = validate_creative_stage('narration', feedback['previous_narration'],
            creative_input['planning_input'], {'script': prior['script']}, binding=binding)
        previous_prior = dict(prior, narration=previous_narration)
    validate_creative_stage(step, feedback['previous_result'], creative_input['planning_input'],
        previous_prior, binding=creative_input['binding'], recording_timeline=creative_input.get('recording_timeline'))
    _strings(feedback['notes'], 1, 12, 600)
    for field in ('segment_id', 'shot_id'):
        if field in feedback:
            value = feedback[field]
            _require(type(value) is str and re.fullmatch('[a-z][a-z0-9_-]{0,39}', value), code)
    if 'segment_id' in feedback and step != 'script':
        _require(feedback['segment_id'] in {row['segment_id'] for row in prior['script']['segments']}, code)
    _require('shot_id' not in feedback or step == 'storyboard', code)


def make_creative_step_input(creative_input, step, prior, feedback=None):
    creative_task_steps({'step': step})
    creative_input = _stage_source(validate_creative_input(creative_input), step)
    _require(step != 'narration' or 'silent_brief' not in creative_input['binding'],
             'joint_plan_silent_narration_must_skip')
    steps = CREATIVE_STAGES[:CREATIVE_STAGES.index(step)]
    document = dict(schema_version=CREATIVE_STEP_INPUT_SCHEMA, creative_input=creative_input, step=step,
                    prior=_creative_stage_rows(creative_input, prior, steps))
    if step == 'storyboard' and creative_input['binding'].get('timing_source') == CONFIRMED_RECORDING:
        _require('recording_timeline' in creative_input, 'joint_plan_recording_timeline_required')
        validate_recording_timeline(creative_input['recording_timeline'], prior['narration'])
    if feedback is not None:
        _validate_step_feedback(step, feedback, prior, creative_input)
        document['feedback'] = deepcopy(feedback)
    _require(len(canonical_bytes(document)) <= CREATIVE_STEP_INPUT_MAX_BYTES, 'joint_plan_input_too_large')
    return document


def validate_creative_step_input(document):
    fields = {'schema_version', 'creative_input', 'step', 'prior'}
    _require(type(document) is dict and fields <= set(document) <= fields | {'feedback'},
             'joint_plan_creative_step_input_invalid')
    step, = creative_task_steps({'step': document['step']})
    steps = CREATIVE_STAGES[:CREATIVE_STAGES.index(step)]
    prior = _creative_outputs_from_rows(document['prior'], steps)
    if 'feedback' in document:
        _require(document['feedback'] is not None, 'joint_plan_creative_step_feedback_invalid')
    checked = make_creative_step_input(document['creative_input'], step, prior, document.get('feedback'))
    _require(checked == document, 'joint_plan_creative_step_input_binding_mismatch')
    return checked


def make_creative_step_result(step_input, output):
    document = validate_creative_step_input(step_input)
    source, step = document['creative_input'], document['step']
    prior = {row['step']: row['result'] for row in document['prior']}
    result = validate_creative_stage(step, output, source['planning_input'], prior, binding=source['binding'],
                                     recording_timeline=source.get('recording_timeline'))
    feedback = document.get('feedback', {})
    if 'previous_narration' in feedback:
        affected = changed_narration_segments(feedback['previous_narration'], prior['narration'])
        validate_narration_storyboard_scope(feedback['previous_result'], result, affected)
    row = dict(step=step, input_sha256=creative_stage_input_sha256(source, step, prior),
               output_sha256=digest(result), result=result)
    record = dict(schema_version=CREATIVE_STEP_RESULT_SCHEMA, input_sha256=digest(document),
                  step=step, stage=row)
    _require(len(canonical_bytes(record)) <= OUTPUT_MAX_BYTES, 'joint_plan_output_too_large')
    return record


def validate_creative_step_result(result, step_input):
    _fields(result, {'schema_version', 'input_sha256', 'step', 'stage'})
    _fields(result['stage'], {'step', 'input_sha256', 'output_sha256', 'result'})
    checked = make_creative_step_result(step_input, result['stage']['result'])
    _require(checked == result, 'joint_plan_creative_step_result_binding_mismatch')
    return checked


def creative_wikiskill_uses(creative_input, creative_result):
    checked = validate_creative_result(creative_result, creative_input)
    sources = _wikiskill_sources(creative_input['planning_input'], creative_input['binding'])
    uses = []
    for stage in checked['stages']:
        for row in stage['result'].get('wikiskill_uses', []):
            source = sources[(row['library'], row['id'])]
            uses.append(dict(**row, step=stage['step'], source=deepcopy(source),
                source_sha256=source.get('sha256') or digest(source)))
    return uses


def _steps_before_block(blocked_step, reason):
    _require(blocked_step in CREATIVE_STAGES and reason in CREATIVE_PARTIAL_REASONS,
             'joint_plan_creative_partial_invalid')
    return CREATIVE_STAGES[:CREATIVE_STAGES.index(blocked_step)]


def make_creative_partial_result(creative_input, outputs, blocked_step, reason):
    creative_input = validate_creative_input(creative_input)
    steps = _steps_before_block(blocked_step, reason)
    result = dict(schema_version=CREATIVE_PARTIAL_SCHEMA, input_sha256=digest(creative_input),
        blocked_step=blocked_step, reason=reason, stages=_creative_stage_rows(creative_input, outputs, steps))
    _require(len(canonical_bytes(result)) <= OUTPUT_MAX_BYTES, 'joint_plan_output_too_large')
    return result


def validate_creative_partial_result(result, creative_input):
    _fields(result, {'schema_version', 'input_sha256', 'blocked_step', 'reason', 'stages'})
    steps = _steps_before_block(result['blocked_step'], result['reason'])
    outputs = _creative_outputs_from_rows(result['stages'], steps)
    checked = make_creative_partial_result(creative_input, outputs, result['blocked_step'], result['reason'])
    _require(checked == result, 'joint_plan_creative_result_binding_mismatch')
    return checked


def make_technical_input(creative_input, creative_result, *, revision_source=None, animatic=None, technical_binding=None):
    document = dict(schema_version=TECHNICAL_INPUT_SCHEMA,
        creative_input=creative_input, creative_result=creative_result)
    if technical_binding is not None:
        document['technical_binding'] = deepcopy(technical_binding)
    if animatic:
        document['animatic'] = animatic
    if revision_source is not None:
        document['technical_revision_source'] = revision_source
    return validate_technical_input(document)


def validate_technical_input(document):
    fields = {'schema_version', 'creative_input', 'creative_result'}
    _require(type(document) is dict and fields <= set(document) <= fields | {'technical_revision_source', 'animatic', 'technical_binding'},
             'joint_plan_technical_input_invalid')
    _require(document['schema_version'] == TECHNICAL_INPUT_SCHEMA, 'joint_plan_technical_input_invalid')
    creative_input = document['creative_input']
    result = validate_creative_result(document['creative_result'], creative_input)
    if 'technical_binding' in document:
        from .video_technical_visibility import TECHNICAL_VISIBILITY_REVISION
        binding = document['technical_binding']
        _require(type(binding) is dict and set(binding) == {'technical_visibility_revision'}
                 and binding['technical_visibility_revision'] == TECHNICAL_VISIBILITY_REVISION
                 and 'direction_prompt_sha256s' in creative_input['binding'],
                 'joint_plan_instruction_binding_mismatch')
    if 'animatic' in document:
        code = 'joint_plan_animatic_invalid'
        rows = document['animatic']
        _require(type(rows) is list and 0 < len(rows) <= 256
                 and len(canonical_bytes(document)) <= MAX_TECHNICAL_INPUT_BYTES, code)
        segments = {s['segment_id']: s for s in creative_input.get('recording_timeline', {}).get('segments', [])}
        board = next(s['result'] for s in result['stages'] if s['step'] == 'storyboard')
        available = {(s['segment_id'], s['shot_id']) for s in board.get('shots', [])}
        for row in rows:
            _require(type(row) is dict and set(row) == {'segment_id','shot_id','recording_sha256',
                'selection_id','beats','acceptance_conditions'} and all(type(row[k]) is str and row[k]
                for k in ('segment_id','shot_id','selection_id','recording_sha256')), code)
            key = row['segment_id'], row['shot_id']
            segment = segments.get(key[0])
            _require(key in available and segment and segment['recording_sha256'] == row['recording_sha256'], code)
            available.remove(key)
            _require(type(row['acceptance_conditions']) is list and 1 <= len(row['acceptance_conditions']) <= 16
                and all(type(c) is str and 0 < len(c) <= 1000 for c in row['acceptance_conditions'])
                and type(row['beats']) is list and 1 <= len(row['beats']) <= 16, code)
            for beat in row['beats']:
                _require(type(beat) is dict and type(beat.get('beat_id')) is str
                    and type(beat.get('description')) is str and type(beat.get('start_frame')) is int
                    and type(beat.get('end_frame')) is int and 'start_frame' in segment
                    and segment['start_frame'] <= beat['start_frame'] < beat['end_frame'] <= segment['end_frame'], code)
    if 'technical_revision_source' in document:
        source = document['technical_revision_source']
        revision = creative_input['binding'].get('staged_revision', {})
        code = 'joint_plan_technical_revision_source_invalid'
        _require(type(revision) is dict and type(source) is dict, code)
        if 'silent_brief' in creative_input['binding']:
            _fields(source, {'schema_version', 'shot_selections', 'scene_groups', 'resource_placements',
                'resource_goals'})
            _require(source['schema_version'] == TECHNICAL_REVISION_SOURCE_SCHEMA
                     and revision.get('restart_step') == 'technical'
                     and len(canonical_bytes(document)) <= MAX_TECHNICAL_INPUT_BYTES, code)
            return deepcopy(document)
        fields = {'schema_version', 'shot_selections', 'scene_groups'}
        from .video_joint_plan_segment_revision import PARTIAL_MODE
        local_revision = source.get('mode') == PARTIAL_MODE
        narration_revision = revision.get('restart_step') == 'narration' or local_revision
        extra = {'mode', 'skill_decisions', 'parent_version_id', 'parent_result_sha256',
                 'parent_draft_sha256', 'sha256'} if local_revision else set()
        if local_revision and 'direction_work' in source:
            extra.add('direction_work')
        if local_revision and 'parent_skill_tool_evidence_sha256' in source:
            extra.add('parent_skill_tool_evidence_sha256')
        _fields(source, (fields | {'affected_segment_ids'} if narration_revision else fields) | extra)
        if local_revision:
            _require(revision.get('restructure_segment') is True and revision.get('restart_step') == 'storyboard'
                     and source['affected_segment_ids'] == [revision.get('segment_id')]
                     and source['sha256'] == digest({k: v for k, v in source.items() if k != 'sha256'}), code)
            _require(type(source['skill_decisions']) is list
                     and all(type(r) is dict and set(r) == {'package_sha256', 'action', 'reason', 'shot_ids'}
                             and type(r['shot_ids']) is list and all(type(i) is str for i in r['shot_ids'])
                             for r in source['skill_decisions'])
                     and all(type(source[k]) is str for k in ('parent_version_id', 'parent_result_sha256', 'parent_draft_sha256')),
                     code)
        _require(source['schema_version'] == TECHNICAL_REVISION_SOURCE_SCHEMA
                 and creative_input['binding'].get('instruction_revision') in MULTI_SHOT_INSTRUCTION_REVISIONS
                 and (revision.get('restart_step') in ('narration', 'technical') or local_revision)
                 and len(canonical_bytes(source)) <= MAX_TECHNICAL_REVISION_SOURCE_BYTES, code)
        script, narration, storyboard = (row['result'] for row in result['stages'])
        _require(type(source['scene_groups']) is list, code)
        cases = set()
        for group in source['scene_groups']:
            _require(type(group) is dict and type(group.get('options')) is list, code)
            for option in group['options']:
                _require(type(option) is dict and (option.get('case_package_sha256') is None
                         or type(option['case_package_sha256']) is str and re.fullmatch(
                             '[0-9a-f]{64}', option['case_package_sha256'])), code)
                if option.get('case_package_sha256') is not None:
                    cases.add(option['case_package_sha256'])
        if narration_revision:
            affected = source['affected_segment_ids']
            segments = [row['segment_id'] for row in narration['segments']]
            _require(type(affected) is list and affected == [identifier for identifier in segments
                     if identifier in affected], code)
            preserved = [shot['shot_id'] for shot in storyboard['shots'] if shot['segment_id'] not in affected]
            _require(type(source['shot_selections']) is list
                     and all(type(row) is dict for row in source['shot_selections'])
                     and [row.get('shot_id') for row in source['shot_selections']] == preserved
                     and all(type(group.get('shot_ids')) is list and group['shot_ids']
                             for group in source['scene_groups'])
                     and [shot_id for group in source['scene_groups'] for shot_id in group['shot_ids']]
                     == preserved, code)
        else:
            adapt_production_scenes(script, narration, storyboard, source['shot_selections'],
                source['scene_groups'], allowed_engines=creative_input['planning_input']['allowed_engines'],
                read_package_sha256s=cases, recording_timeline=creative_input.get('recording_timeline'))
    _require(len(canonical_bytes(document)) <= MAX_TECHNICAL_INPUT_BYTES, 'joint_plan_input_too_large')
    return deepcopy(document)


def creative_projection(technical_input):
    script, narration, storyboard = (row['result'] for row in technical_input['creative_result']['stages'])
    scenes = []
    for segment, recording, board in zip(script['segments'], narration['segments'], storyboard['scenes']):
        scene = {key: segment[key] for key in ('segment_id', 'source_scene_ids', 'title', 'key_points', 'source_quotes')}
        scene.update({key: recording[key] for key in ('narration', 'pronunciation', 'duration_seconds')})
        scene.update({key: board[key] for key in
                      ('visual_description', 'visual_steps', 'spatial_review', 'expression', 'delivery_note')})
        scene['communication_objective'] = dict(understanding=segment['understanding'],
            narration_excerpt=board['narration_excerpt'], visual_relation=board['visual_relation'])
        scenes.append(scene)
    return {**{key: script[key] for key in SCRIPT_FIELDS}, 'scenes': scenes}


def _staged_skill_decisions(raw, storyboard, adaptation):
    _require(type(raw) is list and len(raw) <= 256, 'joint_plan_skill_targets_invalid')
    key_shots = {shot['shot_id'] for shot in storyboard['shots'] if shot['technique_priority'] == 'key'}
    targets_by_package = {}
    decisions = []
    for row in raw:
        _fields(row, {'package_sha256', 'action', 'reason', 'shot_ids'})
        package, shot_ids = row['package_sha256'], row['shot_ids']
        _require(type(package) is str and re.fullmatch('[0-9a-f]{64}', package)
                 and package not in targets_by_package and row['action'] in ('apply', 'adapt', 'reject')
                 and type(shot_ids) is list and len(shot_ids) <= len(key_shots)
                 and all(type(shot_id) is str and shot_id in key_shots for shot_id in shot_ids)
                 and len(shot_ids) == len(set(shot_ids))
                 and bool(shot_ids) == (row['action'] != 'reject'), 'joint_plan_skill_targets_invalid')
        targets = set(shot_ids)
        targets_by_package[package] = targets
        scene_ids = [scene['scene_segment_id'] for scene in adaptation['scenes'] if targets.intersection(scene['shot_ids'])]
        decisions.append(dict(package_sha256=package, action=row['action'], reason=row['reason'],
                              segment_ids=scene_ids))
    for scene in adaptation['scenes']:
        for option in scene['options']:
            package = option['case_package_sha256']
            _require(package is None or set(scene['shot_ids']) & targets_by_package.get(package, set()),
                     'joint_plan_scene_option_evidence_invalid')
    return decisions


def _validate_multishot_result(result, document, *, read_package_sha256s=None, tool_evidence_sha256=None):
    from .video_joint_plan_segment_revision import assemble_technical, frozen_case_packages
    result = assemble_technical(result, document)
    if document.get('technical_revision_source', {}).get('mode'):
        read_package_sha256s = set(read_package_sha256s or ()) | frozen_case_packages(document)
    directed = 'direction_prompt_sha256s' in document['creative_input']['binding']
    _fields(result, {'schema_version', 'input_sha256', 'shot_selections', 'scene_groups',
        'skill_decisions', 'warnings', 'skill_tool_evidence_sha256'} | ({'direction_work'} if directed else set()))
    evidence_sha = result['skill_tool_evidence_sha256']
    _require(result['schema_version'] == TECHNICAL_RESULT_SCHEMA and result['input_sha256'] == digest(document),
             'joint_plan_input_binding_mismatch')
    _require(type(evidence_sha) is str and re.fullmatch('[0-9a-f]{64}', evidence_sha)
             and (tool_evidence_sha256 is None or tool_evidence_sha256 == evidence_sha),
             'joint_plan_skill_evidence_mismatch')
    _require(len(canonical_bytes(result)) <= OUTPUT_MAX_BYTES, 'joint_plan_output_too_large')
    script, narration, storyboard = (row['result'] for row in document['creative_result']['stages'])
    planning = document['creative_input']['planning_input']
    scenes, adaptation = adapt_production_scenes(script, narration, storyboard, result['shot_selections'],
        result['scene_groups'], allowed_engines=planning['allowed_engines'],
        recording_timeline=document['creative_input'].get('recording_timeline'),
        read_package_sha256s=set(read_package_sha256s or ()))
    source = document.get('technical_revision_source', {})
    if 'affected_segment_ids' in source:
        stable_ids = {row['shot_id'] for row in source['shot_selections']}
        _require(source['shot_selections'] == [row for row in result['shot_selections']
                     if row['shot_id'] in stable_ids]
                 and source['scene_groups'] == [row for row in result['scene_groups']
                     if stable_ids.intersection(row['shot_ids'])],
                 'joint_plan_refinement_outside_target')
    decisions = _staged_skill_decisions(result['skill_decisions'], storyboard, adaptation)
    projection = dict(schema_version='video-joint-plan-result.v2', input_sha256=digest(planning),
        **{key: script[key] for key in SCRIPT_FIELDS}, scenes=scenes, method_decision=None, warnings=result['warnings'])
    if planning.get('skill_catalog') is not None:
        projection.update(skill_decisions=decisions, skill_tool_evidence_sha256=evidence_sha)
    else:
        _require(not decisions, 'joint_plan_skill_not_offered')
    checked = validate_joint_plan_result(projection, digest(planning), planning, require_spatial_review=True,
        read_package_sha256s=read_package_sha256s, tool_evidence_sha256=tool_evidence_sha256)
    compiled = dict(result=checked, scene_adaptation=adaptation, technical_result=deepcopy(result))
    if directed:
        compiled['direction'] = compile_direction(storyboard, result,
            recording_timeline=document['creative_input']['recording_timeline'])
    return compiled


def validate_technical_result(result, technical_input, **evidence_options):
    document = validate_technical_input(technical_input)
    creative_input = document['creative_input']
    planning = creative_input['planning_input']
    revision = creative_input['binding'].get('instruction_revision')
    if 'silent_brief' in creative_input['binding']:
        return _validate_silent_technical_result(result, document, **evidence_options)
    if revision in MULTI_SHOT_INSTRUCTION_REVISIONS:
        return _validate_multishot_result(result, document, **evidence_options)
    if revision == CREATIVE_EVIDENCE_INSTRUCTION_REVISION:
        _require(type(result) is dict and result.get('narrative_wikiskill_uses', []) == [],
                 'joint_plan_technical_creative_attribution_forbidden')
    checked = validate_joint_plan_result(result, digest(planning), planning,
                                         require_spatial_review=True, **evidence_options)
    projection = creative_projection(document)
    inputs = [planning['project']['script'], *(row['narration'] for row in planning['scenes']),
              planning['instruction'], *(row['visual_description'] for row in planning['scenes'])]
    projected_scenes = preserve_project_references(projection['scenes'], *inputs)
    code = 'joint_plan_technical_changed_creative'
    _require(all(checked[key] == projection[key] for key in SCRIPT_FIELDS)
             and len(checked['scenes']) == len(projected_scenes), code)
    for actual, expected in zip(checked['scenes'], projected_scenes):
        for key, value in expected.items():
            if key in {'expression', 'delivery_note'}:
                _require(not value or actual[key] == value or actual[key].startswith(value + '\n'), code)
            else:
                _require(actual[key] == value, code)
    return checked


def _validate_silent_technical_result(result, document, *, read_package_sha256s=None,
                                      tool_evidence_sha256=None):
    directed = 'direction_prompt_sha256s' in document['creative_input']['binding']
    _fields(result, {'schema_version', 'input_sha256', 'shot_selections', 'scene_groups',
        'resource_placements', 'resource_goals', 'skill_decisions', 'warnings', 'skill_tool_evidence_sha256'}
        | ({'direction_work'} if directed else set()))
    evidence = result['skill_tool_evidence_sha256']
    offer = document['creative_input']['binding'].get('silent_python2d')
    schema = SILENT_PREFAB_RESULT_SCHEMA if offer is not None else SILENT_TECHNICAL_RESULT_SCHEMA
    _require(result['schema_version'] == schema
             and result['input_sha256'] == digest(document), 'joint_plan_input_binding_mismatch')
    _require(type(evidence) is str and re.fullmatch('[0-9a-f]{64}', evidence)
             and (tool_evidence_sha256 is None or evidence == tool_evidence_sha256),
             'joint_plan_skill_evidence_mismatch')
    _require(len(canonical_bytes(result)) <= OUTPUT_MAX_BYTES, 'joint_plan_output_too_large')
    source = document['creative_input']
    planning = source['planning_input']
    board = document['creative_result']['stages'][2]['result']
    reads = set(read_package_sha256s or ())
    _, groups = silent_production_groups(result, board, planning, reads)
    validate_silent_technical_resources(result['resource_placements'], result['resource_goals'], board, groups,
        manim=source['binding']['silent_manim_available'], python2d_offer=offer)
    _strings(result['warnings'], 0, 30, 1000, prose=True)
    scenes = [dict(shot_ids=ids, scene_segment_id='shot-' + digest(dict(segment_id=segment, shot_ids=ids))[:32],
                   options=options)
              for segment, ids, _, _, options in groups]
    decisions = _staged_skill_decisions(result['skill_decisions'], board, dict(scenes=scenes))
    if planning.get('skill_catalog') is not None:
        validate_planning_skill_decisions(dict(skill_decisions=decisions, skill_tool_evidence_sha256=evidence),
            planning['skill_catalog'], {row['scene_segment_id'] for row in scenes},
            read_package_sha256s=reads, tool_evidence_sha256=evidence)
    else:
        _require(not decisions and not reads, 'joint_plan_skill_not_offered')
    compiled = dict(silent_technical_result=deepcopy(result), skill_decisions=decisions)
    if directed:
        compiled['direction'] = compile_direction(board, result)
    return compiled
