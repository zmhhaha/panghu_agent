"""Regression tests for motion coverage within the 24-frame shot review budget."""
from types import SimpleNamespace

import pytest

from video_workbench import production_media_diagnostics as diagnostics
from video_workbench.production_creative_revision import POLICY_REVISION
from video_workbench.production_shot_sampling import shot_sampling


def _row(count=275):
    return dict(review_motion_coverage='v1', snapshot_manifest=dict(
        frame_window=dict(start_frame=100, end_frame=100 + count),
        shot_start_frame=100, shot_end_frame=100 + count))


def test_reuse_luma_without_changing_legacy_diagnostics(monkeypatch):
    log = b''.join(b'lavfi.signalstats.YDIF=%s\n' % x for x in (b'0', b'3.2', b'12'))
    calls = []

    def run(cmd, **kwargs):
        calls.append(kwargs['input'])
        return SimpleNamespace(returncode=0, stderr=log)

    monkeypatch.setattr(diagnostics.subprocess, 'run', run)
    expanded = diagnostics.analyze(b'clip', include_motion=True)
    assert calls == [b'clip']
    assert expanded.pop('motion_deltas') == [0, 3.2, 12]
    assert expanded == diagnostics.analyze(b'clip')


def test_motion_interior_covered_while_retaining_cuts_and_key_beats():
    row = dict(_row(), actor_motion_review=True, character_motion_review_version='visual-2',
        diagnostics=dict(motion_peak_frames=[28, 90, 93, 161, 196, 272],
            motion_deltas=[8 if 161 < n < 196 else .5 for n in range(275)]),
        staged_review_binding=dict(start_frame=100, end_frame=375, beats=[
            dict(start_fraction=0, end_fraction=1, cue_fraction=n / 275,
                 technique_priority='key') for n in (42, 117, 250)]),
        directed_cuts=[85 / 275, 199 / 275])
    sample = shot_sampling(row)
    frames = set(sample['frame_indices'])
    assert len(frames) == 24
    assert {0, 28, 42, 84, 85, 90, 117, 161, 196, 198, 199, 250, 272, 274} <= frames
    assert frames.intersection(range(92, 116))
    assert frames.intersection(range(118, 161))
    assert len(frames.intersection(range(162, 196))) >= 2
    assert sample['uncovered_motion_windows'] == [
        w for w in sample['visual_motion_windows'] if not set(w['frames']) <= frames]
    legacy = dict(row)
    legacy.pop('review_motion_coverage')
    assert shot_sampling(legacy) == shot_sampling(dict(row, review_motion_coverage='0'))
    assert not set(shot_sampling(legacy)['frame_indices']).intersection(range(162, 196))


@pytest.mark.parametrize('count', [1, 7, 24, 25, 2208])
def test_silent_no_actor_falls_back_to_time_for_partial_or_absent_curve(count):
    row = _row(count)
    sample = shot_sampling(row)
    assert sample == shot_sampling(dict(row, diagnostics=dict(motion_deltas=[1.] * (count - 1))))
    assert 'visual_motion_windows' not in sample
    frames = sample['frame_indices']
    assert frames == sorted(set(frames))
    assert len(frames) == min(24, count) and frames[0] == 0 and frames[-1] == count - 1


def test_cut_spike_does_not_pull_more_samples_to_the_cut():
    row = _row(241)
    def sample(spike):
        signal = [.7] * 241
        signal[133] = spike
        return shot_sampling(dict(row, diagnostics=dict(
            transitions=[133 / 24], motion_deltas=signal)))['frame_indices']
    assert sample(255) == sample(0)
    assert {132, 133} <= set(sample(255))


def test_revision_pins_override_distribution_and_contact_windows_survive():
    row = dict(_row(), creative_revision_policy=POLICY_REVISION,
        pose_binding=dict(report=dict(events=[dict(code='contact_attach_tip', frame=110)])))
    report = dict(frames=[dict(time_seconds=n / 24, frame_id=str(n)) for n in range(50)],
        issues=[dict(frame_ids=['17', '23'], problem='edge')],
        aesthetics=dict(style=dict(status='positive', frame_ids=['33'])))
    prior = dict(review_progress=dict(clip=report))
    sample = shot_sampling(row, prior)
    assert sample['pinned'] == [17, 23, 33] and not sample['incomplete']
    assert {17, 23, 33, 109, 110, 111} <= set(sample['frame_indices'])
    report['issues'][0]['frame_ids'] = [str(n) for n in range(25)]
    sample = shot_sampling(row, prior)
    assert sample['incomplete'] and len(sample['frame_indices']) == 24
