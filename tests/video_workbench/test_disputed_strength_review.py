"""A single disagreement on the original never erases the revised advisory."""
from copy import deepcopy

import pytest

from agent_service.contracts import digest
from video_workbench.production_clip_review import ProductionClipReview
from video_workbench.production_strength_review import disputed_confirmed, disputed_plan


def _report(media, style, pose, texture):
    def note(status, frames):
        return dict(status=status, evidence='View of the cart.', suggestion='Check front panel height.',
                    frame_ids=[f'{media}-{n}' for n in frames])
    return dict(state='completed', stop_proven=True, model_frame_receipt_sha256='seen',
                evaluation_skill_sha256='standard', aesthetics_skill_sha256='art',
                source=media, frames=[dict(frame_id=f'{media}-{i}', time_seconds=i/24,
                    absolute_seconds=2+i/24, sha256=digest([media, i])) for i in range(24)],
                issues=[], aesthetics=dict(style=note(style, pose), material_detail=note('positive', texture)))


def _sample(first='visible_harm', second='positive'):
    original = _report('original', first, [2], [5, 13])
    baseline = _report('original', second, [4, 6], [5, 9])
    new = _report('clip', 'advisory', [10], [21])
    base = dict(review_progress=dict(state='completed', clip=original))
    row = dict(review_intent=dict(frame_indices=list(range(24))),
               review_progress=dict(state='completed', clip=new,
                                    comparison=ProductionClipReview._comparison(new, baseline)))
    return row, base


def _complete(row, base):
    p = disputed_plan(row, base)
    report = _report('clip', 'positive', [2, 4, 6, 10], [5, 9, 13])
    report['visual_checks'] = [dict(id='retain_' + k, status='passed', reason='Visible',
                                    frame_ids=list(v['frame_ids'])) for k, v in report['aesthetics'].items()]
    row['disputed_strength_review'] = dict(plan=p, result=dict(state='completed', clip=report))
    return report


@pytest.mark.parametrize('first,second', [
    ('positive', 'advisory'), ('positive', 'visible_harm'), ('advisory', 'positive'), ('visible_harm', 'positive'),
])
def test_same_frame_dispute_requires_all_prior_positives_and_preserves_advisory(first, second):
    row, base = _sample(first, second)
    before = deepcopy((row, base))
    p = disputed_plan(row, base)
    assert before == (row, base)
    assert p['differences']['style']['positions'] == [2, 4, 6, 10]
    assert p['differences']['material_detail']['positions'] == [5, 9, 13]
    text = next(c['description'] for c in p['checks'] if c['id'] == 'retain_style')
    assert 'Check front panel height.' in text and 'clip-10' in text
    _complete(row, base)
    assert disputed_confirmed(row, base)
    assert row['review_progress'] == before[0]['review_progress'] and base == before[1]
    assert not disputed_confirmed(row, None)


@pytest.mark.parametrize('change', ['agree', 'not_disputed', 'second_advisory', 'veto', 'unseen',
    'new_issue', 'new_damage', 'missing_suggestion', 'wrong_source', 'wrong_media', 'missing_check',
    'skill', 'gap', 'clock', 'missing_evidence', 'unstopped', 'other_review'])
def test_do_not_offer_dispute_for_damage_or_unverified_evidence(change):
    row, base = _sample()
    prior = base['review_progress']['clip']
    current = row['review_progress']['clip']
    paired = row['review_progress']['comparison']
    if change == 'agree':
        prior['aesthetics']['style']['status'] = 'positive'
    if change == 'not_disputed':
        paired['baseline']['aesthetics']['style']['status'] = 'advisory'
    if change == 'second_advisory':
        current['aesthetics']['material_detail']['status'] = 'advisory'
    if change == 'veto':
        current['visual_checks'] = [dict(status='needs_revision')]
    if change == 'unseen':
        prior['aesthetics']['style']['status'] = 'insufficient_evidence'
    if change == 'new_issue':
        current['issues'].append(dict(severity='minor'))
    if change == 'new_damage':
        current['aesthetics']['style']['status'] = 'visible_harm'
    if change == 'missing_suggestion':
        current['aesthetics']['style']['suggestion'] = ''
    if change == 'wrong_source':
        prior['source'] = 'another'
    if change == 'wrong_media':
        prior['frames'][2]['sha256'] = digest('changed')
    if change == 'missing_check':
        prior['aesthetics'].pop('material_detail')
    if change == 'skill':
        prior['evaluation_skill_sha256'] = digest('other')
    if change == 'gap':
        paired['aligned_frames'].pop()
    if change == 'clock':
        row['review_intent']['frame_indices'].pop()
    if change == 'missing_evidence':
        prior['aesthetics']['material_detail']['frame_ids'].append('unknown')
    if change == 'unstopped':
        prior['stop_proven'] = False
    if change == 'other_review':
        row['strength_review'] = dict(result='not accepted')
    assert disputed_plan(row, base) == {}


