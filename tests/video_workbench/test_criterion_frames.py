import hashlib
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError
from video_workbench.animation_method_service import AnimationMethodService
from video_workbench.effect_criterion_frames import (
    MAX_FRAME_TOTAL_BYTES, MAX_IMAGE_BYTES, criterion_times, review_indices,
)


def test_explicit_seconds_compounds_and_actual_frame_edges():
    assert criterion_times([
        dict(id='a', description='7、7.5 和末帧分别可见完整邮票。'),
        dict(id='b', description='叠看0、2.5、4.5、5、7.75秒，位置不变。'),
        dict(id='c', description='6.5 秒，与 5.5 秒的影子对照。',
             observation='5.5s / 6500 ms'),
        dict(id='d', description='0.375 秒比开场多一笔，持续 2 秒。'),
        dict(id='e', description='1280×720，圆心 (640,360)，高约 75%，停留 1 秒。'),
    ]) == {'a': [7, 7.5, 'last'], 'b': [0, 2.5, 4.5, 5, 7.75], 'c': [6.5, 5.5], 'd': [.375, 0]}


def test_native_indices_respect_shared_bytes_and_count():
    sizes = [500] * 192
    times = {str(i): [i / 24] for i in range(1, 25)}
    assert review_indices(times, [sizes]) == list(range(1, 25))
    assert review_indices(times, [sizes, sizes]) == list(range(1, 13))
    assert review_indices({}, [sizes]) is None
    assert review_indices(times, [None]) is None
    assert review_indices(times, [sizes, sizes[:-1]]) is None
    assert review_indices({'a': ['last']}, [[50] * 3]) == [0, 1, 2]
    # A comparison may not spend the entire budget on one side.
    large = [MAX_FRAME_TOTAL_BYTES // 4] * 192
    large[1] = MAX_IMAGE_BYTES + 1
    assert review_indices(times, [large, large]) == [2, 3]
    with pytest.raises(ServiceError, match='animation_method_review_image_budget'):
        review_indices(times, [[MAX_IMAGE_BYTES + 1] * 192])


def _sample(renderer, criteria, pair=False):
    service = SimpleNamespace(renderer=renderer, _artifact_operation_id=lambda owner, op: op)
    def target(key):
        return dict(id=key, operation_id=key, media=dict(sha256=key * 64))
    return AnimationMethodService._review_frames(service, 'owner',
        dict(frozen=dict(duration_seconds=8), deadline_at=150),
        target('b') if pair else None, target('c'), criteria)


def test_delivered_comparison_keeps_repeated_images_and_maps_missing_times():
    selections = []
    def frames(op, max_frames, indices):
        assert len(indices) == max_frames == 12
        selections.append(indices)
        return [dict(raw=b'same image', timestamp_seconds=i / 24) for i in indices]
    renderer = SimpleNamespace(review_frame_sizes=lambda op, media: [10] * 192, frames=frames)
    entries, files, coverage = _sample(renderer, [
        dict(id='pause', description='3.458 秒完整成字'), dict(id='f', description='8 秒'),
        dict(id='quick', description='0.25 秒和 0.251 秒'), dict(id='z', description='末帧')], True)
    assert len(entries) == len(files) == 24
    assert selections[0] == selections[1]
    rows = {row['criterion_id']: row['targets'] for row in coverage['criteria']}
    assert rows['f'] == [dict(seconds=8, frame=None, missing='outside_clip',
                              baseline_frame=None, baseline_missing='outside_clip')]
    assert rows['quick'][0]['candidate'] == rows['quick'][1]['candidate']
    assert rows['z'][0]['frame'] == 191
    by_id = {e['frame_id']: e for e in entries}
    for role in ('baseline', 'candidate'):
        frame = by_id[rows['pause'][0][role]]
        assert frame['candidate_id'] == role[0] and frame['timestamp_seconds'] == 83 / 24
        assert frame['sha256'] == hashlib.sha256(files[frame['file_name']]).hexdigest()


def test_changed_duration_uses_two_distinct_final_frames():
    renderer = SimpleNamespace(
        review_frame_sizes=lambda op, media: [10] * (192 if op == 'b' else 140),
        frames=lambda op, max_frames, indices:
            [dict(timestamp_seconds=i/24, raw=b'image') for i in indices])
    entries, _, coverage = _sample(renderer, [dict(id='end', description='末帧和 7 秒')], True)
    end, late = coverage['criteria'][0]['targets']
    by_id = {row['frame_id']: row['timestamp_seconds'] for row in entries}
    assert by_id[end['baseline']] == 191 / 24 and by_id[end['candidate']] == 139 / 24
    assert late['missing'] == 'outside_clip' and by_id[late['baseline']] == 7


def test_sparse_renderer_only_reports_actual_times_and_legacy_untimed_input():
    renderer = SimpleNamespace(review_frame_sizes=lambda op, media: None, frames=lambda op, max_frames:
        [dict(timestamp_seconds=0, raw=b'first'), dict(timestamp_seconds=4, raw=b'middle')])
    entries, _, coverage = _sample(renderer, [dict(id='gap', description='0.25 秒')])
    assert coverage['criteria'][0]['targets'][0]['missing'] == 'not_sampled'
    assert len(entries) == 2
    assert _sample(renderer, [dict(id='q', description='整体清晰')])[2] is None
    renderer.review_frame_sizes = lambda op, media: [10] * 192
    renderer.frames = lambda op, **kwargs: entries
    with pytest.raises(ServiceError, match='sampling_frame_set_changed'):
        _sample(renderer, [dict(id='gap', description='0.25 秒')])
