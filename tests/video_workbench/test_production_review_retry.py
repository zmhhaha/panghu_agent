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
    assert intent['operation_id'] != previous['review_intent']['operation_id'] and intent['deadline_at'] == start + 1199
    assert intent['clip'] == f.revised['clip'] and intent['baseline'] == f.original['clip']
    for key in ('frame_indices', 'visual_relation', 'narration', 'evaluation_skill_binding'):
        assert intent[key] == previous['review_intent'][key]
    clock.time = lambda: start + 1175
    f.previews.tick()
    assert f.calls == [(intent, 'clip', b'revised', True)]
    saved = f.previews.get('owner', 'run', 'revised')
    recovery = saved['review_recovery']
    assert recovery['clip']['state'] == 'completed' and saved['review_progress']['target'] == 'baseline'
    other = recovery['baseline_intent']
    assert other['deadline_at'] == clock.time() + 1199 <= saved['deadline_at']
    assert other['operation_id'] == intent['operation_id']
    # Restart after the first side's deadline. Only the original side may be submitted now.
    clock.time = lambda: start + 1220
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


def _timeout_clip_again(f):
    def timeout(intent, label, clip, raw, *, submit):
        assert label == 'clip' and raw == b'revised'
        key = ProductionClipReview._identity(intent, 'clip')
        return dict(state='timed_out', stop_proven=True,
                    sampling_id='clip-sample-' + key, review_id='clip-review-' + key)

    advance = f.previews.review._advance_clip
    f.previews.review._advance_clip = timeout
    f.previews.tick()
    f.previews.review._advance_clip = advance
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
        run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
            quality_comparison=dict(improved=False, reason='修订预演未完成'))
        f.runs._write(db, run)
    row = f.previews.get('owner', 'run', 'revised')
    assert row['status'] == 'timed_out'
    return row


@pytest.mark.parametrize('timeout_again', [False, True])
def test_second_manual_review_after_proven_clip_timeout_is_bounded(timed_out, timeout_again):
    f = timed_out
    f.resume()
    prior = _timeout_clip_again(f)
    before = f.snapshot()
    plan = f.preflight()
    assert plan['eligible'] and plan['new_professional_reviews'] == 1
    assert plan['previous_review_id'] == prior['review_progress']['review_id']
    assert plan['new_scene_modules'] == plan['new_correction_modules'] == plan['new_recordings'] == 0
    assert f.snapshot() == before and not f.calls
    run = f.runs.retry_module('owner', 'run', f.revision, 'second-retry')
    after = f.snapshot()
    assert f.runs.retry_module('owner', 'run', f.revision, 'second-retry') == run
    assert after == f.snapshot() and before[1:3] == after[1:3] and not f.calls
    assert before[3][0] == after[3][0] and before[3][1][-1] == after[3][1][-1]
    row = f.previews.get('owner', 'run', 'revised')
    assert row['review_intent']['operation_id'] == 'revised-resume-2'
    assert row['review_recovery']['previous']['review_recovery'] == prior['review_recovery']
    assert row['independent_report'] == prior['independent_report']
    if timeout_again:
        _timeout_clip_again(f)
        assert not f.preflight()['eligible']
        with pytest.raises(ServiceError):
            f.runs.retry_module('owner', 'run', f.revision, 'third-retry')
    else:
        f.previews.tick()
        f.previews.tick()
        assert [c[1] for c in f.calls] == ['clip', 'baseline']
        assert f.previews.get('owner', 'run', 'revised')['status'] == 'completed'


@pytest.mark.parametrize('change', ['receipt', 'original', 'deadline', 'result', 'unstopped', 'rebound'])
def test_second_review_rejects_changed_or_already_delivered_evidence(timed_out, change):
    f = timed_out
    f.resume()
    row = _timeout_clip_again(f)
    with f.runs.store.transaction() as db:
        if change == 'receipt':
            run = f.runs._read(db, 'run', 'owner')
            run['professional_review_retries'][0]['previous_sha256'] = digest('changed')
            f.runs._write(db, run)
        elif change == 'original':
            row['review_recovery']['previous']['stop_proven'] = False
        elif change == 'deadline':
            row['deadline_at'] += 1
        elif change == 'result':
            row['review_recovery']['clip'] = dict(state='completed')
        elif change == 'unstopped':
            row['review_progress']['stop_proven'] = False
        elif change == 'rebound':
            intent = row['review_intent']
            intent['narration'] = 'other'
            intent['sha256'] = digest({k: v for k, v in intent.items() if k != 'sha256'})
        f.previews._save(db, row)
    before = f.snapshot()
    assert not f.preflight()['eligible']
    with pytest.raises(ServiceError):
        f.runs.retry_module('owner', 'run', f.revision, 'second-retry')
    assert not f.calls and f.snapshot() == before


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


