"""Independent resource planning preserves the frozen joint-plan-v1 artifact."""
from copy import deepcopy
import re

from ..contracts import ServiceError, canonical_bytes, digest
from . import video_python2d_contract as python2d
from .video_joint_plan_contract import validate_joint_plan_input, validate_joint_plan_result


INPUT_SCHEMA = 'video-resource-plan-input.v1'
RESULT_SCHEMA = 'video-resource-plan-result.v1'
INPUT_MAX_BYTES = 3 * 1024 * 1024
OUTPUT_MAX_BYTES = 256 * 1024
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z')
_SHA = re.compile(r'[0-9a-f]{64}\Z')
NODE_FIELDS = frozenset({'id', 'kind', 'producer', 'inputs', 'dependencies', 'objective',
    'required_capabilities', 'key_effects', 'local_timing', 'placement'})
IMAGE = 'generated-image'
_MAX_IMAGE_NODES = 16
_MAX_NON_IMAGE_NODES = 16
_MAX_ATTEMPTS = 32
_IMAGE_ATTEMPTS = 2
_SHOT_KEYS = ('scene_segment_id', 'segment_id', 'shot_id')
IMAGE_POSTPROCESS = ('cutout', 'upscale', 'depth')
_IMAGE_OPTIONS = {'prompt', 'width', 'height', 'seed', 'steps', 'reference_node_id', 'postprocess'}


