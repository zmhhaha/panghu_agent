"""Segment restructuring keeps the recording and unrelated work frozen."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError
from agent_service.profiles.video_joint_plan_segment_revision import (
    PARTIAL_MODE, assemble_technical, required_events, validate_segment_storyboard,
)


def shot(segment, name, start, end, text_start, text_end):
    return dict(segment_id=segment, shot_id=name, start_seconds=start, end_seconds=end,
        narration_start=text_start, narration_end=text_end, visual_relation='A causes B',
        cue=dict(id='cue-' + name, start=text_start, end=text_end,
                 excerpt='word', at_seconds=(start + end) / 2))


def board():
    shots = [shot('a', 'a1', 0, 1, 0, 4), shot('a', 'a2', 1, 2, 4, 8),
             shot('b', 'b1', 0, 1, 0, 4)]
    return dict(shots=shots, wikiskill_uses=[], direction=dict(guide={'style': 'blue'}, lead='',
        shots=[dict(shot_id=s['shot_id'], camera='wide') for s in shots]))


def merged_board(original):
    result = deepcopy(original)
    merged = shot('a', 'merged', 0, 2, 0, 8)
    result['shots'] = [merged, result['shots'][2]]
    result['direction']['shots'] = [dict(shot_id='merged', camera='close'), result['direction']['shots'][2]]
    return result


def test_merge_allows_new_identity_when_original_word_and_time_events_remain_covered():
    old = board()
    old_copy = deepcopy(old)
    revised = merged_board(old)
    validate_segment_storyboard(old, revised, 'a', required_events(old, 'a'))
    assert old == old_copy


@pytest.mark.parametrize('drift', ['outside', 'outside_direction', 'guide', 'borrow_id', 'lost_event'])
def test_restructure_rejects_external_drift_and_lost_recording_anchor(drift):
    old = board()
    revised = merged_board(old)
    if drift == 'outside':
        revised['shots'][1]['visual_relation'] = 'unrelated change'
    elif drift == 'outside_direction':
        revised['direction']['shots'][1]['camera'] = 'close'
    elif drift == 'guide':
        revised['direction']['guide']['style'] = 'red'
    elif drift == 'borrow_id':
        revised['shots'][0]['shot_id'] = 'b1'
    else:
        revised['shots'][0]['end_seconds'] = 1
    with pytest.raises(ServiceError):
        validate_segment_storyboard(old, revised, 'a', required_events(old, 'a'))


def test_partial_technical_delivery_is_assembled_in_board_order_without_mutation():
    result = dict(shot_selections=[{'shot_id': 'merged', 'implementation': 'new'}],
        scene_groups=[{'shot_ids': ['merged']}], skill_decisions=[])
    source = dict(mode=PARTIAL_MODE, affected_segment_ids=['a'],
        shot_selections=[{'shot_id': 'b1', 'implementation': 'frozen'}],
        scene_groups=[{'shot_ids': ['b1']}], skill_decisions=[])
    document = dict(technical_revision_source=source,
        creative_result={'stages': [{}, {}, {'result': merged_board(board())}]})
    original_result, original_source = deepcopy(result), deepcopy(source)
    merged = assemble_technical(result, document, partial_only=True)
    assert [row['shot_id'] for row in merged['shot_selections']] == ['merged', 'b1']
    assert merged['shot_selections'][1] == source['shot_selections'][0]
    assert merged['scene_groups'][1] == source['scene_groups'][0]
    assert result == original_result and source == original_source


def test_partial_technical_delivery_cannot_modify_other_segment():
    source = dict(mode=PARTIAL_MODE, affected_segment_ids=['a'],
        shot_selections=[{'shot_id': 'b1'}], scene_groups=[{'shot_ids': ['b1']}], skill_decisions=[])
    document = dict(technical_revision_source=source,
        creative_result={'stages': [{}, {}, {'result': merged_board(board())}]})
    result = dict(shot_selections=[{'shot_id': 'merged'}, {'shot_id': 'b1', 'change': True}],
                  scene_groups=[{'shot_ids': ['merged']}, {'shot_ids': ['b1']}], skill_decisions=[])
    with pytest.raises(ServiceError):
        assemble_technical(result, document, partial_only=True)
