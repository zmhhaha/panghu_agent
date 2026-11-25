"""Service credentials reach the shared learning workspace through the public app."""

import hashlib
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from video_workbench.animation_method_http import MethodLabClient
from video_workbench.app import create_app


PICTURES = '/api/learning/pictures'
VIDEOS = '/api/learning/videos'
PUBLIC = '/api/v1/learning'
SHARED_OWNER = 'animation-owner'
TOKENS = {
    caller: f'machine-learning-fixture-{caller}-' + 'x' * 32
    for caller in ('dsh', 'hermes', 'pi', 'another-service', 'read-only')
}


def bearer(caller):
    return {'Authorization': 'Bearer ' + TOKENS[caller]}


@pytest.fixture
def learning(tmp_path, monkeypatch):
    token_file = tmp_path / 'service-credentials.json'
    token_file.write_text(json.dumps({
        'version': 1,
        'principals': {caller: {'subject': f'service:{caller}'} for caller in TOKENS if caller != 'read-only'},
        'credentials': [{
            'id': f'{caller}-fixture',
            'principal': 'dsh' if caller == 'read-only' else caller,
            'token_hash': hashlib.sha256(token.encode()).hexdigest(),
            'expires_at': '2999-01-01T00:00:00Z',
            'services': ['video-service'],
            'operations': ['read'] if caller == 'read-only' else ['read', 'write'],
        } for caller, token in TOKENS.items()],
    }), encoding='utf-8')
    monkeypatch.setenv('SERVICE_AUTH_TOKENS_FILE', str(token_file))
    monkeypatch.setenv('VIDEO_LEARNING_OWNER', SHARED_OWNER)
    monkeypatch.setenv('VIDEO_METHOD_LAB_URL', 'http://method-lab.example.test')
    monkeypatch.setenv('VIDEO_METHOD_LAB_TOKEN', 'method-lab-fixture-' + 'm' * 32)
    monkeypatch.delenv('VIDEO_METHOD_LAB_TOKEN_FILE', raising=False)
    lab = Mock(spec=MethodLabClient)
    monkeypatch.setattr('video_workbench.animation_method_http.MethodLabClient', lambda *args, **kwargs: lab)
    app = create_app(db_path=tmp_path / 'video.db', background=False, trusted_hosts={'testserver'})
    with TestClient(app) as client:
        yield client, lab


@pytest.mark.parametrize('caller', ['dsh', 'hermes', 'pi'])
def test_callers_share_the_configured_learning_owner(learning, caller):
    client, lab = learning
    lab.picture_get.return_value = {
        'id': 'picture-project',
        'references': [{'url': '/api/picture-lab/references/screenshot/media'}],
    }
    lab.video_get.return_value = {
        'id': 'video-project',
        'references': [{'source_url': 'https://example.test/reference.mp4'}],
        'candidates': [{
            'media_url': '/api/video-lab/projects/video-project/artifacts/video',
            'poster_url': '/api/video-lab/projects/video-project/artifacts/poster',
        }],
    }
    headers = bearer(caller) | {'X-Forwarded-User': 'different-owner'}
    picture = client.get(PICTURES + '/projects/picture-project', headers=headers)
    video = client.get(VIDEOS + '/projects/video-project', headers=headers)
    assert picture.status_code == video.status_code == 200
    assert picture.json()['references'][0]['url'] == PUBLIC + '/pictures/references/screenshot/media'
    candidate = video.json()['candidates'][0]
    assert candidate['media_url'] == PUBLIC + '/videos/projects/video-project/artifacts/video'
    assert candidate['poster_url'] == PUBLIC + '/videos/projects/video-project/artifacts/poster'
    assert video.json()['references'][0]['source_url'] == 'https://example.test/reference.mp4'
    lab.picture_get.assert_called_once_with(SHARED_OWNER, 'picture-project')
    lab.video_get.assert_called_once_with(SHARED_OWNER, 'video-project')


@pytest.mark.parametrize(('headers', 'status'), [
    ({}, 401),
    ({'X-Forwarded-User': SHARED_OWNER}, 403),
    ({'Authorization': 'Bearer unknown-fixture-token-' + 'u' * 32,
      'X-Forwarded-User': SHARED_OWNER}, 401),
    (bearer('another-service'), 403),
])
def test_machine_routes_fail_closed(learning, headers, status):
    client, lab = learning
    response = client.get(PICTURES + '/projects/private-project', headers=headers)
    assert response.status_code == status
    assert not lab.mock_calls