@pytest.mark.parametrize('change', ['dropped_advisory', 'missing_prior', 'unseen', 'partial', 'issue',
    'advisory', 'other_harm', 'lost_report', 'source', 'changed_plan', 'clock', 'missing_check', 'skill'])
def test_supplement_must_cover_all_positions_in_both_citations(change):
    row, base = _sample()
    report = _complete(row, base)
    extra = row['disputed_strength_review']
    if change == 'dropped_advisory':
        report['visual_checks'][0]['frame_ids'].remove('clip-10')
    if change == 'missing_prior':
        report['aesthetics']['material_detail']['frame_ids'].remove('clip-13')
    if change == 'unseen':
        report['visual_checks'][0]['status'] = 'insufficient_evidence'
    if change == 'partial':
        extra['result']['state'] = 'pending'
    if change == 'issue':
        report['issues'].append(dict(severity='minor'))
    if change == 'advisory':
        report['aesthetics']['style']['status'] = 'advisory'
    if change == 'other_harm':
        report['aesthetics']['material_detail']['status'] = 'visible_harm'
    if change == 'lost_report':
        report.pop('model_frame_receipt_sha256')
    if change == 'source':
        report['source'] = 'other'
    if change == 'changed_plan':
        extra['plan']['differences']['style']['positions'].pop()
    if change == 'clock':
        report['frames'][10]['time_seconds'] += 1/24
    if change == 'missing_check':
        report['visual_checks'].pop()
    if change == 'skill':
        report['aesthetics_skill_sha256'] = digest('other')
    assert not disputed_confirmed(row, base)


@pytest.mark.parametrize('change', [
    None, 'original_advice', 'missing_issue', 'not_continuity', 'different_identity', 'new_advice',
    'severity', 'new_issue', 'missing_repair', 'missed_frame', 'different_repair', 'not_failed', 'failed',
    'incomplete', 'harm', 'second_advice', 'extra_frame', 'empty_reason', 'missing_suggestion',
])
def test_existing_advice_needs_a_single_matching_repaired_minor_defect(change):
    row, base = _sample()
    original = base['review_progress']['clip']
    old, new = row['review_progress']['comparison']['baseline'], row['review_progress']['clip']
    times = [2, 4]
    prior_ids, new_ids = [[f'{media}-{n}' for n in times] for media in ('original', 'clip')]
    for report in (original, old):
        report['issues'] = [dict(issue_id='cart', kind='continuity', severity='minor', frame_ids=prior_ids)]
    original['aesthetics']['style']['frame_ids'] = prior_ids
    old['aesthetics']['style']['frame_ids'] = prior_ids + ['original-6', 'original-10']
    new['aesthetics']['style']['frame_ids'] = new_ids
    old['visual_checks'] = [dict(id='repair', frame_ids=prior_ids, status='needs_revision')]
    new['visual_checks'] = [dict(id='repair', frame_ids=new_ids, status='passed', reason='Restored.')]
    row['revision_check_frames'] = dict(repair=[4])
    if change == 'original_advice':
        original['aesthetics']['style']['status'] = 'advisory'
    if change == 'new_advice':
        new['aesthetics']['style']['frame_ids'] = ['clip-6', 'clip-10']
    if change == 'missing_issue':
        old['issues'].clear()
    if change == 'not_continuity':
        original['issues'][0]['kind'] = 'motion'
    if change == 'different_identity':
        old['issues'][0]['issue_id'] = 'other'
    if change == 'severity':
        original['issues'][0]['severity'] = 'major'
    if change == 'missing_repair':
        row['revision_check_frames'].clear()
    if change == 'missed_frame':
        old['visual_checks'][0]['frame_ids'] = ['original-4']
    if change == 'different_repair':
        row['revision_check_frames']['repair'] = [10]
    if change == 'not_failed':
        old['visual_checks'][0]['status'] = 'passed'
    if change == 'failed':
        new['visual_checks'][0]['status'] = 'insufficient_evidence'
    report = _complete(row, base)
    report['aesthetics']['style']['status'] = 'advisory'
    if change == 'new_issue':
        report['issues'].append(dict(severity='minor'))
    if change == 'incomplete':
        report['visual_checks'][0]['status'] = 'insufficient_evidence'
    if change == 'harm':
        report['aesthetics']['style']['status'] = 'visible_harm'
    if change == 'second_advice':
        report['aesthetics']['material_detail']['status'] = 'advisory'
    if change == 'extra_frame':
        report['aesthetics']['style']['frame_ids'].append('clip-22')
    if change == 'empty_reason':
        report['visual_checks'][0]['reason'] = ''
    if change == 'missing_suggestion':
        report['aesthetics']['style']['suggestion'] = ''
    assert disputed_confirmed(row, base) is (change is None)
