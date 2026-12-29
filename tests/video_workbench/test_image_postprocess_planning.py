"""Only an admitted local image offer lets the selector request postprocessing."""
import json

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import generated_image_planning as planner
from video_workbench.resource_producer_catalog import with_image_producer
from test_resource_planning import planning_input, planning_result


SHOTS = [dict(scene_segment_id='queue', segment_id='intro', shot_id='queue-a')]
PICTURE = dict(prompt='Blue marker', objective='Show a marker in front', aspect='wide', uses=[1], reference=0)
OPERATIONS = ['cutout', 'upscale', 'depth']


def select(rows, **options):
    source = planning_input()
    original = planning_result(source)
    checksum = digest(original)
    offers = []

    def selector(offer, *, timeout):
        offers.append(offer)
        return json.dumps(dict(images=rows, reason='Illustrate the queue.')), dict(
            configured_model='test', request_sha256='a' * 64, response_sha256='b' * 64, image_input_count=0)

    plan, evidence = planner.select_images(source, original, {}, SHOTS, 'qwen-1', selector,
                                           timeout=10, max_images=16, **options)
    offer, = offers
    assert evidence['offer_sha256'] == digest(offer)
    assert evidence['agent_result_sha256'] == digest(original) == checksum
    assert plan['nodes'][0] == original['resource_plan']['nodes'][0]
    return plan, evidence, offer


def test_only_enabled_catalogue_advertises_postprocessing():
    legacy, = with_image_producer([], revision='qwen-1', shots=SHOTS)
    enabled, = with_image_producer([], revision='qwen-1', shots=SHOTS, postprocess=True)
    assert enabled['capabilities'] == [*legacy['capabilities'], *OPERATIONS]
    assert with_image_producer([enabled], revision='qwen-1', shots=SHOTS) == [legacy]
    assert with_image_producer([], revision='qwen-1', shots=[], postprocess=True) == []


def test_default_keeps_the_original_offer_prompt_and_node():
    original = select([PICTURE])
    assert original == select([PICTURE], postprocess=False)
    assert 'postprocess' not in original[2] and 'fx' not in planner._system(False)
    assert original[0] == select([dict(PICTURE, fx='')], postprocess=True)[0]
    assert original[0] == select([PICTURE], postprocess=True)[0]
    assert 'postprocess' not in original[0]['nodes'][1]['inputs']
    with pytest.raises(ServiceError):
        select([dict(PICTURE, fx='c')])


@pytest.mark.parametrize('fx,operations', [
    ('c', ['cutout']), ('u', ['upscale']), ('d', ['depth']), ('cu', OPERATIONS[:2]),
    ('cd', ['cutout', 'depth']), ('ud', OPERATIONS[1:]), ('cud', OPERATIONS),
])
def test_fx_keeps_the_original_image_count_dependencies_and_attempt_budget(fx, operations):
    rows = [PICTURE, dict(PICTURE, reference=1, fx=fx)]
    plan, evidence, offer = select(rows, postprocess=True)
    assert offer['postprocess'] is True and evidence['image_count'] == 2
    assert '辅助深度图' in planner._system(True)
    _, first, second = plan['nodes']
    assert second['inputs']['postprocess'] == operations
    assert second['required_capabilities'] == ['static-png', *operations]
    assert second['dependencies'] == [first['id']] == [second['inputs']['reference_node_id']]
    assert (second['inputs']['width'], second['inputs']['height']) == (768, 448)
    assert plan['budget'] == select([PICTURE, dict(PICTURE, reference=1)])[0]['budget']


@pytest.mark.parametrize('fx', [None, False, 1, ['c'], 'cc', 'uc', 'du', 'C', 'u ', 'depth', 'cxd'])
def test_reject_noncanonical_fx(fx):
    with pytest.raises(ServiceError):
        select([dict(PICTURE, fx=fx)], postprocess=True)
