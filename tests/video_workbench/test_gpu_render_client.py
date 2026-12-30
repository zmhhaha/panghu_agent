"""Durable routing of formal preview requests, without a live queue or GPU."""
from copy import deepcopy
from hashlib import sha256
import json
import sys
from types import SimpleNamespace

import httpx
import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from video_workbench import gpu_render_client as client, production_shot_previews as shots
from video_workbench.store import Store
from test_film_creation_workflow import OWNER, completed_modules, env, render_request
from test_film_render_adapter import result_metadata


@pytest.fixture
def preview(monkeypatch, tmp_path):
    token = tmp_path / 'producer'
    token.write_text('x' * 44, encoding='ascii')
    for key, value in dict(GPU_WORKER_URL=client._INTERNAL, GPU_RENDER_DEVICE_ID='gpu2070super',
                           GPU_RENDER_PROJECT_IDS='other,project', GPU_RENDER_PRODUCER_TOKEN_FILE=str(token)).items():
        monkeypatch.setenv(key, value)
    row = dict(id='preview', owner='owner', project_id='project', run_id='run', status='queued',
               deadline_at=4102444800, baseline_id=None, index=0, review_stage='independent')
    snapshot = dict(sha256='f' * 64, frame_window={'start_frame': 784, 'end_frame': 1651}, timeout_seconds=3600)
    packet = b'verified container result'
    body = canonical_bytes(snapshot)
    job = dict(device_id=client.DEVICE, job_id='a' * 32, request_id=client._request_id(row, snapshot),
               input_sha256=sha256(body).hexdigest(), result_sha256=sha256(packet).hexdigest(),
               state='completed', stop_proven=True)
    raw = b'test video'
    media = dict(bytes=len(raw), sha256=sha256(raw).hexdigest())
    provenance = dict(device_id=client.DEVICE, runtime='test-runtime')
    def verify(source, data, device):
        assert (source, data, device) == (snapshot, packet, client.DEVICE)
        return dict(media, gpu_provenance=provenance), raw
    monkeypatch.setitem(sys.modules, 'video_workbench.gpu_render_protocol', SimpleNamespace(verify_result=verify))
    store = Store(tmp_path / 'workbench.db')
    arm, checks, calls, replies = [], [], [], []

    def handle(request):
        assert request.headers['Authorization'] == 'Bearer ' + 'x' * 44
        assert request.headers['X-Device-ID'] == client.DEVICE
        assert request.url.path.startswith('/v1/render/')
        path = request.url.path.removeprefix('/v1/render/')
        calls.append((request.method, path))
        if path == 'jobs':
            assert request.content == body
            assert request.headers['X-Content-SHA256'] == job['input_sha256']
            assert request.headers['X-Request-ID'] == job['request_id']
            assert request.headers['X-Timeout-Seconds'] == '3600'
            assert saved()['gpu_render']['request_id'] == job['request_id']
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, dict):
            return httpx.Response(202 if path == 'jobs' else 200, json=reply)
        return reply

    transport = httpx.MockTransport(handle)
    http_client = httpx.Client
    monkeypatch.setattr(client.httpx, 'Client', lambda **kw: http_client(transport=transport, **kw))
    def render_arm(*args, **kwargs):
        arm.append(kwargs['operation_id'])
        return media, raw
    film = SimpleNamespace(render_git_preview=render_arm, check_git_preview_readiness=lambda: checks.append(1),
                           git_preview_release={'image': 'original'})
    review = SimpleNamespace(freeze=lambda *args, **kw: dict(independent=kw['independent']))
    worker = shots.ProductionShotPreviews(store, film, review)
    monkeypatch.setattr(worker.stopping, 'wait', lambda timeout: False)
    monkeypatch.setattr(worker, '_snapshot', lambda *a: dict(snapshot=snapshot, manifest=snapshot))
    monkeypatch.setattr(shots, 'prepare', lambda *a: None)
    monkeypatch.setattr(shots, 'shot_sampling', lambda *a: {'frame_indices': [1]})
    monkeypatch.setattr('video_workbench.production_media_diagnostics.analyze', lambda data: {})
    with store.transaction() as db:
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,NULL)',
                   (row['id'], row['owner'], row['run_id'], json.dumps(row)))
    def saved():
        return worker.get(row['owner'], row['run_id'], row['id'])
    def run():
        worker._render(saved(), {}, {'revision': 7})
    return SimpleNamespace(**locals())


