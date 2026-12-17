"""Dynamic storyboard comparisons stay unreviewed and bind shared inputs."""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.production_animatic import ProductionAnimaticStore, validate_comparison
from video_workbench.store import Store


OWNER = 'local-developer'


def request():
    def variant(identifier, offset=0):
        return dict(id=identifier, key_poses=[
            dict(pose_id=f'{identifier}-pose-{index}', sha256=str(index + 1) * 64,
                 description=f'pose {index}')
            for index in range(3)],
            background=dict(simplified=True, description='flat paper background'),
            beats=[dict(beat_id=f'{identifier}-beat-{index}', start_frame=100 + offset + index * 10,
                end_frame=100 + offset + index * 10 + 6, description=f'beat {index}')
                for index in range(2)])
    return dict(shot_id='shot-1', segment_id='segment-1', problem='show where the drop lands',
        risk_reasons=['attention'], audio=dict(audio_version_id='audio-1',
            audio_sha256='a' * 64, audio_seconds=9.12),
        frame_window=dict(start_frame=100, end_frame=200, clock='film'),
        content_sha256='b' * 64, budget_sha256='c' * 64,
        variants=[variant('A'), variant('B', 20)])


def store(tmp_path):
    return ProductionAnimaticStore(Store(tmp_path / 'workbench.db'))


def test_comparison_binds_shared_inputs_and_is_never_formal_source(tmp_path):
    animatics = store(tmp_path)
    project = animatics.store.create_project(OWNER, dict(title='animatic', script='write'))
    first = animatics.create(OWNER, project['id'], request(), 'animatic-create-1')
    assert first['status'] == 'unreviewed'
    assert first['formal_source_eligible'] is False
    assert first['audio']['audio_sha256'] == 'a' * 64
    assert [row['id'] for row in first['variants']] == ['A', 'B']
    validate_comparison({key: value for key, value in first.items()
        if key not in {'id', 'project_id'}})
    assert animatics.get(OWNER, first['id']) == first
    assert animatics.list(OWNER, project['id']) == [first]
    assert animatics.create(OWNER, project['id'], request(), 'animatic-create-1') == first


def test_key_pose_count_frame_bounds_and_distinct_arrangements_are_enforced(tmp_path):
    animatics = store(tmp_path)
    project = animatics.store.create_project(OWNER, dict(title='animatic', script='write'))
    for count in (2, 6):
        invalid = request()
        invalid['variants'][0]['key_poses'] = invalid['variants'][0]['key_poses'][:count] \
            if count < 3 else invalid['variants'][0]['key_poses'] * 2
        with pytest.raises(ServiceError, match='production_animatic_key_pose_count_invalid'):
            animatics.create(OWNER, project['id'], invalid, f'animatic-pose-{count}')
    outside = request()
    outside['variants'][0]['beats'][0]['start_frame'] = 99
    with pytest.raises(ServiceError, match='production_animatic_beat_window_invalid'):
        animatics.create(OWNER, project['id'], outside, 'animatic-outside')
    same = request()
    same['variants'][1]['beats'] = deepcopy(same['variants'][0]['beats'])
    with pytest.raises(ServiceError, match='production_animatic_arrangement_unchanged'):
        animatics.create(OWNER, project['id'], same, 'animatic-same')


def test_selection_binds_review_and_beats_without_promoting_the_animatic(tmp_path):
    animatics = store(tmp_path)
    project = animatics.store.create_project(OWNER, dict(title='animatic', script='write'))
    comparison = animatics.create(OWNER, project['id'], request(), 'animatic-create-2')
    selection = dict(variant_id='B', selected_beats=['B-beat-0', 'B-beat-1'],
        acceptance_conditions=['drop lands before the phrase'], review_ref='review-1',
        review_kind='human')
    result = animatics.select(OWNER, comparison['id'], selection, 'animatic-select-1')
    assert result['formal_source_eligible'] is False
    assert result['variant_id'] == 'B'
    assert result['selected_beats'] == ['B-beat-0', 'B-beat-1']
    assert [row['beat_id'] for row in result['selected_beat_details']] == [
        'B-beat-0', 'B-beat-1']
    handoffs = animatics.selected_for_project(OWNER, project['id'])
    assert handoffs[0]['shot_id'] == 'shot-1'
    assert handoffs[0]['selected_beat_details'][0]['beat_id'] == 'B-beat-0'
    assert animatics.select(OWNER, comparison['id'], selection, 'animatic-select-1') == result
    with pytest.raises(ServiceError, match='production_animatic_variant_missing'):
        animatics.select(OWNER, comparison['id'],
            dict(selection, variant_id='C'), 'animatic-select-2')
    with pytest.raises(ServiceError, match='production_animatic_selected_beats_invalid'):
        animatics.select(OWNER, comparison['id'],
            dict(selection, selected_beats=['A-beat-0']), 'animatic-select-3')


def test_animatic_routes_bind_the_project_and_keep_the_unreviewed_status(tmp_path):
    app = create_app(db_path=tmp_path / 'api.db', local_mode=True, background=False,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver',
                    headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='动画分镜', script='先看液滴，再读句子。'))
        assert project.status_code == 200, project.text
        project_id = project.json()['id']
        created = client.post(f'/api/v1/projects/{project_id}/animatic-comparisons',
            json=request(), headers={'Idempotency-Key': 'animatic-http-create'})
        assert created.status_code == 201, created.text
        comparison = created.json()
        assert comparison['project_id'] == project_id
        assert comparison['formal_source_eligible'] is False
        listed = client.get(f'/api/v1/projects/{project_id}/animatic-comparisons')
        assert listed.status_code == 200 and listed.json()['comparisons'] == [comparison]
        selection = dict(variant_id='B', selected_beats=['B-beat-0'],
            acceptance_conditions=['drop is visible first'], review_ref='review-http',
            review_kind='human')
        selected = client.post(f"/api/v1/animatic-comparisons/{comparison['id']}/select",
            json=selection, headers={'Idempotency-Key': 'animatic-http-select'})
        assert selected.status_code == 200, selected.text
        assert selected.json()['formal_source_eligible'] is False