def require(value, code='resource_planning_contract_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def text(value, maximum=16000):
    require(type(value) is str and value.strip() and len(value) <= maximum
        and not any(ord(c) < 32 and c not in '\r\n\t' or 0xD800 <= ord(c) <= 0xDFFF for c in value))
    return value


def labels(value):
    require(type(value) is list and len(value) <= 64
        and all(type(item) is str and _ID.fullmatch(item) for item in value)
        and len(value) == len(set(value)))
    return value


def checksum(value):
    require(type(value) is str and _SHA.fullmatch(value))
    return value


def _shot(row):
    require(all(type(row[key]) is str and _ID.fullmatch(row[key]) for key in _SHOT_KEYS),
            'resource_planning_image_shot_invalid')
    return tuple(row[key] for key in _SHOT_KEYS)


def _image_offer(row):
    limits = row['limits']
    require(row['kind'] == 'image' and 'static-png' in row['capabilities']
            and set(limits) == {'max_jobs', 'shots'} and type(limits['max_jobs']) is int
            and 1 <= limits['max_jobs'] <= _MAX_IMAGE_NODES and type(limits['shots']) is list and limits['shots'],
            'resource_planning_image_offer_invalid')
    shots = set()
    for shot in limits['shots']:
        require(type(shot) is dict and set(shot) == set(_SHOT_KEYS), 'resource_planning_image_shot_invalid')
        key = _shot(shot)
        require(key not in shots, 'resource_planning_image_shot_invalid')
        shots.add(key)


def catalogue(value):
    require(type(value) is list and len(value) <= 16)
    seen = set()
    for row in value:
        require(type(row) is dict and set(row) == {'id', 'kind', 'revision', 'admitted', 'capabilities', 'description', 'limits'})
        require(all(type(row[key]) is str and _ID.fullmatch(row[key]) for key in ('id', 'kind', 'revision'))
            and row['id'] not in seen and row['admitted'] is True)
        seen.add(row['id'])
        labels(row['capabilities'])
        text(row['description'], 4000)
        require(type(row['limits']) is dict)
        if row['id'] == IMAGE:
            _image_offer(row)
        elif row['id'] == python2d.PRODUCER:
            python2d.validate_offer(row)
    require(len(canonical_bytes(value)) <= 128 * 1024, 'resource_planning_catalog_too_large', 413)
    return deepcopy(value)


def _validate_input(document, schema, validate_joint_input, validate_joint_result):
    require(type(document) is dict and set(document) == {'schema_version', 'joint_input', 'joint_input_sha256',
        'joint_result', 'joint_result_sha256', 'producer_catalog', 'producer_catalog_sha256'})
    require(document['schema_version'] == schema)
    validate_joint_input(document['joint_input'])
    require(checksum(document['joint_input_sha256']) == digest(document['joint_input']), 'resource_planning_joint_input_changed', 409)
    validate_joint_result(document['joint_result'], document['joint_input_sha256'], document['joint_input'])
    require(checksum(document['joint_result_sha256']) == digest(document['joint_result']), 'resource_planning_joint_result_changed', 409)
    catalogue(document['producer_catalog'])
    segments = {row['segment_id'] for row in document['joint_result']['scenes']}
    for row in document['producer_catalog']:
        if row['id'] == IMAGE:
            require(all(shot['scene_segment_id'] in segments for shot in row['limits']['shots']),
                    'resource_planning_image_shot_invalid')
    require(checksum(document['producer_catalog_sha256']) == digest(document['producer_catalog']),
        'resource_planning_producers_changed', 409)
    require(len(canonical_bytes(document)) <= INPUT_MAX_BYTES, 'resource_planning_input_too_large', 413)
    return deepcopy(document)


def validate_input(document):
    return _validate_input(document, INPUT_SCHEMA, validate_joint_plan_input, validate_joint_plan_result)


def _image_node(node, producer, placements, uses):
    """Plan by authoritative shot identity. Only the host can supply final frame times."""
    inputs = node['inputs']
    require(set(inputs) <= _IMAGE_OPTIONS and node['local_timing'] == {}
            and 'static-png' in node['required_capabilities'], 'resource_planning_image_options_invalid')
    text(node['objective'], 500)
    text(inputs.get('prompt'), 1000)
    width, height = inputs.get('width', 512), inputs.get('height', 512)
    steps, seed = inputs.get('steps', 25), inputs.get('seed', 42)
    operations = inputs.get('postprocess', [])
    if 'postprocess' in inputs:
        require(type(operations) is list and operations
                and operations == [op for op in IMAGE_POSTPROCESS if op in operations],
                'resource_planning_image_postprocess_invalid')
    require(set(operations) == set(node['required_capabilities']).intersection(IMAGE_POSTPROCESS),
            'resource_planning_image_postprocess_invalid')
    max_side = 768 if operations else 1344
    require(all(type(side) is int and 256 <= side <= max_side and side % 32 == 0 for side in (width, height))
            and width * height <= 1048576 and type(steps) is int and 1 <= steps <= 40
            and type(seed) is int and 0 <= seed < 2 ** 31, 'resource_planning_image_limit')
    if 'reference_node_id' in inputs:
        require('reference-edit' in producer['capabilities']
                and node['dependencies'] == [inputs['reference_node_id']], 'resource_planning_image_reference_invalid')
    else:
        require(not node['dependencies'], 'resource_planning_image_reference_invalid')
    target = node['placement']
    require(type(target) is dict and set(target) == {'placements'}
            and type(target['placements']) is list and target['placements'], 'resource_planning_placement_invalid')
    shots = {_shot(row) for row in producer['limits']['shots']}
    for row in target['placements']:
        require(type(row) is dict and set(row) == {*_SHOT_KEYS, 'placement_id', 'fit'}
                and type(row['placement_id']) is str and _ID.fullmatch(row['placement_id'])
                and row['placement_id'] not in placements and row['fit'] in ('cover', 'contain')
                and _shot(row) in shots, 'resource_planning_placement_invalid')
        placements.add(row['placement_id'])
        segment = row['scene_segment_id']
        uses[segment] = uses.get(segment, 0) + 1
        require(uses[segment] <= 16, 'resource_planning_scene_asset_budget_exceeded')


def validate_result(result, input_sha256, input_document):
    return _validate_result(result, input_sha256, validate_input(input_document), RESULT_SCHEMA)


def _validate_result(result, input_sha256, context, schema):
    require(type(result) is dict and set(result) == {'schema_version', 'input_sha256', 'resource_plan', 'reason', 'warnings'}
        and result['schema_version'] == schema and checksum(input_sha256) == digest(context)
        and result['input_sha256'] == input_sha256, 'resource_planning_input_binding_mismatch', 409)
    text(result['reason'], 8000)
    require(type(result['warnings']) is list and len(result['warnings']) <= 16)
    for warning in result['warnings']:
        text(warning, 2000)
    plan = result['resource_plan']
    require(type(plan) is dict and set(plan) == {'nodes', 'budget'})
    budget = plan['budget']
    fields = {'max_attempts', 'max_attempts_per_node'}
    require(type(budget) is dict and set(budget) in (fields, fields | {'max_image_attempts_per_node'})
            and all(type(value) is int and value > 0 for value in budget.values()))
    separate = 'max_image_attempts_per_node' in budget
    if separate:
        require(budget['max_image_attempts_per_node'] == _IMAGE_ATTEMPTS,
                'resource_planning_image_budget_invalid')
    ceiling = _MAX_ATTEMPTS + (_MAX_IMAGE_NODES * _IMAGE_ATTEMPTS if separate else 0)
    require(budget['max_attempts_per_node'] <= budget['max_attempts'] <= ceiling)
    nodes = plan['nodes']
    # Image nodes have their own quota, independent of the original animation count.
    require(type(nodes) is list and len(nodes) <= _MAX_NON_IMAGE_NODES + _MAX_IMAGE_NODES)
    require(len(nodes) <= budget['max_attempts'], 'resource_planning_budget_insufficient')
    offered = {row['id']: row for row in context['producer_catalog']}
    segments = {row['segment_id'] for row in context['joint_result']['scenes']}
    seen, dependencies = set(), {}
    images, placements, uses, animations = set(), set(), {}, []
    for node in nodes:
        require(type(node) is dict and set(node) == NODE_FIELDS)
        identity = node['id']
        require(type(identity) is str and _ID.fullmatch(identity) and not identity.startswith('audio_')
            and identity not in seen, 'resource_planning_node_invalid')
        seen.add(identity)
        require(type(node['producer']) is str and node['producer'] in offered, 'resource_planning_unoffered_producer')
        producer = offered[node['producer']]
        require(node['kind'] == producer['kind'], 'resource_planning_producer_kind_mismatch')
        require(set(labels(node['required_capabilities'])) <= set(producer['capabilities']),
            'resource_planning_unavailable_capability')
        labels(node['key_effects'])
        text(node['objective'])
        dependencies[identity] = labels(node['dependencies'])
        require(type(node['inputs']) is dict and type(node['local_timing']) is dict)
        if producer['id'] == IMAGE:
            images.add(identity)
            require(len(images) <= producer['limits']['max_jobs'], 'resource_planning_image_budget_exceeded')
            _image_node(node, producer, placements, uses)
            continue
        animations.append(node)
        require(len(animations) <= _MAX_NON_IMAGE_NODES, 'resource_planning_non_image_budget_exceeded')
        placement = node['placement']
        require(type(placement) is dict and set(placement) == {'segment_id', 'start_frame'}
            and type(placement['segment_id']) is str and placement['segment_id'] in segments and type(placement['start_frame']) is int
            and 0 <= placement['start_frame'] < 1440, 'resource_planning_placement_invalid')
        if producer['id'] == python2d.PRODUCER:
            python2d.validate_node(node, producer)
            continue
        require(producer['id'] == 'manim', 'resource_planning_producer_contract_unimplemented')
        require(set(node['inputs']) <= {'resource_authoring', 'guidance'}
            and 'resource_authoring' in node['inputs'], 'resource_planning_manim_options_invalid')
        options = node['inputs']['resource_authoring']
        require(type(options) is dict and set(options) == {'kind', 'width', 'height', 'frame_count', 'global_start_frame', 'seed'}
            and options['kind'] == 'manim' and type(options['global_start_frame']) is int and options['global_start_frame'] == 0,
            'resource_planning_local_clock_required')
        limits = producer['limits']
        for key, low, high in (('width', 320, 640), ('height', 180, 360), ('frame_count', 1, 60)):
            limit = limits.get('max_frames' if key == 'frame_count' else 'max_' + key, high)
            require(type(limit) is int and type(options[key]) is int and low <= options[key] <= min(high, limit),
                'resource_planning_resource_limit')
        require(type(options['seed']) is int and 0 <= options['seed'] <= 2 ** 32 - 1)
        require(node['local_timing'] == dict(fps=24, frame_count=options['frame_count']),
            'resource_planning_local_timing_invalid')
        if 'guidance' in node['inputs']:
            text(node['inputs']['guidance'])
    if separate:
        # Only a mixed plan can reserve a render and one correction per image.
        remaining = budget['max_attempts'] - len(images) * _IMAGE_ATTEMPTS
        require(images and animations and len(animations) <= remaining <= _MAX_ATTEMPTS
                and budget['max_attempts_per_node'] <= remaining, 'resource_planning_image_budget_invalid')
    visited, visiting = set(), set()
    def visit(identity):
        require(identity in dependencies, 'resource_planning_dependency_missing')
        require(identity not in visiting, 'resource_planning_dependency_cycle')
        if identity in visited:
            return
        visiting.add(identity)
        for dependency in dependencies[identity]:
            require((identity in images) == (dependency in images), 'resource_planning_image_reference_invalid')
            visit(dependency)
        visiting.remove(identity)
        visited.add(identity)
    for identity in dependencies:
        visit(identity)
    require(sum(int(node['local_timing']['frame_count']) for node in animations) <= 96,
        'resource_planning_aggregate_budget_exceeded')
    for segment in segments:
        selected = [node for node in animations if node['placement']['segment_id'] == segment]
        manim = [row['inputs']['resource_authoring']['frame_count'] for row in selected if row['producer'] == 'manim']
        frames = [row['local_timing']['frame_count'] for row in selected if row['producer'] == python2d.PRODUCER]
        slots = sum(n + 1 for n in manim) + (2 if manim else 0)
        slots += sum((n + python2d.FRAME_CHUNK - 1) // python2d.FRAME_CHUNK + 1 for n in frames) + bool(frames)
        require(slots <= 60, 'resource_planning_scene_asset_budget_exceeded')
    require(len(canonical_bytes(result)) <= OUTPUT_MAX_BYTES, 'resource_planning_output_too_large', 413)
    return deepcopy(result)
