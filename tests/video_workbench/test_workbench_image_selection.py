"""The workbench may add images without rewriting the central planner's evidence."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import digest
from video_workbench.resource_planning_coordinator import ResourcePlanningCoordinator
from test_resource_planning import OWNER, environment, planning_result, producers


SHOTS = [dict(scene_segment_id='queue', segment_id='intro', shot_id='queue-' + key) for key in 'ab']
FIRST = dict(prompt='A blue ceramic queue marker', objective='Introduce the marker',
             aspect='square', uses=[1], reference=0)
SECOND = dict(prompt='Same marker at the counter', objective='Show the marker arriving',
              aspect='wide', uses=[2], reference=1)


def install(environment, monkeypatch, images, *, shots=SHOTS):
    _, _, _, _, _, coordinator, _, _ = environment
    coordinator.image_revision = 'qwen-1'
    monkeypatch.setattr('video_workbench.resource_planning_coordinator.image_shots',
                        lambda version: deepcopy(shots))
    calls = []

    def select(offer, *, timeout):
        calls.append((deepcopy(offer), timeout))
        if images is None:
            raise ValueError('private diagnostic from unavailable selector')
        raw = json.dumps(dict(images=images, reason='Keep the same blue marker.' if images else 'Use Canvas.'))
        return raw, dict(configured_model='custom-guarded', request_sha256='a' * 64,
                         response_sha256='b' * 64, image_input_count=0)

    coordinator.image_selector = select
    return calls


def finish(environment, calls, *, status):
    _, project, store, joint, planner, coordinator, workflow, op = environment
    for _ in range(4):
        workflow.tick()
    candidate = store.project(OWNER, project['id'])['versions'][0]
    annotation = candidate['resource_planning']
    stage = store.operation(op['id'])['resource_planning']
    original = planning_result(planner.document, with_node=planner.with_node)
    assert planner.document['producer_catalog'] == producers()
    assert annotation['producer_catalog_sha256'] == digest(producers())
    assert annotation['input_sha256'] == digest(planner.document) == stage['input_sha256']
    assert annotation['raw_result'] == original
    assert annotation['result_sha256'] == stage['result_sha256'] == digest(original)
    assert annotation['image_selection']['status'] == status
    assert annotation['status'] == 'completed' and candidate['adoptable']
    coordinator.advance(op['id'])
    workflow.tick()
    assert joint.submissions == planner.submissions == len(calls) == 1
    assert store.project(OWNER, project['id'])['versions'][0] == candidate
    offer, timeout = calls[0]
    assert timeout > 0 and type(offer['max_images']) is int and offer['max_images'] > 0
    assert [row['index'] for row in offer['shots']] == [1, 2]
    if status in ('selected', 'empty'):
        evidence = annotation['image_selection']
        assert evidence['offer_sha256'] == digest(offer)
        assert evidence['agent_result_sha256'] == digest(original)
        assert evidence['plan_sha256'] == digest(candidate['resource_plan'])
        assert evidence['request_sha256'] == 'a' * 64 and evidence['response_sha256'] == 'b' * 64
    return candidate


@pytest.mark.parametrize('with_manim', [False, True])
def test_selected_images_preserve_central_result_and_adopt_by_shot(environment, monkeypatch, with_manim):
    business, project, store, _, planner, _, _, _ = environment
    planner.with_node = with_manim
    calls = install(environment, monkeypatch, [FIRST, SECOND])
    candidate = finish(environment, calls, status='selected')
    plan = candidate['resource_plan']
    central = candidate['resource_planning']['raw_result']['resource_plan']
    assert [node for node in plan['nodes'] if node['producer'] == 'manim'] == central['nodes']
    assert plan['budget']['max_attempts'] >= len(plan['nodes'])
    if with_manim:
        assert plan['budget']['max_attempts_per_node'] == central['budget']['max_attempts_per_node']
    first, second = [node for node in plan['nodes'] if node['producer'] == 'generated-image']
    assert first['dependencies'] == [] and 'reference_node_id' not in first['inputs']
    assert second['dependencies'] == [first['id']] and second['inputs']['reference_node_id'] == first['id']
    for node, image in [(first, FIRST), (second, SECOND)]:
        assert node['inputs']['prompt'] == image['prompt'] and node['objective'] == image['objective']
    adopted = store.adopt(OWNER, project['id'], dict(expected_revision=business.project(OWNER, project['id'])['revision'],
        version_id=candidate['id'], expected_head_version_id=None))
    joint = adopted['joint_plan']
    mapped = joint['resource_plan']
    assert joint['resource_plan_source']['requirements_sha256'] == digest(mapped)
    assert joint['resource_plan_source']['resource_planning_result_sha256'] == digest(
        candidate['resource_planning']['raw_result'])
    images = [node for node in mapped['nodes'] if node['producer'] == 'generated-image']
    for node, shot in zip(images, SHOTS, strict=True):
        use, = node['placement']['placements']
        assert use['scene_id'] == adopted['scenes'][0]['id'] and use['timing'] == 'whole-shot'
        assert use['shot_id'] == shot['shot_id'] and use['segment_id'] == shot['segment_id']
        assert 'scene_segment_id' not in use


@pytest.mark.parametrize('animation', [False, True])
def test_sixteen_images_keep_independent_repair_allowance(environment, monkeypatch, animation):
    monkeypatch.delenv('VIDEO_IMAGE_MAX_IMAGES', raising=False)
    environment[4].with_node = animation
    calls = install(environment, monkeypatch, [dict(FIRST, prompt=f'plate {i}') for i in range(16)])
    candidate = finish(environment, calls, status='selected')
    assert calls[0][0]['max_images'] == 16
    assert calls[0][1] == 120
    assert candidate['resource_planning']['image_selection']['image_count'] == 16
    assert len(candidate['resource_plan']['nodes']) == 16 + int(animation)
    expected = dict(max_attempts=32, max_attempts_per_node=2)
    if animation:
        expected = dict(max_attempts=33, max_attempts_per_node=1, max_image_attempts_per_node=2)
    assert candidate['resource_plan']['budget'] == expected


def test_custom_limit_frozen_at_submission(environment, monkeypatch):
    monkeypatch.setenv('VIDEO_IMAGE_MAX_IMAGES', '5')
    calls = install(environment, monkeypatch, [FIRST] * 6)
    planner, workflow = environment[4], environment[6]
    planner.running = True
    workflow.tick()
    workflow.tick()
    monkeypatch.setenv('VIDEO_IMAGE_MAX_IMAGES', '16')
    planner.running = False
    planner.jobs[planner.operation_id] = planner.view()
    finish(environment, calls, status='unavailable')
    assert calls[0][0]['max_images'] == 5


@pytest.mark.parametrize('images,status', [
    ([FIRST] * 17, 'unavailable'),
    ([], 'empty'),
    (None, 'unavailable'),
    ([dict(FIRST, uses=[True])], 'unavailable'),
    ([dict(FIRST, uses=[1, 1])], 'unavailable'),
    ([dict(FIRST, uses=[0])], 'unavailable'),
    ([dict(FIRST, uses=[3])], 'unavailable'),
    ([dict(FIRST, reference=1)], 'unavailable'),
    ([FIRST, dict(SECOND, reference=3)], 'unavailable'),
    ([dict(FIRST, aspect='invalid')], 'unavailable'),
    ([dict(FIRST, path='other.png')], 'unavailable'),
])
def test_empty_invalid_or_offline_never_mutates_or_retries_central_plan(environment, monkeypatch, images, status):
    calls = install(environment, monkeypatch, images)
    candidate = finish(environment, calls, status=status)
    assert candidate['resource_plan'] == candidate['resource_planning']['raw_result']['resource_plan']
    assert 'private diagnostic' not in json.dumps(candidate)


@pytest.mark.parametrize('claimed', [False, True])
def test_cancel_does_not_start_selection(environment, monkeypatch, claimed):
    _, project, store, _, planner, _, workflow, op = environment
    calls = install(environment, monkeypatch, [FIRST])
    planner.running = True
    workflow.tick()
    if claimed:
        workflow.tick()
    store.cancel(OWNER, op['id'])
    for _ in range(3):
        workflow.tick()
    assert not calls and planner.submissions == int(claimed)
    assert store.operation(op['id'])['status'] == 'cancelled'
    assert not store.project(OWNER, project['id'])['versions'][0]['adoptable']


def test_selection_requires_trusted_shots(environment, monkeypatch):
    _, project, store, _, planner, _, workflow, _ = environment
    calls = install(environment, monkeypatch, [FIRST], shots=[])
    for _ in range(3):
        workflow.tick()
    candidate = store.project(OWNER, project['id'])['versions'][0]
    assert not calls and planner.document['producer_catalog'] == producers()
    assert candidate['adoptable'] and candidate['resource_plan'] == planning_result(planner.document)['resource_plan']


def test_selector_waits_for_accepted_central_evidence(environment, monkeypatch):
    _, project, store, _, planner, _, workflow, _ = environment
    calls = install(environment, monkeypatch, [FIRST])
    planner.proof = False
    for _ in range(3):
        workflow.tick()
    assert not calls and planner.submissions == 1
    assert not store.project(OWNER, project['id'])['versions'][0]['adoptable']
    planner.proof = True
    planner.jobs[planner.operation_id] = planner.view()
    finish(environment, calls, status='selected')


def test_interrupted_claim_survives_restart_without_replaying_the_model_request(environment, monkeypatch):
    _, project, store, _, planner, coordinator, workflow, op = environment
    calls = install(environment, monkeypatch, [FIRST])
    select = coordinator.image_selector

    def crash_after_response(offer, *, timeout):
        select(offer, timeout=timeout)
        raise RuntimeError('simulated process interruption')

    coordinator.image_selector = crash_after_response
    workflow.tick()
    with pytest.raises(RuntimeError, match='process interruption'):
        coordinator.advance(op['id'])
    started = store.operation(op['id'])['resource_planning']['selection_started_at']
    restarted = ResourcePlanningCoordinator(store, planner, producer_catalog=coordinator.producer_catalog,
                                           image_revision='qwen-1', image_selector=select)
    restarted.advance(op['id'])
    assert len(calls) == 1 and not store.project(OWNER, project['id'])['versions'][0]['adoptable']
    monkeypatch.setattr('video_workbench.resource_planning_coordinator.time',
                        SimpleNamespace(time=lambda: started + 151))
    restarted.advance(op['id'])
    candidate = finish(environment, calls, status='unavailable')
    assert candidate['resource_plan'] == planning_result(planner.document)['resource_plan']


def test_cancel_during_selection_discards_late_decision(environment, monkeypatch):
    _, project, store, _, _, coordinator, workflow, op = environment
    calls = install(environment, monkeypatch, [FIRST])
    select = coordinator.image_selector

    def cancel_then_reply(offer, *, timeout):
        store.cancel(OWNER, op['id'])
        return select(offer, timeout=timeout)

    coordinator.image_selector = cancel_then_reply
    for _ in range(4):
        workflow.tick()
    candidate = store.project(OWNER, project['id'])['versions'][0]
    assert len(calls) == 1 and store.operation(op['id'])['status'] == 'cancelled'
    assert not candidate['adoptable'] and 'resource_plan' not in candidate
