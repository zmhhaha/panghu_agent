"""The all-frame grid may close an evidence gap, never displace a veto."""
from copy import deepcopy
from hashlib import sha256

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import production_coverage_review as coverage
from video_workbench.production_review_grid import _header
from video_workbench.production_review_retry import verified_context
from video_workbench.production_spatial_followup import preflight, resume
from test_production_film_runs import env, OWNER
from test_production_module_preparation_resume import journal
from test_production_spatial_followup import stopped, _report, RAW, SKILLS


SPEC = dict(first=0, last=65, crop=[0, 2, 320, 100])
MEDIA = b'grid'


def _grid(raw, count, offset, first, last, crop):
    assert raw == RAW and count == 66 and offset == 42
    grid = _header(sha256(raw).hexdigest(), count, offset, dict(first=first, last=last, crop=list(crop)))
    pages = []
    for i in range(first, last+1, 8):
        tiles = [dict(frame=n, global_frame=n+offset, sha256=digest(n), source_sha256=digest([n]))
                 for n in range(i, min(last+1, i+8))]
        pages.append(dict(index=len(pages), sha256=digest(tiles), tiles=tiles))
    grid.update(pages=pages, media_sha256=sha256(MEDIA).hexdigest())
    grid['sha256'] = digest(grid)
    return MEDIA, grid


def _result(intent, status):
    report = _report(intent, dict(contact=intent['frame_indices']))
    for f in report['frames']:
        f['sha256'] = digest(f)
    report['visual_checks'][0].update(status=status)
    return dict(state='completed', comparison=None, clip=report)


@pytest.fixture
def prior(stopped, monkeypatch):
    args, worker, row = stopped
    monkeypatch.setattr(coverage, '_cached', _grid)
    with pytest.raises(ServiceError):
        preflight(*args, coverage=SPEC)
    resume(*args, 'manual', contact_frames=[*range(9, 21), *range(22, 30)])
    def advance(intent, raw, *, submit):
        assert submit and raw == RAW and len(intent['frame_indices']) == 24
        return _result(intent, 'insufficient_evidence')
    worker.review.advance = advance
    worker.tick()
    args[0].tick()
    return worker.get(OWNER, args[2], row['id'])


def test_full_grid_is_separate_and_gates_selection(env, stopped, prior):
    args, worker, row = stopped
    before = journal(env, args[2])
    result = preflight(*args, coverage=SPEC)
    assert result['eligible'] and result['submissions'] == 0 and len(result['frame_indices']) == 9
    assert before == journal(env, args[2])
    receipt = resume(*args, 'grid', coverage=SPEC)
    assert resume(*args, 'grid', coverage=SPEC) == receipt
    assert receipt['previous_context_sha256'] == digest(prior['context_review'])
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        resume(*args, 'grid', coverage=dict(SPEC, last=64))
    def advance(intent, raw, *, submit):
        assert submit and raw == MEDIA and intent['evaluation_skill_binding'] == SKILLS
        assert intent['frame_indices'] == list(range(9)) and intent['clip']['sha256'] == sha256(MEDIA).hexdigest()
        return _result(intent, 'passed')
    worker.review.advance = advance
    worker.tick()
    saved, raw = worker.get(OWNER, args[2], row['id'], media=True)
    assert raw == RAW and saved['context_review'] == prior['context_review']
    assert saved['review_progress'] == row['review_progress'] and saved['review_intent'] == row['review_intent']
    report = verified_context(saved)
    assert report['frames'][-1]['source_frame_range'] == [106, 107]
    env.runs.tick()
    current = journal(env, args[2])
    state = current['items'][-1]['shot_preview']
    assert state['selected_version_id'] == row['version_id'] and current['phase'] == 'draft'
    assert state['spatial_review']['checks'][0]['context_review_id'] == report['review_id']
    for change in ('missing', 'damaged', 'veto', 'skill', 'crop', 'report', 'evidence'):
        altered = deepcopy(saved)
        extra = altered['coverage_review']
        clip = extra['result']['clip']
        if change == 'missing':
            clip['visual_checks'][0]['frame_ids'].pop()
        if change == 'damaged':
            extra['plan']['grid']['pages'][-1]['tiles'].pop()
        if change == 'veto':
            clip['visual_checks'][0]['status'] = 'needs_revision'
        if change == 'skill':
            clip['evaluation_skill_sha256'] = '3' * 64
        if change == 'crop':
            extra['plan']['grid']['coverage']['crop'][1] = 4
        if change == 'report':
            altered['context_review']['result']['clip']['visual_checks'][0]['reason'] = 'changed'
        if change == 'evidence':
            clip['model_frame_receipt_sha256'] = None
        assert not verified_context(altered)


def test_reject_partial_views_and_untrusted_or_negative_history(stopped, prior):
    args, worker, row = stopped
    for spec in (dict(SPEC, first=1), dict(SPEC, last=64), dict(SPEC, crop=[1, 0, True, 1])):
        with pytest.raises(ServiceError):
            preflight(*args, coverage=spec)
    for change in ('negative', 'passed', 'missing_frame', 'issue', 'skill', 'cut', 'short', 'first_veto'):
        altered = deepcopy(prior)
        report = altered['context_review']['result']['clip']
        if change in ('negative', 'passed'):
            report['visual_checks'][0]['status'] = 'needs_revision' if change == 'negative' else 'passed'
        if change == 'missing_frame':
            report['visual_checks'][0]['frame_ids'].pop()
        if change == 'issue':
            report['issues'] = [dict(severity='major')]
        if change == 'skill':
            report['aesthetics_skill_sha256'] = '1' * 64
        if change == 'cut':
            altered['directed_cuts'] = [0.55]
        if change == 'short':
            report['frames'].pop()
        if change == 'first_veto':
            altered['review_progress']['clip']['visual_checks'][0]['status'] = 'needs_revision'
        with pytest.raises(ServiceError):
            coverage.prepare(altered, RAW, SPEC)
    with pytest.raises(ServiceError):
        coverage.prepare(prior, b'other', SPEC)
