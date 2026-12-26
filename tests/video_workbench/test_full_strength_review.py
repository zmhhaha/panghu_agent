"""Require corroboration of the full prior context, including non-gap positions."""
from copy import deepcopy

import pytest

from agent_service.contracts import digest
from video_workbench.production_clip_review import ProductionClipReview
from video_workbench.production_strength_review import freeze, full_confirmed, full_plan, plan


def _report(label, composition, style, text):
    def cite(positions):
        return dict(status='positive', evidence=text, frame_ids=[f'{label}-{i}' for i in positions])

    return dict(state='completed', stop_proven=True, source=label, issues=[], model_frame_receipt_sha256='seen',
                evaluation_skill_sha256='standard', aesthetics_skill_sha256='art',
                frames=[dict(frame_id=f'{label}-{i}', time_seconds=i/24, absolute_seconds=3+i/24,
                             sha256=digest((label, i))) for i in range(24)],
                aesthetics=dict(composition=cite(composition), style=cite(style)))


def _result(row, proposal, pending=False):
    review = deepcopy(row['review_progress']['clip'])
    review['visual_checks'] = []
    for key, item in proposal['differences'].items():
        frames = [f'clip-{i}' for i in item['positions']]
        review['visual_checks'].append(dict(id='retain_' + key, frame_ids=frames.copy(), reason='Observed',
            status='insufficient_evidence' if pending and key == 'composition' else 'passed'))
        review['aesthetics'][key]['frame_ids'] = frames.copy()
    return dict(state='completed', clip=review, comparison=None)


def _sample():
    original = _report('first', range(12, 24), [1, 2], 'Original composition.')
    old = _report('baseline', range(15), [1, 2], 'Re-assessment. ' + 'x'*450 + ' Keep the final observation.')
    new = _report('clip', range(2, 23), [2], 'Revised.')
    intent = dict(owner='owner', clip='media', evaluation_skill_binding='binding', frame_indices=list(range(24)))
    intent['sha256'] = digest(intent)
    base = dict(review_progress=dict(clip=original))
    row = dict(id='revision', clip='media', visual_relation='drawing', review_intent=intent,
               review_progress=dict(state='completed', clip=new,
                   comparison=ProductionClipReview._comparison(new, old)))
    extra = freeze(row, plan(row, base), 100)
    extra['result'] = _result(row, extra['plan'], pending=True)
    extra['result']['clip']['review_id'] = 'clip-review-' + ProductionClipReview._identity(extra['intent'], 'clip')
    row['strength_review'] = extra
    return row, base


def test_only_inconclusive_check_gets_complete_context_from_both_priors():
    row, base = _sample()
    before = deepcopy((row, base))
    assert row['strength_review']['plan']['differences']['composition']['positions'] == [0, 1, 23]
    result = full_plan(row, base)
    assert before == (row, base)
    assert set(result['differences']) == {'composition'}
    assert result['differences']['composition']['positions'] == list(range(24))
    check, = result['checks']
    assert check['id'] == 'retain_composition'
    assert 'Original composition.' in check['description'] and 'Keep the final observation.' in check['description']
    row['full_strength_review'] = dict(plan=result, result=_result(row, result))
    assert full_confirmed(row)


@pytest.mark.parametrize('change', ['status', 'intent', 'digest', 'frame', 'id', 'source', 'receipt', 'skill',
    'veto', 'all_pass', 'no_pass', 'missing_check', 'missing_aesthetic', 'issue', 'advisory', 'wrong_prior',
    'short_clock', 'alien_frame', 'outside', 'bad_alignment', 'unstopped', 'main_veto', 'main_issue'])
