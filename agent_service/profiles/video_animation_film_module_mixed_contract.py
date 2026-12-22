"""Composable film author artifacts; no legacy seek wrapping or runtime claims.

This worker-only contract has no application imports. The application adapter
cross-checks modules against the independently frozen full-film compiler.
"""
from __future__ import annotations

from copy import deepcopy
from ..video_shot_objective import validate_communication_objective
import hashlib
import math
import re

from ..animation_skills_contract import validate_skill_catalog
from ..contracts import ServiceError, canonical_bytes, digest, safe_relative_path
from .video_animation_production_contract import (
    require, checksum, text, number, validate_clock, validate_film_context,
    validate_runtime_identity,
)
from .video_animation_skill_production_contract import validate_skill_decisions
from .video_motion_contract import validate_beats

INPUT_SCHEMA = 'video.animation-film-module-input.v2'
RESULT_SCHEMA = 'video.animation-film-module-result.v2'
CONTEXT_SCHEMA = 'video.hyperframes-film-author-context.v1'
EXPLICIT_CONTEXT_SCHEMA = 'video.hyperframes-film-author-context.v2'
STRUCTURED_CONTEXT_SCHEMA = 'video.hyperframes-film-author-context.v3'
STRUCTURED_RECORDING_CONTEXT_SCHEMA = 'video.hyperframes-film-author-context.v4'
STRUCTURED_CONTEXT_SCHEMAS = frozenset({STRUCTURED_CONTEXT_SCHEMA, STRUCTURED_RECORDING_CONTEXT_SCHEMA})
APPEARANCE_REFERENCE_SCHEMA = 'video.film-predecessor-appearance-reference.v1'
FILM_CLOCK_SCHEMA = 'video.hyperframes-film-clock.v1'
MODULE_SCHEMA = 'video.hyperframes-composable-module.v1'
BOUNDARY_SCHEMA = 'video.hyperframes-film-boundary.v1'
INPUT_MAX_BYTES = 4 * 1024 * 1024
STRUCTURED_INPUT_MAX_BYTES = 2 * 1024 * 1024
MAX_PREDECESSOR_APPEARANCE_BYTES = 512 * 1024
OUTPUT_MAX_BYTES = 6 * 1024 * 1024
MAX_TOOL_EVIDENCE_BYTES = 2 * 1024 * 1024
MAX_SOURCE_FILE_BYTES = 512 * 1024
MAX_MODULE_BYTES = 2 * 1024 * 1024
DECISION_SCOPE = 'agent_declared_composable_states_and_skill_anchors_not_runtime_or_quality'
CORE_FIELDS = frozenset({'scene', 'film_context', 'target', 'constraints', 'assets', 'base_module'})
ART_ID = re.compile(r'[a-z][a-z0-9_-]{0,47}\Z')
ART_FILE_BYTES = 128 * 1024
ART_TOTAL_BYTES = 512 * 1024
RAW_RESULT_FIELDS = frozenset({'schema', 'input_sha256', 'module', 'strategy',
                              'incoming_boundary', 'skill_decisions', 'rendering_selection'})
LIFECYCLE = dict(protocol='hyperframes-composable-module-1',
    exports=dict(mount='mount', render_at='renderAt', dispose='dispose'),
    scope='mount-root', time='absolute-global-frame', completion='await-returned-promises',
    seek='reconstructive')
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}\Z')
_NS = re.compile(r'[a-z][a-z0-9_]{0,63}\Z')
_MODULE_FIELDS = frozenset({'schema', 'module_id', 'namespace', 'role', 'scene_id',
    'film_sha256', 'engine', 'entry', 'files', 'files_sha256', 'lifecycle', 'assets', 'states'})
_SCENE_FIELDS = frozenset({'scene_id', 'title', 'visual_description', 'narration', 'beats',
                         'alignment', 'audio_sha256', 'style', 'instruction'})


def _identity(value):
    require(type(value) is str and _ID.fullmatch(value), 'film_module_identity_invalid')


def _path(value, prefix):
    try:
        safe_relative_path(value)
    except (ValueError, TypeError):
        raise ServiceError('film_module_path_invalid', 422) from None
    require(len(value) <= 200 and value.startswith(prefix)
        and re.fullmatch(r'[A-Za-z0-9_./-]+', value), 'film_module_path_invalid')


def _bounded_json(value, maximum, code='film_module_metadata_invalid'):
    try:
        raw = canonical_bytes(value)
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        raise ServiceError(code, 422) from None
    require(len(raw) <= maximum, code, 413)
    return raw