def _baseline_expiry(f):
    row = f.previews.get('owner', 'run', 'revised')
    intent = row['review_intent']
    key = ProductionClipReview._identity(intent, 'baseline')
    row['review_recovery'].update(clip=_positive_report(intent, 'clip', 10, []),
                                  baseline_intent=deepcopy(intent))
    row.update(status='timed_out', stop_proven=True, review_progress=dict(
        state='timed_out', target='baseline', stop_proven=True, sampling_id='clip-sample-' + key,
        review_id='clip-review-' + key))
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
        run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
            quality_comparison=dict(improved=False, reason='修订预演未完成'))
        f.runs._write(db, run)
        f.previews._save(db, row)
    return row


@pytest.mark.parametrize('second', [False, True])
def test_restart_only_the_stopped_baseline(timed_out, second):
    f = timed_out
    f.resume()
    if second:
        _timeout_clip_again(f)
        f.runs.retry_module('owner', 'run', f.revision, 'second-retry')
    prior = _baseline_expiry(f)
    plan = f.preflight()
    assert plan['eligible'] and plan['baseline_only'] and plan['new_professional_reviews'] == 1
    first = f.runs.retry_module('owner', 'run', f.revision, 'baseline-only')
    after = f.snapshot()
    assert f.runs.retry_module('owner', 'run', f.revision, 'baseline-only') == first and f.snapshot() == after
    f.previews.tick()
    assert len(f.calls) == 1 and f.calls[0][1:] == ('baseline', b'original', True)
    assert f.calls[0][0]['operation_id'] == 'revised-baseline'
    row = f.previews.get('owner', 'run', 'revised')
    assert row['status'] == 'completed'
    assert row['review_progress']['clip'] == prior['review_recovery']['clip']
    assert row['review_recovery']['previous_baseline']['review_progress'] == prior['review_progress']


@pytest.mark.parametrize('change', ['frames', 'receipt', 'source', 'skill', 'old_status', 'later_attempt'])
def test_baseline_restart_requires_bound_completed_clip(timed_out, change):
    f = timed_out
    f.resume()
    row = _baseline_expiry(f)
    clip = row['review_recovery']['clip']
    if change == 'frames':
        clip['frames'].pop()
    elif change == 'receipt':
        del clip['model_frame_receipt_sha256']
    elif change == 'source':
        clip['source']['sha256'] = digest('another-video')
    elif change == 'skill':
        clip['evaluation_skill_sha256'] = digest('another-skill')
    elif change == 'old_status':
        row['review_progress']['stop_proven'] = False
    elif change == 'later_attempt':
        row['review_recovery']['previous_baseline'] = {}
    with f.runs.store.transaction() as db:
        f.previews._save(db, row)
    before = f.snapshot()
    assert not f.preflight()['eligible']
    assert f.snapshot() == before and not f.calls


@pytest.mark.parametrize('legacy', [True, False])
def test_migrate_only_proven_legacy_baseline_deadline(timed_out, legacy, monkeypatch):
    from video_workbench import production_review_retry as retry
    f = timed_out
    if legacy:
        monkeypatch.setattr(retry, 'REVIEW_SECONDS', 599)
    f.resume()
    prior = _baseline_expiry(f)
    f.runs.retry_module('owner', 'run', f.revision, 'baseline-short')
    monkeypatch.setattr(retry, 'REVIEW_SECONDS', 1199)
    row = f.previews.get('owner', 'run', 'revised')
    intent = row['review_recovery']['baseline_intent']
    key = ProductionClipReview._identity(intent, 'baseline')
    row.update(status='timed_out', stop_proven=True, review_progress=dict(
        state='timed_out', target='baseline', stop_proven=True, sampling_id='clip-sample-' + key,
        review_id='clip-review-' + key))
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        if legacy:
            for receipt in run['professional_review_retries']:
                receipt.pop('review_seconds')
                receipt['sha256'] = digest({k:v for k,v in receipt.items() if k != 'sha256'})
        run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
        run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
            quality_comparison=dict(improved=False, reason='修订预演未完成'))
        f.runs._write(db, run)
        f.previews._save(db, row)
    assert f.preflight()['eligible'] is legacy
    if legacy:
        f.runs.retry_module('owner', 'run', f.revision, 'baseline-extended')
        f.previews.tick()
        assert len(f.calls) == 1 and f.calls[0][1:] == ('baseline', b'original', True)
        assert f.calls[0][0]['operation_id'] == 'revised-baseline-extended'
        result = f.previews.get('owner', 'run', 'revised')
        assert result['status'] == 'completed' and result['deadline_at'] > time.time() + 1100
        assert result['review_progress']['clip'] == prior['review_recovery']['clip']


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


def _record_empty_baseline(f, damage=None):
    row = f.previews.get('owner', 'run', 'revised')
    intent = row['review_recovery']['baseline_intent']
    key = ProductionClipReview._identity(intent, 'baseline')
    row.update(status='failed', stop_proven=True, review_progress=dict(
        state='failed', target='baseline', stop_proven=True, error=None,
        sampling_id='clip-sample-' + key, review_id='clip-review-' + key))
    if damage:
        row['review_progress'].update(damage)
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
        run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
            quality_comparison=dict(improved=False, reason='修订预演未完成'))
        f.runs._write(db, run)
        f.previews._save(db, row)


