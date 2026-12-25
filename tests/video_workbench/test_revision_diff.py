"""Scope changes in reviewed MP4s without treating pixel changes as a verdict."""

import io
import json
import shutil
import subprocess

import numpy as np
import pytest

from video_workbench import production_revision_diff as diff


def compare(before=b'original', after=b'revision', *, count=8, cuts=(3, 6), issues=(3,)):
    return diff.revision_diff(before, after, frame_count=count, action_cuts=list(cuts),
                              issue_frames=list(issues))


@pytest.mark.parametrize('options', [
    dict(before=b''), dict(after=None), dict(count=True), dict(count=0), dict(count=92 * 24 + 1),
    dict(cuts=[-1]), dict(cuts=[8]), dict(issues=[3.5]), dict(issues=[True]), dict(issues=[8]),
])
def test_bad_arguments_never_start_decode(monkeypatch, options):
    monkeypatch.setattr(diff, '_decode', lambda *a: pytest.fail('unexpected decode'))
    assert compare(**options) == dict(status='unavailable', reason='invalid_input')


@pytest.mark.parametrize('error, reason', [
    (FileNotFoundError(), 'decode_failed'),
    (subprocess.TimeoutExpired('ffmpeg', 1), 'timeout'),
    (subprocess.CalledProcessError(1, 'ffmpeg'), 'decode_failed'),
])
def test_decoder_failure_is_not_no_change(monkeypatch, error, reason):
    def fail(*args):
        raise error
    monkeypatch.setattr(diff, '_decode', fail)
    assert compare() == dict(status='unavailable', reason=reason)


def test_bad_timestamp_rejected_even_if_average_rate_and_count_match(monkeypatch):
    info = dict(streams=[dict(width=160, height=90, avg_frame_rate='24/1', time_base='1/48')],
                packets=[dict(pts=n, duration=2) for n in (0, 2, 5, 6, 8, 10, 12, 14)])
    monkeypatch.setattr(diff, '_run', lambda *args: json.dumps(info))
    assert compare() == dict(status='unavailable', reason='invalid_clock')


def test_isolated_noise_and_low_amplitude_differences_ignored():
    before = np.zeros((90, 160, 3), dtype=np.uint8)
    after = before + 10
    after[::4, ::4] = 255
    assert diff._frame_delta(io.BytesIO(before.tobytes()), io.BytesIO(after.tobytes())) == (0, None)


def test_screen_scope_is_unknown_without_issue_evidence():
    before = io.BytesIO(bytes(2 * diff._FRAME_BYTES))
    after = io.BytesIO(b'\xff' * 2 * diff._FRAME_BYTES)
    result = diff._measure(before, after, [0, 1, 2], set(), float('inf'))
    assert result['status'] == 'measured' and result['risk_frames'] == []
    assert result['outside_changed_frames'] is None
    assert all(shot['targeted'] is None for shot in result['shots'])


def test_risk_samples_are_bounded_and_exclude_the_target():
    before = io.BytesIO(bytes(7 * diff._FRAME_BYTES))
    after = io.BytesIO(b'\xff' * 7 * diff._FRAME_BYTES)
    result = diff._measure(before, after, list(range(8)), {2}, float('inf'))
    assert result['outside_changed_frames'] == 6
    assert result['risk_frames'] == [0, 1, 3, 4]


@pytest.fixture(scope='module')
def renders(tmp_path_factory):
    if not all(shutil.which(cmd) for cmd in ('ffmpeg', 'ffprobe')):
        pytest.skip('FFmpeg not installed')
    tmp = tmp_path_factory.mktemp('revision-diff')

    def make(label, effect='null', rate=24, size='160x90'):
        path = tmp / f'{label}.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi',
                        '-i', f'color=black:s={size}:r={rate}', '-vf', effect,
                        '-frames:v', '8', '-threads', '1', '-c:v', 'mpeg4', str(path)],
                       check=True, timeout=10)
        return path.read_bytes()

    return make('source'), make


def test_real_clips_measure_change_on_first_frame_after_cut(renders):
    baseline, make = renders
    revision = make('local', "drawbox=20:10:32:24:white:t=fill:enable='between(n,3,4)'")
    result = compare(baseline, revision)
    assert result['status'] == 'measured' and result['changed_frames'] == 2
    assert result['outside_changed_frames'] == 0 and result['risk_frames'] == []
    assert [s['changed_frames'] for s in result['shots']] == [0, 2, 0]
    assert result['shots'][1]['targeted']
    assert result['shots'][1]['changed_box'] == [20, 10, 52, 34]
    json.dumps(result)


def test_real_clips_flag_large_change_in_an_unrelated_shot(renders):
    baseline, make = renders
    revision = make('other', "drawbox=30:20:40:30:yellow:t=fill:enable='eq(n,6)'")
    result = compare(baseline, revision)
    assert result['status'] == 'risk' and result['risk_frames'] == [6]
    assert result['outside_changed_frames'] == 1
    assert result['peak_frame'] == 6
    assert compare(baseline, baseline)['changed_frames'] == 0


def test_wrong_clock_or_size_produces_no_difference_claim(renders):
    baseline, make = renders
    for invalid in (b'bad mp4', make('wrong-rate', rate=25), make('wrong-size', size='320x180')):
        assert compare(baseline, invalid)['status'] == 'unavailable'
    assert compare(baseline, baseline, count=7)['status'] == 'unavailable'


def test_new_review_excludes_advisories_and_control_frames_from_targets(monkeypatch):
    from hashlib import sha256
    from video_workbench import production_revision_diff
    from video_workbench.production_shot_previews import _measure_revision, POLICY_REVISION
    manifest = dict(shot_start_frame=50, shot_end_frame=110, frame_window=dict(start_frame=50, end_frame=110))
    frames = [dict(frame_id=f'f{i}', time_seconds=i/24) for i in [10, 30, 40]]
    issues = [dict(problem='异常帧[f30] 对照帧[f10] 遮挡', frame_ids=['f10','f30'],
                   severity='minor', kind='continuity'),
              dict(problem='异常帧[f40] 动作', frame_ids=['f40'], severity='minor', kind='motion')]
    first = dict(review_symptoms='v1', creative_revision_policy=POLICY_REVISION,
                 directed_cuts=[.25, .6], snapshot_manifest=manifest,
                 clip=dict(sha256=sha256(b'first').hexdigest()),
                 review_progress=dict(clip=dict(frames=frames, issues=issues)))
    monkeypatch.setattr(production_revision_diff, 'revision_diff', lambda *args, **kwargs: kwargs)
    row = dict(snapshot_manifest=manifest)
    assert _measure_revision(row, first, b'first', b'new') == dict(
        frame_count=60, action_cuts=[15, 36], issue_frames=[30])
    assert _measure_revision(row, first, b'corrupt', b'new')['status'] == 'unavailable'