def validate_states(value):
    require(type(value) is dict and len(value) <= 32, 'film_module_states_invalid')
    nodes = 0
    def walk(item, depth=0):
        nonlocal nodes
        nodes += 1
        require(depth <= 12 and nodes <= 4096, 'film_module_states_invalid')
        if type(item) is dict:
            require(len(item) <= 128 and all(type(key) is str and len(key) <= 200 for key in item),
                    'film_module_states_invalid')
            for child in item.values():
                walk(child, depth + 1)
        elif type(item) is list:
            require(len(item) <= 128, 'film_module_states_invalid')
            for child in item:
                walk(child, depth + 1)
        else:
            require(item is None or type(item) in (bool, str, int, float), 'film_module_states_invalid')
            if type(item) is str:
                text(item, 4000, empty=True)
            if type(item) is float:
                require(math.isfinite(item), 'film_module_states_invalid')
    for object_id, state in value.items():
        _identity(object_id)
        require(type(state) is dict, 'film_module_states_invalid')
        walk(state)
    _bounded_json(value, 64 * 1024, 'film_module_states_invalid')
    return deepcopy(value)


def module_metadata(module):
    """Identity matches the full-film compiler, including sorted asset names."""
    require(type(module) is dict and set(module) == _MODULE_FIELDS,
            'film_module_composable_module_required')
    require(type(module['assets']) is list and all(type(name) is str for name in module['assets']),
            'film_module_assets_invalid')
    value = deepcopy(module)
    value.pop('files')
    value['assets'] = sorted(value['assets'])
    return value


def module_identity(module):
    return digest(module_metadata(module))


def _validate_metadata(module):
    require(type(module) is dict and set(module) == _MODULE_FIELDS - {'files'}
        and module.get('schema') == MODULE_SCHEMA, 'film_module_composable_module_required')
    _identity(module['module_id'])
    checksum(module['film_sha256'])
    require(type(module['namespace']) is str and _NS.fullmatch(module['namespace'])
        and type(module['role']) is str and module['role'] in {'scene', 'transition'}
        and type(module['engine']) is str and module['engine'] in {'html-svg', 'canvas', 'three'},
        'film_module_metadata_invalid')
    if module['role'] == 'scene':
        text(module['scene_id'], 100)
    else:
        require(module['scene_id'] is None, 'film_module_metadata_invalid')
    require(module['lifecycle'] == LIFECYCLE, 'film_module_lifecycle_invalid')
    hashes = module['files_sha256']
    require(type(hashes) is dict and 1 <= len(hashes) <= 32, 'film_module_files_invalid')
    paths = set()
    for name, sha in hashes.items():
        _path(name, 'modules/' + module['namespace'] + '/')
        require(name.rsplit('.', 1)[-1] in {'mjs', 'js', 'css', 'html', 'svg'}
                and name.casefold() not in paths, 'film_module_files_invalid')
        paths.add(name.casefold())
        checksum(sha)
    require(not any('/'.join(name.split('/')[:i]).casefold() in paths
        for name in hashes for i in range(1, len(name.split('/')))), 'film_module_path_collision')
    require(type(module['entry']) is str and module['entry'] in hashes
        and module['entry'].endswith('.mjs'), 'film_module_entry_invalid')
    assets = module['assets']
    require(type(assets) is list and len(assets) <= 64
        and all(type(name) is str for name in assets) and len(set(assets)) == len(assets),
        'film_module_assets_invalid')
    for name in assets:
        _path(name, 'assets/')
    if module['engine'] == 'three':
        require({'assets/three.module.min.js', 'assets/three.LICENSE.txt'} <= set(assets),
                'film_module_three_assets_required')
    states = module['states']
    require(type(states) is dict and set(states) == {'entry', 'exit'}, 'film_module_states_invalid')
    validate_states(states['entry'])
    validate_states(states['exit'])
    _bounded_json(module, 192 * 1024)
    return deepcopy(module)


def validate_module(module, *, context=None, role='scene', reference=False):
    require(type(module) is dict and set(module) == _MODULE_FIELDS,
            'film_module_composable_module_required')
    metadata = _validate_metadata(module_metadata(module))
    files, total = module['files'], 0
    require(type(files) is dict and set(files) == set(metadata['files_sha256']), 'film_module_files_invalid')
    for name, value in files.items():
        text(value, MAX_SOURCE_FILE_BYTES)
        raw = value.encode('utf-8')
        total += len(raw)
        require(len(raw) <= MAX_SOURCE_FILE_BYTES
            and hashlib.sha256(raw).hexdigest() == metadata['files_sha256'][name],
            'film_module_source_changed', 409)
    require(total <= MAX_MODULE_BYTES, 'film_module_source_budget', 413)
    if context is not None:
        target = context['target'] if role == 'scene' else context['target']['transition_target']
        require(target is not None and module['role'] == role
            and all(module[key] == target[key] for key in ('module_id', 'namespace'))
            and module['film_sha256'] == context['film_context']['film_sha256']
            and module['scene_id'] == (context['scene']['scene_id'] if role == 'scene' else None),
            'film_module_target_mismatch', 409)
        # A historical base is inert source, not an execution authorization.
        # Only its retired pose dependency may be absent from the new task;
        # ordinary output validation always checks every declared asset.
        reference_assets = ({'assets/film_pose.mjs'} if reference and
            context['constraints'].get('historical_pose_reference') is True else set())
        require(module['engine'] in context['constraints']['allowed_engines']
            and set(module['assets']) <= set(context['assets']) | reference_assets,
            'film_module_resources_not_admitted', 409)
        characters = context['constraints'].get('online_characters')
        if role == 'scene' and characters and characters['required']:
            require(module['engine'] == 'canvas'
                and set(characters['sources']) <= set(module['assets']),
                'film_module_character_required', 409)
            from ..film_pose import POSE_ASSET, pose_required
            if pose_required(context, module['engine']):
                require(POSE_ASSET in module['assets'], 'film_module_pose_required', 409)
        if role == 'scene' and context.get('art_direction', {}).get('assets'):
            paths = art_paths(context)
            require(module['engine'] == 'canvas' and module['entry'] not in paths.values(),
                    'film_module_art_canvas_required', 409)
            art_sources(context, files, paths)
            if character_study(context):
                require('modules/' + target['namespace'] + '/study.mjs' not in files,
                        'film_module_character_study_entry', 409)
    return deepcopy(module)


