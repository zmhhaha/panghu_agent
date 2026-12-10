from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.staged_plan_facts import (
    build_staged_fact_review,
    confirm_staged_facts,
    staged_facts_confirmed,
)


def fixture():
    planning = {
        'project': {'script': '船有两块帆。它可以转向。'},
        'scenes': [{'scene_id': 'source-scene', 'narration': '前一句。船有两块帆。后一句。'}],
    }
    segments = [
        dict(segment_id='sails', source_scene_ids=['source-scene'], source_quotes=['船有两块帆。']),
        dict(segment_id='turn', source_scene_ids=[], source_quotes=['它可以转向。']),
    ]
    creative = dict(stages=[dict(step='script', result=dict(segments=deepcopy(segments)))])
    result = dict(scenes=[
        dict(segments[0], narration='这条船有两块帆。', visual_description='镜头同时显示左右两帆。'),
        dict(segments[1], narration='观察船的运动。', visual_description='画面标签：它可以转向。'),
    ])
    return planning, creative, result


def test_fact_review_localizes_sources_and_preserves_only_matching_confirmations():
    planning, creative, result = fixture()
    pending = build_staged_fact_review(planning, creative, result)
    sails, turn = pending['facts']
    located = sails['sources'][0]
    assert located['scene_id'] == 'source-scene'
    assert located['source_sha256'] == digest(planning['scenes'][0]['narration'])
    assert planning['scenes'][0]['narration'][located['start']:located['end']] == sails['quote']
    assert sails['carrier'] == 'narration'
    assert turn['carrier'] == 'visual'
    assert not staged_facts_confirmed(pending)

    partial = confirm_staged_facts(pending, pending['review_sha256'], [sails['id']],
                                    basis='human', confirmed_at=10)
    assert partial['status'] == 'pending' and 'confirmation' not in pending['facts'][0]
    approved = confirm_staged_facts(partial, partial['review_sha256'], [turn['id']],
                                     basis='human', confirmed_at=11)
    assert staged_facts_confirmed(approved)
    assert confirm_staged_facts(approved, approved['review_sha256'], [sails['id']],
                               basis='human', confirmed_at=12) == approved

    changed = deepcopy(result)
    changed['scenes'][1]['visual_description'] += '曲线解释转弯原因。'
    next_review = build_staged_fact_review(planning, creative, changed, previous=approved)
    assert next_review['facts'][0] == approved['facts'][0]
    assert next_review['facts'][1]['id'] == turn['id']
    assert 'confirmation' not in next_review['facts'][1]
    assert not staged_facts_confirmed(next_review)
    with pytest.raises(ServiceError, match='joint_plan_fact_review_conflict'):
        confirm_staged_facts(next_review, approved['review_sha256'], [turn['id']],
                             basis='human', confirmed_at=12)

    tampered = deepcopy(approved)
    tampered['facts'][0]['sources'][0]['start'] += 1
    assert not staged_facts_confirmed(tampered)
    with pytest.raises(ServiceError, match='joint_plan_fact_review_conflict'):
        confirm_staged_facts(tampered, approved['review_sha256'], [sails['id']],
                             basis='human', confirmed_at=12)


def test_locked_quote_must_have_exact_source_and_visible_or_spoken_placement():
    planning, creative, result = fixture()
    quote = '船有两块帆。'
    lock = dict(id='known-sails', kind='quote', quote=quote,
                source=dict(kind='project_script', start=0, end=len(quote)))
    review = build_staged_fact_review(planning, creative, result, locked_facts=[lock])
    assert review['facts'][0]['locked_fact'] == {'id': 'known-sails', 'kind': 'quote'}
    assert review['facts'][0]['sources'][0]['kind'] == 'project_script'

    displaced = deepcopy(result)
    displaced['scenes'][0]['narration'] = '这条船有一左一右两面帆。'
    with pytest.raises(ServiceError, match='joint_plan_locked_fact_uncovered'):
        build_staged_fact_review(planning, creative, displaced, locked_facts=[lock])
    paraphrased = build_staged_fact_review(planning, creative, displaced,
                                          locked_facts=[dict(lock, kind='fact', statement='船配两块帆。')])
    assert paraphrased['facts'][0]['carrier'] == 'segment_review'
    assert not staged_facts_confirmed(paraphrased)

    invalid_range = dict(lock, source=dict(lock['source'], start=1))
    with pytest.raises(ServiceError, match='joint_plan_locked_fact_source_mismatch'):
        build_staged_fact_review(planning, creative, result, locked_facts=[invalid_range])


