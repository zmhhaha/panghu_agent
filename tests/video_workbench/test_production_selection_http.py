"""Adoption changes the existing version selection through authorized writes."""

from fastapi.testclient import TestClient

from video_workbench.app import create_app


def test_public_selection_routes_enforce_owner_mutation_revision_and_idempotency(tmp_path):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False)
    owner = 'local-developer'
    project = app.state.store.create_project(owner, dict(title='影片', script='原稿'))
    other = app.state.store.create_project('other-owner', dict(title='另一作品', script='原稿'))
    original = dict(run_id='run-origin', version_id='render-original', sha256='a' * 64)
    candidate = dict(original, version_id='render-candidate', sha256='b' * 64)
    ledger = app.state.production_sequence_store
    sequence = ledger.create(owner, project['id'], original, 'register-origin')
    ledger.bind_source(owner, project['id'], sequence['id'], candidate, 'register-candidate',
        expected_revision=sequence['revision'])

    with TestClient(app, base_url='http://127.0.0.1') as client:
        csrf = client.get('/api/session').json()['csrf_token']
        headers = {'X-CSRF-Token': csrf, 'Origin': 'http://127.0.0.1', 'Idempotency-Key': 'adopt-candidate'}
        endpoint = f"/api/v1/projects/{project['id']}/production-selection"
        initial = client.get(endpoint).json()
        assert initial['adopted'] is None and initial['revision'] == 0
        body = dict(version_id=candidate['version_id'], expected_selection_revision=0)
        assert client.post(endpoint, json=body).status_code == 403
        assert client.post(endpoint, json=body,
            headers={key: value for key, value in headers.items() if key != 'Idempotency-Key'}).status_code == 422
        assert client.post(endpoint, json=dict(body, expected_selection_revision=True), headers=headers).status_code == 422
        outside = f"/api/v1/projects/{other['id']}/production-selection"
        assert client.get(outside).status_code == 404
        assert client.post(outside, json=body, headers=headers).status_code == 404
        adopted = client.post(endpoint, json=body, headers=headers)
        assert adopted.status_code == 200
        assert adopted.json()['adopted'] == dict(candidate, sequence_id=sequence['id'],
            video_url='/api/v1/renders/render-candidate/video')
        assert adopted.json()['history'][0]['request_key'] == headers['Idempotency-Key']
        assert client.get(endpoint).json() == adopted.json()

        restore_headers = dict(headers, **{'Idempotency-Key': 'restore-original'})
        older = dict(version_id=original['version_id'], expected_selection_revision=0)
        conflict = client.post(endpoint, json=older, headers=restore_headers)
        assert conflict.status_code == 409
        assert conflict.json()['detail']['code'] == 'production_selection_revision_conflict'
        restored = client.post(endpoint, json=dict(older, expected_selection_revision=1), headers=restore_headers)
        assert restored.status_code == 200
        assert restored.json()['adopted']['version_id'] == original['version_id']
        assert restored.json()['history'][0]['action'] == 'restore'
        assert client.post(endpoint, json=body, headers=headers).json() == restored.json()

    assert app.state.store.project(owner, project['id'])['revision'] == project['revision']
    assert ledger.get(owner, project['id'], sequence['id'])['revision'] == sequence['revision'] + 1
    assert ledger.operations(owner, project['id'], sequence['id']) == []
