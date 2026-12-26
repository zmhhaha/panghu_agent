"""A supplement can resolve missing observations only for the intended shot."""
from copy import deepcopy

import pytest

from video_workbench.production_context_review import expanded_passed, expanded_plan, passed, plan


def _clip(indices, refs, status='passed'):
    ids = {n: f'frame-{i:03}' for i, n in enumerate(indices)}
    return dict(state='completed', stop_proven=True, issues=[], aesthetics={'style': {'status': 'positive'}},
                frames=[dict(frame_id=ids[n], time_seconds=n / 24) for n in indices],
                visual_checks=[dict(id=k, status=status, frame_ids=[ids[i] for i in positions], reason='Observed')
                               for k, positions in refs.items()])


def _row(shift=0):
    def at(*values):
        return [n + shift for n in values]

    indices = at(0, 26, 27, 28, 29, 41, 42, 43, 84, 88, 89, 90, 91, 116, 117,
                 161, 196, 198, 199, 249, 250, 271, 272, 274)
    refs = dict(spatial_structure=at(0, 29, 42, 84, 161, 196, 198, 199),
                revision_pose_2=at(28, 90, 91, 116, 117, 161, 196, 198, 199, 271, 272, 274),
                staged_beat_1=at(0, 26))
    checks = [dict(id=k, description=f'Check {k}.') for k in refs]
    clip = _clip(indices, refs, 'insufficient_evidence')
    clip['visual_checks'][-1]['status'] = 'passed'
    return dict(review_sampling=dict(incomplete=False, frame_indices=indices, action_cuts=at(85, 199)),
                snapshot_manifest=dict(frame_window=dict(start_frame=80, end_frame=355 + shift),
                                       shot_start_frame=80, shot_end_frame=355 + shift),
                review_progress=dict(clip=clip), required_visual_checks=checks[:1],
                review_intent=dict(required_visual_checks=checks, frame_indices=indices.copy()),
                revision_check_frames=dict(revision_pose_2=at(28, 91, 116, 117, 161, 196, 198, 272)))


@pytest.mark.parametrize('shift', [0, 17])
def test_target_shared_gap_in_one_view_and_keep_citations(shift):
    row = _row(shift)
    before = deepcopy(row)
    p = plan(row)
    assert [c['id'] for c in p['checks']] == ['spatial_structure', 'revision_pose_2']
    assert all(f"Check {c['id']}." in c['description'] for c in p['checks'])
    assert len(p['frame_indices']) == 24
    new = set(p['frame_indices']) - set(row['review_sampling']['frame_indices'])
    assert len(new) == 8 and all(161 + shift < n < 196 + shift for n in new)
    assert all({178 + shift, 190 + shift, 193 + shift} <= set(a) for a in p['required_frames'].values())
    assert set(row['revision_check_frames']['revision_pose_2']) <= set(p['required_frames']['revision_pose_2'])
    assert passed(row, p, _clip(p['frame_indices'], p['required_frames']))
    assert before == row


@pytest.mark.parametrize('change', [
    'needs_revision', 'lost_anchor', 'passed', 'issue', 'incomplete', 'frame', 'cut', 'transition',
    'incoming', 'oversized', 'unknown', 'no_budget', 'different_intent',
])
def test_no_supplement_for_unresolved_damage_or_unreliable_scope(change):
    row = _row()
    clip = row['review_progress']['clip']
    sampling = row['review_sampling']
    if change == 'needs_revision':
        clip['visual_checks'][-1]['status'] = 'needs_revision'
    if change == 'lost_anchor':
        row['revision_check_frames']['revision_pose_2'].append(155)
    if change == 'passed':
        for check in clip['visual_checks']:
            check.update(status='passed')
    if change == 'issue':
        clip['issues'] = [dict(kind='motion', severity='minor')]
    if change == 'incomplete':
        sampling['incomplete'] = True
    if change == 'frame':
        clip['frames'][2]['time_seconds'] += 1/24
    if change == 'cut':
        sampling['action_cuts'] = [20, 39, 75, 95, 165, 191, 210]
    if change == 'transition':
        row['diagnostics'] = dict(transitions=[n/24 for n in (20, 39, 75, 95, 165, 191, 210)])
    if change == 'incoming':
        row['snapshot_manifest']['incoming_transition'] = dict(end_frame=81)
    if change == 'oversized':
        row['review_intent']['required_visual_checks'][0]['description'] = 'x' * 1500
    if change == 'unknown':
        clip['visual_checks'][0]['frame_ids'].append('missing')
    if change == 'no_budget':
        row['revision_check_frames']['revision_pose_2'] = sampling['frame_indices'].copy()
    if change == 'different_intent':
        row['review_intent']['frame_indices'].pop()
    assert plan(row) == {}


