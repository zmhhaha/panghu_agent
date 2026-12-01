import hashlib
import json

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from service_auth import authenticate, issue_csrf, require_write


ACTIVE = 'active-fixture-token-' + 'a' * 32
OVERLAP = 'overlap-fixture-token-' + 'b' * 32
BROWSER = {'X-Forwarded-User': 'existing-owner'}


def credential(token, identity='dsh', **overrides):
    return {
        'id': token.split('-', 1)[0],
        'principal': identity,
        'token_hash': hashlib.sha256(token.encode()).hexdigest(),
        'expires_at': '2999-01-01T00:00:00Z',
        'services': ['video-service'],
        'operations': ['read', 'write'],
    } | overrides


@pytest.fixture
def boundary(tmp_path):
    path = tmp_path / 'credentials.json'
    document = {
        'version': 1,
        'principals': {'dsh': {'subject': 'service:dsh'}},
        'credentials': [credential(ACTIVE), credential(OVERLAP)],
    }

    def publish():
        path.write_text(json.dumps(document), encoding='utf-8')

    publish()
    app = FastAPI()

    @app.api_route('/api/session', methods=['GET', 'POST'])
    def session(request: Request, response: Response):
        principal = authenticate(request, service='video-service', issuer='https://auth.example',
                                 token_file=path)
        require_write(request, principal, allowed_origins={'https://video.example'})
        return {'owner': principal.subject, 'kind': principal.auth_kind, 'credential': principal.credential_id,
                'csrf': issue_csrf(request, response)}

    with TestClient(app, base_url='https://video.example') as client:
        yield client, document, publish, path


def bearer(token=ACTIVE):
    return {'Authorization': f'Bearer {token}'}


def test_rotating_credentials_and_bearer_precedence(boundary):
    client, document, publish, _ = boundary
    for token in (ACTIVE, OVERLAP):
        response = client.post('/api/session', headers=bearer(token) | BROWSER)
        assert response.status_code == 200
        assert response.json() == {'owner': 'service:dsh', 'kind': 'service',
                                   'credential': token.split('-', 1)[0], 'csrf': ''}
        assert 'set-cookie' not in response.headers

    document['credentials'].pop(0)
    publish()
    assert client.get('/api/session', headers=bearer() | BROWSER).status_code == 401
    assert client.get('/api/session', headers=bearer(OVERLAP)).status_code == 200
    assert client.get('/api/session', headers={'Authorization': 'Basic ignored'} | BROWSER).status_code == 401


def test_expiry_permission_and_disabled_principal(boundary):
    client, document, publish, _ = boundary
    row = document['credentials'][0]
    row['operations'] = ['read']
    publish()
    assert client.get('/api/session', headers=bearer()).status_code == 200
    assert client.post('/api/session', headers=bearer()).json()['detail']['code'] == 'service_auth_operation_forbidden'

    row['services'] = ['ppt-service']
    publish()
    assert client.get('/api/session', headers=bearer()).json()['detail']['code'] == 'service_auth_service_forbidden'
    row['services'] = ['video-service']
    document['principals']['dsh']['enabled'] = False
    publish()
    assert client.get('/api/session', headers=bearer()).json()['detail']['code'] == 'service_auth_principal_disabled'
    row['expires_at'] = '2000-01-01T00:00:00Z'
    publish()
    assert client.get('/api/session', headers=bearer()).json()['detail']['code'] == 'service_auth_token_expired'


def test_authoritative_config_reload(boundary):
    client, document, publish, path = boundary
    assert client.get('/api/session', headers=bearer()).status_code == 200
    path.unlink()
    assert client.get('/api/session', headers=bearer() | BROWSER).status_code == 503
    assert client.get('/api/session', headers=BROWSER).json()['owner'] == 'existing-owner'
    document['credentials'].append(credential(ACTIVE, id='duplicate-hash'))
    publish()
    assert client.get('/api/session', headers=bearer()).status_code == 503
    path.write_text('{"version":1,"version":1,"principals":{},"credentials":[]}', encoding='utf-8')
    assert client.get('/api/session', headers=bearer()).status_code == 503
    document['credentials'] = []
    publish()
    assert client.get('/api/session', headers=bearer()).status_code == 401


def test_browser_csrf_binds_owner_and_origin(boundary):
    client, _, _, _ = boundary
    token = client.get('/api/session', headers=BROWSER).json()['csrf']
    csrf = {'X-CSRF-Token': token, 'Origin': 'https://video.example'}
    assert client.post('/api/session', headers=BROWSER | csrf).status_code == 200
    assert client.post('/api/session', headers=BROWSER).status_code == 403
    assert client.post('/api/session', headers=csrf | {'X-Forwarded-User': 'another-user'}).status_code == 403
    assert client.post('/api/session', headers=BROWSER | csrf | {'Origin': 'https://other.example'}).status_code == 403
    assert client.get('/api/session', headers={'X-Forwarded-User': 'service:dsh'}).status_code == 401
