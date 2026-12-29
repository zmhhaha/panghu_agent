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


def context(contract=plain):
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
             limits=dict(max_jobs=3, shots=[deepcopy(SHOT), dict(SHOT, shot_id='shot-b')]))]
    return dict(schema_version=contract.INPUT_SCHEMA, joint_input=source, joint_input_sha256=digest(source),
                joint_result=joint, joint_result_sha256=digest(joint), producer_catalog=rows,
                producer_catalog_sha256=digest(rows))


def picture(key='base', parent=None):
    return dict(id=key, kind='image', producer='generated-image',
        inputs=dict(prompt='Close view of a drop', **(dict(reference_node_id=parent) if parent else {})),
        dependencies=[parent] if parent else [], objective='A drop of water',
        required_capabilities=['static-png'], key_effects=[], local_timing={},
        placement=dict(placements=[dict(SHOT, placement_id='place-' + key, fit='cover')]))


def animation():
    return dict(id='motion', kind='animation', producer='manim',
        inputs=dict(resource_authoring=dict(kind='manim', width=320, height=180,
            frame_count=24, global_start_frame=0, seed=1)), dependencies=[], objective='Wave geometry',
        required_capabilities=['manim'], key_effects=[], local_timing=dict(fps=24, frame_count=24),
        placement=dict(segment_id='s1', start_frame=0))


def output(source, nodes, contract=plain):
    return dict(schema_version=contract.RESULT_SCHEMA, input_sha256=digest(source),
        resource_plan=dict(nodes=nodes, budget=dict(max_attempts=5, max_attempts_per_node=2)),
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
    lambda row: row['limits'].update(max_jobs=4),
    lambda row: row.update(capabilities=['reference-edit']),
    lambda row: row.update(kind='animation'),
])
def test_invalid_image_offers_rejected_even_with_recomputed_digest(change):
    source = context()
    change(source['producer_catalog'][-1])
    source['producer_catalog_sha256'] = digest(source['producer_catalog'])
    with pytest.raises(ServiceError):
        plain.validate_input(source)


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