@pytest.mark.parametrize('damage', [dict(error='validation_failed'), dict(stop_proven=False),
                                  dict(issues=[]), dict(review_id='other'), dict(state='cancelled')])
def test_failed_baseline_must_be_stopped_and_empty(timed_out, damage):
    f = timed_out
    f.resume()
    _baseline_expiry(f)
    _record_empty_baseline(f, damage)
    assert not f.preflight()['eligible']


@pytest.mark.parametrize('finish', [True,False])
def test_empty_baseline_failure_does_not_redraw_or_use_unbounded_retries(timed_out, finish):
    f = timed_out
    f.resume()
    prior = _baseline_expiry(f)
    f.runs.retry_module('owner', 'run', f.revision, 'baseline-0')
    for i in (1,2):
        _record_empty_baseline(f)
        assert f.preflight()['baseline_only']
        key = f'baseline-retry-{i}'
        before = f.runs.retry_module('owner', 'run', f.revision, key)
        assert f.runs.retry_module('owner', 'run', f.revision, key) == before
        row = f.previews.get('owner', 'run', 'revised')
        assert row['review_recovery']['baseline_intent']['operation_id'] == f'revised-baseline-failed-{i}'
    if finish:
        f.previews.tick()
        assert len(f.calls) == 1 and f.calls[0][1:] == ('baseline', b'original', True)
        result = f.previews.get('owner', 'run', 'revised')
        assert result['review_progress']['clip'] == prior['review_recovery']['clip']
    else:
        _record_empty_baseline(f)
        assert not f.preflight()['eligible']
        assert not f.calls


def test_context_check_is_separate_preserves_reports_and_requires_all_references(different_citations):
    from video_workbench.production_shot_previews import _spatial_review
    f = different_citations
    row = f.revised
    row['snapshot_manifest'].update(shot_start_frame=72, shot_end_frame=96)
    spatial = [dict(id='space', description='Confirm contact')]
    pose = [dict(id='pose', description='Check the same arm')]
    row.update(required_visual_checks=spatial, revision_check_frames=dict(pose=[10, 23]))
    intent = row['review_intent']
    intent['required_visual_checks'] = spatial + pose
    intent['sha256'] = digest({k: v for k, v in intent.items() if k != 'sha256'})
    progress = row['review_progress']
    progress['clip']['aesthetics']['composition']['frame_ids'] = ['clip-10']
    progress['clip']['visual_checks'] = [dict(id=c['id'], reason='No contact frame',
        status='insufficient_evidence', frame_ids=['clip-10','clip-23']) for c in spatial + pose]
    with f.runs.store.transaction() as db:
        f.previews._save(db, row)
    assert _spatial_review(row, spatial)['status'] == 'insufficient_evidence'
    assert not compare(row, f.original, mandatory=True)['improved']
    before = f.snapshot()
    plan = f.preflight()
    assert plan['eligible'] and plan['new_context_reviews'] == 1
    assert plan['new_professional_reviews'] == plan['new_shot_previews'] == plan['new_scene_modules'] == 0
    assert set(plan['context_frame_indices']) > {10, 23}
    assert f.snapshot() == before and not f.calls
    f.runs.retry_module('owner', 'run', f.revision, 'context-1')
    def supplement(request, raw, *, submit):
        f.calls.append((request, raw, submit))
        assert request['baseline'] is None and request['operation_id'] == 'revised-context'
        report = _positive_report(request, 'clip', 10, [])
        report['visual_checks'] = [dict(id=c['id'], status='passed', reason='Contact is visible',
            frame_ids=[f'clip-{i}' for i in request['frame_indices']]) for c in spatial + pose]
        return dict(state='completed', clip=report, comparison=None)
    f.previews.review.advance = supplement
    f.previews.tick()
    f.previews.tick()
    final = f.previews.get('owner', 'run', 'revised')
    assert len(f.calls) == 1 and f.calls[0][1:] == (b'revised', True)
    assert final['review_progress'] == progress
    assert compare(final, f.original, mandatory=True)['improved']
    assert _spatial_review(final, spatial)['status'] == 'passed'
    for change in ('citation', 'dropped', 'media', 'receipt', 'skill', 'comparison'):
        changed = deepcopy(final)
        clip = changed['context_review']['result']['clip']
        if change == 'citation':
            clip['visual_checks'][1]['frame_ids'].remove('clip-10')
        elif change == 'dropped':
            clip['frames'].pop()
        elif change == 'media':
            clip['source']['sha256'] = digest('other')
        elif change == 'receipt':
            clip.pop('model_frame_receipt_sha256')
        elif change == 'skill':
            clip['aesthetics_skill_sha256'] = digest('other')
        elif change == 'comparison':
            changed['review_progress']['clip']['summary'] = 'changed'
        assert not compare(changed, f.original, mandatory=True)['improved']
        assert _spatial_review(changed, spatial)['status'] == 'insufficient_evidence'