def test_reject_ineligible_or_unbound_first_supplement(change):
    row, base = _sample()
    extra = row['strength_review']
    clip = extra['result']['clip']
    checks = {c['id']: c for c in clip['visual_checks']}
    original = base['review_progress']['clip']
    if change == 'status':
        extra['result']['state'] = 'cancelled'
    if change == 'intent':
        extra['intent']['deadline_at'] += 2
    if change == 'digest':
        extra['comparison_sha256'] = digest('changed')
    if change == 'frame':
        clip['frames'][1]['sha256'] = 'other'
    if change == 'id':
        clip['review_id'] = 'another'
    if change == 'source':
        clip['source'] = 'other'
    if change == 'receipt':
        clip.pop('model_frame_receipt_sha256')
    if change == 'skill':
        clip['aesthetics_skill_sha256'] = 'changed'
    if change == 'veto':
        checks['retain_style']['status'] = 'needs_revision'
    if change == 'all_pass':
        checks['retain_composition']['status'] = 'passed'
    if change == 'no_pass':
        checks['retain_style']['status'] = 'insufficient_evidence'
        # Even an all-uncertain result may only request the missing context.
        # It cannot be selected until every complete check independently passes.
        result = full_plan(row, base)
        assert set(result['differences']) == {'composition', 'style'}
        assert not full_confirmed(row)
        row['full_strength_review'] = dict(plan=result, result=_result(row, result))
        assert full_confirmed(row)
        row['full_strength_review']['result']['clip']['visual_checks'][0]['status'] = 'insufficient_evidence'
        assert not full_confirmed(row)
        return
    if change == 'missing_check':
        checks['retain_composition']['frame_ids'].pop()
    if change == 'missing_aesthetic':
        clip['aesthetics']['style']['frame_ids'] = ['clip-2']
    if change == 'issue':
        clip['issues'] = [dict(severity='minor')]
    if change == 'advisory':
        clip['aesthetics']['style']['status'] = 'advisory'
    if change == 'wrong_prior':
        original['aesthetics']['composition']['evidence'] = 'new'
    if change == 'short_clock':
        original['frames'].pop()
    if change == 'alien_frame':
        original['aesthetics']['composition']['frame_ids'].append('unknown')
    if change == 'outside':
        original['frames'][-1]['time_seconds'] = 1
    if change == 'bad_alignment':
        row['review_progress']['comparison']['aligned_frames'].pop()
    if change == 'unstopped':
        clip['stop_proven'] = False
    if change == 'main_veto':
        row['review_progress']['clip']['visual_checks'] = [dict(status='needs_revision')]
    if change == 'main_issue':
        row['review_progress']['clip']['issues'] = [dict(severity='minor')]
    assert full_plan(row, base) == {}


@pytest.mark.parametrize('change', ['unresolved', 'old_check', 'omitted_check_frame', 'omitted_positive_frame',
    'plan', 'different_media', 'skill', 'missing_dimension', 'harm', 'issue', 'unstopped', 'incomplete', 'copy'])
def test_full_confirmation_requires_every_position_in_both_citations(change):
    row, base = _sample()
    result = full_plan(row, base)
    extra = row['full_strength_review'] = dict(plan=result, result=_result(row, result))
    clip = extra['result']['clip']
    check = clip['visual_checks'][0]
    if change == 'unresolved':
        check['status'] = 'insufficient_evidence'
    if change == 'old_check':
        row['strength_review']['result']['clip']['visual_checks'][0]['status'] = 'needs_revision'
    if change == 'omitted_check_frame':
        check['frame_ids'].remove('clip-6')
    if change == 'omitted_positive_frame':
        clip['aesthetics']['composition']['frame_ids'].remove('clip-6')
    if change == 'plan':
        extra['plan']['differences']['composition']['positions'].remove(6)
    if change == 'different_media':
        clip['frames'][1]['sha256'] = digest('changed')
    if change == 'skill':
        clip['evaluation_skill_sha256'] = digest('other')
    if change == 'missing_dimension':
        clip['aesthetics'].pop('style')
    if change == 'harm':
        clip['aesthetics']['style']['status'] = 'visible_harm'
    if change == 'issue':
        clip['issues'] = [dict(severity='minor')]
    if change == 'unstopped':
        clip['stop_proven'] = False
    if change == 'incomplete':
        extra['result']['state'] = 'running'
    if change == 'copy':
        row['full_strength_review'] = row['strength_review']
    assert not full_confirmed(row)