def test_fact_cross_step_validation_checks_exact_segments_and_frozen_quotes():
    planning, creative, result = fixture()
    mismatched = deepcopy(result)
    mismatched['scenes'].reverse()
    with pytest.raises(ServiceError, match='joint_plan_fact_coverage_mismatch'):
        build_staged_fact_review(planning, creative, mismatched)
    changed_source = deepcopy(planning)
    changed_source['project']['script'] = '船有两块帆。'
    with pytest.raises(ServiceError, match='joint_plan_fact_source_not_found'):
        build_staged_fact_review(changed_source, creative, result)

    approved = build_staged_fact_review(planning, creative, result)
    with pytest.raises(ServiceError, match='joint_plan_fact_review_conflict'):
        confirm_staged_facts(approved, approved['review_sha256'], ['unknown'],
                             basis='human', confirmed_at=12)


def split_fixture():
    planning, creative, result = fixture()
    sails, turn = result['scenes']
    result['scenes'] = [
        dict(sails, segment_id='sails-left', narration='先看船的左侧。', visual_description='标签：船有两块帆。'),
        dict(sails, segment_id='sails-right', visual_description='再移到右舷。'),
        turn,
    ]
    mapping = dict(scenes=[
        dict(scene_segment_id='sails-left', segment_id='sails', order=0),
        dict(scene_segment_id='sails-right', segment_id='sails', order=1),
        dict(scene_segment_id='turn', segment_id='turn', order=2),
    ])
    return planning, creative, result, mapping


def test_split_segment_confirmation_binds_all_scene_contents():
    planning, creative, result, mapping = split_fixture()
    quote = '船有两块帆。'
    lock = dict(id='known-sails', kind='quote', quote=quote,
        source=dict(kind='project_script', start=0, end=len(quote)))
    review = build_staged_fact_review(planning, creative, result, scene_adaptation=mapping, locked_facts=[lock])
    sails, turn = review['facts']
    assert sails['carrier'] == 'narration_and_visual'
    assert sails['locked_fact']['id'] == lock['id']
    approved = confirm_staged_facts(review, review['review_sha256'], [sails['id'], turn['id']],
                                    basis='human', confirmed_at=10)
    assert staged_facts_confirmed(approved)
    assert build_staged_fact_review(planning, creative, result, scene_adaptation=mapping,
                                    locked_facts=[lock], previous=approved) == approved

    for index in (0, 1):
        changed = deepcopy(result)
        changed['scenes'][index]['visual_description'] += '增加一处标注。'
        refreshed = build_staged_fact_review(planning, creative, changed, scene_adaptation=mapping,
                                             locked_facts=[lock], previous=approved)
        assert refreshed['status'] == 'pending'
        assert refreshed['facts'][0]['id'] == sails['id']
        assert refreshed['facts'][0]['content_sha256'] != sails['content_sha256']
        assert 'confirmation' not in refreshed['facts'][0]
        assert refreshed['facts'][1] == approved['facts'][1]


def test_one_to_one_adaptation_preserves_existing_confirmations():
    planning, creative, result = fixture()
    review = build_staged_fact_review(planning, creative, result)
    confirmed = confirm_staged_facts(review, review['review_sha256'], [fact['id'] for fact in review['facts']],
                                    basis='editorial', confirmed_at=10)
    mapping = dict(scenes=[dict(scene_segment_id=scene['segment_id'], segment_id=scene['segment_id'], order=order)
                           for order, scene in enumerate(result['scenes'])])
    assert build_staged_fact_review(planning, creative, result, scene_adaptation=mapping,
                                    previous=confirmed) == confirmed


@pytest.mark.parametrize('mutation', ['missing', 'scene_id', 'order', 'segment_gap', 'duplicate_scene', 'quote'])
def test_split_adaptation_rejects_incomplete_or_changed_scene_coverage(mutation):
    planning, creative, result, mapping = split_fixture()
    if mutation == 'missing':
        mapping['scenes'].pop()
    elif mutation == 'scene_id':
        mapping['scenes'][1]['scene_segment_id'] = 'unexpected'
    elif mutation == 'order':
        mapping['scenes'][1]['order'] = 2
    elif mutation == 'segment_gap':
        mapping['scenes'][1]['segment_id'] = 'turn'
        mapping['scenes'][2]['segment_id'] = 'sails'
    elif mutation == 'duplicate_scene':
        result['scenes'][1]['segment_id'] = 'sails-left'
        mapping['scenes'][1]['scene_segment_id'] = 'sails-left'
    else:
        result['scenes'][1]['source_quotes'] = []
    with pytest.raises(ServiceError, match='joint_plan_fact_coverage_mismatch'):
        build_staged_fact_review(planning, creative, result, scene_adaptation=mapping)
