"""Automatic touch-up preserves strengths and explicit instructions."""
from copy import deepcopy
import json

import pytest

from video_workbench.production_creative_revision import (
    POLICY_REVISION, REVIEW_PRIORITIES, REPAIR_PRIORITIES, add_optional_field, append_optional_text,
    partition_findings, scene_strengths,
)
from video_workbench.production_preview_choice import compare
from video_workbench.production_refinement_driver import ProductionRefinementDriver
from video_workbench.production_refinement_service import ProductionRefinementService
from video_workbench.production_shot_sampling import revision_checks, shot_sampling
from test_production_shot_previews import preview_flow


def brief_overlap(**changes):
    return dict(dict(issue_id='overlap', severity='minor', kind='clarity', frame_ids=['before', 'mid', 'after'],
        start_seconds=1, end_seconds=2, problem='【短暂遮字】异常帧[mid] 对照帧[before,after] 笔杆经过旧字，前后可读，不影响理解。',
        change_target='保持自然握姿。'), **changes)


@pytest.mark.parametrize('change', [
    dict(severity='major'), dict(required=True), dict(beat_id='beat'), dict(technique_priority='key'),
    dict(source='spatial'), dict(source='beat'), dict(check='subtitle_clipping'), dict(kind='continuity'),
    dict(problem='遮住关键教学信息'), dict(problem='看起来在点读上一行，动作语义有误'),
    dict(problem='持续遮字无法读完'), dict(problem='【短暂遮字】异常帧[mid] 对照帧[before]'),
    dict(frame_ids=['mid', 'before', 'after']), dict(frame_ids=['before', 'mid', 'other', 'after']),
    dict(kind='composition', problem='【人物结构】手腕变形'), dict(kind='motion', problem='【动作物理】悬空握物'),
])
def test_ambiguity_and_required_checks_remain_actionable(change):
    issue = brief_overlap(**change)
    assert partition_findings([issue]) == ([issue], [])


def test_incidental_word_overlap_keeps_original_without_repair_or_new_recheck(preview_flow):
    flow = preview_flow
    assert flow.advance()
    issue = brief_overlap()
    first = flow.saved['original']
    first.update(status='completed', creative_revision_policy=POLICY_REVISION, clip={},
                 review_progress=dict(clip=dict(issues=[issue], frames=[
                     dict(frame_id=k, time_seconds=1 + i/2) for i, k in enumerate(issue['frame_ids'])])))
    assert not flow.advance() and not flow.calls
    assert flow.item['shot_preview']['selected_version_id'] == 'original'
    assert flow.item['shot_preview']['advisory_issues'] == [issue]
    row = dict(snapshot_manifest=dict(frame_window=dict(start_frame=0, end_frame=60)))
    sample = shot_sampling(row, first)
    assert not sample['concerns'] and not sample['pinned']
    first['review_progress']['clip']['visual_checks'] = [
        dict(id='required', status='needs_revision', frame_ids=['mid'], problem='必须能看清当前公式')]
    sample = shot_sampling(row, first)
    checks, anchors = revision_checks(sample, 1, check_action=True)
    assert anchors == dict(revision_pose_1=[36])
    assert '必须能看清当前公式' in checks[0]['description'] and '扭曲' in checks[0]['description']


def test_whole_film_filters_only_automatic_ordinary_overlap():
    context = dict(film=dict(scenes=[dict(start_seconds=0, end_seconds=3)]),
                   repair_priorities=REPAIR_PRIORITIES)
    state = dict(context=context, kind='automatic', creative_revision_policy=POLICY_REVISION,
                 request=dict(items=[]), review=dict(issues=[brief_overlap()], limitations=[]))
    assert ProductionRefinementService._first_changed(state) is None
    harmful = brief_overlap(problem='持续遮住当前教学公式，无法理解')
    state['review']['issues'].append(harmful)
    assert ProductionRefinementService._first_changed(state) == 0
    automatic = json.loads(ProductionRefinementDriver._instruction(context, state, 0))
    assert automatic['observed_issues'] == [harmful]
    assert REPAIR_PRIORITIES in automatic['task']
    state['kind'] = 'user_requested'
    explicit = json.loads(ProductionRefinementDriver._instruction(context, state, 0))
    assert explicit['observed_issues'] == state['review']['issues']


@pytest.mark.parametrize('change', [
    dict(kind='motion', problem='手臂扭曲'), dict(kind='composition', problem='手臂扭曲'),
    dict(kind='motion', problem='拿起道具时手穿过了它'), dict(kind='clarity', problem='持续遮住关键教学文字'),
    dict(kind='continuity', problem='关键信息丢失'), dict(kind='composition', problem='【动作物理】道具悬空'),
])
def test_several_fixed_details_cannot_pay_for_action_or_meaning_loss(change):
    old = dict(issues=[dict(severity='major', kind='composition'), brief_overlap()])
    new = dict(issues=[brief_overlap(**change)])
    second = dict(creative_revision_policy=POLICY_REVISION, review_intent=dict(review_priorities=REVIEW_PRIORITIES),
                  review_progress=dict(clip=new, comparison=dict(baseline=old, aligned_frames=['same'])))
    assert not compare(second, mandatory=True)['improved']
    new.update(issues=[brief_overlap()])
    result = compare(second, mandatory=True)
    assert result['improved'] and result['after'] == 0
    new.update(visual_checks=[dict(id='key', status='needs_revision')])
    assert not compare(second, mandatory=True)['improved']


