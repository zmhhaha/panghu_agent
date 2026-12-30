"""The planner only receives a Python2D vocabulary through its bound catalogue."""
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.engines import StopEvidence
from agent_service.profiles import implementation, video_resource_plan, video_resource_plan_mixed
from agent_service.profiles import video_python2d_contract as py2d
from video_workbench.python2d_renderer import validate_recipe
from test_resource_plan_images import animation, context, mixed, output, picture, plain


def offered(contract=plain, **overrides):
    frozen = context(contract)
    limits = dict(py2d.default_limits(), **overrides)
    frozen['producer_catalog'].append(dict(id='python2d', kind='animation', admitted=True,
        revision='python2d-v1-test', capabilities=list(py2d.CAPABILITIES),
        description=py2d.description(limits), limits=limits))
    frozen['producer_catalog_sha256'] = digest(frozen['producer_catalog'])
    return frozen


def clip(count=24, backend='pillow', key='rain', segment='s1'):
    layers = [
        dict(kind='polygon', points=[[4, 5], [15, 18], [2, 12]], color=[125, 225, 255, 200],
             clip=[[2, 0], [200, 0], [200, 150]], keys=[[0, 1, 2, .5], [count-1, 8, 9, .7]]),
        dict(kind='stroke', points=[[1, 2], [20, 30]], color=[0, 0, 0, 220], width=1),
        dict(kind='particles', points=[[15, 3], [78, 90]], color=[255, 255, 0, 188],
             count=12, period=24, radius=1.25)]
    recipe = dict(schema=py2d.SCHEMA, backend=backend, width=320, height=180, layers=layers,
                  seed=941, fps=24, frame_count=count)
    return dict(id=key, kind='animation', producer='python2d', inputs=dict(recipe=recipe),
                dependencies=[], objective='Rain against the window',
                required_capabilities=list(py2d.CAPABILITIES), key_effects=[],
                local_timing=dict(fps=24, frame_count=count),
                placement=dict(segment_id=segment, start_frame=2))


@pytest.mark.parametrize('contract,profile', [(plain, video_resource_plan), (mixed, video_resource_plan_mixed)])
@pytest.mark.parametrize('backend', ['skia', 'pillow'])
def test_bound_offers_admit_real_python2d_alongside_images_and_manim(tmp_path, contract, profile, backend):
    source = offered(contract, backends=[backend])
    py = clip(backend=backend)
    assert validate_recipe(py['inputs']['recipe'])
    value = output(source, [py, animation(), picture()], contract)
    value['resource_plan']['budget']['max_image_attempts_per_node'] = 2
    frozen = canonical_bytes(source)
    (tmp_path / 'inputs').mkdir()
    (tmp_path / 'inputs' / profile.INPUT_NAME).write_bytes(frozen)
    (tmp_path / 'output.json').write_bytes(canonical_bytes(value))
    identity = str(uuid4())
    envelope = SimpleNamespace(profile=profile.PROFILE, profile_revision='1', attempt_id=identity,
        task=dict(input_sha256=digest(source)), inputs=[InlineFile.from_bytes(profile.INPUT_NAME, frozen)],
        checkpoint_inputs=[], checkpoint_ref=None)
    proof = StopEvidence(execution_id=identity, all_writers_stopped=True, resource_ids=('fixture-only',))
    artifact, = implementation(profile.PROFILE).collect_output(tmp_path, envelope, proof)
    assert json.loads(artifact.content()) == value and canonical_bytes(source) == frozen


@pytest.mark.parametrize('contract', [plain, mixed])
def test_catalogue_is_bound_and_sample_obeys_actual_limits(contract):
    original = context(contract)
    with pytest.raises(ServiceError, match='unoffered_producer'):
        contract.validate_result(output(original, [clip()], contract), digest(original), original)
    frozen = offered(contract, max_frames=12, max_width=200, max_height=80, backends=['skia'])
    row = frozen['producer_catalog'][-1]
    sample = json.loads(row['description'].splitlines()[1])
    validate_recipe(sample['inputs']['recipe'])
    value = output(frozen, [sample], contract)
    assert contract.validate_result(value, digest(frozen), frozen) == value
    row['limits']['max_frames'] = 8
    with pytest.raises(ServiceError, match='producers_changed'):
        contract.validate_input(frozen)
    frozen['producer_catalog_sha256'] = digest(frozen['producer_catalog'])
    with pytest.raises(ServiceError, match='python2d_recipe_invalid'):
        contract.validate_result(output(frozen, [sample], contract), digest(frozen), frozen)


