"""Regression for cross-action character structure evidence on the clip clock."""
import pytest

from video_workbench.production_shot_sampling import revision_checks, shot_sampling


# De-identified timing from a 275-frame preview: opening a book around F124,
# then raising a pen at F168-198. The first review cited the latter only.
CITED = [168, 169, 188, 190, 191, 198]
BOOK = set(range(117, 138))


def case(count=275):
    return dict(
        snapshot_manifest=dict(frame_window=dict(start_frame=0, end_frame=count),
            shot_start_frame=0, shot_end_frame=count),
        actor_motion_review=True, character_motion_review_version='visual-2',
        diagnostics=dict(motion_peak_frames=[17, 52, 124, 168, 190, 252]),
    )


def original_review(problem='【人物结构】提笔时上臂与肩部连接被遮挡'):
    frames = [dict(frame_id=f'f{n}', time_seconds=n / 24) for n in CITED]
    return dict(clip=dict(frames=frames, issues=[dict(
        frame_ids=[f'f{n}' for n in CITED], problem=problem)]))


def test_structure_revision_keeps_book_and_cited_evidence_in_both_passes():
    row = case()
    initial = shot_sampling(row)
    assert len(initial['frame_indices']) == 24
    assert BOOK.intersection(initial['frame_indices'])
    review = original_review()
    blind = shot_sampling(row, dict(review_sampling=initial, review_progress=review))
    professional = shot_sampling(row, dict(review_sampling=blind, review_progress={}))
    for sampling in (blind, professional):
        selected = set(sampling['frame_indices'])
        assert len(selected) == 24
        assert set(CITED) <= selected
        anchors = set(sampling['structure_anchors'])
        assert anchors & BOOK
        assert anchors <= selected
        checks, check_anchors = revision_checks(sampling, 2)
        assert checks
        assert anchors <= set().union(*(set(v) for v in check_anchors.values()))
        assert set(CITED).intersection(set().union(*(set(v) for v in check_anchors.values())))


def test_original_case_wording_also_activates_structure_review():
    row = case()
    initial = shot_sampling(row)
    review = original_review('7秒伸手时袖子从肩位斜向肘部。' + '姿势描述。' * 35 + '上臂看起来从胸口中段伸出，难以辨认它与远肩的连接。')
    revised = shot_sampling(row, dict(review_sampling=initial, review_progress=review))
    assert BOOK.intersection(revised['structure_anchors'])
    checks, anchors = revision_checks(revised, 2)
    assert set(revised['structure_anchors']) <= set().union(*(set(v) for v in anchors.values()))
    assert '不同动作' in checks[0]['description']


@pytest.mark.parametrize('variant', ['no_actor', 'ordinary', 'legacy'])
def test_structure_review_is_not_enabled_for_unrelated_or_old_cases(variant):
    row = case()
    initial = shot_sampling(row)
    review = original_review()
    if variant == 'no_actor':
        row.pop('actor_motion_review')
    elif variant == 'legacy':
        row.pop('character_motion_review_version')
    else:
        review = original_review('纸张边缘颜色不一致')
    revised = shot_sampling(row, dict(review_sampling=initial, review_progress=review))
    assert not revised.get('structure_anchors')
    assert len(revised['frame_indices']) == 24
    assert set(CITED) <= set(revised['frame_indices'])


def test_structure_review_marks_no_check_slots_incomplete():
    row = case()
    initial = shot_sampling(row)
    revised = shot_sampling(row, dict(review_sampling=initial, review_progress=original_review()))
    checks, anchors = revision_checks(revised, 0)
    assert checks == [] and anchors == {}
    assert revised['incomplete']


def test_structure_revision_cannot_claim_complete_when_cited_frames_exceed_budget():
    row = case()
    frames = [dict(frame_id=f'f{n}', time_seconds=n / 24) for n in range(25)]
    prior = dict(review_sampling=shot_sampling(row), review_progress=dict(clip=dict(
        frames=frames, issues=[dict(frame_ids=[f'f{n}' for n in range(25)],
                                   problem='【人物结构】肩臂连接异常')])) )
    revised = shot_sampling(row, prior)
    assert len(revised['frame_indices']) == 24
    assert revised['incomplete']


def test_short_clip_never_samples_outside_its_frame_budget():
    row = case(8)
    row['diagnostics'] = dict(motion_peak_frames=[2, 5])
    initial = shot_sampling(row)
    prior = dict(review_sampling=initial, review_progress=dict(clip=dict(
        frames=[dict(frame_id='f5', time_seconds=5 / 24)],
        issues=[dict(frame_ids=['f5'], problem='【人物结构】肩臂连接异常')])))
    revised = shot_sampling(row, prior)
    assert revised['frame_indices'] == list(range(8))
    assert 5 in revised['pinned']


def test_cross_action_anchors_respect_observable_shot_boundaries():
    row = case()
    row['snapshot_manifest'].update(shot_start_frame=100, shot_end_frame=220,
                                    incoming_transition=dict(end_frame=110))
    row['directed_cuts'] = [.5]
    initial = shot_sampling(row)
    revised = shot_sampling(row, dict(review_sampling=initial, review_progress=original_review()))
    assert BOOK.intersection(revised['structure_anchors'])
    assert all(110 <= n < 220 for n in revised['structure_anchors'])
    checks, _ = revision_checks(revised, 2)
    assert '机位' in checks[0]['description']


def test_original_unmarked_issue_is_recognized():
    problem = (
        '7.000至7.042秒伸手时，执笔侧黄袖从下颌旁的肩位斜向肘部。'
        '7.833至7.958秒笔已举起，袖子靠身体的一端却在胸前偏下处以深色竖边平截，'
        '上方露出一段横向衣纹。8.250秒收肘时仍能看到这个截口。'
        '肘到握笔手的走向清楚，但上臂看起来从胸口中段伸出，难以辨认它与远肩的连接。'
    )
    row = case()
    revised = shot_sampling(row, dict(review_sampling=shot_sampling(row),
                                      review_progress=original_review(problem)))
    checks, anchors = revision_checks(revised, 2)
    assert BOOK.intersection(revised['structure_anchors'])
    assert set(revised['structure_anchors']) <= set().union(*(set(v) for v in anchors.values()))
    assert '不同动作' in checks[0]['description']


def test_citing_only_the_fixed_gesture_does_not_approve_a_structure_change():
    from video_workbench.production_preview_choice import compare
    row = case()
    row['directed_cuts'] = [199 / 275]
    review = original_review()
    sampled = shot_sampling(row, dict(review_sampling=shot_sampling(row), review_progress=review))
    assert sampled['structure_anchors'] == [124]
    _, anchors = revision_checks(sampled, 2)
    frames = [dict(frame_id=str(n), time_seconds=n/24) for n in sampled['frame_indices']]
    check = dict(id='revision_pose_1', status='passed', frame_ids=list(map(str, CITED)))
    result = dict(review_sampling=sampled, revision_check_frames=anchors,
        review_progress=dict(clip=dict(visual_checks=[check], frames=frames, issues=[]),
            comparison=dict(aligned_frames=frames, baseline=review['clip'] | {'frames': frames})))
    assert not compare(result)['improved']
    check['frame_ids'].append('124')
    assert compare(result)['improved']
    anchors['revision_pose_1'].remove(124)
    assert not compare(result)['improved']
