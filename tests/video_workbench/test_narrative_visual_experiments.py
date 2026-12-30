from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError
from test_narrative_learning_engine import Responses, _storyboard
from test_narrative_learning_service import Engine, learn
from test_narrative_storyboard_motion import SOURCE, sequence
from video_workbench.narrative_learning_engine import (
    NarrativeLearningEngine, StoryboardGroundingRejected, _routes, _camera)
from video_workbench.narrative_learning_service import NarrativeLearningService


def test_only_opted_in_jobs_preserve_visual_mode_across_restart(tmp_path):
    path = tmp_path / 'study.sqlite'
    service = NarrativeLearningService(path, Engine())
    src = learn(service, 'script', 0)
    ids = src['id'], src['candidates'][0]['id']
    with pytest.raises(ServiceError, match='usage_request_invalid'):
        service.begin_validation('alice', 'script', 'a', *ids, visual_experiment='camera')
    result = service.begin_validation('alice', 'script', 'a', *ids, visual_experiment='metaphor')
    service = NarrativeLearningService(path, Engine())
    assert service.get_validation('alice', 'script', result['id'])['visual_experiment'] == 'metaphor'
    with pytest.raises(ServiceError, match='validation_active'):
        service.begin_validation('alice', 'script', 'b', *ids)
    assert service.begin_validation('alice', 'script', 'a', *ids, visual_experiment='metaphor')['id'] == result['id']


def test_script_alternatives_compare_one_claim_in_two_distinct_ways():
    excerpt = [dict(id='s1', text='热量从热处流向冷处。', start_seconds=1, end_seconds=4)]
    left = dict(source_id='s1', claim='热量从热处流向冷处', metaphor='山坡', structure='cause',
                opening='山顶起步', turn='沿斜坡下滑', payoff='山脚汇合', limitation='不是重力')
    right = dict(left, metaphor='两个水槽', structure='contrast', opening='两边水位不同',
                 turn='打开阀门', payoff='两侧水位趋同', limitation='不是物质流动')
    results = dict(paragraphs=['无外界做功时，热总会从较热的一端走向较冷的一端。'],
                   visual_routes=[left, right], changes=[dict(location='s1', summary='重提温差')])
    model = Responses([results])
    engine = NarrativeLearningEngine(None, model)
    _, revised, _ = engine._revise_script(dict(visual_experiment='metaphor'), [excerpt], '温差', None)
    assert revised['visual_routes'] == [left, right]
    assert 'visual_routes' in model.messages[0][0]['content']
    for broken in (dict(right, source_id='wrong'), dict(right, claim='伪造'),
                   dict(right, structure='cause'), dict(right, metaphor='山坡')):
        with pytest.raises(ServiceError, match='evidence_invalid'):
            _routes(dict(visual_routes=[left, broken]), excerpt)


def test_camera_hypothesis_keeps_chronological_observations_and_rejects_static_fallback():
    target = dict(source=SOURCE, shots=[dict(_storyboard()[0], end_seconds=1.5)], topic='几何')
    plan = dict(first_id='shot-1', last_id='shot-1', evidence_mode='movement', motion_start_seconds=0)
    camera = dict(technique='pan', evidence_ids=['beat-1', 'beat-2'], near='方块向右',
                  far='背景单色，缺少参照物', alternative='方块自身运动', test='调整先后顺序')
    model = Responses([plan,
        dict(suitable=True, factor='order', goal='何时看向右侧？', selection_reason='两侧轮流运动',
             evidence_ids=['beat-1', 'beat-2'], camera=camera, shots=[
                 dict(id='beat-1', description='左边的方块'), dict(id='beat-2', description='右边的方块')]),
        dict(factor='order', shots=[dict(source_shot_id='beat-2'), dict(source_shot_id='beat-1')],
             changes=[dict(location='beat-2', summary='右侧先动')])])
    engine = NarrativeLearningEngine(SimpleNamespace(motion_window=lambda *a, **k: sequence('movement')), model)
    args = ('alice', 'storyboard', dict(topic='手表'), dict(title='横移', visual_experiment='camera'), target)
    original = engine.validate_case(*args)['original']
    assert original['camera']['times'] == [row['evidence_time'] for row in original['shots']]
    assert original['camera']['alternative'] == '方块自身运动'
    with pytest.raises(ServiceError, match='evidence_invalid'):
        _camera(dict(camera, evidence_ids=['beat-2', 'beat-1']), original['shots'])
    with pytest.raises(StoryboardGroundingRejected):
        NarrativeLearningEngine(None, Responses([dict(plan, evidence_mode='static')])).validate_case(*args)