def test_verified_media_and_provenance_pass_normal_review(preview):
    p = preview
    p.replies.extend([dict(p.job, state='running', stop_proven=False), p.job,
                      httpx.Response(200, content=p.packet, headers={'X-Content-SHA256': p.job['result_sha256']})])
    p.run()
    row = p.saved()
    assert row['gpu_provenance'] == p.provenance and row['status'] == 'reviewing'
    assert row['review_intent']['independent'] and row['clip']['source_sha256'] == p.snapshot['sha256']
    assert row['clip']['offset_seconds'] == 784 / 24 and row['clip']['duration_seconds'] == 867 / 24
    assert p.checks == [1] and p.arm == [] and [r[0] for r in p.calls] == ['POST', 'GET', 'GET']
    assert p.job['request_id'] != client._request_id(dict(p.row, id='other'), p.snapshot)
    assert p.job['request_id'] != client._request_id(p.row, dict(p.snapshot, sha256='b'*64))


@pytest.mark.parametrize('variable', ['GPU_RENDER_DEVICE_ID', 'GPU_RENDER_PROJECT_IDS', 'GPU_WORKER_URL',
                                      'GPU_RENDER_PRODUCER_TOKEN_FILE'])
def test_opt_in_requires_all_settings(preview, monkeypatch, variable):
    monkeypatch.setenv(variable, 'different')
    preview.run()
    assert not preview.calls and preview.arm == ['preview'] and preview.checks == [1]


@pytest.mark.parametrize('status,detail', [(409, 'device_unavailable'), (429, 'queue_full')])
def test_unavailable_device_latches_arm_route(preview, status, detail):
    p = preview
    p.replies.append(httpx.Response(status, json={'detail': detail}))
    p.run()
    assert p.saved()['gpu_render']['fallback'] == 'unavailable'
    assert p.arm == ['preview'] and p.calls == [('POST', 'jobs')]


def test_lost_response_and_expired_lease_never_cause_parallel_render(preview):
    p = preview
    p.replies.extend([httpx.ReadTimeout('lost'), dict(p.job, state='failed', stop_proven=False),
                      httpx.ReadTimeout('lost'), dict(p.job, state='failed')])
    for _ in range(2):
        with pytest.raises(ServiceError, match='gpu_render_stop_unconfirmed') as error:
            p.run()
        assert error.value.status == 503 and not p.arm
    p.run()
    assert p.arm == ['preview'] and p.calls.count(('POST', 'jobs')) == 1
    assert p.saved()['gpu_render']['fallback'] == 'failed'


def test_unknown_submission_fenced_before_fallback(preview):
    p = preview
    p.replies.extend([httpx.WriteTimeout('lost'), httpx.Response(404),
                      dict(p.job, state='cancelled', input_sha256=None)])
    with pytest.raises(ServiceError):
        p.run()
    p.run()
    assert p.calls[-1] == ('POST', 'requests/' + p.job['request_id'] + '/cancel')
    assert p.arm == ['preview']


def test_cancel_requires_evidence_of_worker_stop(preview):
    p = preview
    p.replies.extend([httpx.ReadTimeout('lost'), dict(p.job, state='cancelled', stop_proven=False),
                      dict(p.job, state='cancelled')])
    with pytest.raises(ServiceError):
        p.run()
    p.worker._cancel_event(p.row['id']).set()
    with pytest.raises(ServiceError, match='production_shot_preview_cancelled'):
        p.run()
    assert p.calls[-2:] == [('POST', 'requests/' + p.job['request_id'] + '/cancel')] * 2
    assert not p.arm


def test_mismatched_payload_not_reviewed(preview):
    p = preview
    p.replies.extend([p.job, httpx.Response(200, content=b'changed',
                                            headers={'X-Content-SHA256': p.job['result_sha256']})])
    with pytest.raises(ServiceError, match='gpu_render_result_invalid'):
        p.run()
    assert not p.arm and 'clip' not in p.saved() and 'gpu_provenance' not in p.saved()


def test_all_projects_is_explicit_and_full_film_has_its_own_gate(preview, monkeypatch):
    monkeypatch.setenv('GPU_RENDER_PROJECT_IDS', '*')
    monkeypatch.delenv('GPU_RENDER_FULL_FILM', raising=False)
    row = dict(preview.row, project_id='new-project', kind='render', request={})
    full = dict(sha256=preview.snapshot['sha256'])
    client.plan(row, full)
    assert 'gpu_render' not in row
    monkeypatch.setenv('GPU_RENDER_FULL_FILM', '1')
    row['request']['execution_mode'] = 'streaming-png-v2'
    client.plan(row, full)
    assert 'gpu_render' not in row
    row['request'].clear()
    client.plan(row, full)
    assert row['gpu_render']['request_id'].startswith('film-')
    assert row['gpu_render']['request_id'] != client._request_id(row, preview.snapshot)


