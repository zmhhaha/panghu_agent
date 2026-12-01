"""Exercise proxy identity, Vault credentials and project ownership."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from ppt_service.server.app import create_app
from ppt_service.server.auth import Settings
from ppt_service.server.migrate import migrate


PROXY_PEER = ('127.0.0.1', 12345)
PUBLIC_ORIGIN = 'https://ppt.test'
ISSUER = 'https://casdoor.test'
MACHINE_TOKEN = 'ppt-test-machine-token-' + 'x' * 32


def proxy_headers(sub='stable-alice'):
    return {'X-Forwarded-User': sub}


def write_credentials(path, *, services=None, expired=False):
    delta = timedelta(minutes=-5 if expired else 5)
    Path(path).write_text(json.dumps({
        'version': 1,
        'principals': {'dsh': {'subject': 'service:dsh'}},
        'credentials': [{
            'id': 'dsh-test',
            'principal': 'dsh',
            'token_hash': hashlib.sha256(MACHINE_TOKEN.encode()).hexdigest(),
            'expires_at': (datetime.now(timezone.utc) + delta).isoformat(),
            'services': services or ['ppt-service'],
            'operations': ['read', 'write'],
        }],
    }), encoding='utf-8')


@pytest.fixture
def auth_client(tmp_path):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    migrate(engine)
    path = tmp_path / 'credentials.json'
    write_credentials(path)
    config = Settings('sqlite://', str(tmp_path), auth_issuer=ISSUER, auth_tokens_file=str(path),
                      trusted_proxy_cidrs=('127.0.0.1/32',), allowed_origins=(PUBLIC_ORIGIN,))
    app = create_app(config, engine)
    with TestClient(app, base_url=PUBLIC_ORIGIN, client=PROXY_PEER) as client:
        yield app, client, proxy_headers
    engine.dispose()


def test_proxy_identity_and_csrf(auth_client):
    _, client, browser = auth_client
    headers = browser() | {'X-Auth-Request-User': 'ignored'}
    me = client.get('/api/v1/me', headers=headers)
    assert me.status_code == 200 and me.json()['sub'] == 'stable-alice'
    assert client.post('/api/v1/projects', json={'title': 'browser'}, headers=headers).status_code == 403
    mutation = headers | {'Origin': PUBLIC_ORIGIN, 'X-CSRF-Token': me.json()['csrf_token']}
    assert client.post('/api/v1/projects', json={'title': 'browser'}, headers=mutation).status_code == 201
    for override in ({'Origin': 'https://other.test'}, {'X-CSRF-Token': 'wrong'}):
        response = client.post('/api/v1/projects', json={'title': 'browser'}, headers=mutation | override)
        assert response.status_code == 403


@pytest.mark.parametrize('sub', ['', 'has spaces', 'x' * 257, 'service:dsh'])
def test_proxy_subject_validation(auth_client, sub):
    _, client, browser = auth_client
    assert client.get('/api/v1/me', headers=browser(sub)).status_code == 401


def test_browser_identity_requires_physical_proxy_peer(auth_client):
    app, _, browser = auth_client
    with TestClient(app, base_url=PUBLIC_ORIGIN, client=('192.0.2.3', 12345)) as other:
        assert other.get('/api/v1/me').status_code == 401
        assert other.get('/api/v1/me', headers=browser()).status_code == 401


@pytest.mark.parametrize('authorization', ['Bearer ', 'Bearer unknown-token', 'Basic ignored'])
def test_malformed_authorization_requires_valid_credential(auth_client, authorization):
    _, client, browser = auth_client
    response = client.get('/api/v1/me', headers=browser() | {'Authorization': authorization})
    assert response.status_code == 401


def test_machine_has_own_projects_and_does_not_issue_browser_cookie(auth_client):
    app, client, browser = auth_client
    machine = {'Authorization': 'Bearer ' + MACHINE_TOKEN}
    with TestClient(app, base_url=PUBLIC_ORIGIN, client=('192.0.2.4', 12345)) as caller:
        me = caller.get('/api/v1/me', headers=machine)
        assert me.status_code == 200
        assert me.json()['sub'] == 'service:dsh'
        assert me.json()['csrf_token'] == ''
        assert 'Set-Cookie' not in me.headers
        response = caller.post('/api/v1/projects', json={'title': 'Machine project'}, headers=machine)
        assert response.status_code == 201
        path = '/api/v1/projects/' + response.json()['id']
        assert caller.get(path, headers=machine).status_code == 200
        assert client.get(path, headers=browser()).status_code == 404


@pytest.mark.parametrize(('settings', 'status'), [
    ({'services': ['video-service']}, 403),
    ({'expired': True}, 401),
])
def test_machine_scope_and_expiry(auth_client, settings, status):
    app, client, _ = auth_client
    write_credentials(app.state.settings.auth_tokens_file, **settings)
    assert client.get('/api/v1/me', headers={'Authorization': 'Bearer ' + MACHINE_TOKEN}).status_code == status


def test_browser_subject_and_issuer_keep_ownership_separate(auth_client):
    app, client, browser = auth_client
    alice = browser()
    me = client.get('/api/v1/me', headers=alice).json()
    project = client.post('/api/v1/projects', json={'title': 'Alice private project'},
                          headers=alice | {'Origin': PUBLIC_ORIGIN, 'X-CSRF-Token': me['csrf_token']})
    assert project.status_code == 201
    path = '/api/v1/projects/' + project.json()['id']
    assert client.get(path, headers=alice).status_code == 200
    assert client.get(path, headers=browser('stable-bob')).status_code == 404
    app.state.settings.auth_issuer = 'https://other-casdoor.test'
    assert client.get(path, headers=alice).status_code == 404
