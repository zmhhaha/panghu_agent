from copy import deepcopy
from io import BytesIO

from PIL import Image
import pytest

from agent_service.contracts import ServiceError
from video_workbench import formal_timeline_sampling as formal
from video_workbench.visual_sampling import MAX_FRAMES, VisualSamplingService, local_change_score


plan = VisualSamplingService.plan_incremental


def picture(color, *, tile=False, fmt='PNG'):
    image = Image.new('RGB', (96, 54), color)
    if tile:
        image.paste('white', (0, 0, 16, 18))
    buffer = BytesIO()
    image.save(buffer, fmt)
    return buffer.getvalue()


def test_incremental_rounds_cover_gaps_without_repeating_targets():
    old = [dict(time=t) for t in (0, 2, 4, 6, 8, 10, 12, 14)]
    original = deepcopy(old)
    first = plan(16, 8, old)
    assert first['times'] == [1, 3, 5, 7, 9, 11, 13, 15]
    assert first == plan(16, 8, old[::-1] + old)
    assert old == original
    known = old + [dict(time=t) for t in first['times']]
    second = plan(16, 8, known)
    assert len(second['times']) == 8
    assert not set(second['times']).intersection(r['time'] for r in known)
    assert second['times'] == sorted(set(second['times']))


def test_formal_and_incremental_use_same_local_difference_and_keep_original_change_bounds():
    assert formal._change_score is local_change_score
    old = [dict(time=t, bytes=picture('black', tile=t >= 75)) for t in (0, 25, 50, 75, 100)]
    result = plan(125, 6, old)
    assert result['changes'] == [dict(start_seconds=50, end_seconds=75, score=63.75)]
    assert len(result['coverage_times']) == 4
    assert len(result['change_times']) == 2
    assert all(50 < t < 75 for t in result['change_times'])
    assert result['times'] == sorted(result['coverage_times'] + result['change_times'])
    assert 'not_cut' in result['evidence_scope']


def test_nearby_changes_cannot_displace_unexplored_ranges():
    old = [dict(time=t, bytes=picture(color, fmt='JPEG'))
           for t, color in [(0, 'black'), (0.5, 'white'), (1, 'black'), (30, 'black')]]
    result = plan(120, 9, old)
    assert len(result['changes']) == 2 and not result['change_times']
    assert all(t > 1 for t in result['times'])


def test_two_second_24fps_clip_handles_pts_rounded_to_six_decimals():
    from bisect import bisect_left
    actual = [index / 24 for index in range(48)]
    old = [dict(time=round(t, 6)) for t in actual[::2]]
    requests = plan(2, 24, old)['times']
    assert [bisect_left(actual, t) for t in requests] == list(range(1, 48, 2))


def test_eight_more_samples_on_uniform_overview_probe_strongest_change_twice():
    colors = [0, 80, 10, 85, 25, 255, 200, 240]
    old = [dict(time=i * 11.25, bytes=picture((color,) * 3)) for i, color in enumerate(colors)]
    result = plan(90, 8, old)
    assert len(result['times']) == 8
    assert [t for t in result['change_times'] if 45 < t < 56.25] == [48.75, 52.5]
    assert all(t not in {row['time'] for row in old} for t in result['times'])
    assert len(result['coverage_times']) >= 5


@pytest.mark.parametrize('image', [None, b'bad data', picture('black'), picture('#010101')])
def test_missing_invalid_or_nearly_static_frames_fall_back_to_coverage(image):
    old = [dict(time=0, bytes=picture('black')), dict(time=5, bytes=image)]
    assert plan(10, 6, old) == plan(10, 6, [dict(time=0), dict(time=5)])


def test_overlapping_learned_ranges_are_avoided_even_if_their_pixels_change():
    old = [dict(time=0, bytes=picture('black')), dict(time=5, bytes=picture('white'))]
    result = plan(60, 6, old, exclude_ranges=[(48, 60), (0, 20), (18, 38)])
    assert len(result['times']) == 6 and all(38 < t < 48 for t in result['times'])
    assert plan(60, 6, old, exclude_ranges=[(0, 60)])['times'] == plan(60, 6, old)['times']


def test_short_or_exhausted_source_may_supply_fewer_than_the_request_limit():
    assert plan(0.02, 8, [])['times'] == [0]
    assert not plan(0.02, 8, [dict(time=0)])['times']
    targets = plan(1, MAX_FRAMES, [])['times']
    assert 0 < len(targets) <= 24
    assert all(0 <= t < 1 for t in targets)
    assert all(b - a >= 1 / 24 for a, b in zip(targets, targets[1:]))


@pytest.mark.parametrize('duration,count,old,ranges', [
    (0, 4, [], ()), (float('inf'), 4, [], ()), (1, True, [], ()), (1, MAX_FRAMES + 1, [], ()),
    (1, 2, [dict(time=-1)], ()), (1, 2, [dict(time=float('nan'))], ()), (1, 2, [], [(1, 0)]),
])
def test_invalid_inputs_rejected(duration, count, old, ranges):
    with pytest.raises(ServiceError):
        plan(duration, count, old, exclude_ranges=ranges)