def character_study(context):
    return any(asset['kind'] == 'character'
               for asset in context.get('art_direction', {}).get('assets', []))


def art_paths(context):
    prefix = 'modules/' + context['target']['namespace'] + '/art/'
    return {row['id']: prefix + row['id'] + '.mjs'
            for row in context.get('art_direction', {}).get('assets', [])}


def art_sources(context, files, paths):
    """Resolve only assigned component paths, including immutable inherited source."""
    require(type(files) is dict, 'film_module_files_invalid')
    inherited = context['art_direction']['components']
    selected = {}
    total = 0
    for key, path in paths.items():
        source = files.get(path)
        require(type(source) is str and bool(source.strip()), 'film_module_art_missing', 409)
        data = source.encode('utf8')
        total += len(data)
        require(len(data) <= ART_FILE_BYTES and total <= ART_TOTAL_BYTES,
                'film_module_art_size_invalid', 413)
        require(key not in inherited or source == inherited[key]['source'],
                'film_module_art_changed', 409)
        if (key == 'character' and context['constraints'].get('canvas_candidate') == 'promotion'
                and 'canvas_revision' not in context['constraints']):
            require(source == context['base_module']['files'][path],
                    'canvas_candidate_source_changed',409)
        selected[path] = source
    return selected


def _art_direction(value, engines):
    """Creative direction may change in-scene framing, never the film clock."""
    require(type(value) is dict and set(value) - {'character_windows'} == {'style', 'continuity', 'scene_plan', 'assets', 'components'},
            'film_module_art_direction_invalid')
    text(value['style'], 10000, empty=True)
    text(value['continuity'], 16000, empty=True)
    plan = value['scene_plan']
    require(type(plan) is dict and set(plan) == {'action', 'blocking', 'shots'},
            'film_module_art_plan_invalid')
    text(plan['action'], 4000)
    text(plan['blocking'], 4000)
    shots = plan['shots']
    require(type(shots) is list and 1 <= len(shots) <= 12, 'film_module_art_shots_invalid')
    for i, shot in enumerate(shots):
        require(type(shot) is dict and set(shot) == {'at', 'camera'}
                and type(shot['at']) in (int, float) and 0 <= shot['at'] < 1
                and (shot['at'] > shots[i-1]['at'] if i else shot['at'] == 0),
                'film_module_art_shots_invalid')
        text(shot['camera'], 2000)
    assets, components = value['assets'], value['components']
    require(type(assets) is list and len(assets) <= 8 and (not assets or 'canvas' in engines)
            and type(components) is dict, 'film_module_art_assets_invalid')
    seen = set()
    for row in assets:
        require(type(row) is dict and set(row) == {'id', 'kind', 'brief'}
                and type(row['id']) is str and ART_ID.fullmatch(row['id']) and row['id'] not in seen
                and row['kind'] in ('scene', 'prop', 'character'), 'film_module_art_assets_invalid')
        text(row['brief'], 4000)
        seen.add(row['id'])
    require(components.keys() <= seen, 'film_module_art_assets_invalid')
    total = 0
    for item in components.values():
        require(type(item) is dict and set(item) == {'source', 'sha256'}, 'film_module_art_assets_invalid')
        text(item['source'], ART_FILE_BYTES)
        raw = item['source'].encode()
        total += len(raw)
        require(len(raw) <= ART_FILE_BYTES and total <= ART_TOTAL_BYTES,
                'film_module_art_size_invalid', 413)
        require(hashlib.sha256(raw).hexdigest() == item['sha256'], 'film_module_art_changed', 409)


def _character_inputs(binding, assets, *, engines, directed):
    # Signed into the task and catalog along with the ordinary asset hashes.
    # Only the entry ESM for each approved, standalone character is transported.
    require(type(binding) is dict and set(binding) - {'authored'} == {'sources', 'required'}
        and type(binding['required']) is bool
        and (not binding['required'] or directed and 'canvas' in engines)
        and type(binding['sources']) is dict and 1 <= len(binding['sources']) <= 8,
        'film_module_character_invalid')
    if 'authored' in binding:
        names = binding['authored']
        require(type(names) is list and len(names) == 1 and type(names[0]) is str
                and set(names) == set(binding['sources']) and binding['required']
                and re.fullmatch(r'assets/art/canvas-author-[a-f0-9]{32}/character/character\.mjs', names[0]),
                'film_module_character_invalid')
    for name, source in binding['sources'].items():
        require(type(name) is str and name.startswith('assets/art/') and name.endswith('.mjs')
            and name in assets and type(source) is str, 'film_module_character_invalid')
        _path(name, 'assets/art/')
        require(not name.startswith('assets/art/canvas-author-') or 'authored' in binding,
                'film_module_character_invalid')
        data = source.encode('utf-8')
        require(0 < len(data) <= 128 * 1024, 'film_module_character_size_invalid', 413)
        require(hashlib.sha256(data).hexdigest() == assets[name],
            'film_module_character_changed', 409)


