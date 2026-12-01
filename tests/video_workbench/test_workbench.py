import hashlib
import io
import json
import time
import zipfile
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError, digest
from video_workbench.app import create_app
from video_workbench.service import Workflow
from video_workbench.store import Store


SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720"><rect width="1280" height="720" fill="#101a2c"/><text x="80" y="160" fill="white" font-size="60">测试画面</text></svg>'
SCENE = dict(title='原理', narration='这里介绍核心原理。', visual_description='蓝色背景，展示原理。', duration_seconds=8, format='svg')


class FakeGateway:
    """Deterministic remote contract boundary, never a model or paid request."""
    def __init__(self):
        self.jobs = {}
        self.submits = 0
        self.lookups = 0
        self.cancelled = []
        self.ambiguous = False
        self.ready = False
        self.bad_hash = False
        self.unsafe = False
        self.storyboard_scene_count = 1

    def upload(self, document):
        return dict(input_id=str(uuid4()), sha256=digest(document), path='video-input.json', role='video_input')

    def submit(self, operation_id, kind, document, deadline_at, input_ref=None):
        self.submits += 1
        assert input_ref['sha256'] == digest(document)
        job = dict(job_id=str(uuid4()), state='running', document=document, kind=kind)
        self.jobs[operation_id] = job
        if self.ambiguous:
            raise ServiceError('service_unavailable', 503)
        return job

    def lookup(self, operation_id):
        self.lookups += 1
        if operation_id not in self.jobs:
            raise ServiceError('not_found', 404)
        return self.jobs[operation_id]

    def poll(self, job_id):
        job = next(j for j in self.jobs.values() if j['job_id'] == job_id)
        return dict(job, state='cancelled' if job_id in self.cancelled else 'completed' if self.ready else 'running')

    def cancel(self, job_id):
        self.cancelled.append(job_id)
        return dict(job_id=job_id, state='cancelling')

    def collect(self, job_id, kind, input_sha256):
        output = dict(schema_version='1', scenes=[dict(SCENE) for _ in range(self.storyboard_scene_count)]) if kind == 'storyboard' else dict(
            schema_version='1', format='svg', source='<svg><script>alert(1)</script></svg>' if self.unsafe else SVG, summary='候选画面')
        return dict(schema_version='1', kind=kind, input_sha256='0' * 64 if self.bad_hash else input_sha256, output=output)