def test_upload_start_and_analysis_use_the_same_workspace(learning):
    client, lab = learning
    video_reference = 'video-reference'
    picture_reference = 'picture-reference'
    lab.video_upload.return_value = {'id': video_reference}
    lab.picture_upload.return_value = {'id': picture_reference}
    lab.picture_start.return_value = {'id': 'picture-project', 'state': 'queued'}
    lab.video_start.return_value = {'id': 'video-project', 'state': 'queued'}
    lab.video_analyze.return_value = {'id': 'analysis-1', 'state': 'queued'}
    lab.video_analysis.return_value = {'id': 'analysis-1', 'state': 'completed'}
    remote = {
        'request_id': 'reference-request',
        'source_type': 'video-url',
        'source_url': 'https://www.bilibili.com/video/BV1xx411c7mD/?p=1',
    }
    screenshot = {
        'request_id': 'screenshot-request',
        'file_name': 'reference.png',
        'mime_type': 'image/png',
        'content_base64': 'aW1hZ2U=',
    }
    project = {'request_id': 'project-request', 'title': 'Reference study', 'goal': 'Study its motion'}
    picture_project = project | {'reference_ids': [picture_reference]}
    video_project = project | {'reference_ids': [video_reference], 'start_seconds': 0, 'end_seconds': 2}
    analysis = {'request_id': 'analysis-request', 'goal': 'Find a candidate segment.', 'max_seconds': 600}
    analysis_path = VIDEOS + f'/references/{video_reference}/analyses'
    operations = [
        (VIDEOS + '/references', 'dsh', remote, 201),
        (PICTURES + '/references', 'hermes', screenshot, 201),
        (PICTURES + '/projects', 'pi', picture_project, 202),
        (VIDEOS + '/projects', 'hermes', video_project, 202),
        (analysis_path, 'pi', analysis, 202),
    ]
    for path, caller, body, expected in operations:
        result = client.post(path, headers=bearer(caller), json=body)
        assert result.status_code == expected, result.text
    result = client.get(analysis_path + '/analysis-1', headers=bearer('dsh'))
    assert result.status_code == 200
    assert result.json()['state'] == 'completed'
    lab.video_upload.assert_called_once_with(SHARED_OWNER, remote)
    lab.picture_upload.assert_called_once_with(SHARED_OWNER, screenshot)
    lab.picture_start.assert_called_once_with(SHARED_OWNER, picture_project)
    lab.video_start.assert_called_once_with(SHARED_OWNER, video_project)
    lab.video_analyze.assert_called_once_with(SHARED_OWNER, video_reference, analysis)
    lab.video_analysis.assert_called_once_with(SHARED_OWNER, video_reference, 'analysis-1')


@pytest.mark.parametrize('path', [
    PICTURES + '/projects/project-1/adopt',
    VIDEOS + '/projects/project-1/adopt',
    PICTURES + '/projects/project-1/experiments/experiment-1/transfer',
    VIDEOS + '/projects/project-1/experiments/experiment-1/approve',
])
def test_machine_write_scope_excludes_adoption_and_approval_endpoints(learning, path):
    client, lab = learning
    response = client.post(path, headers=bearer('dsh'), json={})
    assert response.status_code == 404
    assert not lab.mock_calls


@pytest.mark.parametrize('body', [
    {'request_id': 'transfer-request', 'mode': 'transfer'},
    {'request_id': 'approval-request', 'mode': 'continue', 'approve_candidate': 'candidate-1'},
])
def test_experiment_routes_keep_transfer_and_candidate_approval_in_the_browser(learning, body):
    client, lab = learning
    for prefix in (PICTURES, VIDEOS):
        response = client.post(prefix + '/projects/project-1/experiments', headers=bearer('dsh'), json=body)
        assert response.status_code == 403
    assert not lab.mock_calls


def test_read_only_machine_token_cannot_start_learning(learning):
    client, lab = learning
    lab.picture_catalogue.return_value = {'projects': []}
    assert client.get(PICTURES + '/catalog', headers=bearer('read-only')).status_code == 200
    response = client.post(PICTURES + '/projects', headers=bearer('read-only'), json={})
    assert response.status_code == 403
    lab.picture_catalogue.assert_called_once_with(SHARED_OWNER)
    assert len(lab.mock_calls) == 1


@pytest.mark.parametrize(('body', 'media_type', 'status'), [
    ('{"request_id":"first","request_id":"second"}', 'application/json', 400),
    ('[]', 'application/json', 422),
    ('{}', 'text/plain', 415),
])
def test_malformed_body_is_rejected_before_lab(learning, body, media_type, status):
    client, lab = learning
    response = client.post(VIDEOS + '/references', content=body,
                           headers=bearer('dsh') | {'Content-Type': media_type})
    assert response.status_code == status
    assert not lab.mock_calls