def _target(value):
    require(type(value) is dict and set(value) == {'module_id', 'namespace'}, 'film_module_target_invalid')
    _identity(value['module_id'])
    require(type(value['namespace']) is str and _NS.fullmatch(value['namespace']), 'film_module_target_invalid')


def validate_author_film(film, film_sha256, *, explicit=False):
    """Validate a deliberate visual clock without inferring silence from gaps.

    This pure worker contract mirrors the independent project compiler's
    explicit clock. The older recording-backed context keeps its own checks.
    """
    if not explicit:
        return validate_film_context(dict(schema='video.film-context.v1', film=film,
            film_sha256=film_sha256, current_scene_index=0, predecessor=None))['film']
    require(type(film) is dict and set(film) == {'schema', 'project_id', 'joint_plan_version_id',
        'content_binding_sha256', 'title', 'script', 'understanding_goal', 'style', 'scenes', 'total_seconds'}
        and film['schema'] == FILM_CLOCK_SCHEMA, 'film_module_explicit_clock_invalid')
    checksum(film_sha256); checksum(film['content_binding_sha256'])
    require(digest(film) == film_sha256, 'film_module_film_integrity')
    for key, maximum in [('project_id', 100), ('joint_plan_version_id', 100), ('title', 300),
            ('script', 100000), ('understanding_goal', 16000), ('style', 10000)]:
        text(film[key], maximum, empty=key in {'script', 'style'})
    require(type(film['scenes']) is list and 1 <= len(film['scenes']) <= 24,
        'film_module_explicit_clock_invalid')
    previous, seen = 0, set()
    for row in film['scenes']:
        fields = {'scene_id', 'title', 'narration', 'visual_intent',
            'audio_version_id', 'audio_sha256', 'audio_seconds', 'start_seconds', 'end_seconds',
            'leading_silence_seconds', 'trailing_silence_seconds', 'clock_source'}
        require(type(row) is dict and fields <= set(row) <= fields | {'communication_objective'},
            'film_module_explicit_clock_invalid')
        if 'communication_objective' in row:
            validate_communication_objective(row['communication_objective'],
                None if row['clock_source'] == 'silent' else row['narration'])
        for key, maximum in [('scene_id', 100), ('title', 300), ('visual_intent', 16000)]:
            text(row[key], maximum)
        require(row['scene_id'] not in seen, 'film_module_explicit_clock_invalid'); seen.add(row['scene_id'])
        start, end = (number(row[key], 0, 600) for key in ('start_seconds', 'end_seconds'))
        require(abs(start * 24 - round(start * 24)) <= 1e-6
            and abs(end * 24 - round(end * 24)) <= 1e-6 and start == previous
            and start < end <= start + 60, 'film_module_explicit_clock_invalid')
        previous = end
        seconds, leading, trailing = (number(row[key], 0, 60) for key in
            ('audio_seconds', 'leading_silence_seconds', 'trailing_silence_seconds'))
        require(abs(end - start - seconds - leading - trailing) <= 1e-6,
            'film_module_explicit_clock_invalid')
        if row['clock_source'] == 'silent':
            require(row['audio_version_id'] is None and row['audio_sha256'] is None and seconds == leading == 0
                and row['narration'] == '', 'film_module_silent_interval_invalid')
        else:
            require(row['clock_source'] == 'recording' and seconds > 0, 'film_module_explicit_clock_invalid')
            text(row['audio_version_id'], 100); checksum(row['audio_sha256']); text(row['narration'], 10000)
    number(film['total_seconds'], 1 / 24, 600)
    require(film['total_seconds'] == previous, 'film_module_explicit_clock_invalid')
    return deepcopy(film)


def is_silent_task(document):
    """Use only after core validation; absence of a recording is never a flag."""
    context = document['film_context']
    return (context['schema'] in {EXPLICIT_CONTEXT_SCHEMA, STRUCTURED_CONTEXT_SCHEMA}
        and context['film']['scenes'][context['current_scene_index']]['clock_source'] == 'silent')


