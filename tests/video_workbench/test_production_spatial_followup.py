"""A real local worker and selection gate, synthetic sampled-frame evidence."""
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.production_clip_review import SCHEMA, ProductionClipReview
from video_workbench.production_context_review import original_plan
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.production_spatial_followup import preflight, resume, ERROR
from test_production_context_review import _clip
from test_production_film_runs import env, OWNER, current_plan_fixture, begin, audio_phase, module_phase, children
from test_production_module_preparation_resume import journal


RAW = b'original-preview'
CHECKS = [dict(id='contact', description='Check the order of contact.'),
          dict(id='light', description='Look for the light.')]
SKILLS = dict(sha256='a' * 64, aesthetics=dict(sha256='b' * 64))


def _report(intent, refs):
    key = ProductionClipReview._identity(intent, 'clip')
    report = _clip(intent['frame_indices'], refs)
    report.update(review_id='clip-review-' + key, sampling_id='clip-sample-' + key,
        source={k: intent['clip'][k] for k in ('run_id', 'version_id', 'sha256')},
        evaluation_skill_sha256='a' * 64, aesthetics_skill_sha256='b' * 64,
        sampling_manifest_sha256='c' * 64, model_frame_receipt_sha256='d' * 64)
    for f in report['frames']:
        f['absolute_seconds'] = intent['clip']['offset_seconds'] + f['time_seconds']
    return report


@pytest.fixture
def stopped(env):
    env.project = current_plan_fixture(env.store, env.joint, env.project, final_shot_checks=CHECKS)
    env.facade.git_preview_available = True
    worker = env.runs.shot_previews = ProductionShotPreviews(env.store, env.facade, SimpleNamespace())
    run = begin(env)
    audio_phase(env)
    module_phase(env)
    item = journal(env, run['id'])['items'][-1]
    row = worker.get(OWNER, run['id'], item['shot_preview']['preview_id'])
    revision = env.store.project(OWNER, run['project_id'])['revision']
    clip = dict(run_id=run['id'], version_id=row['id'], sha256=sha256(RAW).hexdigest(),
                source_sha256='e' * 64, duration_seconds=66/24, offset_seconds=42/24)
    indices = [0, 1, 8, 21, 33, 45, 55, 64]
    intent = dict(schema=SCHEMA, operation_id=row['id'], owner=OWNER, project_id=run['project_id'],
        baseline=None, clip=clip, frame_indices=indices, required_visual_checks=CHECKS, evaluation_skill_binding=SKILLS)
    intent['sha256'] = digest(intent)
    report = _report(intent, dict(contact=[8, 21, 33, 45], light=[55]))
    report['visual_checks'][0]['status'] = 'insufficient_evidence'
    row.update(status='completed', stop_proven=True, project_revision=revision, clip=clip,
        snapshot_sha256=clip['source_sha256'], snapshot_manifest=dict(shot_start_frame=42, shot_end_frame=108,
            frame_window=dict(start_frame=42, end_frame=108)),
        review_intent=intent, review_sampling=dict(frame_indices=indices, incomplete=False),
        review_progress=dict(state='completed', comparison=None, clip=report))
    with env.store.transaction() as db:
        db.execute('UPDATE production_shot_previews SET video=? WHERE id=?', (RAW, row['id']))
        worker._save(db, row)
    env.runs.tick()
    run = journal(env, run['id'])
    assert run['error'] == 'production_shot_spatial_review_required'
    return (env.runs, OWNER, run['id'], revision), worker, row


def test_same_view_covers_multiple_gaps_and_respects_cuts(stopped):
    args, worker, row = stopped
    p = original_plan(row)
    assert set(p['required_frames']) == {'contact'} and {36, 39, 42} <= set(p['frame_indices'])
    assert {11, 14, 17, 24, 27, 30} <= set(p['frame_indices'])
    row['directed_cuts'] = [38/66]
    assert not {36, 39, 42}.intersection(original_plan(row)['frame_indices'])
    row['snapshot_manifest']['incoming_transition'] = dict(end_frame=53)
    assert not original_plan(row)


def test_explicit_contact_positions_must_be_new_and_inside_same_view_citations(stopped):
    args, worker, row = stopped
    selected = [18, 19, 20, 22, 23, 34, 35]
    manual = original_plan(row, contact_frames=selected)
    assert manual['frame_indices'] == sorted([8, 21, 33, 45, *selected])
    assert manual['required_frames'] == {'contact': manual['frame_indices']}
    for invalid in ([1], [4], [45], [46], [True], [11.0], [19, 18], [18, 18], [],
                    [n for n in range(9, 32) if n != 21]):
        assert not original_plan(row, contact_frames=invalid)
    for kwargs in (dict(reference_shot_id='other'), dict(contact_window=[18, 22])):
        with pytest.raises(ServiceError, match=ERROR):
            preflight(*args, contact_frames=selected, **kwargs)
    for kind in ('directed', 'sampling', 'transition'):
        changed = deepcopy(row)
        if kind == 'directed':
            changed['directed_cuts'] = [21/66]
        elif kind == 'sampling':
            changed['review_sampling']['action_cuts'] = [20]
        else:
            changed['diagnostics'] = dict(transitions=[12/24])
        assert not original_plan(changed, contact_frames=selected)
        assert original_plan(changed, contact_frames=[22, 23])


