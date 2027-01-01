from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from video_workbench import whole_film_direction as direction
from video_workbench.joint_plan_store import JointPlanStore


def test_legacy_operations_keep_original_inputs_and_public_view():
    staged = dict(phase='creative', binding=dict(timing_source='confirmed_recording_v1'))
    original = deepcopy(staged)
    assert JointPlanStore._public_staged(staged) == {'phase': 'creative'}
    assert direction.from_staged(staged) is direction.checked_plan(dict(direction={})) is None
    assert staged == original


def test_director_keeps_non_linear_order_and_script_identity():
    script = dict(summary='参观旧港口', understanding_goal='看懂变化',
                  continuity='从今日老码头回到旧照，结尾回到原地。',
                  segments=[dict(segment_id=k, title=t, understanding=u) for k, t, u in (
                      ('now', '现在', '提出问题'), ('past', '旧照', '解释成因'), ('return', '再看码头', '回答问题'))])
    source = dict(step='script', result=script, output_sha256=digest(script))
    staged = dict(binding=dict(whole_film_direction=direction.guidance(silent=True)),
                  creative_result=dict(stages=[source]))
    plan = direction.from_staged(staged)
    assert [s['segment_id'] for s in plan['segments']] == ['now', 'past', 'return']
    assert plan['continuity'] == script['continuity']
    script['segments'][1]['title'] = '改写旧照'
    assert plan['segments'][1]['title'] == '旧照'
    with pytest.raises(ServiceError, match='direction_changed'):
        direction.from_staged(staged)
    plan['segments'].reverse()
    with pytest.raises(ServiceError, match='direction_changed'):
        direction.checked_plan(dict(whole_film_direction=plan))


def test_first_freeze_makes_room_for_direction_without_editing_reference_content():
    offered = [dict(id='first', evidence='甲' * 1000), dict(id='second', evidence='乙' * 2500)]
    frozen = dict(whole_film_direction=direction.guidance(silent=False), sound_references=offered,
                  locked_facts=['x' * 57000])
    assert len(canonical_bytes(frozen)) > 65536
    direction.fit_references(frozen)
    assert len(canonical_bytes(frozen)) <= 65536
    assert frozen['sound_references'] == [offered[0]] and len(offered) == 2
    assert frozen['locked_facts'] == ['x' * 57000]
    assert frozen['whole_film_direction'] == direction.guidance(silent=False)