@pytest.mark.parametrize('legacy', [False, True])
def test_context_covers_both_sides_of_a_cut_and_can_expand_an_uncertain_legacy_review(
        different_citations, monkeypatch, legacy):
    from video_workbench import production_context_review as context
    from video_workbench.production_shot_previews import _spatial_review
    f = different_citations
    row = f.revised
    row['snapshot_manifest'].update(shot_start_frame=72, shot_end_frame=96)
    spatial = [dict(id='space', description='Two short contacts on either side of a cut.')]
    row.update(required_visual_checks=spatial)
    indices = [0, 8, 10, 23]
    row['review_sampling'].update(frame_indices=indices, action_cuts=[10])
    intent = row['review_intent']
    intent.update(required_visual_checks=spatial, frame_indices=indices)
    intent['sha256'] = digest({k: v for k, v in intent.items() if k != 'sha256'})
    revised = _positive_report(intent, 'clip', 10, [])
    revised['visual_checks'] = [dict(id='space', reason='No contact frame', status='insufficient_evidence',
        frame_ids=[f'clip-{i}' for i in indices])]
    original = _positive_report(intent, 'baseline', 10, [dict(kind='clarity', severity='minor')])
    row['review_progress'].update(clip=revised, comparison=ProductionClipReview._comparison(revised, original))
    with f.runs.store.transaction() as db:
        f.previews._save(db, row)
    def supplement(request, raw, *, submit):
        f.calls.append((request, raw, submit))
        report = _positive_report(request, 'clip', 10, [])
        both = any(0 < n < 8 for n in request['frame_indices'])
        report['visual_checks'] = [dict(id='space', status='passed' if both else 'insufficient_evidence',
            reason='Examined both windows' if both else 'First gap missing',
            frame_ids=[f'clip-{i}' for i in request['frame_indices']])]
        return dict(state='completed', clip=report, comparison=None)
    f.previews.review.advance = supplement
    with monkeypatch.context() as m:
        if legacy:
            m.setattr(context, 'expanded_plan', lambda row: {})
        f.runs.retry_module('owner', 'run', f.revision, 'contact-recheck')
        f.previews.tick()
    if legacy:
        prior = f.previews.get('owner', 'run', 'revised')
        assert _spatial_review(prior, spatial)['status'] == 'insufficient_evidence'
        with f.runs.store.transaction() as db:
            run = f.runs._read(db, 'run', 'owner')
            run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
            run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
                quality_comparison=dict(improved=False, reason='同镜补查证据未通过'))
            f.runs._write(db, run)
        plan = f.preflight()
        assert plan['eligible'] and plan['expanded_context_only'] and plan['new_context_reviews'] == 1
        assert any(0 < n < 8 for n in plan['context_frame_indices'])
        first = f.runs.retry_module('owner', 'run', f.revision, 'other-shots')
        assert f.runs.retry_module('owner', 'run', f.revision, 'other-shots') == first
        f.previews.tick()
    final = f.previews.get('owner', 'run', 'revised')
    assert _spatial_review(final, spatial)['status'] == 'passed'
    assert compare(final, f.original, mandatory=True)['improved']
    assert final['review_progress'] == row['review_progress'] and len(f.calls) == (2 if legacy else 1)
    if legacy:
        assert final['context_review'] == prior['context_review']
        final['context_review']['result']['clip']['visual_checks'][0]['status'] = 'needs_revision'
        assert _spatial_review(final, spatial)['status'] == 'insufficient_evidence'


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


@pytest.fixture
def closed_strength_review(different_citations):
    from video_workbench.production_strength_review import MISSING
    f = different_citations
    # Two findings in the original professional comparison, one separate minor
    # finding in the targeted review. The former policy rejected every finding.
    row = f.revised
    row['review_progress']['comparison']['baseline']['issues'].append(
        dict(kind='continuity', severity='minor', frame_ids=['baseline-10', 'baseline-23']))
    with f.runs.store.transaction() as db:
        f.previews._save(db, row)
    f.resume_strength()

    def review(request, raw, *, submit):
        assert raw == b'revised' and submit
        issue = dict(issue_id='paper-drift', kind='motion', severity='minor', frame_ids=['clip-0', 'clip-10'])
        clip = _positive_report(request, 'clip', 10, [issue])
        clip['visual_checks'] = [dict(id='retain_composition', status='passed', frame_ids=['clip-10'])]
        return dict(state='completed', clip=clip, comparison=None)

    f.previews.review.advance = review
    f.previews.tick()
    f.previews.review.advance = f.previews.reserve = lambda *a, **kw: pytest.fail('new work requested')
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
        run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
            quality_comparison=dict(improved=False, reason=MISSING))
        f.runs._write(db, run)
    f.reselect = lambda: f.runs.retry_module('owner', 'run', f.revision, 'reselect-1')
    return f


