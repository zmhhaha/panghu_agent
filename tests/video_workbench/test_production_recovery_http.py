"""Real workbench/facade/SQLite downloads; no live model or media render."""
from copy import deepcopy
import hashlib
import json

from fastapi.testclient import TestClient
import pytest

from agent_service.contracts import canonical_bytes, digest
from video_workbench.app import create_app
from video_workbench.film_creation_workflow import FilmCreationWorkflow
import test_film_creation_workflow as workflow_fixture
from test_film_creation_workflow import env as workflow_env, start_module
from test_film_author_context_v3_review import synthetic_source

OWNER_TOKEN = 'synthetic-recovery-package-owner-token-20261130'
OTHER_TOKEN = 'synthetic-recovery-package-other-token-20261130'
WRITE_ONLY_TOKEN = 'synthetic-recovery-package-write-only-20261130'
OWNER = 'service:dsh'


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow_fixture, 'OWNER', OWNER)
    return workflow_env.__wrapped__(tmp_path)


def database_snapshot(store):
    with store.transaction() as db:
        schema = [tuple(row) for row in db.execute('SELECT * FROM sqlite_master ORDER BY name')]
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        rows = {name: [tuple(row) for row in db.execute('SELECT * FROM "' + name.replace('"', '""') + '"')]
            for name in tables}
    return schema, rows


@pytest.fixture
def http(env, monkeypatch, tmp_path):
    original = workflow_fixture.raw_result
    def full_source(document):
        result = original(document)
        module = result['module']
        module['files'][module['entry']] = synthetic_source(26000)
        module['files'][f"modules/{module['namespace']}/original.css"] = '/* exact original */\r\n.subject { color: #123; }\r\n'
        module['states']['exit']['subject']['appearance'] = {'material': 'Preserve this exact state.'}
        return result
    monkeypatch.setattr(workflow_fixture, 'raw_result', full_source)
    first = start_module(env)
    env.workflow.tick()
    first = env.creation.operation('module', first['id'])
    assert first['status'] == 'completed' and first['stop_proven'] is True
    package = env.creation.module_package(OWNER, first['version_id'])
    tokens = tmp_path / 'service-auth.json'
    tokens.write_text(json.dumps(dict(version=1,
        principals={'owner': {'subject': OWNER}, 'other': {'subject': 'service:other'}},
        credentials=[dict(id=name, principal=principal, token_hash=hashlib.sha256(token.encode()).hexdigest(),
            expires_at='2099-01-01T00:00:00Z', services=['video-service'], operations=operations)
            for name, principal, token, operations in (
                ('owner-read', 'owner', OWNER_TOKEN, ['read']),
                ('other-read', 'other', OTHER_TOKEN, ['read']),
                ('owner-write-only', 'owner', WRITE_ONLY_TOKEN, ['write']))])), encoding='utf-8')
    monkeypatch.setenv('SERVICE_AUTH_ISSUER', 'https://issuer.test')
    monkeypatch.setenv('SERVICE_AUTH_TOKENS_FILE', str(tokens))
    app = create_app(db_path=env.store.path, local_mode=False, background=False,
        trusted_hosts={'testserver'}, film_creation=env.workflow,
        production_runs_enabled=False, refinement_enabled=False)
    assert isinstance(app.state.film_creation, FilmCreationWorkflow)
    assert app.state.film_creation is env.workflow
    assert app.state.film_creation.store is env.store
    assert not hasattr(env.store, 'module_package')
    def no_admission(*args, **kwargs):
        pytest.fail('package GET must never check fresh admission or create paid work')
    monkeypatch.setattr(env.workflow, 'readiness', no_admission)
    with TestClient(app, base_url='https://testserver', raise_server_exceptions=False) as client:
        yield env, client, first, package


@pytest.mark.parametrize('prefix', ['/api', '/api/v1'])
def test_real_workflow_downloads_exact_complete_package_without_new_work(http, prefix):
    env, client, operation, expected = http
    before = database_snapshot(env.store)
    calls = deepcopy(env.gateway.calls), deepcopy(env.catalog_calls)
    path = prefix + '/film-module-versions/' + operation['version_id'] + '/package'
    for _ in range(2):
        response = client.get(path, headers={'Authorization': 'Bearer ' + OWNER_TOKEN})
        assert response.status_code == 200, response.text
        assert 'no-store' in response.headers['cache-control'].split(', ')
        actual = response.json()
        assert canonical_bytes(actual) == canonical_bytes(expected)
        assert digest(actual) == digest(expected)
        assert actual['input_sha256'] == expected['input_sha256']
        assert actual['result_sha256'] == expected['result_sha256']
        module = actual['result']['module']
        assert len(module['files'][module['entry']].encode()) == 26000
        assert '\r\n' in module['files'][module['entry']]
        assert len(module['files']) == 2
        assert all(hashlib.sha256(raw.encode()).hexdigest() == module['files_sha256'][name]
            for name, raw in module['files'].items())
    assert database_snapshot(env.store) == before
    assert (env.gateway.calls, env.catalog_calls) == calls
    assert env.creation.active_operations() == []
    assert env.creation.module_package(OWNER, operation['version_id']) == expected


def test_real_package_download_preserves_auth_scope_owner_and_missing_version_boundaries(http):
    env, client, operation, _ = http
    before = database_snapshot(env.store)
    calls = deepcopy(env.gateway.calls), deepcopy(env.catalog_calls)
    for prefix in ('/api', '/api/v1'):
        path = prefix + '/film-module-versions/' + operation['version_id'] + '/package'
        assert client.get(path).status_code == 401
        forbidden = client.get(path, headers={'Authorization': 'Bearer ' + WRITE_ONLY_TOKEN})
        assert forbidden.status_code == 403
        assert forbidden.json()['detail']['code'] == 'service_auth_operation_forbidden'
        hidden = client.get(path, headers={'Authorization': 'Bearer ' + OTHER_TOKEN})
        assert hidden.status_code == 404
        assert hidden.json()['detail']['code'] == 'not_found'
        missing = client.get(prefix + '/film-module-versions/missing/package',
            headers={'Authorization': 'Bearer ' + OWNER_TOKEN})
        assert missing.status_code == 404
    assert database_snapshot(env.store) == before
    assert (env.gateway.calls, env.catalog_calls) == calls


def test_authenticated_discovery_and_docs_do_not_create_work(http):
    env, client, _, _ = http
    before = database_snapshot(env.store)
    calls = deepcopy(env.gateway.calls), deepcopy(env.catalog_calls)
    for prefix in ('/api', '/api/v1'):
        assert client.get(prefix + '/production-api').status_code == 401
        headers = {'Authorization': 'Bearer ' + OWNER_TOKEN}
        response = client.get(prefix + '/production-api', headers=headers)
        assert response.status_code == 200
        value = response.json()
        assert value['routes']['retry_module']['body'] == {'expected_revision': 'current project integer revision'}
        assert 'agent_failed' in value['routes']['retry_module']['supported_failures']
        assert 'worker_output_invalid' in value['routes']['retry_module']['terminal_failure_constraint']
        assert value['evaluation']['skill'] == 'production-review'
        assert client.get(prefix + '/production-api/docs', headers=headers).status_code == 200
    assert database_snapshot(env.store) == before
    assert (env.gateway.calls, env.catalog_calls) == calls
