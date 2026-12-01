"""Verify the public boundary without an identity-provider or model call."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from scientific_agent.workbench_server import create_app
from service_auth import CSRF_COOKIE


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        Path(self.root.name, 'index.html').write_text('<html>Workbench</html>')
        self.calls = []

        def transport(*args):
            self.calls.append(args)
            return 200, {'Content-Type': 'application/json'}, b'{"projects":[]}'

        self.credentials = Path(self.root.name, 'credentials.json')
        self.app = create_app(static_root=self.root.name, public_origin='https://research.test',
                              transport=transport, auth_issuer='https://identity.test',
                              auth_tokens_file=self.credentials)
        self.client = TestClient(self.app, base_url='https://research.test')
        self.identity = {'X-Forwarded-User': 'alice'}

    def tearDown(self):
        self.client.close()
        self.root.cleanup()

    def mutation(self, **changes):
        token = self.client.get('/api/v1/research/me', headers=self.identity).json()['csrf_token']
        headers = dict(self.identity, Origin='https://research.test', **{'X-CSRF-Token': token})
        headers.update(changes)
        return self.client.post('/api/v1/research/projects', headers=headers, json={'requirements': {'question': 'bounded'}})

    def test_no_anonymous_data_or_writes(self):
        self.assertEqual(self.client.get('/api/v1/research/projects').status_code, 401)
        self.assertEqual(self.client.get('/api/v1/research/me').status_code, 401)
        self.assertEqual(self.client.post('/api/v1/research/projects', headers=self.identity, json={}).status_code, 403)
        self.assertEqual(self.calls, [])

    def test_csrf_origin_and_header_both_required(self):
        self.assertEqual(self.mutation(Origin='https://other.test').status_code, 403)
        self.assertEqual(self.mutation(**{'X-CSRF-Token': 'wrong'}).status_code, 403)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.mutation().status_code, 200)

    def test_secure_cookie_and_minimal_forwarding(self):
        response = self.client.get('/api/v1/research/me', headers=self.identity)
        cookie = response.headers['set-cookie']
        self.assertIn(CSRF_COOKIE, cookie)
        self.assertIn('Secure', cookie)
        self.assertIn('HttpOnly', cookie)
        self.assertNotIn('Domain=', cookie)
        self.assertEqual(self.mutation(**{'X-Auth-Request-User': 'mallory',
            'X-Forwarded-For': '127.0.0.1', 'Idempotency-Key': 'operation-one'}).status_code, 200)
        forwarded = self.calls[-1][3]
        self.assertEqual(forwarded['X-Forwarded-User'], 'alice')
        self.assertEqual(forwarded['Idempotency-Key'], 'operation-one')
        self.assertNotIn('Authorization', forwarded)
        self.assertNotIn('Cookie', forwarded)
        self.assertNotIn('X-Forwarded-For', forwarded)
        self.assertNotIn('X-Auth-Request-User', forwarded)

    def store_credential(self, token, service='scientific-agent', operations=('read', 'write'), enabled=True):
        self.credentials.write_text(json.dumps({
            'version': 1, 'principals': {'dsh': {'subject': 'service:dsh', 'enabled': enabled}},
            'credentials': [{'id': 'dsh-current', 'principal': 'dsh',
                             'token_hash': hashlib.sha256(token.encode()).hexdigest(),
                             'expires_at': '2100-01-01T00:00:00Z', 'services': [service],
                             'operations': operations}],
        }), encoding='utf-8')

    def test_service_write_uses_stable_owner_and_keeps_credentials_at_gateway(self):
        token = 'first-machine-credential-for-testing-only'
        self.store_credential(token)
        credential = {'Authorization': 'Bearer ' + token}
        profile = self.client.get('/api/v1/research/me', headers=credential)
        self.assertEqual(profile.json(), {'user_id': 'service:dsh', 'csrf_token': ''})
        self.assertNotIn('set-cookie', profile.headers)
        mutation = self.client.post('/api/v1/research/projects',
                                    headers={**credential, **self.identity, 'Idempotency-Key': 'create'},
                                    json={'requirements': {'question': 'bounded'}})
        self.assertEqual(mutation.status_code, 200)
        self.assertEqual(self.calls[-1][3], {'X-Forwarded-User': 'service:dsh',
                                            'Content-Type': 'application/json',
                                            'Idempotency-Key': 'create', 'Accept': '*/*'})
        replacement = 'replacement-credential-for-testing-only'
        self.store_credential(replacement)
        self.assertEqual(self.client.get('/api/v1/research/projects', headers=credential).status_code, 401)
        self.assertEqual(self.client.get('/api/v1/research/projects',
                                        headers={'Authorization': 'Bearer ' + replacement}).status_code, 200)
        self.assertEqual(self.calls[-1][3]['X-Forwarded-User'], 'service:dsh')

    def test_invalid_service_credentials_fail_before_forwarding(self):
        token = 'machine-credential-for-other-test-service'
        credential = {'Authorization': 'Bearer ' + token}
        self.assertEqual(self.client.get('/api/v1/research/projects', headers=credential).status_code, 503)
        self.store_credential(token, service='ppt-service')
        self.assertEqual(self.client.get('/api/v1/research/projects', headers=credential).status_code, 403)
        self.assertEqual(self.client.get('/api/v1/research/projects',
                                        headers={**self.identity, 'Authorization': 'invalid'}).status_code, 401)
        self.assertEqual(self.calls, [])

    def test_read_only_and_disabled_credentials_cannot_write(self):
        token = 'read-only-machine-credential-for-testing'
        credential = {'Authorization': 'Bearer ' + token}
        self.store_credential(token, operations=('read',))
        self.assertEqual(self.client.get('/api/v1/research/projects', headers=credential).status_code, 200)
        self.assertEqual(self.client.post('/api/v1/research/projects', headers=credential, json={}).status_code, 403)
        self.store_credential(token, enabled=False)
        response = self.client.get('/api/v1/research/projects', headers=credential)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['detail']['code'], 'service_auth_principal_disabled')
        self.assertEqual(len(self.calls), 1)

    def test_retired_routes_and_unknown_apis_do_not_become_html(self):
        for path in ('/scientific-reports', '/scientific-download/task',
                     '/scientific-report-versions/version/download',
                     '/scientific-research/00000000-0000-4000-8000-000000000001/citations'):
            for method in ('GET', 'HEAD', 'POST'):
                with self.subTest(path=path, method=method):
                    self.assertEqual(self.client.request(method, path, headers=self.identity).status_code, 404)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.client.get('/api/not-real', headers=self.identity).status_code, 404)
        self.assertEqual(self.client.get('/assets/missing.js').status_code, 404)
        self.assertEqual(self.client.get('/').status_code, 200)

    def test_upload_limit_and_security_headers(self):
        response = self.client.post('/api/v1/research/projects', headers=dict(self.identity,
            Origin='https://research.test', **{'X-CSRF-Token': 'x' * 43, 'Content-Length': str(13 * 1024 * 1024)}))
        # CSRF is checked before reading an oversized unauthenticated body.
        self.assertEqual(response.status_code, 403)
        self.assertIn("frame-ancestors 'none'", response.headers['content-security-policy'])
        self.assertEqual(response.headers['cache-control'], 'no-store')


if __name__ == '__main__':
    unittest.main()