def _completed_full_check(different_citations, *, advisory=False):
    from video_workbench.production_strength_review import MISSING
    f = different_citations
    row = f.revised
    for report in (row['review_progress']['comparison']['baseline'], f.original['review_progress']['clip']):
        report['aesthetics']['style'] = deepcopy(report['aesthetics']['composition'])
        report['aesthetics']['composition']['frame_ids'].append('baseline-23')
    new = row['review_progress']['clip']
    new['aesthetics']['style'] = deepcopy(new['aesthetics']['composition'])
    for report in (row['review_progress']['clip'], row['review_progress']['comparison']['baseline'],
                   f.original['review_progress']['clip']):
        for frame in report['frames']:
            frame['sha256'] = digest(frame['time_seconds'])
    if advisory:
        for report, status in ((f.original['review_progress']['clip'], 'advisory'),
                               (row['review_progress']['comparison']['baseline'], 'visible_harm'),
                               (new, 'positive')):
            report['aesthetics']['depth'] = dict(report['aesthetics']['style'], status=status)
    with f.runs.store.transaction() as db:
        f.previews._save(db, row)
        f.previews._save(db, f.original)
    f.resume_strength()
    def check(request, raw, *, submit):
        f.calls.append((request, raw, submit))
        clip = _positive_report(request, 'clip', 10, [])
        for frame in clip['frames']:
            frame['sha256'] = digest(frame['time_seconds'])
        second = len(f.calls) > 1
        ids = ['clip-10', 'clip-23'] if second else ['clip-10']
        clip['aesthetics']['composition']['frame_ids'] = ids
        clip['visual_checks'] = [dict(id='retain_composition', frame_ids=ids, reason='Observed',
                                     status='passed' if second else 'insufficient_evidence')]
        clip['aesthetics']['style'] = dict(status='positive', frame_ids=['clip-10'], evidence='clear')
        if advisory:
            clip['aesthetics']['depth'] = dict(clip['aesthetics']['style'],
                status='advisory' if second else 'positive', evidence='Desk line slightly faint.')
        if not second:
            clip['visual_checks'].append(dict(id='retain_style', frame_ids=['clip-10'],
                                              reason='Observed', status='passed'))
        return dict(state='completed', clip=clip, comparison=None)
    f.previews.review.advance = check
    f.previews.tick()
    before = f.previews.get('owner', 'run', 'revised')
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
        run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
            quality_comparison=dict(improved=False, reason=MISSING))
        f.runs._write(db, run)
    assert not compare(before, f.original, mandatory=True)['improved']
    plan = f.preflight()
    assert plan['eligible'] and plan['full_strength_only'] and plan['new_strength_reviews'] == 1
    assert plan['new_professional_reviews'] == plan['new_shot_previews'] == plan['new_scene_modules'] == 0
    run = f.runs.retry_module('owner', 'run', f.revision, 'all-references')
    assert f.runs.retry_module('owner', 'run', f.revision, 'all-references') == run
    f.previews.tick()
    final = f.previews.get('owner', 'run', 'revised')
    assert len(f.calls) == 2 and f.calls[-1][0]['operation_id'] == 'revised-full-strengths'
    assert final['strength_review'] == before['strength_review']
    assert final['review_progress'] == before['review_progress']
    return final


def test_full_strength_retry_keeps_missing_result_and_requires_real_confirmation(different_citations):
    f = different_citations
    final = _completed_full_check(f)
    assert compare(final, f.original, mandatory=True)['improved']
    for damage in ('intent', 'comparison', 'receipt', 'old_verdict'):
        bad = deepcopy(final)
        full = bad['full_strength_review']
        if damage == 'intent':
            full['intent']['operation_id'] = 'another'
        elif damage == 'comparison':
            full['comparison_sha256'] = digest('other')
        elif damage == 'receipt':
            full['result']['clip']['model_frame_receipt_sha256'] = None
        elif damage == 'old_verdict':
            bad['strength_review']['result']['clip']['visual_checks'][0]['status'] = 'needs_revision'
        assert not compare(bad, f.original, mandatory=True)['improved']


