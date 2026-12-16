"""Queue boundary tests with no network and no real credentials."""
import hashlib
import io
import json
import wave

import httpx
import pytest

from agent_service.contracts import ServiceError
from video_workbench import gpu_speech as gpu

ID = '1' * 32
ARGS = dict(request_id='video:unit', speaker='Dylan', text='一滴雨。', instruction='疑惑')


@pytest.fixture
def endpoint(monkeypatch, tmp_path):
    token = tmp_path / 'producer.token'
    token.write_text('s' * 44 + '\n', encoding='ascii')
    monkeypatch.setenv('GPU_PRODUCER_TOKEN_FILE', str(token))
    monkeypatch.setenv('GPU_WORKER_URL', gpu._INTERNAL)
    original = httpx.Client
    calls = []
    replies = []

    def send(r):
        assert r.headers['authorization'] == 'Bearer ' + 's' * 44
        assert r.headers['accept-encoding'] == 'identity'
        calls.append(r)
        return replies.pop(0)

    def client(**kw):
        assert not kw['trust_env'] and not kw['follow_redirects']
        return original(transport=httpx.MockTransport(send), **kw)

    monkeypatch.setattr(gpu.httpx, 'Client', client)
    return calls, replies


def test_exchange_tracks_one_request(endpoint):
    calls, replies = endpoint
    out = io.BytesIO()
    with wave.open(out, 'wb') as w:
        w.setparams((1, 2, 24000, 0, 'NONE', 'NONE'))
        w.writeframes(b'\x0a\x00' * 24000)
    audio = out.getvalue()
    job = dict(request_id=ARGS['request_id'], job_id=ID)
    replies.extend([
        httpx.Response(202, json=dict(job, state='queued')),
        httpx.Response(200, json=dict(job, state='running')),
        httpx.Response(200, json=dict(job, state='completed', audio_sha256=hashlib.sha256(audio).hexdigest(),
                                      duration_seconds=1)),
        httpx.Response(200, content=audio, headers={'Content-Type': 'audio/wav'}),
    ])
    assert gpu.exchange(job_id=None, **ARGS) == {'job_id': ID, 'state': 'queued'}
    assert gpu.exchange(job_id=ID, **ARGS)['state'] == 'running'
    assert gpu.exchange(job_id=ID, **ARGS)['data'] == audio
    assert [r.method for r in calls] == ['POST', 'GET', 'GET', 'GET']
    assert json.loads(calls[0].content)['task'] == dict(model=gpu.MODEL, seed=42,
        speaker='Dylan', text='一滴雨。', instruction='疑惑')
    assert calls[3].url.path == '/v1/jobs/' + ID + '/audio'


@pytest.mark.parametrize('status,code', [(503, 'gpu_queue_unavailable'), (401, 'gpu_queue_unauthorized'),
                                          (409, 'gpu_queue_request_conflict'), (302, 'gpu_queue_invalid_response')])
def test_private_errors_and_no_redirects(endpoint, status, code):
    calls, replies = endpoint
    replies.append(httpx.Response(status, headers={'location': 'https://example.org'}, text='secret'))
    with pytest.raises(ServiceError) as err:
        gpu.exchange(job_id=ID, **ARGS)
    assert err.value.code == code and len(calls) == 1


def test_job_and_audio_integrity(endpoint):
    _, replies = endpoint
    job = dict(job_id=ID, state='completed', request_id='another', audio_sha256='0' * 64)
    replies.append(httpx.Response(200, json=job))
    with pytest.raises(ServiceError, match='gpu_queue_invalid_response'):
        gpu.exchange(job_id=ID, **ARGS)
    replies.extend([httpx.Response(200, json=dict(job, request_id=ARGS['request_id'])),
                    httpx.Response(200, content=b'changed', headers={'content-type': 'audio/wav'})])
    with pytest.raises(ServiceError, match='gpu_queue_audio_mismatch'):
        gpu.exchange(job_id=ID, **ARGS)
    replies.append(httpx.Response(200, json=dict(job, state='failed', error='internal info',
                                               request_id=ARGS['request_id'])))
    assert gpu.exchange(job_id=ID, **ARGS)['error'] == 'synthesis_failed'


def test_only_trusted_queue_and_device_independent_token(endpoint, monkeypatch):
    assert gpu.configured()
    monkeypatch.setenv('GPU_WORKER_URL', 'http://example.org')
    assert not gpu.configured()
    monkeypatch.setenv('GPU_WORKER_URL', 'https://queue.example.org')
    assert gpu.configured()
    monkeypatch.delenv('GPU_PRODUCER_TOKEN_FILE')
    assert not gpu.configured()
