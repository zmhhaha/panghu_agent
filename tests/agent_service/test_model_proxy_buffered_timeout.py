"""Buffered upstream waits remain bounded by a signed task, with no replay spend."""
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

import httpx
import pytest
from sqlalchemy import select, update

from agent_service.contracts import ServiceError
from agent_service.model_proxy import requests
from agent_service.model_timeouts import (
    MODEL_PROXY_IO_TIMEOUT_SECONDS, buffered_model_idle_timeout,
)
from agent_service.store import attempts, jobs, worker_allocations
from test_model_proxy import execution


def grant_for(run, monkeypatch, remaining):
    now = time.time()
    monkeypatch.setattr('agent_service.model_proxy.time.time', lambda: now)
    deadline = now + remaining
    envelope = run.envelope.model_copy(update={'deadline_at': deadline})
    with run.store.engine.begin() as db:
        db.execute(update(jobs).where(jobs.c.id == run.envelope.job_id)
            .values(deadline_at=deadline, lease_expires_at=deadline))
        db.execute(update(attempts).where(attempts.c.id == run.envelope.attempt_id)
            .values(deadline_at=deadline, lease_expires_at=deadline))
        db.execute(update(worker_allocations).where(worker_allocations.c.attempt_id == envelope.attempt_id)
            .values(request_sha256=envelope.request_sha256))
    # This synthetic grant exercises transport waiting, not route admission.
    return run.proxy.issuer.issue(envelope, run.model_policy)


@pytest.mark.parametrize('remaining,read,io,connect', [
    (3500, 3500, 600, 10),
    (7200, 3600, 600, 10),
    (120, 120, 120, 10),
    (4, 4, 4, 4),
    (.01, .01, .01, .01),
])
def test_only_upstream_read_wait_expands_within_the_signed_remaining_deadline(
        execution, monkeypatch, remaining, read, io, connect):
    run = execution()
    token = grant_for(run, monkeypatch, remaining)
    run.proxy.respond(token, run.body)
    timeout = run.calls[0].extensions['timeout']
    assert timeout == pytest.approx(dict(connect=connect, read=read, write=io, pool=io), abs=1e-6)
    # Enlarging the control-plane wait does not alter the accepted Worker idle policy.
    assert MODEL_PROXY_IO_TIMEOUT_SECONDS == 600
    assert buffered_model_idle_timeout(60) == 630
    assert buffered_model_idle_timeout(3600) == 3600


def test_timeout_after_long_buffered_wait_is_uncertain_and_cannot_spend_again(execution, monkeypatch):
    run = execution()
    token = grant_for(run, monkeypatch, 3500)
    calls = []
    def stalled(request):
        calls.append(request)
        assert request.extensions['timeout']['read'] == 3500
        raise httpx.ReadTimeout('offline buffered upstream remained silent', request=request)
    with closing(httpx.Client(transport=httpx.MockTransport(stalled))) as client:
        run.proxy.client = client
        with pytest.raises(ServiceError) as failure:
            run.proxy.respond(token, run.body)
        assert failure.value.code == 'model_admission_uncertain' and failure.value.status == 502
        with pytest.raises(ServiceError) as replay:
            run.proxy.respond(token, run.body)
        assert replay.value.code == 'model_admission_uncertain' and replay.value.status == 409
    assert len(calls) == 1
    with run.store.engine.connect() as db:
        row = db.execute(select(requests)).mappings().one()
    assert row['state'] == 'admitted' and row['status'] is None and row['response'] is None


def test_grant_expiring_between_authorization_and_transport_starts_no_upstream(execution, monkeypatch):
    run = execution()
    token = grant_for(run, monkeypatch, 10)
    grant = run.proxy.issuer.decode(token)
    clock = [grant['exp'] - 10]
    monkeypatch.setattr('agent_service.model_proxy.time.time', lambda: clock[0])
    authorize = run.proxy.authorize
    checks = []
    def just_expired(value):
        result = authorize(value)
        checks.append(result)
        if len(checks) == 2:
            clock[0] = grant['exp'] + .01
        return result
    monkeypatch.setattr(run.proxy, 'authorize', just_expired)
    with pytest.raises(ServiceError) as failure:
        run.proxy.respond(token, run.body)
    assert failure.value.code == 'model_admission_uncertain'
    assert len(checks) == 2 and run.calls == []
    with run.store.engine.connect() as db:
        assert db.execute(select(requests.c.state)).scalar_one() == 'admitted'


def test_real_http_header_wait_can_outlast_the_short_io_limit_without_retry(execution, monkeypatch):
    run = execution()
    received = []
    class BufferedUpstream(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers['Content-Length'])))
            # Scale down the production 600/3600 limits to prove that a real
            # read of response headers uses the read limit, with no slow test.
            time.sleep(.15)
            raw = json.dumps(dict(object='response', output=[])).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    server = ThreadingHTTPServer(('127.0.0.1', 0), BufferedUpstream)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr('agent_service.model_proxy.MODEL_PROXY_IO_TIMEOUT_SECONDS', .05)
    monkeypatch.setattr('agent_service.model_proxy.MODEL_PROXY_BUFFERED_READ_TIMEOUT_SECONDS', .8)
    run.proxy.settings = replace(run.proxy.settings,
        upstream_base_url='http://127.0.0.1:'+str(server.server_port)+'/v1')
    try:
        with httpx.Client(trust_env=False, follow_redirects=False,
                transport=httpx.HTTPTransport(retries=0)) as client:
            run.proxy.client = client
            status, media, raw = run.proxy.respond(run.token, run.body)
            assert status == 200 and media == 'application/json'
            assert json.loads(raw)['object'] == 'response'
            assert run.proxy.respond(run.token, run.body) == (status, media, raw)
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5)
    assert len(received) == 1