def test_complete_check_advisory_is_charged_and_reselected_without_any_new_work(different_citations, monkeypatch):
    from video_workbench.production_strength_review import FULL_MISSING
    f = different_citations
    final = _completed_full_check(f, advisory=True)
    saved = deepcopy(final)
    choice = compare(final, f.original, mandatory=True)
    assert final == saved and choice['improved'] and choice['before'] == 40 and choice['after'] == 1
    assert choice['advisory_dimensions'] == ['depth']
    assert choice['full_strength_review_id'] == final['full_strength_review']['result']['clip']['review_id']
    assert not compare(final, mandatory=True)['improved']
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
        run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
            quality_comparison=dict(improved=False, reason=FULL_MISSING))
        f.runs._write(db, run)
    before = f.snapshot()
    plan = f.preflight()
    assert plan['eligible'] and plan['selection_only'] and plan['selection'] == choice
    assert plan['previous_review_id'] == choice['full_strength_review_id']
    assert all(plan[k] == 0 for k in ('new_strength_reviews', 'new_professional_reviews', 'new_correction_modules',
        'new_scene_modules', 'new_shot_previews', 'whole_film_renders', 'new_recordings', 'submissions'))
    assert before == f.snapshot()
    queued = f.runs.retry_module('owner', 'run', f.revision, 'reselect-full')
    assert f.runs.retry_module('owner', 'run', f.revision, 'reselect-full') == queued
    after = f.snapshot()
    run = deepcopy(after[0])
    assert after[1:] == before[1:] and run['professional_review_retries'][:-1] == before[0]['professional_review_retries']
    assert run['professional_review_retries'][-1]['selection']['comparison'] == choice
    assert len(f.calls) == 2
    # No spatial requirement in this fixture. Selection must still compare both prior reports.
    def no_work(*a, **kw):
        pytest.fail('unexpected review, preview or blind preference')
    monkeypatch.setattr(f.previews, '_prefer_revision', no_work)
    monkeypatch.setattr(f.previews, 'reserve', no_work)
    monkeypatch.setattr(f.previews.review, 'advance', no_work)
    monkeypatch.setattr(f.previews.film, 'module_package', lambda *args: {})
    monkeypatch.setattr('video_workbench.creative_film_module_contract.validate_module_package', lambda package: package)
    monkeypatch.setattr(f.runs, '_film_predecessor', lambda *args: None)
    def bind(current, index, child, package, predecessor):
        current['items'][index]['module_version_id'] = child['version_id']
    monkeypatch.setattr(f.runs, '_bind_module_result', bind)
    assert not f.previews._advance(f.runs, run, {}, 3, run['items'][3])
    state = run['items'][3]['shot_preview']
    assert state['selected_version_id'] == final['version_id'] and state['quality_comparison'] == choice
    assert f.snapshot() == after


def test_complete_check_advisory_cannot_trade_an_earlier_strength_or_tie(different_citations):
    f = different_citations
    final = _completed_full_check(f, advisory=True)
    for damage in ('original', 'baseline', 'required', 'evidence', 'tie'):
        row, base = deepcopy((final, f.original))
        before = row['review_progress']['comparison']['baseline']
        advice = row['full_strength_review']['result']['clip']['aesthetics']
        if damage == 'original':
            base['review_progress']['clip']['aesthetics']['depth']['status'] = 'positive'
        if damage == 'baseline':
            before['aesthetics']['depth']['status'] = 'positive'
        if damage == 'required':
            advice['composition']['status'] = 'advisory'
            advice['depth']['status'] = 'positive'
        if damage == 'evidence':
            advice['depth']['evidence'] = ''
        if damage == 'tie':
            before['aesthetics']['depth']['status'] = 'advisory'
            before['issues'] = []
        if damage in ('tie', 'baseline'):
            row['strength_review']['comparison_sha256'] = digest(row['review_progress'])
            row['full_strength_review'].update(comparison_sha256=digest(row['review_progress']),
                                               prior_strength_sha256=digest(row['strength_review']))
        choice = compare(row, base, mandatory=True)
        assert not choice['improved']
        if damage == 'tie':
            assert choice['before'] == choice['after'] == 1


def test_disputed_axis_keeps_advisory_penalty_after_authenticated_recheck(different_citations):
    f = different_citations
    row = f.revised
    first = f.original['review_progress']['clip']
    first['aesthetics']['composition'].update(status='visible_harm', suggestion='Check the desk.')
    current = row['review_progress']['clip']
    current['aesthetics']['composition'].update(status='advisory', suggestion='Compare the desk edge.')
    for report in (first, current, row['review_progress']['comparison']['baseline']):
        for frame in report['frames']:
            frame['sha256'] = digest(frame['time_seconds'])
    with f.runs.store.transaction() as db:
        f.previews._save(db, f.original)
        f.previews._save(db, row)
    pending = f.preflight()
    assert pending['eligible'] and pending['disputed_strength_only'] and pending['new_strength_reviews'] == 1
    assert pending['new_shot_previews'] == pending['new_professional_reviews'] == pending['new_scene_modules'] == 0
    def recheck(request, raw, *, submit):
        f.calls.append(request)
        clip = _positive_report(request, 'clip', 10, [])
        for frame in clip['frames']:
            frame['sha256'] = digest(frame['time_seconds'])
        clip['aesthetics']['composition']['frame_ids'] = ['clip-10', 'clip-23']
        clip['visual_checks'] = [dict(id='retain_composition', frame_ids=['clip-10','clip-23'],
                                     status='passed', reason='Both views verified.')]
        return dict(state='completed', clip=clip, comparison=None)
    f.previews.review.advance = recheck
    result = f.runs.retry_module('owner', 'run', f.revision, 'disputed-only')
    assert f.runs.retry_module('owner', 'run', f.revision, 'disputed-only') == result
    f.previews.tick()
    final = f.previews.get('owner', 'run', 'revised')
    assert len(f.calls) == 1 and f.calls[0]['operation_id'] == 'revised-disputed'
    assert final['review_progress'] == row['review_progress']
    choice = compare(final, f.original, mandatory=True)
    assert choice['improved'] and choice['after'] == 1 and choice['advisory_dimensions'] == ['composition']
    assert not compare(final)['improved']
    final['disputed_strength_review']['result']['clip']['visual_checks'][0]['status'] = 'insufficient_evidence'
    assert not compare(final, f.original, mandatory=True)['improved']