@pytest.fixture
def whole(env, monkeypatch, tmp_path):
    """Use the real claim, store, result decoder and caller-side validation, without FFmpeg."""
    from video_workbench import gpu_render_protocol as protocol
    monkeypatch.delenv('GPU_RENDER_DEVICE_ID', raising=False)
    modules = completed_modules(env)
    token = tmp_path / 'gpu-render-test-token'
    token.write_text('x' * 44)
    for name, value in dict(GPU_WORKER_URL=client._INTERNAL, GPU_RENDER_DEVICE_ID=client.DEVICE,
            GPU_RENDER_PROJECT_IDS='*', GPU_RENDER_FULL_FILM='1', GPU_RENDER_PRODUCER_TOKEN_FILE=str(token)).items():
        monkeypatch.setenv(name, value)
    row = env.workflow.start_render(OWNER, env.project['id'], render_request(env, modules), 'gpu-test-render')
    saved = lambda: env.creation.operation('render', row['id'])
    snapshot = env.creation.render_snapshot(row['id'])
    raw = b'0000ftypfixture'
    metadata = result_metadata(snapshot)
    proof = dict(schema='video.gpu-film.v1', device_id=client.DEVICE, gpu='RTX 2070 SUPER Direct3D11',
                 chromium='140.0.0', encoder='h264_nvenc', binaries_sha256='a' * 64)
    proof.update(fingerprint=digest(proof), stability_sha256='b' * 64, frame_inventory_sha256='c' * 64)
    metadata.update(bytes=len(raw), sha256=sha256(raw).hexdigest(), gpu_provenance=proof)
    export = metadata['film_export']
    del export['job_binding'], export['admission_sha256']
    export['job_result_sha256'] = protocol._binding(metadata)
    header = canonical_bytes(metadata)
    packet = protocol.MAGIC + len(header).to_bytes(4, 'big') + header + raw
    monkeypatch.setattr(protocol, '_probe', lambda *args: None)
    job = dict(device_id=client.DEVICE, job_id='c' * 32, request_id=client._request_id(row, snapshot),
               input_sha256=digest(snapshot), result_sha256=sha256(packet).hexdigest(),
               state='completed', stop_proven=True)
    calls, replies = [], []
    def handle(request):
        path = request.url.path.removeprefix('/v1/render/')
        calls.append((request.method, path))
        if path == 'jobs':
            persisted = saved()
            assert persisted['submit_attempted'] and not persisted['stop_proven']
            assert persisted['gpu_render']['request_id'] == request.headers['X-Request-ID'] == job['request_id']
            assert request.content == canonical_bytes(snapshot)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(200, json=reply) if type(reply) is dict else reply
    transport = httpx.MockTransport(handle)
    original = httpx.Client
    monkeypatch.setattr(client.httpx, 'Client', lambda **kw: original(transport=transport, **kw))
    download = httpx.Response(200, content=packet, headers={'X-Content-SHA256': job['result_sha256']})
    return SimpleNamespace(**locals())


def test_whole_film_recovery_keeps_original_route_and_accepts_only_bound_metadata(whole, monkeypatch):
    p = whole
    p.replies.extend([httpx.ReadTimeout('lost'), p.job, p.download])
    p.env.workflow.tick()
    assert p.saved()['error'] == 'gpu_render_stop_unconfirmed' and not p.saved()['stop_proven']
    monkeypatch.delenv('GPU_RENDER_FULL_FILM')
    monkeypatch.delenv('GPU_RENDER_PROJECT_IDS')
    p.env.workflow.tick()
    op = p.saved()
    assert op['status'] == 'completed' and op['stop_proven']
    assert p.env.workflow.video(OWNER, op['id']) == p.raw
    assert p.calls == [('POST', 'jobs'), ('GET', 'requests/' + p.job['request_id']),
                       ('GET', 'jobs/' + p.job['job_id'] + '/result')]
    assert not p.env.renderer.calls
    public = p.env.creation.get_render(OWNER, op['id'])
    assert client.validate_saved_result(p.env.creation, OWNER, public, p.snapshot) == p.metadata
    public['result']['gpu_provenance']['encoder'] = 'other'
    with pytest.raises(ServiceError):
        client.validate_saved_result(p.env.creation, OWNER, public, p.snapshot)
    op['gpu_render']['metadata_sha256'] = '0' * 64
    with pytest.raises(ServiceError):
        client.validation_options(op, p.snapshot, p.metadata)