@pytest.fixture
def env(tmp_path):
    gateway = FakeGateway()
    app = create_app(db_path=tmp_path / 'state.db', gateway=gateway, background=False, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-Forwarded-User'] = 'alice'
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        yield client, app.state.store, app.state.workflow, gateway


def project(client, with_scene=True):
    response = client.post('/api/projects', json=dict(title='视频', script='输入文稿', style='深蓝色信息图'))
    assert response.status_code == 200, response.text
    result = response.json()
    if with_scene:
        result = client.post(f'/api/projects/{result["id"]}/scenes', json=SCENE).json()
    return result


def generate(client, p, key='generate-1', **fields):
    return client.post(f'/api/scenes/{p["scenes"][0]["id"]}/generate',
                       headers={'Idempotency-Key': key}, json=dict(expected_revision=p['revision'], **fields))


def test_scene_edit_survives_other_scene_completion_without_overwriting_it(env):
    client, store, workflow, gateway = env
    p = project(client)
    p = client.post(f'/api/projects/{p["id"]}/scenes', json=dict(SCENE, title='另一个镜头')).json()
    first, second = p['scenes']
    base = {key: second[key] for key in SCENE}
    old_revision = p['revision']
    assert generate(client, p).status_code == 202
    gateway.ready = True
    workflow.tick()
    latest = client.get('/api/projects/' + p['id']).json()
    assert latest['revision'] > old_revision
    generated_ids = [v['id'] for v in latest['scenes'][0]['versions']]
    assert generated_ids
    response = client.patch('/api/scenes/' + second['id'], json=dict(
        base, narration='这段旁白仍在编辑。', expected_revision=old_revision, base_fields=base))
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved['scenes'][1]['narration'] == '这段旁白仍在编辑。'
    assert [v['id'] for v in saved['scenes'][0]['versions']] == generated_ids
    assert saved['scenes'][0]['head_version_id'] is None
    # A late request from the same original editor must not overwrite this edit.
    late = client.patch('/api/scenes/' + second['id'], json=dict(
        base, title='迟到的标题', expected_revision=old_revision, base_fields=base))
    assert late.status_code == 409 and late.json()['detail']['code'] == 'scene_edit_conflict'
    assert client.get('/api/projects/' + p['id']).json() == saved


def test_storyboard_public_clock_is_persisted_without_exposing_frozen_input(env):
    client, store, workflow, gateway = env
    p = project(client, with_scene=False)
    accepted = client.post(f'/api/projects/{p["id"]}/storyboard',
        headers={'Idempotency-Key': 'clock-storyboard'}, json=dict(expected_revision=p['revision']))
    assert accepted.status_code == 202, accepted.text
    public = accepted.json()
    assert set(public) == {'id', 'kind', 'status', 'error', 'job_id', 'created_at'}
    assert public['created_at'] > 0
    observed = client.get('/api/projects/' + p['id']).json()['storyboard_operation']
    assert observed['created_at'] == public['created_at']
    assert Store(store.path).project('alice', p['id'])['storyboard_operation']['created_at'] == public['created_at']


def test_scene_edit_base_does_not_relax_legacy_future_or_owner_checks(env):
    client, store, workflow, gateway = env
    p = project(client)
    scene = p['scenes'][0]
    base = {key: scene[key] for key in SCENE}
    assert generate(client, p).status_code == 202
    gateway.ready = True
    workflow.tick()
    latest = client.get('/api/projects/' + p['id']).json()
    path = '/api/scenes/' + scene['id']
    legacy = client.patch(path, json=dict(base, expected_revision=p['revision']))
    assert legacy.status_code == 409 and legacy.json()['detail']['code'] == 'revision_conflict'
    future = client.patch(path, json=dict(base, expected_revision=latest['revision'] + 1, base_fields=base))
    assert future.status_code == 409
    malformed = client.patch(path, json=dict(base, expected_revision=p['revision'], base_fields={'title': base['title']}))
    assert malformed.status_code == 422
    client.headers['X-Forwarded-User'] = 'bob'
    denied = client.patch(path, json=dict(base, expected_revision=p['revision'], base_fields=base))
    assert denied.status_code in {401, 403, 404}
    client.headers['X-Forwarded-User'] = 'alice'
    assert client.get('/api/projects/' + p['id']).json() == latest


def test_scene_edit_compares_generated_base_whitespace_exactly(env):
    client, store, workflow, gateway = env
    p = project(client)
    sid = p['scenes'][0]['id']
    with store.transaction() as db:
        raw = store._project(db, 'alice', p['id'])
        raw['scenes'][0].update(title=' 原标题 ', narration='原始旁白。\n', visual_description=' 原始画面 ')
        store._save(db, raw)
    p = client.get('/api/projects/' + p['id']).json()
    base = {key: p['scenes'][0][key] for key in SCENE}
    assert generate(client, p).status_code == 202
    gateway.ready = True
    workflow.tick()
    response = client.patch('/api/scenes/' + sid, json=dict(base, narration='修改后的旁白。',
        expected_revision=p['revision'], base_fields=base))
    assert response.status_code == 200, response.text
    assert response.json()['scenes'][0]['narration'] == '修改后的旁白。'


def test_generate_review_revise_adopt_and_export(env):
    client, store, workflow, gateway = env
    p = project(client)
    response = generate(client, p)
    assert response.status_code == 202, response.text
    gateway.ready = True
    workflow.tick()
    p = client.get('/api/projects/' + p['id']).json()
    scene = p['scenes'][0]
    first = scene['versions'][0]['id']
    assert scene['head_version_id'] is None  # Candidate requires explicit adoption.
    assert client.get(f'/api/projects/{p["id"]}/export').status_code == 409
    adopted = client.post(f'/api/scenes/{scene["id"]}/adopt', json=dict(version_id=first, expected_head_version_id=None))
    assert adopted.status_code == 200
    p = adopted.json()
    revision = client.post(f'/api/scenes/{scene["id"]}/revise', headers={'Idempotency-Key': 'revision-1'},
                          json=dict(expected_revision=p['revision'], base_version_id=first, instruction='把标题放大'))
    assert revision.status_code == 202, revision.text
    workflow.tick()
    p = client.get('/api/projects/' + p['id']).json()
    assert p['scenes'][0]['head_version_id'] == first
    assert len(p['scenes'][0]['versions']) == 2
    last_job = list(gateway.jobs.values())[-1]
    assert last_job['document']['base_source'] == SVG
    package = client.get(f'/api/projects/{p["id"]}/export')
    assert package.status_code == 200
    with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['scenes'][0]['version_id'] == first
        assert archive.read('scenes/001.svg').decode() == SVG
        assert 'sandbox=""' in archive.read('index.html').decode()
    preview = client.get(f'/api/versions/{first}/preview')
    assert preview.status_code == 200
    assert "connect-src 'none'" in preview.headers['content-security-policy']
    assert 'allow-same-origin' not in preview.headers['content-security-policy']
    source = client.get(f'/api/versions/{first}/source')
    assert source.headers['content-disposition'].startswith('attachment;')
    assert source.text == SVG


def test_storyboard_and_project_edit_lock(env):
    client, store, workflow, gateway = env
    p = project(client, False)
    r = client.post(f'/api/projects/{p["id"]}/storyboard', json=dict(expected_revision=p['revision']), headers={'Idempotency-Key': 'storyboard-1'})
    assert r.status_code == 202
    assert store.operation(r.json()['id'])['document']['max_scenes'] == 12
    assert client.post(f'/api/projects/{p["id"]}/scenes', json=SCENE).status_code == 409
    gateway.ready = True
    workflow.tick()
    p = client.get('/api/projects/' + p['id']).json()
    assert len(p['scenes']) == 1
    assert p['storyboard_operation']['status'] == 'completed'
    assert client.post(f'/api/projects/{p["id"]}/storyboard', json=dict(expected_revision=p['revision']), headers={'Idempotency-Key': 'storyboard-2'}).status_code == 409


@pytest.mark.parametrize('limit', [0, 13, 1.5, 1.0, '1', True, None])
def test_invalid_storyboard_limit_is_rejected_before_operation(env, limit):
    client, store, workflow, gateway = env
    p = project(client, False)
    response = client.post(f'/api/projects/{p["id"]}/storyboard',
                           json=dict(expected_revision=p['revision'], max_scenes=limit),
                           headers={'Idempotency-Key': 'invalid-storyboard-limit'})
    assert response.status_code == 422
    assert store.active_operations() == [] and gateway.submits == 0
    assert client.get('/api/projects/' + p['id']).json()['revision'] == p['revision']


def test_one_scene_limit_is_hash_bound_and_preserved_through_submission(env):
    client, store, workflow, gateway = env
    p = project(client, False)
    response = client.post(f'/api/projects/{p["id"]}/storyboard',
                           json=dict(expected_revision=p['revision'], max_scenes=1),
                           headers={'Idempotency-Key': 'one-scene-storyboard'})
    assert response.status_code == 202
    operation_id = response.json()['id']
    operation = Store(store.path).operation(operation_id)
    assert operation['document']['max_scenes'] == 1
    assert operation['input_sha256'] == digest(operation['document'])
    gateway.ready = True
    workflow.tick()
    submitted = gateway.jobs[operation_id]['document']
    assert submitted == operation['document'] and submitted['max_scenes'] == 1
    assert store.operation(operation_id)['input_ref']['sha256'] == digest(submitted)
    result = client.get('/api/projects/' + p['id']).json()
    assert result['storyboard_operation']['status'] == 'completed' and len(result['scenes']) == 1


def test_storyboard_above_requested_limit_never_creates_scenes(env):
    client, store, workflow, gateway = env
    p = project(client, False)
    response = client.post(f'/api/projects/{p["id"]}/storyboard',
                           json=dict(expected_revision=p['revision'], max_scenes=1),
                           headers={'Idempotency-Key': 'too-many-scenes-storyboard'})
    assert response.status_code == 202
    gateway.storyboard_scene_count = 2
    gateway.ready = True
    workflow.tick()
    operation = store.operation(response.json()['id'])
    assert operation['status'] == 'failed' and operation['error'] == 'video_scene_limit_exceeded'
    assert client.get('/api/projects/' + p['id']).json()['scenes'] == []


def test_storyboard_idempotency_binds_requested_scene_limit(env):
    client, store, workflow, gateway = env
    p = project(client, False)
    path = f'/api/projects/{p["id"]}/storyboard'
    headers = {'Idempotency-Key': 'storyboard-limit-intent'}
    body = dict(expected_revision=p['revision'], max_scenes=1)
    first = client.post(path, json=body, headers=headers)
    replay = client.post(path, json=body, headers=headers)
    assert first.status_code == replay.status_code == 202 and first.json()['id'] == replay.json()['id']
    conflict = client.post(path, json=dict(body, max_scenes=2), headers=headers)
    assert conflict.status_code == 409 and conflict.json()['detail']['code'] == 'idempotency_conflict'
    assert len(store.active_operations()) == 1
    assert store.operation(first.json()['id'])['document']['max_scenes'] == 1
    workflow.tick()
    assert gateway.submits == 1


def test_default_storyboard_limit_replays_legacy_request_hash(env):
    client, store, workflow, gateway = env
    p = project(client, False)
    request = dict(expected_revision=p['revision'])
    legacy = store.start('alice', p['id'], 'storyboard', request, 'legacy-storyboard-limit')
    with store.transaction() as db:
        saved_hash = db.execute('SELECT request_hash FROM operations WHERE id=?', (legacy['id'],)).fetchone()[0]
    assert saved_hash == digest(dict(project_id=p['id'], scene_id=None, kind='storyboard', request=request))
    replay = client.post(f'/api/projects/{p["id"]}/storyboard', json=dict(request, max_scenes=12),
                         headers={'Idempotency-Key': 'legacy-storyboard-limit'})
    assert replay.status_code == 202 and replay.json()['id'] == legacy['id']
    assert len(store.active_operations()) == 1


def test_idempotency_replay_before_revision_check(env):
    client, store, workflow, gateway = env
    p = project(client)
    a, b = generate(client, p), generate(client, p)
    assert a.status_code == b.status_code == 202
    assert a.json()['id'] == b.json()['id']
    assert generate(client, p, instruction='different').status_code == 409
    assert generate(client, p, key='generate-2').json()['detail']['code'] == 'revision_conflict'
    workflow.tick()
    assert gateway.submits == 1


def test_ambiguous_submit_survives_restart_without_second_post(env):
    client, store, workflow, gateway = env
    p = project(client)
    gateway.ambiguous = True
    op = generate(client, p).json()
    workflow.tick()
    persisted = Store(store.path).operation(op['id'])
    assert persisted['submit_attempted'] is True and persisted['input_ref'] is not None
    assert persisted['job_id'] is None
    recovered = Workflow(Store(store.path), gateway)
    gateway.ready = True
    recovered.tick()
    recovered.tick()
    assert gateway.submits == 1 and gateway.lookups == 1
    assert store.operation(op['id'])['status'] == 'completed'
    assert len(client.get('/api/projects/' + p['id']).json()['scenes'][0]['versions']) == 1


def test_cancel_ambiguous_late_admission_is_confirmed_by_poll(env):
    client, store, workflow, gateway = env
    p = project(client)
    gateway.ambiguous = True
    op = generate(client, p).json()
    workflow.tick()
    assert client.post('/api/operations/' + op['id'] + '/cancel').json()['status'] == 'cancelling'
    workflow.tick()
    assert gateway.cancelled
    assert store.operation(op['id'])['status'] == 'cancelling'
    workflow.tick()
    assert store.operation(op['id'])['status'] == 'cancelled'
    assert not client.get('/api/projects/' + p['id']).json()['scenes'][0]['versions']


def test_cancel_before_submission_and_deadline(env):
    client, store, workflow, gateway = env
    p = project(client)
    op = generate(client, p).json()
    client.post('/api/operations/' + op['id'] + '/cancel')
    workflow.tick()
    assert store.operation(op['id'])['status'] == 'cancelled'
    assert gateway.submits == 0


@pytest.mark.parametrize('failure', ['bad_hash', 'unsafe'])
def test_invalid_result_never_becomes_version(env, failure):
    client, store, workflow, gateway = env
    p = project(client)
    op = generate(client, p).json()
    gateway.ready = True
    setattr(gateway, failure, True)
    workflow.tick()
    assert store.operation(op['id'])['status'] == 'failed'
    assert client.get('/api/projects/' + p['id']).json()['scenes'][0]['versions'] == []


def test_owner_isolation_and_csrf(env):
    client, store, workflow, gateway = env
    p = project(client)
    assert client.post('/api/projects', headers={'X-CSRF-Token': 'bad'}, json=dict(title='a', script='b')).status_code == 403
    assert client.post('/api/projects', headers={'Origin': 'https://evil.test'}, json=dict(title='a', script='b')).status_code == 403
    client.headers['X-Forwarded-User'] = 'bob'
    assert client.get('/api/projects/' + p['id']).status_code == 404
    assert client.get('/api/projects').json()['projects'] == []
    token = client.get('/api/session').json()['csrf_token']
    client.headers['X-CSRF-Token'] = token
    assert client.patch('/api/scenes/' + p['scenes'][0]['id'], json=dict(SCENE, expected_revision=p['revision'])).status_code == 404
    assert client.get(f'/api/projects/{p["id"]}/export').status_code == 404


def test_stale_edit_and_adoption_and_unconfigured(env, tmp_path):
    client, store, workflow, gateway = env
    p = project(client)
    old_revision = p['revision']
    op = generate(client, p)
    gateway.ready = True
    workflow.tick()
    assert client.patch('/api/scenes/' + p['scenes'][0]['id'], json=dict(SCENE, expected_revision=old_revision)).status_code == 409
    p = client.get('/api/projects/' + p['id']).json()
    scene = p['scenes'][0]
    body = dict(version_id=scene['versions'][0]['id'], expected_head_version_id=None)
    assert client.post('/api/scenes/' + scene['id'] + '/adopt', json=body).status_code == 200
    assert client.post('/api/scenes/' + scene['id'] + '/adopt', json=body).status_code == 409
    standalone = create_app(db_path=tmp_path / 'off.db', background=False, local_mode=True, trusted_hosts={'testserver'})
    with TestClient(standalone, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as c:
        c.headers['X-CSRF-Token'] = c.get('/api/session').json()['csrf_token']
        p = project(c)
        assert generate(c, p).json()['detail']['code'] == 'agent_not_configured'


def test_expired_unknown_submission_stops_lookup_without_resubmitting(env):
    client, store, workflow, gateway = env
    p = project(client)
    op = generate(client, p).json()
    store.update_operation(op['id'], submit_attempted=True, deadline_at=time.time() - 1)
    workflow.tick()
    assert store.operation(op['id'])['status'] == 'timed_out'
    assert gateway.submits == 0


def test_authentication_and_host_required(tmp_path):
    app = create_app(db_path=tmp_path / 'auth.db', background=False, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        assert client.get('/api/session').status_code == 401
        assert client.get('/api/session', headers={'Host': 'evil.test'}).status_code == 400

    local = create_app(db_path=tmp_path / 'loopback.db', background=False, local_mode=True)
    with TestClient(local, base_url='http://127.0.0.1') as client:
        session = client.get('/api/v1/session')
        assert session.status_code == 200 and session.json()['user_id'] == 'local-developer'
        created = client.post('/api/v1/projects', json={'title': 'Local project', 'script': 'Fixture'},
                              headers={'Origin': 'http://127.0.0.1', 'X-CSRF-Token': session.json()['csrf_token']})
        assert created.status_code == 200
        assert client.get('/api/v1/projects?deleted=true').json() == {'projects': []}


def test_machine_projects_use_the_stable_owner_without_browser_csrf(tmp_path, monkeypatch):
    credentials = tmp_path / 'credentials.json'
    monkeypatch.setenv('SERVICE_AUTH_TOKENS_FILE', str(credentials))
    token, rotated, unrelated = 'd' * 43, 'r' * 43, 'p' * 43

    def credential(value, key, service):
        return dict(id=key, principal='dsh', token_hash=hashlib.sha256(value.encode()).hexdigest(),
                    expires_at='2099-01-01T00:00:00Z', services=[service], operations=['read', 'write'])

    def configure(values):
        credentials.write_text(json.dumps(dict(version=1, principals={'dsh': {'subject': 'service:dsh'}},
                                               credentials=values)), encoding='utf-8')

    configure([credential(token, 'old', 'video-service'),
               credential(rotated, 'new', 'video-service'),
               credential(unrelated, 'other-service', 'ppt-service')])
    app = create_app(db_path=tmp_path / 'auth.db', background=False, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver') as client:
        browser = {'X-Forwarded-User': 'alice', 'Origin': 'https://testserver'}
        session = client.get('/api/session', headers=browser)
        browser['X-CSRF-Token'] = session.json()['csrf_token']
        body = dict(title='浏览器草稿', script='原稿')
        assert client.post('/api/projects', headers={**browser, 'Origin': ''}, json=body).status_code == 403
        original = client.post('/api/projects', headers=browser, json=body)
        assert original.status_code == 200
        human_project = original.json()['id']

        bearer = {'Authorization': f'Bearer {token}'}
        machine_session = client.get('/api/session', headers=bearer)
        assert machine_session.json()['user_id'] == 'service:dsh'
        assert machine_session.json()['csrf_token'] == ''
        assert 'set-cookie' not in machine_session.headers
        created = client.post('/api/projects', headers=bearer, json=dict(title='机器草稿', script='原稿'))
        assert created.status_code == 200
        machine_project = created.json()['id']
        assert client.get(f'/api/projects/{human_project}', headers=bearer).status_code == 404
        assert client.get(f'/api/projects/{machine_project}', headers=browser).status_code == 404
        assert client.get('/', headers=bearer).status_code == 403
        assert client.get('/api/projects', headers={'Authorization': f'Bearer {unrelated}'}).status_code == 403

        configure([credential(rotated, 'new', 'video-service')])
        retired = client.get('/api/projects', headers={**browser, **bearer})
        assert retired.status_code == 401
        assert client.get(f'/api/projects/{machine_project}',
                          headers={'Authorization': f'Bearer {rotated}'}).status_code == 200


def test_cancel_after_input_upload_with_stale_snapshot_never_submits(env):
    client, store, workflow, gateway = env
    p = project(client)
    op = generate(client, p).json()
    current = store.operation(op['id'])
    snapshot = store.update_operation(op['id'], input_ref=gateway.upload(current['document']))
    store.cancel('alice', op['id'])
    workflow._step(snapshot)
    assert gateway.submits == 0
    assert store.operation(op['id'])['status'] == 'cancelled'


def test_disabled_route_is_definitive_failure(env):
    client, store, workflow, gateway = env
    p = project(client)
    op = generate(client, p).json()
    def disabled(*args, **kwargs):
        raise ServiceError('video_profile_unavailable', 503)
    gateway.submit = disabled
    workflow.tick()
    assert store.operation(op['id'])['status'] == 'failed'
    assert store.operation(op['id'])['error'] == 'video_profile_unavailable'


def test_completed_operation_cannot_be_reopened_by_cancellation(env):
    client, store, workflow, gateway = env
    p = project(client)
    op = generate(client, p).json()
    gateway.ready = True
    workflow.tick()
    assert client.post('/api/operations/' + op['id'] + '/cancel').json()['status'] == 'completed'
    workflow.tick()
    assert len(client.get('/api/projects/' + p['id']).json()['scenes'][0]['versions']) == 1


def test_malformed_csrf_and_origin_rejected(env):
    client, store, workflow, gateway = env
    assert client.post('/api/projects', headers={'Origin': 'http://['}, json=dict(title='a', script='b')).status_code == 403
