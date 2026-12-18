"""Blind first-pass recall is stored before professional materials are released."""
import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_review_passes import ProductionReviewStore
from video_workbench.store import Store


OWNER = 'local-developer'


def media():
    return dict(clip_sha256='a' * 64, duration_seconds=9.12, source_kind='shot-preview',
        source_id='preview-1', source_sha256='b' * 64)


def recall():
    return dict(what_happened='The drop fell on the shoe, then the sentence appeared.',
        noticed_first='the pink drop', remembered_sentence='啪嗒',
        uncertainties=['I did not finish reading the last sentence'])


def materials():
    return dict(goal='Show that the drop lands before the sentence is read.',
        beat_sheet=[dict(beat_id='drop', start_frame=10, end_frame=30)],
        teaching_objective='notice the sound detail',
        adjacent_shots=[dict(scene_id='scene-0'), dict(scene_id='scene-2')],
        word_points=[dict(text='啪嗒', start_seconds=8.28)],
        frame_evidence=[dict(frame_id='frame-1', sha256='c' * 64)])


def finding(identifier='finding-1', cause='attention', severity='major'):
    return dict(finding_id=identifier, cause=cause, severity=severity,
        reason='The drop competes with the sentence', frame_range=dict(start_frame=10, end_frame=30),
        objects=['shoe'], layers=['droplet'], evidence=['frame-1'], expected='Look at the drop first.')


def setup(tmp_path):
    reviews = ProductionReviewStore(Store(tmp_path / 'workbench.db'))
    project = reviews.store.create_project(OWNER, dict(title='review', script='write'))
    return reviews, project


def test_first_pass_has_a_neutral_prompt_and_stores_recall_once(tmp_path):
    reviews, project = setup(tmp_path)
    first = reviews.create_first(OWNER, project['id'], dict(media=media(),
        reviewer_kind='model', subject_id='reviewer-model'), 'review-first-1')
    assert first['status'] == 'awaiting_recall'
    assert 'No script' in first['neutral_prompt']
    assert first['recall'] is None and first['formal_review_approved'] is False
    assert reviews.create_first(OWNER, project['id'], dict(media=media(),
        reviewer_kind='model', subject_id='reviewer-model'), 'review-first-1') == first
    saved = reviews.submit_recall(OWNER, first['id'], recall(), 'review-recall-1')
    assert saved['status'] == 'recall_saved'
    assert saved['recall'] == recall()
    assert reviews.submit_recall(OWNER, first['id'], recall(), 'review-recall-1') == saved
    with pytest.raises(ServiceError, match='production_review_recall_closed'):
        reviews.submit_recall(OWNER, first['id'],
            dict(recall(), noticed_first='something else'), 'review-recall-2')


def test_professional_materials_wait_for_recall_and_keep_the_first_answer(tmp_path):
    reviews, project = setup(tmp_path)
    first = reviews.create_first(OWNER, project['id'], dict(media=media(),
        reviewer_kind='human', subject_id='reviewer-human'), 'review-first-2')
    request = dict(reviewer_kind='human', subject_id='professional-1', materials=materials())
    with pytest.raises(ServiceError, match='production_review_recall_required'):
        reviews.open_professional(OWNER, first['id'], request, 'review-professional-early')
    saved = reviews.submit_recall(OWNER, first['id'], recall(), 'review-recall-2')
    with pytest.raises(ServiceError, match='production_review_materials_invalid'):
        reviews.open_professional(OWNER, first['id'],
            dict(request, materials={'goal': 'only a goal'}), 'review-professional-missing')
    professional = reviews.open_professional(OWNER, first['id'], request,
        'review-professional-1')
    assert professional['id'] != first['id']
    assert professional['first_pass_id'] == first['id']
    assert professional['media'] == saved['media']
    assert professional['first_recall'] == recall()
    assert professional['formal_review_approved'] is False
    assert reviews.open_professional(OWNER, first['id'], request,
        'review-professional-1') == professional
    with pytest.raises(ServiceError, match='production_review_professional_closed'):
        reviews.open_professional(OWNER, first['id'],
            dict(request, subject_id='another'), 'review-professional-2')


def test_hidden_intent_cannot_enter_the_first_pass_and_reviewers_stay_separate(tmp_path):
    reviews, project = setup(tmp_path)
    with pytest.raises(ServiceError, match='production_review_first_request_invalid'):
        reviews.create_first(OWNER, project['id'], dict(media=media(), reviewer_kind='model',
            subject_id='reviewer', goal='the expected answer'), 'review-hidden-intent')
    model = reviews.create_first(OWNER, project['id'], dict(media=media(),
        reviewer_kind='model', subject_id='model-1'), 'review-first-model')
    child = reviews.create_first(OWNER, project['id'], dict(media=media(),
        reviewer_kind='child', subject_id='child-pseudonym-1'), 'review-first-child')
    assert model['reviewer_kind'] == 'model' and child['reviewer_kind'] == 'child'
    assert {row['id'] for row in reviews.list(OWNER, project['id'])} == {model['id'], child['id']}