def test_full_film_overlay_preserves_verified_gpu_receipt(whole, monkeypatch):
    from video_workbench import production_overlays
    p = whole
    with p.env.store.transaction() as db:
        op = p.env.creation._read(db, 'render', p.row['id'])
        op['overlays'] = [{'id': 'test'}]
        p.env.creation._write(db, op)
    def apply_layers(store, owner, project_id, data, overlays):
        assert data == p.raw and overlays == op['overlays']
        return data + b'overlay'
    monkeypatch.setattr(production_overlays, 'apply_layers', apply_layers)
    p.replies.extend([p.job, p.download])
    p.env.workflow.tick()
    saved = p.saved()
    assert saved['status'] == 'completed' and saved['base_render_result'] == p.metadata
    raw = p.env.workflow.video(OWNER, saved['id'])
    assert raw == p.raw + b'overlay'
    assert client.validate_saved_result(p.env.creation, OWNER, saved, p.snapshot) == dict(
        p.metadata, bytes=len(raw), sha256=sha256(raw).hexdigest())


def test_full_cancellation_waits_for_remote_stop(whole):
    p = whole
    p.replies.extend([httpx.ReadTimeout('lost'), dict(p.job, state='cancelled', stop_proven=False),
                      httpx.ReadTimeout('lost'), dict(p.job, state='cancelled')])
    p.env.workflow.tick()
    p.env.workflow.cancel_render(OWNER, p.row['id'])
    p.env.workflow.tick()
    assert not p.saved()['stop_proven']
    p.env.workflow.tick()
    assert p.saved()['status'] == 'cancelled' and p.saved()['stop_proven']
    assert not p.env.renderer.calls and p.calls.count(('POST', 'jobs')) == 1


def test_full_gpu_refusal_latches_arm_and_never_admits_again(whole):
    p = whole
    p.replies.append(httpx.Response(429, json={'detail': 'queue_full'}))
    p.env.renderer.uncertain = True
    p.env.workflow.tick()
    assert p.saved()['gpu_render']['fallback'] == 'unavailable'
    p.env.renderer.uncertain = False
    p.env.workflow.tick()
    assert p.saved()['status'] == 'completed' and p.calls == [('POST', 'jobs')]
    assert 'gpu_provenance' not in p.saved()['result']


def test_full_packet_mismatch_never_falls_back_or_publishes(whole):
    p = whole
    p.replies.extend([p.job, httpx.Response(200, content=b'changed')])
    p.env.workflow.tick()
    assert p.saved()['status'] == 'failed' and p.saved()['error'] == 'gpu_render_result_invalid'
    assert p.saved()['stop_proven'] and not p.env.renderer.calls
    with pytest.raises(ServiceError):
        p.env.creation.video(OWNER, p.row['id'])


FAILURE = dict(schema='video.render-failure.v1', code='film_capture_repeat_mismatch', stage='capture',
               frame=1217, comparison='repeat', changed_pixels=1928, max_delta=222)


def test_preview_failure_survives_server_fallback_and_stays_bounded(preview):
    from video_workbench.production_local_preview import public
    p = preview
    p.replies.append(dict(p.job, state='failed', error='render_failed',
                          diagnostic=dict(FAILURE, stderr='private payload', image='private bytes')))
    p.run()
    saved = p.saved()
    assert 'private' not in json.dumps(saved)
    assert saved['status'] == 'reviewing' and p.arm == ['preview']
    detail = dict(error='render_failed', diagnostic=FAILURE, job_id=p.job['job_id'])
    assert public(saved)['gpu_failure'] == detail
    state = {}
    shots.ProductionShotPreviews._update_staged_assessment({}, 0, state, saved)
    assert state['gpu_failure'] == detail
    assert 'gpu_render' not in public(saved)


@pytest.mark.parametrize('unsafe', [
    dict(frame=-1), dict(frame=True), dict(frame=14400), dict(comparison='other'),
    dict(stage='unknown'), dict(max_delta=256), dict(changed_pixels=2073601), dict(code='unsafe/path'),
])
def test_invalid_diagnostic_does_not_block_server_fallback(preview, unsafe):
    p = preview
    p.replies.append(dict(p.job, state='failed', error='render_failed', diagnostic={**FAILURE, **unsafe}))
    p.run()
    assert p.arm == ['preview']
    assert client.public_failure(p.saved())['gpu_failure'] == dict(job_id=p.job['job_id'], error='render_failed')


def test_whole_film_publishes_failure_after_gpu_to_server_recovery(whole):
    p = whole
    p.replies.append(dict(p.job, state='failed', error='render_failed', diagnostic=FAILURE))
    p.env.workflow.tick()
    item = p.env.creation.get_render(OWNER, p.row['id'])
    assert item['status'] == 'completed' and 'gpu_render' not in item
    assert item['gpu_failure'] == dict(error='render_failed', diagnostic=FAILURE, job_id=p.job['job_id'])
    assert 'gpu_provenance' not in item['result']