@pytest.mark.parametrize('change', [
    'missing', 'issue', 'adverse', 'gap', 'contact', 'status', 'extra', 'unknown', 'reused_id', 'moved',
    'stale_plan', 'unstopped', 'omitted_check', 'dropped_anchor', 'wrong_images',
])
def test_all_supplemental_frames_and_passed_checks_required(change):
    row = _row()
    p = plan(row)
    check = _clip(p['frame_indices'], p['required_frames'])
    if change == 'missing':
        check['frames'].pop()
    if change == 'issue':
        check['issues'] = [dict(kind='motion', severity='minor')]
    if change == 'adverse':
        check['aesthetics']['style']['status'] = 'visible_harm'
    if change in ('gap', 'contact'):
        position = 178 if change == 'gap' else 190
        check['visual_checks'][0]['frame_ids'].remove(check['frames'][p['frame_indices'].index(position)]['frame_id'])
    if change == 'status':
        check['visual_checks'][1]['status'] = 'insufficient_evidence'
    if change == 'extra':
        check['visual_checks'].append(check['visual_checks'][1])
    if change == 'unknown':
        check['visual_checks'][0]['frame_ids'].append('missing')
    if change == 'reused_id':
        check['frames'][2]['frame_id'] = check['frames'][1]['frame_id']
    if change == 'moved':
        check['frames'][1]['time_seconds'] += 0.01
    if change == 'stale_plan':
        p['required_frames']['spatial_structure'].pop()
    if change == 'unstopped':
        check['stop_proven'] = False
    if change == 'omitted_check':
        check['visual_checks'].pop()
    if change == 'dropped_anchor':
        check['visual_checks'][1]['frame_ids'].pop(0)
    if change == 'wrong_images':
        check['frames'] = row['review_progress']['clip']['frames']
    assert passed(row, p, check) is False


def _multi_view(shift=0):
    def at(*values):
        return [n + shift for n in values]

    indices = at(0, 19, 20, 41, 57, 82, 108, 113, 114, 142, 153, 182, 202, 213, 226,
                 227, 246, 255, 268, 281, 290, 307, 308, 334)
    refs = dict(space=at(0, 19, 20, 41, 57, 268, 281, 290, 307, 308, 334))
    checks = [dict(id='space', description='Check the release, landing and recovery.')]
    return dict(review_sampling=dict(incomplete=False, frame_indices=indices, action_cuts=at(114, 227),
                    visual_motion_windows=[dict(frame=n, kind='motion') for n in at(19, 108, 142, 202, 255, 290)]),
                snapshot_manifest=dict(frame_window=dict(start_frame=587, end_frame=922 + shift),
                                       shot_start_frame=587, shot_end_frame=922 + shift),
                diagnostics=dict(transitions=[(308 + shift)/24]), required_visual_checks=checks,
                review_intent=dict(required_visual_checks=checks, frame_indices=indices.copy()),
                review_progress=dict(clip=_clip(indices, refs, 'insufficient_evidence')))


def _prior(row):
    p = plan(row)
    return dict(plan=p, result=dict(state='completed', clip=_clip(p['frame_indices'], p['required_frames'],
                                                               'insufficient_evidence')))


@pytest.mark.parametrize('shift', [0, 12])
def test_multiple_views_keep_required_samples_and_share_the_remaining_slots(shift):
    row = _multi_view(shift)
    prior = plan(row)
    initial = expanded_plan(row)
    row['context_review'] = _prior(row)
    before = deepcopy(row)
    expanded = expanded_plan(row)
    assert before == row and initial == expanded and plan(row) == prior
    assert expanded['frame_indices'] == sorted(set(expanded['frame_indices']))
    assert len(expanded['frame_indices']) == 24
    required = set(expanded['required_frames']['space'])
    old = set(prior['required_frames']['space'])
    assert old <= required
    extra = {n - shift for n in required - old}
    assert {3, 6, 9, 12, 16} <= extra
    assert len([n for n in extra if 268 < n < 307]) == 5
    report = _clip(expanded['frame_indices'], expanded['required_frames'])
    assert expanded_passed(row, expanded, report)
    assert not passed(row, expanded, report)
    assert not expanded_passed(row, prior, report)
    report['visual_checks'][0]['frame_ids'].remove(report['frames'][2]['frame_id'])
    assert not expanded_passed(row, expanded, report)


@pytest.mark.parametrize('change', ['veto', 'already_passed', 'unstopped', 'issue', 'shifted', 'changed_plan',
                                    'adverse', 'pending', 'primary_veto', 'altered_clock'])
def test_expansion_rejects_adverse_or_unverified_previous_evidence(change):
    row = _multi_view()
    row['context_review'] = previous = _prior(row)
    report = previous['result']['clip']
    if change == 'veto':
        report['visual_checks'][0]['status'] = 'needs_revision'
    if change == 'already_passed':
        report['visual_checks'][0]['status'] = 'passed'
    if change == 'unstopped':
        report['stop_proven'] = False
    if change == 'issue':
        report['issues'] = [dict(kind='motion', severity='minor')]
    if change == 'shifted':
        report['frames'][0]['time_seconds'] += 1/24
    if change == 'changed_plan':
        previous['plan']['required_frames']['space'].pop()
    if change == 'adverse':
        report['aesthetics']['style']['status'] = 'visible_harm'
    if change == 'pending':
        previous['result']['state'] = 'running'
    if change == 'primary_veto':
        row['review_progress']['clip']['visual_checks'][0]['status'] = 'needs_revision'
    if change == 'altered_clock':
        row['review_intent']['frame_indices'].pop()
    assert expanded_plan(row) == {}


def test_no_expansion_when_the_same_view_is_already_covered_or_both_sides_span_a_cut():
    row = _multi_view()
    row['review_sampling']['action_cuts'] = []
    row['diagnostics']['transitions'] = []
    assert plan(row) and not expanded_plan(row)
    row['review_sampling']['action_cuts'] = [10, 30, 50, 110, 220, 270, 284, 300, 308]
    assert plan(row) and not expanded_plan(row)
