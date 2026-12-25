"""Only verified symptom references can establish tagged issue coverage."""
from copy import deepcopy

import pytest

from video_workbench.production_revision_evidence import revision_issues, revision_selection


def samples(*numbers):
    return [dict(frame_id=f'frame-{i:03}', time_seconds=n / 24) for i, n in enumerate(numbers)]


def test_symptoms_survive_a_wide_action_and_other_gestures():
    frames = samples(0, 26, 27, 28, 29, 41, 42, 43, 84, 85, 88, 89, 90, 91, 116, 117,
                     161, 196, 198, 199, 249, 250, 272, 274)
    ids = [f['frame_id'] for f in frames]
    issues = revision_issues([
        dict(issue_id='edge', severity='minor', frame_ids=ids[13:19],
             problem='【人物结构】异常帧[frame-017,frame-018] 对照帧[frame-016] 袖根边缘断开。')],
        beats=[dict(beat_status='needs_revision', evidence_frame_ids=ids[:9])])
    original = deepcopy(issues)
    legacy = revision_selection(issues, frames, context_frames=[28, 272])
    selected = revision_selection(issues, frames, context_frames=[28, 272], prefer_symptoms=True)
    assert legacy['frame_ids'] == [ids[i] for i in [3, 4, 15, 22]]
    assert selected['frame_ids'] == [ids[i] for i in [4, 16, 17, 18]]
    assert selected['covered_issue_indices'] == [0, 1]
    assert set(legacy) == set(selected)
    assert original == issues


@pytest.mark.parametrize('label', [
    '异常帧[frame-999]',                   # Not sampled
    '异常帧[frame-001]',                   # Sampled but not cited by this issue
    '对照帧[frame-000]',                   # Normal only
    '异常帧[frame-000] 对照帧[frame-000]',  # Contradictory
    '异常帧[frame-000',                    # Truncated
    '异常帧[]',
])
def test_invalid_symptoms_are_insufficient_even_when_another_issue_selects_the_reference(label):
    frames = samples(10, 40, 70)
    bad = dict(problem=label, frame_ids=['frame-000', 'frame-999'], severity='major')
    selected = revision_selection([bad], frames, context_frames=[10, 70], prefer_symptoms=True)
    assert selected['frame_ids'] == []
    assert selected['insufficient_evidence_issue_indices'] == [0]
    other = dict(problem='异常帧[frame-000]', frame_ids=['frame-000'])
    selected = revision_selection([bad, other], frames, prefer_symptoms=True)
    assert selected['covered_issue_indices'] == [1]
    assert selected['insufficient_evidence_issue_indices'] == [0]


def test_no_images_never_claim_coverage_and_no_labels_preserve_the_original_selector():
    issues = [dict(problem='遮挡', frame_ids=['frame-000', 'frame-001'])]
    frames = samples(8, 10, 30)
    assert revision_selection(issues, frames, prefer_symptoms=True) == revision_selection(issues, frames)
    selected = revision_selection(issues, [], prefer_symptoms=True)
    assert selected['frame_ids'] == selected['covered_issue_indices'] == []
    assert selected['insufficient_evidence_issue_indices'] == [0]


def test_a_shared_symptom_can_also_cover_a_broad_required_spatial_check():
    frames = samples(3, 9, 18, 26, 45, 49)
    ids = [f['frame_id'] for f in frames]
    issues = revision_issues([
        dict(problem='异常帧［frame-005、frame-005］ 对照帧【frame-000】', frame_ids=ids),
        *[dict(problem=f'异常帧[{k}]', frame_ids=[k], severity='major') for k in ids[1:4]]],
        spatial=[dict(id='geometry', status='needs_revision', frame_ids=[ids[0], ids[5]])])
    selected = revision_selection(issues, frames, prefer_symptoms=True)
    assert selected['frame_ids'] == ids[1:4] + [ids[5]]
    assert selected['covered_issue_indices'] == list(range(5))


