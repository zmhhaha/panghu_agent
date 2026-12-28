"""Revision evidence budgets frames per blocking issue without dropping the rest."""
import hashlib
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError
from video_workbench.production_revision_evidence import (GROUP_ITEM_SCHEMA, GROUP_SCHEMA,
    group_revision_frames, select_revision_frames)
from video_workbench.production_shot_previews import ProductionShotPreviews


def test_middle_pose_and_neighbors_cover_ordinary_and_beat_findings_together():
    from video_workbench.production_revision_evidence import revision_issues, revision_selection
    frames = [dict(frame_id=str(n), time_seconds=n/24) for n in (48, 60, 96, 107, 108, 109, 120, 140)]
    issues = revision_issues([dict(severity='minor', problem='衣摆露底', frame_ids=['96', '108', '120'])],
        [dict(id='spatial', status='insufficient_evidence', frame_ids=[])],
        [dict(beat_id='open', beat_status='needs_revision', reason='书本离手',
              evidence_frame_ids=['48', '60', '140'])])
    assert [row['source'] for row in issues] == ['ordinary', 'beat']
    selected = revision_selection(issues, frames)
    assert selected['frame_ids'] == ['60', '107', '108', '109']
    assert selected['covered_issue_indices'] == [0, 1]


def test_blocking_issues_get_a_frame_before_extra_or_minor_frames():
    issues = [
        dict(severity='minor', frame_ids=['minor-1']),
        dict(severity='major', frame_ids=['major-1', 'major-2']),
        dict(severity='blocker', frame_ids=['blocker-1']),
        dict(severity='major', frame_ids=['other-1']),
    ]
    selected = select_revision_frames(issues)
    assert selected['frame_ids'] == ['blocker-1', 'major-1', 'other-1', 'major-2']
    assert selected['covered_issue_indices'] == [1, 2, 3]
    assert selected['blocking_unassessed_issue_indices'] == []
    assert selected['unassessed_issue_indices'] == [0]


def test_more_than_four_blocking_issues_leave_the_rest_unassessed():
    issues = [dict(severity='major', frame_ids=[f'frame-{index}']) for index in range(5)]
    selected = select_revision_frames(issues)
    assert selected['frame_ids'] == ['frame-0', 'frame-1', 'frame-2', 'frame-3']
    assert selected['blocking_unassessed_issue_indices'] == [4]
    assert selected['unassessed_issue_indices'] == [4]


def test_one_frame_can_cover_multiple_blocking_issues():
    issues = [
        dict(severity='major', frame_ids=['shared']),
        dict(severity='blocker', frame_ids=['shared']),
    ]
    selected = select_revision_frames(issues)
    assert selected['frame_ids'] == ['shared']
    assert selected['covered_issue_indices'] == [0, 1]
    assert selected['blocking_unassessed_issue_indices'] == []


def test_a_blocking_issue_without_frames_stays_insufficient():
    issues = [
        dict(severity='major', frame_ids=[]),
        dict(severity='major', frame_ids=['frame-1']),
    ]
    selected = select_revision_frames(issues)
    assert selected['frame_ids'] == ['frame-1']
    assert selected['insufficient_evidence_issue_indices'] == [0]
    assert selected['blocking_unassessed_issue_indices'] == []


def test_grouped_revision_plan_covers_remaining_blocking_issues():
    issues = [dict(severity='major', frame_ids=[f'frame-{index}'])
        for index in range(6)]
    plan = group_revision_frames(issues)
    assert plan['schema'] == GROUP_SCHEMA
    assert [group['frame_ids'] for group in plan['groups']] == [
        ['frame-0', 'frame-1', 'frame-2', 'frame-3'], ['frame-4', 'frame-5']]
    assert all(group['schema'] == GROUP_ITEM_SCHEMA for group in plan['groups'])
    assert plan['groups'][0]['covered_issue_indices'] == [0, 1, 2, 3]
    assert plan['groups'][0]['blocking_unassessed_issue_indices'] == [4, 5]
    assert plan['groups'][1]['covered_issue_indices'] == [4, 5]
    assert plan['covered_issue_indices'] == [0, 1, 2, 3, 4, 5]
    assert plan['unassessed_issue_indices'] == []
    assert plan['blocking_unassessed_issue_indices'] == []
    assert plan['exhausted'] is False


def test_groups_preserve_missing_evidence_and_attach_short_clips():
    issues = [
        dict(severity='major', frame_ids=['a', 'b']),
        dict(severity='major', frame_ids=[]),
        dict(severity='major', frame_ids=['c']),
        dict(severity='major', frame_ids=['d']),
        dict(severity='major', frame_ids=['e']),
        dict(severity='major', frame_ids=['f']),
    ]
    def clip(clip_id, issue_indices):
        return dict(clip_id=clip_id, start_frame=0, end_frame=24,
            sha256='a' * 64, mime_type='video/mp4', bytes=1000,
            issue_indices=issue_indices)
    plan = group_revision_frames(issues, clips=[
        clip('clip-a', [0]), clip('clip-b', [5]), clip('clip-c', [1])])
    assert plan['insufficient_evidence_issue_indices'] == [1]
    assert plan['groups'][0]['covered_issue_indices'] == [0, 2, 3, 4]
    assert plan['groups'][0]['clip_ids'] == ['clip-a']
    assert plan['groups'][1]['covered_issue_indices'] == [5]
    assert plan['groups'][1]['clip_ids'] == ['clip-b']
    assert plan['unassigned_clip_ids'] == ['clip-c']
    assert plan['blocking_unassessed_issue_indices'] == [1]
    assert plan['unassessed_issue_indices'] == [1]
    assert plan['unresolved_blocking_issue_indices'] == []
    assert plan['exhausted'] is False
    assert plan['clips'][0]['clip_id'] == 'clip-a'