def validate_predecessor_appearance(reference, document):
    """Bind complete inert source to the exact already-validated predecessor."""
    fields = {'schema', 'film_sha256', 'scene_id', 'module_sha256', 'input_sha256',
        'result_sha256', 'module_id', 'namespace', 'engine', 'entry', 'files',
        'files_sha256', 'assets_sha256', 'exit_states', 'sha256'}
    require(type(reference) is dict and set(reference) == fields
        and reference['schema'] == APPEARANCE_REFERENCE_SCHEMA,
        'film_module_predecessor_appearance_invalid')
    _bounded_json(reference, MAX_PREDECESSOR_APPEARANCE_BYTES,
        'film_module_predecessor_appearance_too_large')
    context = document['film_context']; predecessor = context['predecessor']
    previous = predecessor['module']
    require(reference['sha256'] == digest({key: value for key, value in reference.items() if key != 'sha256'})
        and all(reference[key] == predecessor[key] for key in ('module_sha256', 'input_sha256', 'result_sha256'))
        and all(reference[key] == previous[key] for key in
            ('film_sha256', 'scene_id', 'module_id', 'namespace', 'engine', 'entry', 'files_sha256'))
        and canonical_bytes(reference['exit_states']) == canonical_bytes(previous['states']['exit']),
        'film_module_predecessor_appearance_binding_mismatch', 409)
    require(type(reference['assets_sha256']) is dict
        and set(reference['assets_sha256']) == set(previous['assets']),
        'film_module_predecessor_appearance_assets_changed', 409)
    for value in reference['assets_sha256'].values():
        checksum(value)
    require(all((name == 'assets/film_pose.mjs' and name not in document['assets']
        and document['constraints'].get('historical_pose_reference') is True)
        or name in document['assets'] and document['assets'][name] == value
        for name, value in reference['assets_sha256'].items()),
        'film_module_predecessor_appearance_assets_changed', 409)
    # Reuse the full source validator, including original file hashes, allowed
    # namespace/extension, aggregate byte limits and unchanged metadata identity.
    validate_module(dict(previous, files=reference['files']))
    return deepcopy(reference)


