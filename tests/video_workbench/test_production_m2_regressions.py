"""M2 regressions for review routing, rough animatics and rejected variants."""
import pytest

from agent_service.contracts import ServiceError
from video_workbench.production_animatic import ProductionAnimaticStore
from video_workbench.production_review_passes import ProductionReviewStore
from video_workbench.store import Store
from test_production_animatic_render import (comparison_request, fake_renderer,
    png_bytes, project_with_audio)
from test_production_review_passes import (finding, materials, media as review_media,
    recall)


OWNER = 'local-developer'


def animatic_setup(tmp_path):
    store = Store(tmp_path / 'm2-regressions.db')
    project, audio = project_with_audio(store)
    animatics = ProductionAnimaticStore(store, renderer=fake_renderer)
    poses = [animatics.store_asset(OWNER, project['id'], 'image/png',
        png_bytes(color))['sha256'] for color in ('red', 'green', 'blue')]
    comparison = animatics.create(OWNER, project['id'],
        comparison_request(project, audio, poses), 'm2-regression-comparison')
    reviews = ProductionReviewStore(store)
    return store, project, audio, animatics, reviews, comparison


def render(animatics, project, comparison):
    batch = animatics.render(OWNER, project['id'], comparison['id'],
        'm2-regression-render')
    return {row['variant_id']: row for row in batch['variants']}


def media(comparison, clip_sha):
    return dict(clip_sha256=clip_sha,
        duration_seconds=(comparison['frame_window']['end_frame']
            - comparison['frame_window']['start_frame']) / 24,
        source_kind='animatic', source_id=comparison['id'],
        source_sha256=comparison['sha256'])


def review(reviews, project_id, comparison, variant_id, clip_sha, verdict, findings,
           reviewer='model'):
    first = reviews.create_first(OWNER, project_id, dict(
        media=media(comparison, clip_sha), reviewer_kind=reviewer,
        subject_id=variant_id), 'm2-first-' + variant_id)
    reviews.submit_recall(OWNER, first['id'], recall(), 'm2-recall-' + variant_id)
    professional = reviews.open_professional(OWNER, first['id'], dict(
        reviewer_kind=reviewer, subject_id='professional-' + variant_id,
        materials=materials()), 'm2-professional-' + variant_id)
    return reviews.submit_findings(OWNER, professional['id'],
        dict(verdict=verdict, findings=findings), 'm2-findings-' + variant_id)


def test_unclear_intent_routes_to_4_1_without_replacing_the_audio(tmp_path):
    store, project, audio, animatics, reviews, comparison = animatic_setup(tmp_path)
    variants = render(animatics, project, comparison)
    before = store.audio_version(OWNER, audio['id'])['data']
    saved = review(reviews, project['id'], comparison, 'A', variants['A']['sha256'],
        'needs_revision', [finding(cause='clarity', severity='major')])
    assert saved['findings'][0]['route'] == 'creative_replan'
    assert saved['findings'][0]['stage'] == '4.1'
    assert saved['formal_review_approved'] is False
    assert store.audio_version(OWNER, audio['id'])['data'] == before
    assert animatics.get(OWNER, comparison['id'])['audio']['audio_sha256'] == audio['sha256']


def test_rough_animatic_stays_unreviewed_after_pass_review_and_selection(tmp_path):
    store, project, audio, animatics, reviews, comparison = animatic_setup(tmp_path)
    variants = render(animatics, project, comparison)
    saved = review(reviews, project['id'], comparison, 'A', variants['A']['sha256'],
        'pass', [])
    selection = animatics.select(OWNER, comparison['id'], dict(variant_id='A',
        selected_beats=['A-1'], acceptance_conditions=['show the drop first'],
        review_ref=saved['id'], review_kind='model'), 'm2-regression-selection')
    assert selection['formal_source_eligible'] is False
    assert saved['formal_review_approved'] is False
    assert animatics.get(OWNER, comparison['id'])['status'] == 'unreviewed'
    assert all(row['formal_source_eligible'] is False for row in variants.values())


def test_saved_first_recall_is_required_before_professional_materials(tmp_path):
    reviews = ProductionReviewStore(Store(tmp_path / 'recall.db'))
    project = reviews.store.create_project(OWNER, dict(title='recall', script='write'))
    first = reviews.create_first(OWNER, project['id'], dict(media=review_media(),
        reviewer_kind='human', subject_id='reviewer'), 'm2-first-recall')
    with pytest.raises(ServiceError, match='production_review_recall_required'):
        reviews.open_professional(OWNER, first['id'], dict(reviewer_kind='human',
            subject_id='professional', materials=materials()), 'm2-professional-recall')


def test_both_animatic_variants_can_be_rejected_without_selecting_one(tmp_path):
    store, project, audio, animatics, reviews, comparison = animatic_setup(tmp_path)
    variants = render(animatics, project, comparison)
    first = review(reviews, project['id'], comparison, 'A', variants['A']['sha256'],
        'reject', [finding()], reviewer='model')
    second = review(reviews, project['id'], comparison, 'B', variants['B']['sha256'],
        'reject', [finding()], reviewer='human')
    assert first['verdict'] == second['verdict'] == 'reject'
    assert animatics.selected_for_project(OWNER, project['id']) == []
    assert animatics.get(OWNER, comparison['id'])['status'] == 'unreviewed'