@pytest.mark.parametrize('invalid', [
    dict(backends=[]), dict(backends=['other']), dict(backends=['skia', 'skia']),
    dict(max_frames=97), dict(max_height=False), dict(max_width=641), dict(directory='assets'),
])
def test_invalid_offers_rejected(invalid):
    frozen = offered()
    frozen['producer_catalog'][-1]['limits'].update(invalid)
    with pytest.raises(ServiceError, match='python2d_offer_invalid'):
        plain.catalogue(frozen['producer_catalog'])


@pytest.mark.parametrize('backend', ['skia','pillow'])
def test_shared_frame_and_segment_file_limits(backend):
    frozen = offered(mixed)
    def validate(nodes):
        value = output(frozen, nodes, mixed)
        assert mixed.validate_result(value, digest(frozen), frozen) == value
    validate([clip(96, backend)])
    validate([clip(48, backend), animation(frames=48, segment='s2')])
    with pytest.raises(ServiceError, match='aggregate_budget_exceeded'):
        validate([clip(49, backend), animation(frames=48, segment='s2')])
    # Two Manim helpers, one Python2D helper, one manifest per resource and one JSON chunk.
    validate([clip(8, backend), animation(frames=54)])
    with pytest.raises(ServiceError, match='scene_asset_budget_exceeded'):
        validate([clip(9, backend), animation(frames=54)])


@pytest.mark.parametrize('field,update', [
    ('recipe', dict(schema='other')), ('recipe', dict(backend='javascript')),
    ('recipe', dict(seed=True)), ('recipe', dict(width=0)), ('recipe', dict(height=721)),
    ('recipe', dict(fps=24.0)), ('recipe', dict(frame_count=0)), ('recipe', dict(layers=[])),
    ('recipe', dict(code='import os')), ('recipe', dict(url='https://invalid.example')),
    ('polygon', dict(points=[[1, 1], [4, 4]])), ('polygon', dict(clip=[])),
    ('polygon', dict(keys=[[1, 2, 0, 1], [1, 1, 2, 1]])), ('polygon', dict(keys=[[24, 1, 2, 1]])),
    ('polygon', dict(color=[255]*3)), ('polygon', dict(color=[1, 1, 1, False])),
    ('stroke', dict(width=257)), ('stroke', dict(kind='executable')),
    ('particles', dict(points=[[2, 1], [2, 1]])), ('particles', dict(radius=.4)),
    ('particles', dict(count=129)), ('particles', dict(period=4097)),
])
def test_recipe_rejections_agree_with_renderer(field, update):
    node = clip()
    recipe = node['inputs']['recipe']
    target = recipe if field == 'recipe' else next(l for l in recipe['layers'] if l['kind']==field)
    target.update(update)
    with pytest.raises(ValueError):
        validate_recipe(recipe)
    frozen = offered()
    with pytest.raises(ServiceError, match='python2d_recipe_invalid'):
        plain.validate_result(output(frozen, [node]), digest(frozen), frozen)


@pytest.mark.parametrize('alter', [
    lambda n: n['inputs'].update(library_binding={}), lambda n: n['inputs'].update(script='command'),
    lambda n: n['inputs']['recipe'].update(backend='skia'), lambda n: n['inputs']['recipe'].update(width=641),
    lambda n: n['inputs']['recipe'].update(height=361), lambda n: n['local_timing'].update(frame_count=24.0),
    lambda n: n['local_timing'].update(fps=23), lambda n: n.update(key_effects=['invented']),
    lambda n: n.update(required_capabilities=[]), lambda n: n['placement'].update(start_frame=-1),
    lambda n: n['placement'].update(segment_id='unbound'),
])
def test_strict_local_clock_and_node_inputs(alter):
    node = clip()
    alter(node)
    frozen = offered(backends=['pillow'])
    with pytest.raises(ServiceError):
        plain.validate_result(output(frozen, [node]), digest(frozen), frozen)
