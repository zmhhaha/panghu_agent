"""Revision evidence budgets frames per blocking issue without dropping the rest."""
from types import SimpleNamespace

from video_workbench.production_revision_evidence import select_revision_frames
from video_workbench.production_shot_previews import ProductionShotPreviews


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