def validate_core_task(document):
    require(type(document) is dict and set(document) - {'art_direction'} == CORE_FIELDS, 'film_module_core_invalid')
    scene, bounds, context = document['scene'], document['constraints'], document['film_context']
    context_fields = {'schema', 'film', 'film_sha256', 'current_scene_index', 'predecessor'}
    structured = type(context) is dict and context.get('schema') in STRUCTURED_CONTEXT_SCHEMAS
    if structured:
        context_fields.add('predecessor_appearance')
    require(type(context) is dict and set(context) == context_fields
        and context['schema'] in {CONTEXT_SCHEMA, EXPLICIT_CONTEXT_SCHEMA, *STRUCTURED_CONTEXT_SCHEMAS},
        'film_module_context_invalid')
    film = validate_author_film(context['film'], context['film_sha256'],
        explicit=context['schema'] in {EXPLICIT_CONTEXT_SCHEMA, STRUCTURED_CONTEXT_SCHEMA})
    index = context['current_scene_index']
    require(film['total_seconds'] <= 600 and type(index) is int and 0 <= index < len(film['scenes']),
        'film_module_context_invalid')
    row, silent = film['scenes'][index], is_silent_task(document)
    require(type(scene) is dict and _SCENE_FIELDS <= set(scene) <= _SCENE_FIELDS | {'communication_objective'},
        'film_module_scene_invalid')
    if 'communication_objective' in scene:
        validate_communication_objective(scene['communication_objective'], None if silent else row['narration'])
        require('communication_objective' not in row or scene['communication_objective'] == row['communication_objective'],
            'film_module_film_scene_mismatch', 409)
    for key, maximum in [('scene_id', 100), ('title', 300), ('visual_description', 16000),
        ('narration', 10000), ('style', 10000), ('instruction', 16000)]:
        text(scene[key], maximum, empty=key in {'style', 'instruction'} or silent and key == 'narration')
    if silent:
        require(scene['narration'] == '' and scene['beats'] is None and scene['alignment'] is None
            and scene['audio_sha256'] is None, 'film_module_silent_interval_invalid')
    else:
        beats = validate_beats(scene['beats'])
        alignment = validate_clock(scene['alignment'], beats)
        checksum(scene['audio_sha256'])
        require(beats['source_text'] == scene['narration']
            and alignment['audio_sha256'] == scene['audio_sha256'], 'film_module_audio_binding_mismatch')
    if 'canvas_candidate' in bounds:
        require(bounds['canvas_candidate'] in ('draft', 'promotion') and character_study(document),
                'canvas_candidate_invalid')
    required_bounds = {'width', 'height', 'fps', 'duration_seconds', 'allowed_engines', 'runtime_identity'}
    require(type(bounds) is dict and set(bounds) - {'online_characters', 'canvas_revision', 'canvas_candidate',
        'observed_character_calls_required', 'historical_pose_reference'} == required_bounds | {'spatial_rendering'},
        'film_module_constraints_invalid')
    require(all(type(bounds[key]) is int and bounds[key] == value
        for key, value in [('width', 1280), ('height', 720), ('fps', 24)]), 'film_module_constraints_invalid')
    engines = bounds['allowed_engines']
    require(type(engines) is list and bool(engines) and all(type(engine) is str
        and engine in {'html-svg', 'canvas', 'three'} for engine in engines)
        and len(set(engines)) == len(engines), 'film_module_engines_invalid')
    if 'spatial_rendering' in bounds:
        from ..mixed_rendering_contract import validate_rendering_offer, choice_engines
        offer = validate_rendering_offer(bounds['spatial_rendering'])
        require(engines == choice_engines(offer['choices']), 'film_module_choices_engine_mismatch', 409)
    validate_runtime_identity(bounds['runtime_identity'])
    number(bounds['duration_seconds'], 1 / 24 if silent else .1, 60)
    require(bounds['duration_seconds'] == (row['end_seconds'] - row['start_seconds'] if silent
        else alignment['audio_seconds']), 'film_module_audio_binding_mismatch')
    require(row['scene_id'] == scene['scene_id'] and row['narration'] == scene['narration']
        and row['audio_sha256'] == scene['audio_sha256']
        and (silent or row['audio_seconds'] == bounds['duration_seconds']), 'film_module_film_scene_mismatch', 409)
    target = document['target']
    require(type(target) is dict and set(target) == {'module_id', 'namespace', 'transition_target'},
        'film_module_target_invalid')
    _target({key: target[key] for key in ('module_id', 'namespace')})
    transition = target['transition_target']
    if transition is not None:
        _target(transition)
        require(index > 0 and transition['module_id'] != target['module_id']
            and transition['namespace'] != target['namespace'], 'film_module_target_invalid')
    assets = document['assets']
    require(type(assets) is dict and len(assets) <= 128, 'film_module_assets_invalid')
    for name, sha in assets.items():
        _path(name, 'assets/'); checksum(sha)
    if 'historical_pose_reference' in bounds:
        previous = context['predecessor']
        require((document['base_module'] is None or type(document['base_module']) is dict)
            and (previous is None or type(previous) is dict and type(previous.get('module')) is dict),
            'film_module_resources_not_admitted', 409)
        references = (document['base_module'] or {}, (previous or {}).get('module', {}))
        require(bounds['historical_pose_reference'] is True and 'assets/film_pose.mjs' not in assets
            and all(type(module.get('assets', [])) is list for module in references)
            and any('assets/film_pose.mjs' in module.get('assets', ()) for module in references),
            'film_module_resources_not_admitted', 409)
    if 'online_characters' in bounds:
        _character_inputs(bounds['online_characters'], assets, engines=engines,
                          directed=index == 0 or 'art_direction' in document)
    if 'observed_character_calls_required' in bounds:
        require(bounds['observed_character_calls_required'] is True
            and bounds.get('online_characters', {}).get('required') is True,
            'film_module_character_invalid')
    if 'art_direction' in document:
        _art_direction(document['art_direction'], engines)
        if 'character_windows' in document['art_direction']:
            windows = document['art_direction']['character_windows']
            require(character_study(document) and type(windows) is dict and set(windows) in (
                {'motion'}, {'gait'}, {'contact'}, {'gait','contact'}), 'film_module_character_windows_invalid')
            length = round((row['end_seconds'] - row['start_seconds'])*24)
            cuts = [min(length-1, int(s['at']*length+.5)) for s in document['art_direction']['scene_plan']['shots']]
            for kind, frames in windows.items():
                require(type(frames) is list and (1 <= len(frames) <= 3 if kind == 'motion'
                        else len(frames) == (5 if kind == 'gait' else 3))
                        and all(type(n) is int and 0 <= n < length for n in frames)
                        and frames == sorted(set(frames))
                        and not any(frames[0] < cut <= frames[-1] for cut in cuts),
                        'film_module_character_windows_invalid')
        if character_study(document):
            direction = document['art_direction']
            require(index == 0 and engines == ['canvas'] and (document['base_module'] is None
                    or 'canvas_revision' in bounds or bounds.get('canvas_candidate') == 'promotion')
                    and 'online_characters' not in bounds
                    and (not direction['components'] or bounds.get('canvas_candidate') == 'promotion'
                         and set(direction['components']) == {'character'})
                    and len(direction['assets']) == 1 and direction['assets'][0]['id'] == 'character',
                    'film_module_character_study_invalid', 409)
    if 'three' in engines:
        require({'assets/three.module.min.js', 'assets/three.LICENSE.txt'} <= set(assets),
                'film_module_three_assets_required')
    predecessor = context['predecessor']
    if index == 0:
        require(predecessor is None and transition is None, 'film_module_predecessor_invalid')
    else:
        require(type(predecessor) is dict and set(predecessor) == {'module', 'module_sha256',
            'input_sha256', 'result_sha256'}, 'film_module_predecessor_invalid')
        for key in ('input_sha256', 'result_sha256', 'module_sha256'):
            checksum(predecessor[key])
        previous = _validate_metadata(predecessor['module'])
        require(previous['role'] == 'scene' and previous['scene_id'] == film['scenes'][index - 1]['scene_id']
            and previous['film_sha256'] == context['film_sha256']
            and digest(previous) == predecessor['module_sha256']
            and previous['module_id'] != target['module_id'] and previous['namespace'] != target['namespace'],
            'film_module_predecessor_invalid', 409)
        if transition is not None:
            require(previous['module_id'] != transition['module_id']
                and previous['namespace'] != transition['namespace'], 'film_module_target_invalid')
    if structured:
        if index == 0:
            require(context['predecessor_appearance'] is None,
                'film_module_predecessor_appearance_invalid')
        else:
            validate_predecessor_appearance(context['predecessor_appearance'], document)
    if document['base_module'] is not None:
        validate_module(document['base_module'], context=document, reference=True)
    if 'canvas_revision' in bounds:
        from ..canvas_revision import validate_control
        require(character_study(document) and bool(document['art_direction'].get('character_windows')),
                'canvas_revision_character_required', 409)
        validate_control(bounds['canvas_revision'], document['base_module'])
    _bounded_json(document, STRUCTURED_INPUT_MAX_BYTES if structured else INPUT_MAX_BYTES,
        'film_module_input_too_large')
    return deepcopy(document)


