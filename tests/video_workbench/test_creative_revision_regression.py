"""Automatic touch-up preserves strengths and explicit instructions."""
from copy import deepcopy

from video_workbench.production_creative_revision import (
    POLICY_REVISION, add_optional_field, append_optional_text, partition_findings, scene_strengths,
)
from video_workbench.production_preview_choice import compare
from video_workbench.production_refinement_service import ProductionRefinementService
from test_production_shot_previews import preview_flow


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
