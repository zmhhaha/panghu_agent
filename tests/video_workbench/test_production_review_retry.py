"""Reopen a stopped professional comparison, retaining both rendered previews."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
import time

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.film_revision_evidence import freeze_revision_evidence
from video_workbench import production_correction_retry as correction
from video_workbench import production_shot_scope
from video_workbench.film_creation_store import FilmCreationStore
from video_workbench.production_clip_review import ProductionClipReview, SCHEMA
from video_workbench.production_creative_revision import POLICY_REVISION
from video_workbench.production_preview_choice import compare
from video_workbench.production_run_store import ProductionRunStore
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.store import Store


def _report(run, preview_id, version, raw, baseline=None):
    clip = dict(run_id=run['id'], version_id=preview_id, sha256=sha256(raw).hexdigest(),
                source_sha256=digest(version), offset_seconds=3, duration_seconds=1)
    preview = dict(id=preview_id, owner=run['owner'], project_id=run['project_id'], index=3,
        scene_id='scene-4', run_id=run['id'], version_id=version, baseline_id=baseline and baseline['id'],
        project_revision=run['items'][3]['shot_preview']['correction_revision'],
        versions=['v1', 'v2', 'v3', version], creative_revision_policy=POLICY_REVISION,
        original_film_sha256=run['film_sha256'], snapshot_sha256=clip['source_sha256'],
        snapshot_manifest=dict(frame_window=dict(start_frame=72, end_frame=96)),
        clip=clip, status='completed', stop_proven=True, cancel_requested=False, deadline_at=100,
        narration='One drop.', visual_relation='The character reaches for the pen.',
        review_stage='professional', review_sampling=dict(frame_indices=[0, 10, 23]))
    if baseline is None:
        preview['review_progress'] = dict(state='completed', clip=dict(
            sampling_manifest_sha256=digest('sampling'), issues=run['items'][3]['shot_preview']['revision_issues']))
        return preview
    intent = dict(schema=SCHEMA, owner=run['owner'], project_id=run['project_id'], operation_id=preview_id + '-retry',
        clip=clip, baseline=baseline['clip'], narration=preview['narration'], visual_relation=preview['visual_relation'],
        evaluation_skill_binding=dict(skill_id='production-review', sha256=digest('review-skill'),
                                      aesthetics=dict(sha256=digest('aesthetics-skill'))),
        frame_indices=[0, 10, 23], deadline_at=90)
    intent['sha256'] = digest(intent)
    key = ProductionClipReview._identity(intent, 'clip')
    preview.update(status='timed_out', error=None, review_intent=intent, review_retry_error='timed_out',
        independent_report=dict(review_id='independent-read', summary='One drop appears.',
            source_sha256=clip['sha256'], sampling_manifest_sha256=digest('sampling-2'),
            frame_indices=intent['frame_indices'], evidence_scope='sampled_frames',
            continuous_playback_reviewed=False, audio_reviewed=False),
        review_progress=dict(state='timed_out', target='clip', error=None,
            sampling_id='clip-sample-' + key, review_id='clip-review-' + key, stop_proven=True))
    return preview


@pytest.fixture
def timed_out(tmp_path, monkeypatch):
    store = Store(tmp_path / 'review.db')
    project = store.create_project('owner', dict(title='Rain', script='One drop.'))
    pid, revision = project['id'], project['revision']
    film = FilmCreationStore.for_recovery(store)
    config = dict(profile='4')
    config['sha256'] = digest(config)
    film.configuration = config
    runs = ProductionRunStore(store, None, None, None, film_creation=film, resource_stage=object())
    calls = []

    def advance_clip(intent, label, clip, raw, *, submit):
        assert clip == intent[label]
        calls.append((deepcopy(intent), label, raw, submit))
        frames = [dict(absolute_seconds=3 + i/24, time_seconds=i/24, frame_id=f'{label}-{i}')
                  for i in intent['frame_indices']]
        return dict(state='completed', stop_proven=True, frames=frames, issues=[])

    reviewer = ProductionClipReview.__new__(ProductionClipReview)
    reviewer._advance_clip = advance_clip
    previews = runs.shot_previews = ProductionShotPreviews(store, film, reviewer)
    monkeypatch.setattr(runs, '_matches', lambda *a: True)
    monkeypatch.setattr(correction, '_recordings', lambda *a: [dict(scene_id='scene-4', audio_version_id='audio-4')])
    scenes = [dict(id=f'scene-{i}', leading_seconds=0, trailing_seconds=0) for i in range(1, 5)]
    frozen = dict(scenes=scenes, joint_plan=dict(recording_adoption=dict(id='timeline')))
    items = [dict(scene_id=s['id'], status='completed', audio_version_id=f'audio-{i}',
                  module_status='completed', module_operation_id=f'operation-{i}', module_version_id=f'v{i}',
                  module_package_sha256=digest(i), shot_preview=dict(status='completed', selected_version_id=f'v{i}'))
             for i, s in enumerate(scenes, 1)]
    key = 'shot-preview:original:correction:retry:failed-child'
    state = items[3]['shot_preview'] = dict(preview_id='original', original_version_id='v4',
        selected_version_id=None, status='needs_input', error=correction.ERROR, creative_revision_policy=POLICY_REVISION,
        revised_preview_id='revised', correction_operation_id='correction', correction_revision=revision,
        revision_issues=[dict(kind='clarity', severity='minor', frame_ids=['frame'])],
        revision_evidence=dict(frame_ids=['frame']), revision_stop=None, correction_retry_key=key)
    run = dict(id='run', owner='owner', project_id=pid, status='failed', phase='shot_preview', finished_at=110,
        error=correction.ERROR, frozen=frozen, binding_sha256=digest(frozen), film={}, film_sha256=digest({}),
        items=items, shot_preview_indices=list(range(4)), production_scope=production_shot_scope.initial(
            dict(mode='batch', count=4), 4), film_creation_configuration=dict(configuration_sha256=config['sha256']),
        module_targets=[{} for _ in items])
    original = _report(run, 'original', 'v4', b'original')
    revised = _report(run, 'revised', 'v4-revised', b'revised', original)
    frame = bytes.fromhex('89504e470d0a1a0a')
    evidence = freeze_revision_evidence(source=previews._correction_source(run, items[3], original),
        frames=[dict(frame_id='frame', time_seconds=.5, sha256=sha256(frame).hexdigest(), raw=frame)])
    request = dict(film={}, film_sha256=run['film_sha256'], expected_revision=revision, current_scene_index=3,
                   target={}, configuration_sha256=config['sha256'], base_module_version_id='v4')
    child = dict(id='correction', kind='module', owner='owner', project_id=pid, scene_id='scene-4',
        request=request, request_key=key, request_sha256=digest(request), configuration=config,
        configuration_sha256=config['sha256'], film_sha256=run['film_sha256'], input_sha256=digest({}), document={},
        job_id='job', status='completed', submit_attempted=True, stop_proven=True, error=None, finished_at=60,
        version_id='v4-revised', cancel_requested=False, revision_evidence=evidence['manifest'],
        base_module_reference=dict(version_id='v4', package_sha256=items[3]['module_package_sha256']))
    state.update(correction_retry_source_id='failed-child', correction_retry_request_sha256=digest(request),
                 correction_retry_evidence_sha256=digest(evidence['manifest']))
    version = dict(id=child['version_id'], operation_id=child['id'], project_id=pid, owner='owner',
                   scene_id='scene-4', package_sha256=digest({}))
    with store.transaction() as db:
        db.execute('INSERT INTO production_runs VALUES(?,?,?,?,?,?)',
                   ('run', 'owner', pid, 'original-request', digest(run), json.dumps(run)))
        db.execute('INSERT INTO film_module_operations VALUES(?,?,?,?,?,?,?)',
                   (child['id'], 'owner', pid, 'scene-4', key, digest(request), json.dumps(child)))
        db.execute('INSERT INTO film_module_versions VALUES(?,?,?,?,?,?,?)',
                   (version['id'], 'owner', pid, 'scene-4', child['id'], json.dumps(version), '{}'))
        for name, data in evidence['files'].items():
            db.execute('INSERT INTO film_module_revision_frames VALUES(?,?,?,?)', (child['id'], 'owner', name, data))
        for preview in (original, revised):
            db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
                       (preview['id'], 'owner', 'run', json.dumps(preview), preview['id'].encode()))

    def snapshot():
        with store.transaction() as db:
            return (runs._read(db, 'run', 'owner'), [tuple(r) for r in db.execute(
                'SELECT * FROM film_module_operations')], [tuple(r) for r in db.execute(
                'SELECT * FROM film_module_versions')], [tuple(r) for r in db.execute(
                'SELECT * FROM production_shot_previews ORDER BY id')])

    return SimpleNamespace(runs=runs, revision=revision, calls=calls, snapshot=snapshot, original=original,
        revised=revised, previews=previews, preflight=lambda: runs.module_retry_preflight('owner', 'run'),
        resume=lambda: runs.retry_module('owner', 'run', revision, 'resume-review-1'))


def test_review_retry_keeps_media_and_resubmits_only_professional_comparison(timed_out, monkeypatch):
    f = timed_out
    start = time.time()
    clock = SimpleNamespace(time=lambda: start)
    monkeypatch.setattr('video_workbench.production_review_retry.time', clock)
    before = f.snapshot()
    plan = f.preflight()
    assert plan['eligible'], plan
    assert plan['new_professional_reviews'] == 1 and plan['new_correction_modules'] == 0
    assert plan['previous_review_id'] == f.revised['review_progress']['review_id']
    assert plan['revised_preview_id'] == 'revised'
    assert plan['new_scene_modules'] == plan['whole_film_renders'] == plan['new_recordings'] == plan['submissions'] == 0
    assert f.snapshot() == before and not f.calls

    first = f.resume()
    after = f.snapshot()
    assert f.resume() == first and f.snapshot() == after and not f.calls
    assert after[0]['items'][:3] == before[0]['items'][:3] and after[1:3] == before[1:3]
    assert len(after[3]) == 2 and after[3][0] == before[3][0]
    state = after[0]['items'][3]['shot_preview']
    assert state['status'] == 'comparing' and len(first['professional_review_retries']) == 1
    assert state['selected_version_id'] is None and state['correction_operation_id'] == 'correction'
    assert state['revised_preview_id'] == 'revised' and not state.get('revision_attempt_id')
    row, raw = f.previews.get('owner', 'run', 'revised', media=True)
    assert raw == b'revised' and row['status'] == 'reviewing' and row['review_stage'] == 'professional'
    assert row['clip'] == f.revised['clip'] and row['independent_report'] == f.revised['independent_report']
    assert row['version_id'] == 'v4-revised' and row['baseline_id'] == 'original'
    previous = row['review_recovery']['previous']
    assert previous['review_progress'] == f.revised['review_progress']
    assert previous['review_intent'] == f.revised['review_intent']
    intent = row['review_intent']
    ProductionClipReview._check_intent(intent)
    assert intent['operation_id'] != previous['review_intent']['operation_id'] and intent['deadline_at'] == start + 599
    assert intent['clip'] == f.revised['clip'] and intent['baseline'] == f.original['clip']
    for key in ('frame_indices', 'visual_relation', 'narration', 'evaluation_skill_binding'):
        assert intent[key] == previous['review_intent'][key]
    clock.time = lambda: start + 575
    f.previews.tick()
    assert f.calls == [(intent, 'clip', b'revised', True)]
    saved = f.previews.get('owner', 'run', 'revised')
    recovery = saved['review_recovery']
    assert recovery['clip']['state'] == 'completed' and saved['review_progress']['target'] == 'baseline'
    other = recovery['baseline_intent']
    assert other['deadline_at'] == clock.time() + 599 <= saved['deadline_at']
    assert other['operation_id'] == intent['operation_id']
    # Restart after the first side's deadline. Only the original side may be submitted now.
    clock.time = lambda: start + 620
    restarted = ProductionShotPreviews(f.runs.store, f.previews.film, f.previews.review)
    restarted.tick()
    assert f.calls == [(intent, 'clip', b'revised', True), (other, 'baseline', b'original', True)]
    final = restarted.get('owner', 'run', 'revised')
    assert final['status'] == 'completed' and final['stop_proven'] is True
    assert final['review_progress']['clip'] == recovery['clip']
    pair = final['review_progress']['comparison']
    assert pair == ProductionClipReview._comparison(recovery['clip'], pair['baseline'])
    assert len(pair['aligned_frames']) == 3
    restarted.tick()
    assert len(f.calls) == 2 and f.snapshot()[1:3] == before[1:3]
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        f.runs.retry_module('owner', 'run', f.revision + 1, 'resume-review-1')


@pytest.mark.parametrize('change', (
    'unstopped', 'independent', 'other_version', 'bad_clip', 'wrong_baseline', 'stale_intent',
    'other_review', 'no_recall', 'budgeted', 'replaced_frames', 'other_side'))
def test_review_retry_rejects_unverified_timeout(timed_out, change):
    f = timed_out
    row = f.revised
    if change == 'unstopped':
        row['review_progress']['stop_proven'] = False
    if change == 'independent':
        row['review_stage'] = 'independent'
    if change == 'other_version':
        row['version_id'] = 'v4'
    if change == 'wrong_baseline':
        row['baseline_id'] = 'other'
    if change == 'stale_intent':
        row['review_intent']['narration'] = 'changed'
    if change == 'other_review':
        row['review_progress']['review_id'] = 'different-review'
    if change == 'no_recall':
        row.pop('independent_report')
    if change == 'replaced_frames':
        row['review_sampling']['frame_indices'] = [1, 7, 19]
    if change == 'other_side':
        row['review_progress']['target'] = 'baseline'
    with f.runs.store.transaction() as db:
        if change == 'budgeted':
            run = f.runs._read(db, 'run', 'owner')
            run['items'][3]['shot_preview']['revision_attempt_id'] = 'closed'
            f.runs._write(db, run)
        db.execute('UPDATE production_shot_previews SET document=?, video=? WHERE id=?',
                   (json.dumps(row), b'changed' if change == 'bad_clip' else b'revised', row['id']))
    before = f.snapshot()
    assert not f.preflight()['eligible']
    with pytest.raises(ServiceError):
        f.resume()
    assert f.snapshot() == before and not f.calls


def _positive_report(intent, label, cited, issues):
    source = intent[label]
    key = ProductionClipReview._identity(intent, label)
    binding = intent['evaluation_skill_binding']
    frames = [dict(frame_id=f'{label}-{i}', time_seconds=i/24, absolute_seconds=3 + i/24)
              for i in intent['frame_indices']]
    return dict(state='completed', stop_proven=True, review_id='clip-review-' + key,
        sampling_id='clip-sample-' + key, sampling_manifest_sha256=digest('sampling'),
        source={k: source[k] for k in ('run_id', 'version_id', 'sha256')}, frames=frames, issues=issues,
        model_frame_receipt_sha256=digest(frames),
        evaluation_skill_sha256=binding['sha256'], aesthetics_skill_sha256=binding['aesthetics']['sha256'],
        aesthetics=dict(composition=dict(status='positive', frame_ids=[f'{label}-{cited}'],
            evidence='The pen stands out clearly against the desk.')))


@pytest.fixture
def different_citations(timed_out):
    f = timed_out
    # Complete both sides of the prior recovery before requesting any further evidence.
    f.resume()
    f.previews.tick()
    f.previews.tick()
    f.calls.clear()
    row = f.previews.get('owner', 'run', 'revised')
    intent = row['review_intent']
    issues = f.original['review_progress']['clip']['issues']
    original = _positive_report(intent, 'baseline', 10, issues)
    baseline = _positive_report(intent, 'baseline', 10, issues)
    candidate = _positive_report(intent, 'clip', 23, [])
    f.original['review_progress']['clip'] = original
    row['review_sampling'].update(incomplete=False, pinned=[10], concerns=[])
    row['review_progress'] = dict(state='completed', clip=candidate,
        comparison=ProductionClipReview._comparison(candidate, baseline))
    row['review_recovery']['clip'] = candidate
    comparison = compare(row, f.original, mandatory=True)
    assert comparison == dict(improved=False, reason='同帧对照未保留首稿已观察到的亮点')
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
        run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
            quality_comparison=comparison, protected_strengths=original['aesthetics'])
        f.runs._write(db, run)
        for preview in (f.original, row):
            f.previews._save(db, preview)
    f.revised = row
    f.resume_strength = lambda: f.runs.retry_module('owner', 'run', f.revision, 'check-strength-1')
    return f


@pytest.mark.parametrize('evidence', ('confirmed', 'missing_check_frame', 'missing_positive_frame'))
def test_positive_citation_recheck_keeps_original_professional_evidence(different_citations, evidence):
    f = different_citations
    before = f.snapshot()
    plan = f.preflight()
    assert plan['eligible'], plan
    assert plan['new_strength_reviews'] == 1 and plan.get('new_professional_reviews', 0) == 0
    assert plan['new_correction_modules'] == plan['new_scene_modules'] == plan['whole_film_renders'] == 0
    assert f.snapshot() == before and not f.calls
    first = f.resume_strength()
    after = f.snapshot()
    assert f.resume_strength() == first and f.snapshot() == after and not f.calls
    assert after[0]['items'][:3] == before[0]['items'][:3] and after[1:3] == before[1:3]
    assert after[3][0] == before[3][0] and len(after[3]) == 2
    assert after[0]['items'][3]['shot_preview']['selected_version_id'] is None
    pending = f.previews.get('owner', 'run', 'revised')
    intent = pending['strength_review']['intent']
    ProductionClipReview._check_intent(intent)
    assert intent['operation_id'] != f.revised['review_intent']['operation_id']
    assert intent['clip'] == f.revised['clip'] and intent['baseline'] is None
    assert intent['deadline_at'] > time.time()
    check, = intent['required_visual_checks']
    assert check['id'] == 'retain_composition' and 'clip-10' in check['description']
    for key in ('frame_indices', 'evaluation_skill_binding'):
        assert intent[key] == f.revised['review_intent'][key]

    def review(request, raw, *, submit):
        f.calls.append((deepcopy(request), raw, submit))
        result = _positive_report(request, 'clip', 23 if evidence == 'missing_positive_frame' else 10, [])
        cited = 'clip-23' if evidence == 'missing_check_frame' else 'clip-10'
        result['visual_checks'] = [dict(id=check['id'], status='passed', frame_ids=[cited])]
        return dict(state='completed', clip=result, comparison=None)

    f.previews.review.advance = review
    f.previews.tick()
    f.previews.tick()
    assert f.calls == [(intent, b'revised', True)]
    final = f.previews.get('owner', 'run', 'revised')
    assert final['status'] == 'completed'
    choice = compare(final, f.original, mandatory=True)
    if evidence == 'confirmed':
        assert choice['improved']
    else:
        assert choice == dict(improved=False, reason='同帧对照未保留首稿已观察到的亮点')
    for key in ('clip', 'review_intent', 'review_progress', 'independent_report', 'review_recovery'):
        assert pending[key] == final[key] == f.revised[key]
    assert f.snapshot()[1:3] == before[1:3]