def test_shot_repair_retains_action_priority_and_cited_issue(preview_flow):
    flow = preview_flow
    assert flow.advance()
    issue = brief_overlap(kind='motion', problem='【人物结构】手臂扭曲')
    flow.saved['original'].update(status='completed', clip={}, creative_revision_policy=POLICY_REVISION,
        review_intent=dict(review_priorities=REVIEW_PRIORITIES), review_progress=dict(clip=dict(issues=[issue])))
    requests = []
    flow.worker._start_correction = lambda *args: requests.append(args[3])
    assert flow.advance()
    assert REPAIR_PRIORITIES in requests[0]['instruction'] and issue['problem'] in requests[0]['instruction']


def test_only_ordinary_minor_findings_are_advisory():
    issues = [dict(id='minor', severity='minor', kind='motion'),
              dict(id='clarity', severity='minor', kind='clarity'),
              dict(id='required', severity='minor', required=True),
              dict(id='unknown', kind='motion'), dict(id='major', severity='major')]
    actionable, advisory = partition_findings(issues)
    assert [x['id'] for x in advisory] == ['minor']
    assert [x['id'] for x in actionable] == ['clarity', 'required', 'unknown', 'major']


def test_automatic_minor_does_not_trigger_repaint_but_explicit_user_request_does():
    value = dict(kind='automatic', creative_revision_policy=POLICY_REVISION,
        context={'film': {'scenes': [dict(start_seconds=0, end_seconds=5)]}},
        request={'items': []}, review={'issues': [dict(start_seconds=1, end_seconds=2,
                                                         severity='minor', kind='motion')]})
    assert ProductionRefinementService._first_changed(value) is None
    value['kind'] = 'user_requested'
    assert ProductionRefinementService._first_changed(value) == 0
    value['kind'] = 'automatic'
    value['review']['issues'][0]['kind'] = 'clarity'
    assert ProductionRefinementService._first_changed(value) == 0


def test_mandatory_fix_cannot_win_if_cited_strength_disappears():
    frames = [dict(frame_id='old', time_seconds=1)]
    original = dict(frames=frames, issues=[dict(kind='motion', severity='major')],
        aesthetics={'expression': dict(status='positive', frame_ids=['old'])})
    new = dict(frames=[dict(frame_id='new', time_seconds=1)], issues=[],
        aesthetics={'expression': dict(status='advisory', frame_ids=['new'])})
    second = dict(creative_revision_policy=POLICY_REVISION,
        review_progress=dict(clip=new, comparison=dict(baseline=deepcopy(original), aligned_frames=frames)))
    choice = compare(second, dict(review_progress={'clip': original}), mandatory=True)
    assert not choice['improved']
    new['aesthetics']['expression']['status'] = 'positive'
    assert compare(second, dict(review_progress={'clip': original}), mandatory=True)['improved']


def test_major_issue_and_lost_strength_leave_selection_unresolved(preview_flow):
    flow = preview_flow
    assert flow.advance()
    assert flow.advance()
    original = dict(frames=[dict(frame_id='old', time_seconds=1)],
        issues=[dict(severity='major', kind='motion', frame_ids=['old'])],
        aesthetics={'expression': dict(status='positive', frame_ids=['old'])})
    flow.saved['original'].update(status='completed', clip={}, creative_revision_policy=POLICY_REVISION,
                                 review_progress={'clip': original})
    assert flow.advance()
    assert flow.advance()
    revised = dict(frames=[dict(frame_id='new', time_seconds=1)], issues=[],
        aesthetics={'expression': dict(status='advisory', frame_ids=['new'])})
    flow.saved['revised'].update(status='completed', clip={}, creative_revision_policy=POLICY_REVISION,
        review_progress=dict(clip=revised, comparison=dict(aligned_frames=[dict(time_seconds=1)], baseline=original)))
    assert not flow.advance()
    state = flow.item['shot_preview']
    assert state['status'] == 'needs_input'
    assert not state.get('selected_version_id')
    assert flow.item['module_version_id'] == 'original'


def test_optional_strengths_never_displace_or_truncate_required_instruction():
    payload = {'task': '必须修复问题', 'observed_issues': [{'problem': 'X' * 100}]}
    original = deepcopy(payload)
    assert not add_optional_field(payload, 'strengths', ['Y' * 100], limit=140)
    assert payload == original
    assert add_optional_field(payload, 'strengths', ['保留'], limit=300)
    assert payload['observed_issues'] == original['observed_issues']
    assert append_optional_text('必须修复', '亮点' * 100, limit=20) == '必须修复'


def test_timeline_strengths_are_limited_to_the_current_scene():
    report = {'aesthetic_batches': [{'review_id': 'r', 'times': {'a': 1, 'b': 7},
        'aesthetics': {'expression': {'status': 'positive', 'frame_ids': ['a', 'b'], 'evidence': 'clear'}}}]}
    result = scene_strengths(report, 0, 5)
    assert len(result) == 1 and result[0]['frame_ids'] == ['a'] and result[0]['global_seconds'] == [1]
