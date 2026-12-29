"""Both resource planners must bind generated pictures to the host's actual shot offer."""
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.engines import StopEvidence
from agent_service.profiles import implementation
from agent_service.profiles import video_resource_plan, video_resource_plan_mixed
from agent_service.profiles import video_resource_plan_contract as plain
from agent_service.profiles import video_resource_plan_mixed_contract as mixed
from test_joint_plan_profile import document, result
from test_mixed_rendering_contracts import plan


SHOT = dict(scene_segment_id='s1', segment_id='original', shot_id='shot-a')


def context(contract=plain, *, max_jobs=3):
    if contract is mixed:
        source, joint = plan()
    else:
        source = document()
        joint = result(source)
    rows = [
        dict(id='manim', kind='animation', revision='manim-1', admitted=True, capabilities=['manim'],
             description='Cairo', limits={}),
        dict(id='generated-image', kind='image', revision='image-1', admitted=True,
             capabilities=['static-png', 'reference-edit'], description='A picture',
             limits=dict(max_jobs=max_jobs, shots=[deepcopy(SHOT), dict(SHOT, shot_id='shot-b')]))]
    return dict(schema_version=contract.INPUT_SCHEMA, joint_input=source, joint_input_sha256=digest(source),
                joint_result=joint, joint_result_sha256=digest(joint), producer_catalog=rows,
                producer_catalog_sha256=digest(rows))


def picture(key='base', parent=None):
    return dict(id=key, kind='image', producer='generated-image',
        inputs=dict(prompt='Close view of a drop', **(dict(reference_node_id=parent) if parent else {})),
        dependencies=[parent] if parent else [], objective='A drop of water',
        required_capabilities=['static-png'], key_effects=[], local_timing={},
        placement=dict(placements=[dict(SHOT, placement_id='place-' + key, fit='cover')]))


def animation(key='motion', *, frames=24, segment='s1'):
    return dict(id=key, kind='animation', producer='manim',
        inputs=dict(resource_authoring=dict(kind='manim', width=320, height=180,
            frame_count=frames, global_start_frame=0, seed=1)), dependencies=[], objective='Wave geometry',
        required_capabilities=['manim'], key_effects=[], local_timing=dict(fps=24, frame_count=frames),
        placement=dict(segment_id=segment, start_frame=0))


def output(source, nodes, contract=plain, *, attempts=5):
    return dict(schema_version=contract.RESULT_SCHEMA, input_sha256=digest(source),
        resource_plan=dict(nodes=nodes, budget=dict(max_attempts=attempts, max_attempts_per_node=2)),
        reason='Illustrate droplets', warnings=[])


@pytest.mark.parametrize('contract,profile', [(plain, video_resource_plan), (mixed, video_resource_plan_mixed)])
def test_real_planner_collects_mixed_graph_and_preserves_frozen_inputs(tmp_path, contract, profile):
    source = context(contract)
    first = picture()
    first['placement']['placements'].append(dict(SHOT, shot_id='shot-b', placement_id='reuse', fit='contain'))
    value = output(source, [first, picture('edited', 'base'), animation()], contract)
    task = dict(input_sha256=digest(source))
    handler = implementation(profile.PROFILE)
    prompt = handler.build_prompt(task)
    assert 'generated-image' in prompt and 'limits.shots' in prompt and 'reference_node_id' in prompt
    (tmp_path / 'inputs').mkdir()
    frozen = canonical_bytes(source)
    (tmp_path / 'inputs' / profile.INPUT_NAME).write_bytes(frozen)
    (tmp_path / 'output.json').write_bytes(canonical_bytes(value))
    identity = str(uuid4())
    envelope = SimpleNamespace(profile=profile.PROFILE, profile_revision='1', attempt_id=identity,
        task=task, inputs=[InlineFile.from_bytes(profile.INPUT_NAME, frozen)],
        checkpoint_inputs=[], checkpoint_ref=None)
    proof = StopEvidence(execution_id=identity, all_writers_stopped=True, resource_ids=('fixture-only',))
    artifact, = handler.collect_output(tmp_path, envelope, proof)
    assert json.loads(artifact.content()) == value and frozen == canonical_bytes(source)


@pytest.mark.parametrize('contract', [plain, mixed])
def test_postprocess_requires_offered_capabilities_and_reserves_no_extra_node(contract):
    source, node = context(contract), picture()
    steps = ['cutout', 'upscale', 'depth']
    node['inputs'].update(width=768, height=768, postprocess=steps)
    node['required_capabilities'].extend(steps)
    with pytest.raises(ServiceError, match='unavailable_capability'):
        contract.validate_result(output(source, [node], contract), digest(source), source)
    source['producer_catalog'][-1]['capabilities'].extend(steps)
    source['producer_catalog_sha256'] = digest(source['producer_catalog'])
    value = output(source, [node], contract)
    assert contract.validate_result(value, digest(source), source) == value
    node['required_capabilities'].pop()
    with pytest.raises(ServiceError, match='postprocess_invalid'):
        contract.validate_result(value, digest(source), source)


