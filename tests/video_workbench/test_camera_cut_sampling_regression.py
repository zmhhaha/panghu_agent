"""Cut evidence must be sampled on the actual clip clock, even without actors."""
import pytest
import time
from types import SimpleNamespace

from video_workbench.production_shot_sampling import shot_sampling
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.store import Store


def row(**extra):
    return dict(snapshot_manifest=dict(frame_window=dict(start_frame=100, end_frame=340),
                                      shot_start_frame=100, shot_end_frame=340), **extra)


@pytest.mark.parametrize('actor', [False, True])
def test_cut_has_before_at_and_after_frames_for_actor_and_empty_scene(actor):
    sample = shot_sampling(row(directed_cuts=[0.5], actor_motion_review=actor))
    assert {119, 120, 121} <= set(sample['frame_indices'])
    assert len(sample['frame_indices']) <= 24
    assert sample['camera_windows']
    assert not sample['uncovered_camera_windows']


def test_camera_windows_respect_frozen_window_and_report_budget_exhaustion():
    cuts = [i / 20 for i in range(1, 20)]
    sample = shot_sampling(row(directed_cuts=cuts))
    assert len(sample['frame_indices']) == 24
    assert sample['uncovered_camera_windows']
    assert all(0 <= frame < 240 for frame in sample['frame_indices'])
    assert all(window in sample['camera_windows'] for window in sample['uncovered_camera_windows'])


def test_legacy_shot_without_cut_metadata_still_samples():
    sample = shot_sampling(row())
    assert len(sample['frame_indices']) == 24
    assert sample['frame_indices'][0] == 0 and sample['frame_indices'][-1] == 239
    assert not sample.get('camera_windows')


def test_observed_transition_without_actor_gets_neighboring_frames_and_deduplicates_planned_cut():
    observed = shot_sampling(row(diagnostics=dict(transitions=[5.0])))
    assert {119, 120, 121} <= set(observed['frame_indices'])
    assert len(observed['camera_windows']) == 1
    mixed = shot_sampling(row(directed_cuts=[0.5], diagnostics=dict(transitions=[5.0])))
    assert {119, 120, 121} <= set(mixed['frame_indices'])
    assert len(mixed['camera_windows']) == 1


def test_real_review_freeze_receives_camera_coverage_and_actual_frame_indices(tmp_path):
    sampled = shot_sampling(row(directed_cuts=[i / 20 for i in range(1, 20)]))
    calls = []
    review = SimpleNamespace(freeze=lambda *args, **kwargs: calls.append((args, kwargs)) or {'id': 'intent'})
    previews = ProductionShotPreviews(Store(tmp_path / 'review.db'), None, review)
    preview = dict(id='preview', owner='owner', project_id='project', deadline_at=time.time() + 600,
                   narration='', visual_relation='看队列关系', review_sampling=sampled)
    previews._freeze_review(preview, {'sha256': 'a' * 64}, None)
    options = calls[0][1]
    assert options['frame_indices'] == sampled['frame_indices']
    assert '实际抽帧窗口' in options['visual_relation']
    assert '窗口缺证' in options['visual_relation']


def test_cut_at_shot_boundary_reports_missing_neighbor_as_insufficient():
    sampled = shot_sampling(row(directed_cuts=[0]))
    window, = sampled['camera_windows']
    assert window['complete'] is False
    assert window in sampled['uncovered_camera_windows']