@pytest.fixture
def closed_disputed_advisory(different_citations):
    """A completed comparison rejected solely because the supplement retained the advisory."""
    f = different_citations
    row = f.revised
    first = f.original['review_progress']['clip']
    progress = row['review_progress']
    baseline, current = progress['comparison']['baseline'], progress['clip']
    for report, label in ((first, 'baseline'), (baseline, 'baseline'), (current, 'clip')):
        for frame in report['frames']:
            frame['sha256'] = digest(frame['time_seconds'])
        cites = [label + '-10', label + '-23']
        report['aesthetics']['composition']['frame_ids'] = cites.copy()
        if report is not current:
            report['issues'] = [dict(issue_id='cart', kind='continuity', severity='minor',
                                     problem='The cart loses its display.', frame_ids=cites.copy())]
        if report is not first:
            report['visual_checks'] = [dict(id='revision_pose_1', frame_ids=cites.copy(),
                status='passed' if report is current else 'needs_revision',
                reason='The display is restored.' if report is current else 'The display disappears.')]
    first['aesthetics']['composition'].update(status='visible_harm', suggestion='Restore the cart display.')
    current['aesthetics']['composition'].update(status='advisory', suggestion='Compare the panel height.')
    row['revision_check_frames'] = dict(revision_pose_1=[23])
    with f.runs.store.transaction() as db:
        f.previews._save(db, f.original)
        f.previews._save(db, row)
    assert f.preflight()['disputed_strength_only']

    def recheck(request, raw, *, submit):
        assert raw == b'revised' and submit
        f.calls.append(request)
        clip = _positive_report(request, 'clip', 10, [])
        for frame in clip['frames']:
            frame['sha256'] = digest(frame['time_seconds'])
        clip['aesthetics']['composition'].update(status='advisory', suggestion='Align the panel heights.',
            evidence='The same cart and display remain identifiable despite a taller front panel.',
            frame_ids=['clip-10', 'clip-23'])
        clip['visual_checks'] = [dict(id='retain_composition', status='passed', frame_ids=['clip-10', 'clip-23'],
                                     reason='Display continuity is restored. The panel is slightly taller.')]
        return dict(state='completed', clip=clip, comparison=None)

    f.previews.review.advance = recheck
    f.runs.retry_module('owner', 'run', f.revision, 'review-dispute')
    f.previews.tick()
    assert len(f.calls) == 1
    f.calls.clear()
    f.previews.review.advance = f.previews.reserve = lambda *a, **kw: pytest.fail('new work requested')
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        run.update(status='failed', phase='shot_preview', error=correction.ERROR, finished_at=time.time())
        run['items'][3]['shot_preview'].update(status='needs_input', error=correction.ERROR,
            quality_comparison=dict(improved=False, reason='争议亮点完整核对未通过'))
        f.runs._write(db, run)
    f.reselect = lambda: f.runs.retry_module('owner', 'run', f.revision, 'select-dispute')
    return f


def test_closed_disputed_advisory_reselects_without_rerender_or_review(closed_disputed_advisory, monkeypatch):
    f = closed_disputed_advisory
    before = f.snapshot()
    proposal = f.preflight()
    assert proposal['eligible'] and proposal['selection_only'] and proposal['selection']['improved']
    assert proposal['selection']['after'] == 1 and proposal['selection']['advisory_dimensions'] == ['composition']
    assert all(proposal[k] == 0 for k in ('new_strength_reviews', 'new_professional_reviews', 'new_correction_modules',
        'new_scene_modules', 'new_shot_previews', 'whole_film_renders', 'new_recordings', 'submissions'))
    assert f.snapshot() == before
    queued = f.reselect()
    after = f.snapshot()
    assert f.reselect() == queued and after == f.snapshot() and before[1:] == after[1:]
    run = after[0]
    assert run['professional_review_retries'][:-1] == before[0]['professional_review_retries']
    receipt = run['professional_review_retries'][-1]
    assert receipt['selection_only'] and receipt['selection']['comparison'] == proposal['selection']
    assert receipt['previous_comparison']['reason'] == '争议亮点完整核对未通过'
    assert run['items'][3]['shot_preview']['status'] == 'comparing'

    def follow(runs, current, index, item, original, child, *, retained):
        assert retained == f.previews.get('owner', 'run', 'revised')
        assert compare(retained, original, mandatory=True) == proposal['selection']
        return False

    monkeypatch.setattr(f.previews, '_follow_correction', follow)
    assert not f.previews._advance(f.runs, run, {}, 3, run['items'][3])
    assert f.snapshot() == after and not f.calls