@pytest.mark.parametrize('operations', [
    [], ['depth', 'depth'], ['upscale', 'cutout'], ['custom'], 'cutout', [['depth']], None, 1,
])
def test_invalid_postprocess_list_rejected(operations):
    source, node = context(), picture()
    source['producer_catalog'][-1]['capabilities'].extend(['cutout', 'upscale', 'depth'])
    source['producer_catalog_sha256'] = digest(source['producer_catalog'])
    node['inputs']['postprocess'] = operations
    with pytest.raises(ServiceError, match='postprocess_invalid'):
        plain.validate_result(output(source, [node]), digest(source), source)


@pytest.mark.parametrize('side', ['width', 'height'])
def test_only_processed_sources_are_limited_to_768_pixels_per_side(side):
    source, node = context(), picture()
    source['producer_catalog'][-1]['capabilities'].append('depth')
    source['producer_catalog_sha256'] = digest(source['producer_catalog'])
    node['inputs'][side] = 800
    value = output(source, [node])
    assert plain.validate_result(value, digest(source), source) == value
    node['inputs']['postprocess'] = ['depth']
    node['required_capabilities'].append('depth')
    with pytest.raises(ServiceError, match='image_limit'):
        plain.validate_result(value, digest(source), source)


@pytest.mark.parametrize('contract', [plain, mixed])
def test_empty_and_manim_only_plans_stay_supported_without_picture_capability(contract):
    source = context(contract)
    source['producer_catalog'].pop()
    source['producer_catalog_sha256'] = digest(source['producer_catalog'])
    for nodes in ([], [animation()]):
        value = output(source, nodes, contract)
        assert contract.validate_result(value, digest(source), source) == value
    with pytest.raises(ServiceError, match='unoffered'):
        contract.validate_result(output(source, [picture()], contract), digest(source), source)


@pytest.mark.parametrize('change', [
    lambda row: row['limits'].update(shots=[]),
    lambda row: row['limits'].update(shots=[dict(SHOT, scene_segment_id='other')]),
    lambda row: row['limits'].update(shots=[SHOT, SHOT]),
    lambda row: row['limits'].update(max_jobs=0),
    lambda row: row['limits'].update(max_jobs=17),
    lambda row: row['limits'].update(max_jobs=True),
    lambda row: row['limits'].update(max_jobs=16.0),
    lambda row: row.update(capabilities=['reference-edit']),
    lambda row: row.update(kind='animation'),
])
def test_invalid_image_offers_rejected_even_with_recomputed_digest(change):
    source = context()
    change(source['producer_catalog'][-1])
    source['producer_catalog_sha256'] = digest(source['producer_catalog'])
    with pytest.raises(ServiceError):
        plain.validate_input(source)


@pytest.mark.parametrize('contract', [plain, mixed])
@pytest.mark.parametrize('limit', [1, 3, 4, 16])
def test_offer_controls_image_count_independently_of_manim(contract, limit):
    source = context(contract, max_jobs=limit)
    nodes = [animation(), *(picture(str(i)) for i in range(limit))]
    value = output(source, nodes, contract, attempts=len(nodes) + 1)
    assert contract.validate_result(value, digest(source), source) == value
    value['resource_plan']['nodes'].append(picture('extra'))
    with pytest.raises(ServiceError, match='image_budget_exceeded'):
        contract.validate_result(value, digest(source), source)


@pytest.mark.parametrize('contract', [plain, mixed])
def test_legacy_budget_shares_32_attempts_with_animation_and_repairs(contract):
    source = context(contract, max_jobs=16)
    images = [picture(str(i)) for i in range(16)]
    animations = [animation(f'motion-{i}', frames=1, segment='s2' if contract is mixed else 's1')
                  for i in range(16)]
    for nodes in (images, [*images, *animations]):
        value = output(source, nodes, contract, attempts=32)
        assert contract.validate_result(value, digest(source), source) == value
        value['resource_plan']['budget']['max_attempts'] = 33
        with pytest.raises(ServiceError):
            contract.validate_result(value, digest(source), source)
    value['resource_plan']['budget']['max_attempts'] = 31
    with pytest.raises(ServiceError, match='budget_insufficient'):
        contract.validate_result(value, digest(source), source)
    excessive = output(source, [*images, *animations, picture('extra')], contract, attempts=32)
    with pytest.raises(ServiceError):
        contract.validate_result(excessive, digest(source), source)


@pytest.mark.parametrize('contract', [plain, mixed])
@pytest.mark.parametrize('count,manim_attempts,per_node', [(1, 1, 1), (16, 1, 1), (16, 32, 32)])
def test_reserved_image_attempts_preserve_original_animation_limits(contract, count, manim_attempts, per_node):
    source = context(contract, max_jobs=16)
    nodes = [animation(), *(picture(str(i)) for i in range(count))]
    value = output(source, nodes, contract, attempts=manim_attempts + count * 2)
    value['resource_plan']['budget'].update(max_attempts_per_node=per_node, max_image_attempts_per_node=2)
    assert contract.validate_result(value, digest(source), source) == value