def test_group_cap_reports_unresolved_blocking_issues():
    issues = [dict(severity='major', frame_ids=[f'frame-{index}'])
        for index in range(6)]
    plan = group_revision_frames(issues, max_frames=1, max_groups=2)
    assert len(plan['groups']) == 2
    assert plan['groups'][0]['frame_ids'] == ['frame-0']
    assert plan['groups'][1]['frame_ids'] == ['frame-1']
    assert plan['unresolved_blocking_issue_indices'] == [2, 3, 4, 5]
    assert plan['blocking_unassessed_issue_indices'] == [2, 3, 4, 5]
    assert plan['exhausted'] is True


def test_grouped_revision_plan_rejects_invalid_clip_evidence():
    issues = [dict(severity='major', frame_ids=['a'])]
    with pytest.raises(ServiceError, match='production_revision_clip_invalid'):
        group_revision_frames(issues, clips=[dict(clip_id='clip-1',
            start_frame=0, end_frame=24, sha256='a' * 64, mime_type='video/mp4',
            bytes=1000, issue_indices=[3])])
    with pytest.raises(ServiceError, match='production_revision_clip_duplicate'):
        group_revision_frames(issues, clips=[dict(clip_id='clip-1', start_frame=0,
            end_frame=24, sha256='a' * 64, mime_type='video/mp4', bytes=1000,
            issue_indices=[0]), dict(clip_id='clip-1', start_frame=24,
            end_frame=48, sha256='b' * 64, mime_type='video/mp4', bytes=1000,
            issue_indices=[0])])
    with pytest.raises(ServiceError, match='production_revision_clip_invalid'):
        group_revision_frames(issues, clips=[dict(clip_id='clip-1',
            start_frame=0, end_frame=24, sha256='a' * 64, mime_type='video/mp4',
            bytes=1000, issue_indices=[])])


def test_correction_uses_selected_frames_and_records_unassessed_issues(monkeypatch):
    captured = {}
    previews = ProductionShotPreviews.__new__(ProductionShotPreviews)
    previews.review = SimpleNamespace(author_frames=lambda intent, output, frame_ids: [
        dict(frame_id=frame_id, time_seconds=index / 24, sha256='a' * 64, raw=b'png')
        for index, frame_id in enumerate(frame_ids)])
    previews.film = SimpleNamespace(start_module=lambda *args, **kwargs:
        captured.update(args=args, kwargs=kwargs))
    from agent_service import film_revision_evidence
    monkeypatch.setattr(film_revision_evidence, 'freeze_revision_evidence',
        lambda *, source, frames: dict(source=source, frames=frames,
            manifest=dict(sha256='b' * 64)))
    first = dict(id='preview-1', version_id='module-1', original_film_sha256='c' * 64,
        clip=dict(sha256='d' * 64, sampling_manifest_sha256='e' * 64),
        snapshot_sha256='f' * 64,
        snapshot_manifest=dict(frame_window=dict(start_frame=0, end_frame=240)),
        review_intent=dict(scene_id='scene-1'),
        review_progress=dict(clip=dict(sampling_manifest_sha256='e' * 64, issues=[
            dict(severity='major', frame_ids=['major-1', 'major-2']),
            dict(severity='blocker', frame_ids=['blocker-1']),
            dict(severity='minor', frame_ids=['minor-1']),
            dict(severity='major', frame_ids=['extra-1']),
            dict(severity='major', frame_ids=['extra-2']),
            dict(severity='major', frame_ids=['extra-3']),
        ])))
    item = dict(scene_id='scene-1')
    run = dict(id='run-1', owner='owner', project_id='project')
    previews._start_correction(run, item, first, dict(instruction='fix'), 'correction-1')
    assert [frame['frame_id'] for frame in captured['kwargs']['revision_evidence']['frames']
        ] == ['blocker-1', 'major-1', 'extra-1', 'extra-2']
    state = item['shot_preview']['revision_evidence']
    assert state['frame_ids'] == ['blocker-1', 'major-1', 'extra-1', 'extra-2']
    assert state['covered_issue_indices'] == [0, 1, 3, 4]
    assert state['unassessed_issue_indices'] == [2, 5]
    assert state['blocking_unassessed_issue_indices'] == [5]


@pytest.mark.parametrize('end', [301*24, 600*24, 600*24+1])
def test_revision_clips_and_agent_manifest_share_recorded_film_boundary(end):
    from agent_service.film_revision_evidence import freeze_revision_evidence

    issues=[dict(severity='major', frame_ids=['a'])]
    clip=dict(clip_id='late', start_frame=end-24, end_frame=end,
              sha256='a'*64, mime_type='video/mp4', bytes=256, issue_indices=[0])
    source=dict(run_id='r', scene_id='s', module_version_id='m', preview_id='preview',
                film_sha256='b'*64, preview_sha256='c'*64, preview_snapshot_sha256='d'*64,
                sampling_manifest_sha256='e'*64, frame_window=dict(start_frame=end-24, end_frame=end))
    raw=bytes((137,80,78,71,13,10,26,10))+b'fixture'
    frame=dict(frame_id='a', time_seconds=.5, raw=raw, sha256=hashlib.sha256(raw).hexdigest())
    if end>600*24:
        with pytest.raises(ServiceError, match='production_revision_clip_invalid'):
            group_revision_frames(issues, clips=[clip])
        with pytest.raises(ServiceError, match='film_revision_evidence_invalid'):
            freeze_revision_evidence(source=source, frames=[frame])
    else:
        assert group_revision_frames(issues, clips=[clip])['groups'][0]['clip_ids']==['late']
        assert freeze_revision_evidence(source=source, frames=[frame])['manifest']['source']==source