def test_fifth_defect_is_unassessed_even_if_its_contrast_is_present():
    frames = samples(1, 4, 8, 9, 17)
    ids = [f['frame_id'] for f in frames]
    issues = [dict(problem=f'异常帧[{k}]', severity='major', frame_ids=[k]) for k in ids]
    issues[-1].update(frame_ids=[ids[0], ids[-1]], problem='异常帧[frame-004] 对照帧[frame-000]')
    selected = revision_selection(issues, frames, prefer_symptoms=True)
    assert selected['frame_ids'] == ids[:4]
    assert selected['covered_issue_indices'] == [0, 1, 2, 3]
    assert selected['unassessed_issue_indices'] == selected['blocking_unassessed_issue_indices'] == [4]


@pytest.mark.parametrize('source', ['beat', 'spatial'])
def test_advisory_only_reorders_cited_required_check_images(source):
    frames = samples(3, 9, 18, 26, 45, 49, 55)
    ids = [f['frame_id'] for f in frames]
    issues = [dict(source=source, frame_ids=ids[:3])]
    hints = [dict(problem='异常帧[frame-003,frame-002] 对照帧[frame-001]', frame_ids=ids[1:4])]
    context = [45, 49, 55]
    before = revision_selection(issues, frames, context_frames=context, advisory=hints)
    assert before['frame_ids'] == [ids[1], *ids[4:]]
    result = revision_selection(issues, frames, context_frames=context, advisory=hints, prefer_symptoms=True)
    assert result['frame_ids'] == [ids[2], *ids[4:]]
    assert result['covered_issue_indices'] == [0]
    assert not result['unassessed_issue_indices']
    hints[0]['frame_ids'] = [ids[3]]
    assert revision_selection(issues, frames, context_frames=context, advisory=hints, prefer_symptoms=True) == before


def test_missing_required_evidence_blocks_even_when_another_issue_has_an_image():
    issues = [dict(source='beat', frame_ids=['absent']),
              dict(problem='异常帧[frame-000]', frame_ids=['frame-000']),
              dict(problem='对照帧[frame-000]', severity='major', frame_ids=['frame-000']),
              dict(problem='异常帧[frame-001]', severity='minor', frame_ids=['frame-001'])]
    result = revision_selection(issues, samples(3), prefer_symptoms=True)
    assert result['covered_issue_indices'] == [1]
    assert result['insufficient_evidence_issue_indices'] == [0, 2, 3]
    assert result['blocking_unassessed_issue_indices'] == [0, 2]


def test_review_pins_marked_problem_instead_of_normal_middle_frame():
    from video_workbench.production_shot_sampling import _prior_frames, revision_checks
    frames = [dict(frame_id=f'frame-{i:03d}', time_seconds=n/24)
              for i, n in enumerate([10, 20, 30])]
    issue = dict(frame_ids=[x['frame_id'] for x in frames],
                 problem='异常帧[frame-002] 对照帧[frame-001] 物件在 frame-002 断开')
    prior = dict(review_symptoms='v1', review_progress=dict(clip=dict(frames=frames, issues=[issue])))
    pinned, concerns, missing = _prior_frames(prior)
    assert pinned == [10, 20, 30] and not missing
    checks, anchors = revision_checks(dict(concerns=concerns), 1)
    assert anchors == {'revision_pose_1': [30]}
    assert 'frame-' not in checks[0]['description']
    issue['problem'] = '异常帧[frame-999] 对照帧[frame-001]'
    assert _prior_frames(prior)[2]
    prior.pop('review_symptoms')
    assert _prior_frames(prior)[1][0]['frame'] == 20


def test_first_frame_is_valid_symptom():
    from video_workbench.production_shot_sampling import _prior_frames
    prior = dict(review_symptoms='v1', review_progress=dict(clip=dict(
        frames=[dict(frame_id='frame-000', time_seconds=0)],
        issues=[dict(frame_ids=['frame-000'], problem='异常帧[frame-000] 轮廓异常')])))
    assert _prior_frames(prior) == ([0], [dict(frame=0, problem='轮廓异常')], False)