def validate_input(document):
    require(type(document) is dict and set(document) - {'art_direction'} == CORE_FIELDS | {'schema', 'skill_catalog'}
        and document['schema'] == INPUT_SCHEMA, 'film_module_input_invalid')
    core = validate_core_task({k: v for k, v in document.items() if k not in ('schema', 'skill_catalog')})
    catalog = validate_skill_catalog(document['skill_catalog'])
    require(catalog['task_sha256'] == digest(core)
        and catalog['allowed_engines'] == core['constraints']['allowed_engines'],
        'film_module_catalog_binding_mismatch', 409)
    _bounded_json(document, STRUCTURED_INPUT_MAX_BYTES
        if core['film_context']['schema'] in STRUCTURED_CONTEXT_SCHEMAS else INPUT_MAX_BYTES,
        'film_module_input_too_large')
    return deepcopy(document)


def _normalize_module(module):
    require(type(module) is dict and set(module) == _MODULE_FIELDS - {'files_sha256'}
        and type(module['files']) is dict, 'film_module_agent_module_invalid')
    value = deepcopy(module)
    require(all(type(raw) is str for raw in value['files'].values()), 'film_module_files_invalid')
    try:
        value['files_sha256'] = {name: hashlib.sha256(raw.encode('utf-8')).hexdigest()
                                for name, raw in value['files'].items()}
    except UnicodeError:
        raise ServiceError('film_module_files_invalid', 422) from None
    return value


def scene_draft(module, context):
    """The author may omit inherited bytes. Preview and collection mount the same exact source."""
    control = context['constraints'].get('canvas_revision')
    if control:
        from ..canvas_revision import merge_sources
        require(type(module) is dict and type(module.get('files')) is dict, 'film_module_files_invalid')
        module = dict(module, files=merge_sources(control, context['base_module'], module['files']))
    pinned = context.get('art_direction', {}).get('components', {})
    if pinned:
        require(type(module) is dict and type(module.get('files')) is dict, 'film_module_files_invalid')
        paths = art_paths(context)
        files = {paths[key]: value['source'] for key, value in pinned.items()}
        module = dict(module, files={**files, **module['files']})
    checked = validate_module(_normalize_module(module), context=context)
    if control:
        from ..canvas_revision import validate_change
        validate_change(control, context['base_module'], checked, final=False)
    return checked


def _boundary_from_raw(raw, context, module):
    index = context['film_context']['current_scene_index']
    if index == 0:
        require(raw is None, 'film_module_first_boundary_invalid')
        return None
    require(type(raw) is dict and set(raw) == {'intent', 'objects', 'transition'},
            'film_module_boundary_invalid')
    text(raw['intent'], 8000)
    previous = context['film_context']['predecessor']['module']
    shared = set(previous['states']['exit']) & set(module['states']['entry'])
    require(type(raw['objects']) is list and len(raw['objects']) <= 32, 'film_module_boundary_invalid')
    seen, objects = set(), []
    for row in raw['objects']:
        require(type(row) is dict and set(row) == {'object_id', 'mode'}
            and type(row['object_id']) is str and row['object_id'] in shared and row['object_id'] not in seen
            and type(row['mode']) is str and row['mode'] in {'retain', 'transform'}, 'film_module_boundary_invalid')
        oid = row['object_id']; seen.add(oid)
        outgoing, incoming = digest(previous['states']['exit'][oid]), digest(module['states']['entry'][oid])
        require(row['mode'] != 'retain' or outgoing == incoming, 'film_module_retained_state_changed')
        require(row['mode'] != 'transform' or raw['transition'] is not None,
                'film_module_transform_requires_transition')
        objects.append(dict(object_id=oid, mode=row['mode'], outgoing_state_sha256=outgoing,
                            incoming_state_sha256=incoming))
    require(seen == shared, 'film_module_shared_states_incomplete')
    film = context['film_context']['film']; left, right = film['scenes'][index - 1:index + 1]
    at = round(right['start_seconds'] * 24)
    transition, transition_module = None, None
    if raw['transition'] is not None:
        item = raw['transition']
        require(type(item) is dict and set(item) == {'module', 'start_frame', 'end_frame'},
                'film_module_transition_invalid')
        transition_module = validate_module(item['module'], context=context, role='transition')
        start, end = item['start_frame'], item['end_frame']
        require(type(start) is int and type(end) is int
            and round(left['start_seconds'] * 24) <= start <= at < end <= round(right['end_seconds'] * 24)
            and 0 < end - start <= 48, 'film_module_transition_clock_invalid')
        require(transition_module['states']['entry'] == {oid: previous['states']['exit'][oid] for oid in shared}
            and transition_module['states']['exit'] == {oid: module['states']['entry'][oid] for oid in shared},
            'film_module_transition_states_invalid')
        transition = dict(module_id=transition_module['module_id'],
            module_sha256=module_identity(transition_module), start_frame=start, end_frame=end)
    boundary = dict(schema=BOUNDARY_SCHEMA, from_scene_id=left['scene_id'], to_scene_id=right['scene_id'],
        from_module_sha256=context['film_context']['predecessor']['module_sha256'],
        to_module_sha256=module_identity(module), at_frame=at, objects=objects, transition=transition)
    return dict(intent=raw['intent'], boundary=boundary, transition_module=transition_module)


