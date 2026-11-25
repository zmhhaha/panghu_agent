"""Exercise installed image and exact bundled assets; only synthetic proxy and machine identities with SQLite."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func, inspect, text
from sqlalchemy.pool import StaticPool
from ppt_service.server.auth import Settings
from ppt_service.server.migrate import REVISION, migrate
from ppt_service.server.models import Job
from ppt_service.server.site import create_site
import ppt_service.server.site as site_module
import ppt_service.server.needs_input as questions_module
import ppt_service.server.quality_diagnostics as quality_module


def main():
    root = Path('/opt/ppt-service')
    assert str(site_module.__file__) == str(root / 'ppt_service/server/site.py')
    assert 'PPT_LOCAL_TEST_ONLY' not in os.environ
    assert os.environ['PPT_EXECUTION_ENABLED'] == 'false'
    assert os.getuid() == 10000 and os.getgid() == 10000
    assert not (root / 'ppt_service/control').exists()
    inputs = json.loads((root / 'build-info/site-inputs.json').read_text())
    assert 'code/service_auth/__init__.py' in inputs
    assert 'code/ppt_service/server/needs_input.py' in inputs
    assert str(questions_module.__file__) == str(root / 'ppt_service/server/needs_input.py')
    assert 'code/ppt_service/server/quality_diagnostics.py' in inputs
    assert str(quality_module.__file__) == str(root / 'ppt_service/server/quality_diagnostics.py')
    for key, expected in inputs.items():
        path = root / key.removeprefix('code/')
        data = path.read_bytes()
        assert len(data) == expected['bytes']
        assert hashlib.sha256(data).hexdigest() == expected['sha256']
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    migrate(engine)
    with engine.connect() as db:
        assert db.scalar(text('SELECT max(revision) FROM api_schema_revision')) == REVISION == 4
    assert {'ppt_acceptance_entries', 'ppt_acceptance_streams'}.issubset(inspect(engine).get_table_names())
    with tempfile.TemporaryDirectory() as scratch:
        token = 'ppt-image-verify-machine-token-' + 'x' * 32
        token_file = Path(scratch) / 'credentials.json'
        token_file.write_text(json.dumps({
            'version': 1,
            'principals': {'dsh': {'subject': 'service:dsh'}},
            'credentials': [{
                'id': 'dsh-image-test',
                'principal': 'dsh',
                'token_hash': hashlib.sha256(token.encode()).hexdigest(),
                'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                'services': ['ppt-service'],
                'operations': ['read', 'write'],
            }],
        }), encoding='utf-8')
        settings = Settings('sqlite://', scratch, auth_issuer='https://p1.test',
                            auth_tokens_file=str(token_file), trusted_proxy_cidrs=('127.0.0.1/32',),
                            allowed_origins=('https://ppt.test',))
        site = create_site(settings, engine, str(root / 'web/dist'))
        client = TestClient(site, base_url='https://ppt.test', client=('127.0.0.1', 1234))
        assert client.get('/').status_code == 401
        headers = {'X-Forwarded-User': 'p1-owner'}
        with TestClient(site, base_url='https://ppt.test', client=('192.0.2.4', 1234)) as caller:
            machine = {'Authorization': 'Bearer ' + token}
            me = caller.get('/api/v1/me', headers=machine)
            assert me.status_code == 200 and me.json()['sub'] == 'service:dsh' and not me.json()['csrf_token']
            project = caller.post('/api/v1/projects', headers=machine, json={'title': 'Machine image fixture'})
            assert project.status_code == 201
            assert client.get('/api/v1/projects/' + project.json()['id'], headers=headers).status_code == 404
        asset_count = 0
        for name in inputs:
            if not name.startswith('web/dist/'):
                continue
            path = '/' if name.endswith('/index.html') else '/' + name.removeprefix('web/dist/')
            response = client.get(path, headers=headers)
            assert response.status_code == 200 and response.content == (root / name).read_bytes()
            assert client.get(path).status_code == 401
            asset_count += 1
        me = client.get('/api/v1/me', headers=headers)
        assert me.status_code == 200
        headers |= {'Origin': 'https://ppt.test', 'X-CSRF-Token': me.json()['csrf_token']}
        # Real mounted review routes retain normal authentication and ownership;
        # a synthetic nonexistent version never creates a record or a model Job.
        review_path = '/api/v1/projects/synthetic/versions/synthetic/acceptance'
        assert client.get(review_path).status_code == 401
        assert client.get(review_path, headers=headers).status_code == 404
        assert client.post('/api/v1/projects', headers=headers, json={'title': 'P1 image-only fixture'}).status_code == 201
        assert client.post('/api/v1/projects/synthetic/plans', headers=headers, json={}).status_code == 503
        with site.state.sessions() as session:
            assert session.scalar(select(func.count(Job.id))) == 0
        assert client.get('/healthz').json() == {'status': 'ok'}
        assert client.get('/oauth2/callback').status_code == 404
        assert client.get('/assets/private.js.map', headers=headers).status_code == 404
    engine.dispose()
    print(json.dumps({'installed_image': True, 'runtime_inputs_verified': len(inputs),
                      'bundled_http_assets': asset_count, 'proxy_and_machine_auth': True,
                      'review_schema_revision': REVISION, 'review_routes_authenticated': True,
                      'execution_disabled': True, 'model_requests': 0, 'production_ready': False}))


if __name__ == '__main__':
    main()
