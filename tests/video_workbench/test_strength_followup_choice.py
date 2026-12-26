from copy import deepcopy

import pytest

from agent_service.contracts import digest
from video_workbench.production_creative_revision import POLICY_REVISION
from video_workbench.production_preview_choice import compare
from video_workbench.production_clip_review import ProductionClipReview
from video_workbench.production_strength_review import freeze, plan


def example(harm='visible_harm'):
    frames = [dict(time_seconds=i/24, frame_id=str(i)) for i in (1, 2, 5)]
    def report(cite, composition, issues):
        return dict(state='completed', source='clip', frames=deepcopy(frames), issues=issues,
                    evaluation_skill_sha256='skill', aesthetics_skill_sha256='art',
                    aesthetics=dict(style=dict(status='positive', frame_ids=[cite]),
                                    composition=dict(status=composition, frame_ids=['5'])))
    old = report('1', harm, [dict(issue_id='collision', severity='minor', kind='composition')])
    first = dict(review_progress=dict(clip=deepcopy(old)))
    new = report('2', 'positive', [])
    new['visual_checks'] = [dict(id='pose', status='passed', frame_ids=['5'])]
    second = dict(id='revision', creative_revision_policy=POLICY_REVISION, clip='clip', visual_relation='',
                  review_intent=dict(owner='owner', evaluation_skill_binding='skill', clip='clip', sha256='orig'),
                  revision_check_frames=dict(pose=[5]),
                  review_sampling=dict(incomplete=False, pinned=[5], frame_indices=[1, 2, 5], concerns=[dict(frame=5)]),
                  review_progress=dict(clip=new, comparison=dict(baseline=old, aligned_frames=frames)))
    extra = freeze(second, plan(second, first), 1000)
    check = report('1', 'advisory', [dict(issue_id='drift', severity='minor', kind='continuity', frame_ids=['1','2'])])
    check.update(stop_proven=True, model_frame_receipt_sha256='receipt',
                 visual_checks=[dict(id='retain_style', status='passed', frame_ids=['1'])],
                 review_id='clip-review-' + ProductionClipReview._identity(extra['intent'], 'clip'))
    extra['result'] = dict(state='completed', clip=check)
    second['strength_review'] = extra
    return first, second, check


def test_followup_counts_separate_observation_once_and_preserves_reports():
    first, second, check = example()
    snapshot = deepcopy((first, second))
    for choice in (compare(second), compare(second, first, mandatory=True)):
        assert choice['improved'] and (choice['before'], choice['after']) == (40, 11)
        assert choice['followup_issue_ids'] == ['drift'] and choice['followup_review_id'] == check['review_id']
    assert snapshot == (first, second)


def test_equal_score_cannot_hide_followup_finding():
    first, second, _ = example('advisory')
    choice = compare(second, first, mandatory=True)
    assert choice['before'] == choice['after'] == 11 and not choice['improved']


@pytest.mark.parametrize('change', [
    dict(severity='major'), dict(severity=None), dict(kind='clarity'), dict(kind='unknown'),
    dict(required=True), dict(source='spatial'), dict(source='beat'), dict(beat_id='act'),
    dict(technique_priority='key'), dict(issue_id='collision'), dict(frame_ids=['1','5']),
    dict(frame_ids=['1']), dict(frame_ids=['1','bad']),
])
def test_followup_cannot_trade_required_or_unsupported_findings(change):
    first, second, check = example()
    check['issues'][0].update(change)
    assert not compare(second, first, mandatory=True)['improved']


@pytest.mark.parametrize('damage', ['harm', 'frame', 'citation', 'check', 'skill', 'source', 'receipt'])
def test_followup_requires_both_citations_and_bound_evidence(damage):
    first, second, check = example()
    if damage == 'harm':
        check['aesthetics']['composition']['status'] = 'visible_harm'
    elif damage == 'frame':
        check['frames'].pop()
    elif damage == 'citation':
        check['aesthetics']['style']['frame_ids'] = ['2']
    elif damage == 'check':
        check['visual_checks'][0]['status'] = 'insufficient_evidence'
    elif damage == 'skill':
        check['evaluation_skill_sha256'] = digest('changed')
    elif damage == 'source':
        check['source'] = 'changed'
    else:
        check['model_frame_receipt_sha256'] = None
    assert not compare(second, first, mandatory=True)['improved']