def normalize_agent_result(document, input_document, *, tool_evidence_sha256):
    """Add host-calculated hashes and boundaries; never rewrite source/lifecycle."""
    context = validate_input(input_document)
    require(type(document) is dict and set(document) == RAW_RESULT_FIELDS,
            'film_module_agent_output_invalid')
    value = deepcopy(document)
    value['module'] = scene_draft(value['module'], context)
    raw_boundary = value['incoming_boundary']
    if type(raw_boundary) is dict and type(raw_boundary.get('transition')) is dict:
        item = raw_boundary['transition']
        require('module' in item, 'film_module_transition_invalid')
        item['module'] = _normalize_module(item['module'])
    value['incoming_boundary'] = _boundary_from_raw(raw_boundary, context, value['module'])
    value['skill_tool_evidence_sha256'] = tool_evidence_sha256
    return value


def validate_result(document, input_sha256, input_document, *, read_package_sha256s, tool_evidence_sha256):
    context = validate_input(input_document)
    checksum(input_sha256); checksum(tool_evidence_sha256)
    require(type(document) is dict and set(document) == RAW_RESULT_FIELDS | {'skill_tool_evidence_sha256'}
        and document['schema'] == RESULT_SCHEMA and document['input_sha256'] == input_sha256
        and digest(context) == input_sha256 and document['skill_tool_evidence_sha256'] == tool_evidence_sha256,
        'film_module_result_binding_mismatch', 409)
    module = validate_module(document['module'], context=context)
    from ..mixed_rendering_contract import validate_rendering_selection
    validate_rendering_selection(document['rendering_selection'],
        context['constraints']['spatial_rendering'], module)
    strategy = document['strategy']
    require(type(strategy) is dict and set(strategy) == {'description', 'tradeoffs'}, 'film_module_strategy_invalid')
    for value in strategy.values():
        text(value, 8000)
    incoming = document['incoming_boundary']
    if context['film_context']['current_scene_index'] == 0:
        require(incoming is None, 'film_module_first_boundary_invalid')
    else:
        require(type(incoming) is dict and set(incoming) == {'intent', 'boundary', 'transition_module'},
                'film_module_boundary_invalid')
        boundary = incoming['boundary']
        require(type(boundary) is dict and set(boundary) == {'schema', 'from_scene_id', 'to_scene_id',
            'from_module_sha256', 'to_module_sha256', 'at_frame', 'objects', 'transition'}
            and type(boundary['objects']) is list, 'film_module_boundary_invalid')
        objects = boundary['objects']
        require(all(type(row) is dict and set(row) == {'object_id', 'mode',
            'outgoing_state_sha256', 'incoming_state_sha256'} for row in objects), 'film_module_boundary_invalid')
        raw = dict(intent=incoming['intent'], objects=[{key: row[key] for key in ('object_id', 'mode')}
            for row in objects], transition=None)
        if boundary['transition'] is not None:
            transition = boundary['transition']
            require(type(transition) is dict and set(transition) == {'module_id', 'module_sha256',
                'start_frame', 'end_frame'}, 'film_module_transition_invalid')
            raw['transition'] = dict(module=incoming['transition_module'], start_frame=transition['start_frame'],
                                     end_frame=transition['end_frame'])
            require(type(incoming['transition_module']) is dict
                and incoming['transition_module'].get('engine') == module['engine'],
                'film_module_transition_selected_engine_mismatch', 409)
        expected = _boundary_from_raw(raw, context, module)
        require(incoming == expected, 'film_module_boundary_binding_mismatch', 409)
    files = dict(module['files'])
    if incoming is not None and incoming['transition_module'] is not None:
        files.update(incoming['transition_module']['files'])
    validate_skill_decisions(document['skill_decisions'], context['skill_catalog'], {'files': files},
                             read_package_sha256s)
    _bounded_json(document, OUTPUT_MAX_BYTES, 'film_module_output_too_large')
    return deepcopy(document)