def test_explicit_contact_receipt_and_full_citations_required(env, stopped):
    from video_workbench.production_review_retry import verified_context
    args, worker, row = stopped
    contact = [18, 19, 20, 22, 23, 34, 35]
    check = preflight(*args, contact_frames=contact)
    receipt = resume(*args, 'manual', contact_frames=contact)
    assert receipt['contact_frames'] == check['contact_frames'] == contact
    assert receipt['plan_sha256'] == check['plan_sha256']
    assert receipt == resume(*args, 'manual', contact_frames=contact)
    for different in (None, [18, 19]):
        with pytest.raises(ServiceError, match='idempotency_conflict'):
            resume(*args, 'manual', contact_frames=different)
    def advance(intent, raw, *, submit):
        assert submit and raw == RAW and intent['evaluation_skill_binding'] == SKILLS
        assert intent['frame_indices'] == sorted([8, 21, 33, 45, *contact])
        return dict(state='completed', comparison=None, clip=_report(intent, dict(contact=intent['frame_indices'])))
    worker.review.advance = advance
    worker.tick()
    saved = worker.get(OWNER, args[2], row['id'])
    assert verified_context(saved)
    for change in ('anchor', 'new', 'plan', 'negative'):
        changed = deepcopy(saved)
        extra = changed['context_review']
        verdict = extra['result']['clip']['visual_checks'][0]
        if change == 'plan':
            extra['plan']['contact_frames'].pop()
        elif change == 'negative':
            verdict['status'] = 'needs_revision'
        else:
            verdict['frame_ids'].pop(0 if change == 'anchor' else 1)
        assert not verified_context(changed)
    env.runs.tick()
    assert journal(env, args[2])['items'][-1]['shot_preview']['selected_version_id'] == row['version_id']


@pytest.mark.parametrize('outcome', ['passed', 'insufficient_evidence', 'needs_revision', 'skill_changed', 'missing'])
def test_only_verified_supplement_releases_normal_selection(env, stopped, outcome):
    args, worker, row = stopped
    before = journal(env, args[2])
    check = preflight(*args)
    assert check['submissions'] == 0 and check['checks'] == ['contact'] and before == journal(env, args[2])
    receipt = resume(*args, 'followup')
    assert receipt == resume(*args, 'followup')
    with pytest.raises(ServiceError):
        resume(*args, 'again')
    def advance(intent, raw, *, submit):
        assert submit and raw == RAW and intent['clip'] == row['clip'] and intent['evaluation_skill_binding'] == SKILLS
        assert [c['id'] for c in intent['required_visual_checks']] == ['contact']
        report = _report(intent, original_plan(row)['required_frames'])
        if outcome == 'skill_changed':
            report['evaluation_skill_sha256'] = '4' * 64
        elif outcome == 'missing':
            report['visual_checks'][0]['frame_ids'].pop()
        else:
            report['visual_checks'][0]['status'] = outcome
        return dict(state='completed', comparison=None, clip=report)
    worker.review.advance = advance
    worker.tick()
    env.runs.tick()
    after = journal(env, args[2])
    state = after['items'][-1]['shot_preview']
    saved = worker.get(OWNER, args[2], row['id'])
    assert saved['review_progress'] == row['review_progress'] and saved['review_intent'] == row['review_intent']
    assert before['film'] == after['film']
    assert receipt['previous_spatial_review'] == before['items'][-1]['shot_preview']['spatial_review']
    if outcome == 'passed':
        assert state['selected_version_id'] == row['version_id'] and after['phase'] == 'draft'
        assert state['spatial_review']['checks'][0]['context_review_id']
        assert state['spatial_review']['checks'][1] == receipt['previous_spatial_review']['checks'][1]
        assert len(children(env, 'film_render_operations')) == 1
    else:
        assert not state['selected_version_id'] and after['error'] == 'production_shot_spatial_review_required'
        assert not children(env, 'film_render_operations')
        with pytest.raises(ServiceError):
            resume(*args, 'repeat')


def test_reject_changed_evidence_or_media(env, stopped):
    args, worker, row = stopped
    for change in ('version', 'media', 'issue', 'skill', 'missing_stop'):
        altered = deepcopy(row)
        report = altered['review_progress']['clip']
        if change == 'version':
            altered['version_id'] = 'other'
        if change == 'issue':
            report['issues'].append(dict(severity='major'))
        if change == 'skill':
            report['aesthetics_skill_sha256'] = '0' * 64
        if change == 'missing_stop':
            altered['stop_proven'] = False
        with env.store.transaction() as db:
            worker._save(db, altered)
            db.execute('UPDATE production_shot_previews SET video=? WHERE id=?',
                (b'wrong' if change == 'media' else RAW, row['id']))
        with pytest.raises(ServiceError, match=ERROR):
            resume(*args, 'changed')