@pytest.mark.parametrize('change', ('evidence', 'receipt', 'reason'))
def test_closed_disputed_advisory_rejects_changed_history(closed_disputed_advisory, change):
    f = closed_disputed_advisory
    row = f.previews.get('owner', 'run', 'revised')
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        if change == 'evidence':
            row['disputed_strength_review']['result']['clip']['visual_checks'][0]['frame_ids'].pop()
        if change == 'receipt':
            run['professional_review_retries'].pop()
        if change == 'reason':
            run['items'][3]['shot_preview']['quality_comparison']['reason'] = '必检项未通过'
        f.runs._write(db, run)
        f.previews._save(db, row)
    before = f.snapshot()
    assert not f.preflight()['eligible']
    with pytest.raises(ServiceError):
        f.reselect()
    assert f.snapshot() == before and not f.calls


def test_selection_only_reuses_terminal_media_and_evidence(closed_strength_review, monkeypatch):
    f = closed_strength_review
    before = f.snapshot()
    plan = f.preflight()
    assert plan['eligible'] and plan['selection_only'] and plan['selection']['improved']
    assert plan['selection']['after'] == 10 and plan['selection']['before'] == 20
    assert plan['selection']['followup_issue_ids'] == ['paper-drift']
    assert all(plan[k] == 0 for k in ('new_strength_reviews', 'new_professional_reviews', 'new_correction_modules',
        'new_scene_modules', 'new_shot_previews', 'whole_film_renders', 'new_recordings', 'submissions'))
    assert f.snapshot() == before
    queued = f.reselect()
    after = f.snapshot()
    assert f.reselect() == queued and f.snapshot() == after
    assert after[1:] == before[1:] and after[0]['items'][:3] == before[0]['items'][:3]
    run = after[0]
    item = run['items'][3]
    state = item['shot_preview']
    receipt = run['professional_review_retries'][-1]
    assert run['professional_review_retries'][:-1] == before[0]['professional_review_retries']
    assert receipt['selection_only'] and receipt['selection']['comparison'] == plan['selection']
    assert state['quality_comparison'] == receipt['previous_comparison'] == before[0]['items'][3]['shot_preview']['quality_comparison']
    assert state['status'] == 'comparing' and state['selected_version_id'] is None

    def follow(runs, current, index, target, original, child, *, retained):
        assert current is run and target is item and index == 3 and child['id'] == 'correction'
        assert original == f.previews.get('owner', 'run', 'original')
        assert retained == f.previews.get('owner', 'run', 'revised')
        assert compare(retained, original, mandatory=True) == plan['selection']
        return False

    monkeypatch.setattr(f.previews, '_follow_correction', follow)
    assert not f.previews._advance(f.runs, run, {}, 3, item)
    assert f.snapshot() == after and not f.calls


@pytest.mark.parametrize('change', ('plan', 'frame', 'major', 'media', 'receipt', 'other_reason', 'spatial'))
def test_selection_only_rejects_unverified_or_unrelated_failure(closed_strength_review, change):
    f = closed_strength_review
    row = f.previews.get('owner', 'run', 'revised')
    extra = row['strength_review']
    with f.runs.store.transaction() as db:
        run = f.runs._read(db, 'run', 'owner')
        if change == 'plan':
            extra['plan']['checks'][0]['description'] = 'changed'
        if change == 'frame':
            extra['result']['clip']['visual_checks'][0]['frame_ids'] = ['clip-23']
        if change == 'major':
            extra['result']['clip']['issues'][0]['severity'] = 'major'
        if change == 'media':
            db.execute('UPDATE production_shot_previews SET video=? WHERE id=?', (b'changed', row['id']))
        if change == 'receipt':
            run['professional_review_retries'].pop()
        if change == 'other_reason':
            run['items'][3]['shot_preview']['quality_comparison']['reason'] = 'other'
        if change == 'spatial':
            run['frozen']['scenes'][3]['spatial_review'] = [dict(id='required_missing')]
            run['binding_sha256'] = digest(run['frozen'])
        f.runs._write(db, run)
        f.previews._save(db, row)
    before = f.snapshot()
    assert not f.preflight()['eligible']
    with pytest.raises(ServiceError):
        f.reselect()
    assert f.snapshot() == before and not f.calls


def test_selection_only_never_recreates_missing_preview_after_queue(closed_strength_review):
    f = closed_strength_review
    f.reselect()
    with f.runs.store.transaction() as db:
        db.execute('DELETE FROM production_shot_previews WHERE id=?', ('revised',))
    before = f.snapshot()
    run = before[0]
    with pytest.raises(ServiceError, match='production_shot_preview_not_found'):
        f.previews._advance(f.runs, run, {}, 3, run['items'][3])
    assert f.snapshot() == before and not f.calls
