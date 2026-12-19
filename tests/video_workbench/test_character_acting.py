"""Rehearsal performance cannot change the approved drawing or skeleton."""
import json

import pytest

from agent_service.contracts import ServiceError
from video_workbench.character_acting import sample_acting, validate_acting


def take():
    return {'keys': [
        [0, 'neutral', -1, -1, 0, -3, -3, -2, 0],
        [8, 'happy', 1, 1, 0, 3, 3, 2, 1],
        [27, 'pant', .5, .5, 0, 0, 2, 1, .8],
        [29, 'pant', .5, .5, 1, 0, 2, 1, .7],
        [31, 'pant', .5, .5, 0, 0, 2, 1, .6],
        [44, 'focus', 0, 1, 0, 1, 2, 1, 0],
        [49, 'worried', .9, 0, 0, 0, 1, -.5, .2],
        [70, 'focus', 1, 0, 0, 1, 0, 1, 0],
        [82, 'wow', 1, -1, 0, -1, -2, -2, 1],
        [95, 'happy', 1, -1, 0, 0, -1, -1, .4],
    ]}


def test_key_snapshots_and_deterministic_frame_sampling():
    source = take()
    validated = validate_acting(source)
    source['keys'][0][1] = 'bad'
    assert validated == take()
    samples = [sample_acting(validated, i) for i in range(96)]
    assert samples[0] == dict(emotion='neutral', look=-1, down=-1, blink=0, headX=-3,
                              headY=-3, brow=-2, mouth=0)
    assert samples[2]['look'] == pytest.approx(-.6875)
    assert samples[4] == dict(emotion='neutral', look=0, down=0, blink=0, headX=0,
                              headY=0, brow=0, mouth=.5)
    assert samples[7]['emotion'] == 'neutral'
    assert samples[8]['emotion'] == 'happy'
    assert [s['blink'] for s in samples[27:32]] == [0, .5, 1, .5, 0]
    assert samples[49]['look'] == .9
    assert samples[82]['emotion'] == 'wow'
    assert samples[95]['emotion'] == 'happy' and samples[95]['mouth'] == .4
    assert samples == [sample_acting(json.loads(json.dumps(validated)), i) for i in range(96)]
    assert validated == take()


@pytest.mark.parametrize('frame', [-1, 96, True, 4.0, '2', None])
def test_frames_are_zero_based_and_local_to_the_selected_side(frame):
    with pytest.raises(ServiceError, match='character_acting_frame_invalid') as error:
        sample_acting(take(), frame)
    assert error.value.status == 422


@pytest.mark.parametrize('invalid', [
    None, {}, [], {'keys': []}, {'keys': {}}, dict(take(), code='other'),
    {'keys': take()['keys'][:7]}, {'keys': take()['keys'] * 4},
    {'keys': take()['keys'][1:]}, {'keys': take()['keys'][:-1]},
    {'keys': [0] + take()['keys']}, {'keys': [[0, 'focus']] + take()['keys'][1:]},
    {'keys': [take()['keys'][0] + ['extra']] + take()['keys'][1:]},
])
def test_reject_non_timeline_or_unbounded_content(invalid):
    with pytest.raises(ServiceError, match='character_acting_invalid') as error:
        validate_acting(invalid)
    assert error.value.status == 422


@pytest.mark.parametrize('column,bad', [
    (0, 0), (0, 28), (0, True), (0, 8.0),
    (1, 'invalid'), (1, []), (2, -1.01), (3, 1.01), (4, -1), (5, 3.1),
    (6, -4), (7, 2.1), (8, 1.01), (2, float('nan')), (3, float('inf')),
    (5, None), (6, []), (7, '1'), (8, False),
])
def test_invalid_key_is_rejected_before_any_frame_is_sampled(column, bad):
    invalid = take()
    invalid['keys'][1][column] = bad
    with pytest.raises(ServiceError, match='character_acting_invalid'):
        sample_acting(invalid, 0)