@pytest.mark.parametrize('contract', [plain, mixed])
@pytest.mark.parametrize('pictures,animations,total,per_node,per_image', [
    (0, 1, 2, 1, 2),       # Manim only
    (1, 0, 2, 1, 2),       # images only
    (1, 2, 3, 1, 2),       # not enough for each animation after reserving images
    (1, 1, 3, 2, 2),       # per-node ceiling exceeds the remaining budget
    (1, 1, 35, 2, 2),      # animation portion above 32
    (16, 1, 65, 2, 2),     # combined portion above 64
    (1, 1, 3, 1, 1),
    (1, 1, 3, 1, 3),
    (1, 1, 3, 1, 2.0),
    (1, 1, 3, 1, True),
])
def test_reject_invalid_reserved_image_budget(contract, pictures, animations, total, per_node, per_image):
    source = context(contract, max_jobs=16)
    nodes = [animation(f'motion-{i}') for i in range(animations)]
    nodes.extend(picture(str(i)) for i in range(pictures))
    value = output(source, nodes, contract, attempts=total)
    value['resource_plan']['budget'].update(max_attempts_per_node=per_node, max_image_attempts_per_node=per_image)
    with pytest.raises(ServiceError):
        contract.validate_result(value, digest(source), source)


@pytest.mark.parametrize('contract', [plain, mixed])
def test_image_headroom_cannot_be_spent_on_more_manim_nodes(contract):
    source = context(contract, max_jobs=16)
    animations = [animation(f'motion-{i}', frames=1) for i in range(17)]
    for nodes in (animations, [picture(), *animations]):
        with pytest.raises(ServiceError, match='non_image_budget_exceeded'):
            contract.validate_result(output(source, nodes, contract, attempts=32), digest(source), source)


def test_image_headroom_preserves_manim_aggregate_and_scene_limits():
    source = context(mixed, max_jobs=16)
    nodes = [picture(), animation('a', frames=48), animation('b', frames=48, segment='s2')]
    value = output(source, nodes, mixed)
    assert mixed.validate_result(value, digest(source), source) == value
    nodes[-1] = animation('b', frames=49, segment='s2')
    with pytest.raises(ServiceError, match='aggregate_budget_exceeded'):
        mixed.validate_result(value, digest(source), source)
    nodes[-1] = animation('b', frames=9)
    with pytest.raises(ServiceError, match='scene_asset_budget_exceeded'):
        mixed.validate_result(value, digest(source), source)


@pytest.mark.parametrize('bad', [
    dict(path='/tmp/data'), dict(url='https://bad.invalid'), dict(reference_sha256='0' * 64),
    dict(image_base64='AA=='), dict(request_id='custom'), dict(reference_node_id='external'),
    dict(width=True), dict(height=1350), dict(width=257), dict(width=1344, height=1344),
    dict(seed=2 ** 31), dict(steps=41), dict(prompt=' '), dict(prompt='x' * 1001),
])
def test_invalid_image_request_is_not_a_media_instruction(bad):
    source, node = context(), picture()
    node['inputs'].update(bad)
    with pytest.raises(ServiceError):
        plain.validate_result(output(source, [node]), digest(source), source)


@pytest.mark.parametrize('bad', [
    dict(shot_id='foreign'), dict(segment_id='foreign'), dict(scene_segment_id='foreign'),
    dict(scene_id='preselected'), dict(fit='stretch'), dict(start_frame=0), dict(frame_count=24),
    dict(placement_id='../foreign'),
])
def test_planner_cannot_invent_shots_scene_ids_or_frame_times(bad):
    source, node = context(), picture()
    node['placement']['placements'][0].update(bad)
    with pytest.raises(ServiceError):
        plain.validate_result(output(source, [node]), digest(source), source)


@pytest.mark.parametrize('nodes', [
    [picture('p', 'motion'), animation()],
    [picture('p'), dict(animation(), dependencies=['p'])],
    [picture('p', 'q'), picture('q', 'p')],
    [picture('p', 'missing')],
    [picture('p'), dict(picture('q'), dependencies=['p'])],
    [picture('p'), dict(picture('q'), placement=picture('p')['placement'])],
    [picture(str(i)) for i in range(4)],
    [dict(picture(), required_capabilities=[])],
    [dict(picture(), local_timing=dict(fps=24))],
    [dict(picture(), objective='x' * 501)],
    [dict(picture(), placement=dict(placements=[
        dict(SHOT, placement_id='place-' + str(i), fit='cover') for i in range(17)]))],
])
def test_rejects_external_or_cyclic_dependencies_and_excess_usage(nodes):
    source = context()
    with pytest.raises(ServiceError):
        plain.validate_result(output(source, nodes), digest(source), source)