def test_review_routes_keep_the_recall_gate_and_separate_rows(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='review', script='write')).json()
        unavailable = client.post('/api/v1/production-runs/missing/shot-previews/missing/viewings',
            json=dict(reviewer_kind='human'), headers={'Idempotency-Key': 'missing-preview'})
        assert unavailable.status_code == 404 and 'production_shot_preview_not_found' in unavailable.text
        created = client.post(f"/api/v1/projects/{project['id']}/review-passes",
            json=dict(media=media(), reviewer_kind='human', subject_id='human-1'),
            headers={'Idempotency-Key': 'review-http-first'})
        assert created.status_code == 201, created.text
        first = created.json()
        early = client.post(f"/api/v1/review-passes/{first['id']}/professional",
            json=dict(reviewer_kind='human', subject_id='professional-1', materials=materials()),
            headers={'Idempotency-Key': 'review-http-early'})
        assert early.status_code == 409
        saved = client.post(f"/api/v1/review-passes/{first['id']}/recall",
            json=recall(), headers={'Idempotency-Key': 'review-http-recall'})
        assert saved.status_code == 200, saved.text
        professional = client.post(f"/api/v1/review-passes/{first['id']}/professional",
            json=dict(reviewer_kind='human', subject_id='professional-1', materials=materials()),
            headers={'Idempotency-Key': 'review-http-professional'})
        assert professional.status_code == 200, professional.text
        assert professional.json()['id'] != first['id']


def test_professional_findings_keep_routes_server_side_and_do_not_pass_automatically(tmp_path):
    reviews, project = setup(tmp_path)
    first = reviews.create_first(OWNER, project['id'], dict(media=media(),
        reviewer_kind='human', subject_id='human-1'), 'review-first-findings')
    reviews.submit_recall(OWNER, first['id'], recall(), 'review-recall-findings')
    professional = reviews.open_professional(OWNER, first['id'], dict(
        reviewer_kind='human', subject_id='professional-1', materials=materials()),
        'review-professional-findings')
    request = dict(verdict='needs_revision', findings=[finding(),
        finding('finding-2', cause='occlusion', severity='blocker')])
    saved = reviews.submit_findings(OWNER, professional['id'], request, 'review-findings-1')
    assert saved['status'] == 'findings_saved'
    assert saved['verdict'] == 'needs_revision'
    assert [row['route'] for row in saved['findings']] == ['creative_replan', 'stage5_local']
    assert saved['formal_review_approved'] is False
    assert reviews.submit_findings(OWNER, professional['id'], request, 'review-findings-1') == saved
    with pytest.raises(ServiceError, match='production_review_findings_closed'):
        reviews.submit_findings(OWNER, professional['id'],
            dict(request, verdict='pass', findings=[]), 'review-findings-2')
    with pytest.raises(ServiceError, match='production_review_finding_invalid'):
        reviews.submit_findings(OWNER, first['id'], dict(request, findings=[
            dict(finding(), route='creative_replan')]), 'review-findings-extra')
    with pytest.raises(ServiceError, match='production_review_finding_duplicate'):
        reviews.submit_findings(OWNER, first['id'], dict(request, findings=[
            finding('a'), finding('b')]), 'review-findings-duplicate')
    with pytest.raises(ServiceError, match='production_review_findings_required'):
        reviews.submit_findings(OWNER, first['id'],
            dict(verdict='needs_revision', findings=[]), 'review-findings-empty')


def test_viewing_uses_original_clip_and_checks_elapsed_time(tmp_path, monkeypatch):
    import hashlib
    import json
    from video_workbench.production_shot_previews import ProductionShotPreviews
    reviews, project = setup(tmp_path)
    ProductionShotPreviews(reviews.store, None, None)
    raw = b'clip'
    clip = dict(run_id='run', version_id='preview', duration_seconds=5,
                sha256=hashlib.sha256(raw).hexdigest(), source_sha256='b' * 64)
    with reviews.store.transaction() as db:
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
            ('preview', OWNER, 'run', json.dumps(dict(project_id=project['id'], clip=clip)), raw))
    for owner, run, kind in [('foreign','run','child'), (OWNER,'wrong','human'), (OWNER,'run','model')]:
        with pytest.raises(ServiceError):
            reviews.start_viewing(owner, run, 'preview', kind, 'viewing-test')
    now = [100]
    monkeypatch.setattr('video_workbench.production_review_passes.time.time', lambda: now[0])
    first = reviews.start_viewing(OWNER, 'run', 'preview', 'child', 'viewing-test')
    assert first['media']['clip_sha256'] == clip['sha256']
    with pytest.raises(ServiceError, match='production_review_playback_incomplete'):
        reviews.submit_recall(OWNER, first['id'], recall(), 'recall-test')
    now[0] += 5
    saved = reviews.submit_recall(OWNER, first['id'], recall(), 'recall-test')
    assert saved['status'] == 'recall_saved' and not saved['formal_review_approved']
