"""Real bounded HTTP/inbox/queue handoff; tiny fixtures, no paid execution."""
from contextlib import ExitStack
from dataclasses import replace
import hashlib
import json
import sqlite3
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError

from agent_service.contracts import (MAX_ARTIFACT_BYTES, MAX_FILES, MAX_INPUT_BYTES,
    MAX_INPUT_FILES, MAX_INPUT_TOTAL_BYTES, ExecutionEnvelope, InlineFile, InputRef,
    JobRequest, Principal, ProfilePolicy, ProfileRegistry, ServiceError, StagedInputFile,
    WorkerResult, digest, validate_workspace_task, verify_receipt)
from agent_service.engines import NativeOutcome
from agent_service.kubernetes_provider import KubernetesWorkerAdapter
from agent_service.staging import stage_inputs
from agent_service.store import Store, inputs
from agent_service.transport import RemoteWorkerAdapter, WorkerEndpoint
from agent_service.worker_api import WorkerHost, create_worker_app
from test_kubernetes_provider import Harness


TOKEN = 'large-input-offline-capsule-token-0000000'
KEY = b'large-input-offline-receipt-key-0000000'


def policy():
    return ProfilePolicy('workspace-task.v1', '1', 'pi', 'r1', 'sha256:' + 'a' * 64,
        enabled=True, task_validator=validate_workspace_task, supports_inputs=True,
        max_input_bytes=MAX_INPUT_BYTES, max_input_total_bytes=MAX_INPUT_TOTAL_BYTES,
        max_input_files=MAX_INPUT_FILES)


def descriptor(name, raw):
    return StagedInputFile(input_id=str(uuid4()), name=name,
        sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))


def envelope(files, configured=None):
    configured = configured or policy()
    return ExecutionEnvelope(job_id=str(uuid4()), attempt_id=str(uuid4()), fence=1,
        engine='pi', profile=configured.name, profile_revision=configured.revision,
        runtime_revision=configured.runtime_revision, image_digest=configured.image_digest,
        task={'prompt': 'offline'}, deadline_at=1500.0, lease_expires_at=1100.0,
        inputs=files, **configured.execution_limits())


class InputDriver:
    engine, ready = 'pi', True
    def __init__(self):
        self.calls, self.loaded, self.released = 0, {}, False

    def execute_with_context(self, request, workspace, emit, cancel, *, context):
        self.calls += 1
        self.loaded = {str(path.relative_to(context.input_root)).replace('\\', '/'): path.read_bytes()
            for path in context.input_root.rglob('*') if path.is_file()}
        emit({'type': 'engine_progress'})
        return NativeOutcome('completed', output='verified', stopped=True,
                             resource_ids=('offline-native',))

    def release_context(self, request):
        self.released = True


@pytest.fixture
def worker(tmp_path, monkeypatch):
    import agent_service.worker_api as module
    monkeypatch.setattr(module, 'stage_inputs', lambda *args, **kwargs:
                        stage_inputs(*args, **kwargs, require_root=False))
    driver = InputDriver()
    now = [1000.0]
    host = WorkerHost(policy(), driver, tmp_path / 'control', tmp_path / 'work', KEY,
                      clock=lambda: now[0])
    with TestClient(create_worker_app(host, TOKEN)) as api:
        trace = []
        def forward(request):
            trace.append((request.method, request.url.path, len(request.content)))
            target = request.url.path + ('?' + request.url.query.decode() if request.url.query else '')
            response = api.request(request.method, target, content=request.content,
                                   headers=dict(request.headers))
            return httpx.Response(response.status_code, content=response.content,
                                  headers=dict(response.headers))
        adapter = RemoteWorkerAdapter(WorkerEndpoint('http://capsule', TOKEN, KEY),
            client=httpx.Client(transport=httpx.MockTransport(forward)))
        yield host, driver, api, adapter, now, trace
        adapter.close()


def test_bounded_http_inbox_only_starts_after_all_files_verified(worker):
    host, driver, api, remote, _, trace = worker
    raw = [b'first-content', b'\x00\xffsecond']
    admitted = envelope([descriptor('inputs/source.json', raw[0]), descriptor('records/second.bin', raw[1])])
    assert remote.begin_staging(admitted)['received'] == []
    remote.upload_staged_input(admitted, 0, raw[0])
    assert host._state is None and driver.calls == 0
    with pytest.raises(ServiceError):
        remote.start(admitted)
    assert host._state is None and driver.calls == 0
    # Exact repeats reconcile this inbox; they never consume a second native admission.
    remote.upload_staged_input(admitted, 0, raw[0])
    assert remote.begin_staging(admitted)['received'] == [0]
    with pytest.raises(ServiceError):
        remote.upload_staged_input(admitted, 1, b'WRONG!!')
    assert remote.staging_status(admitted)['received'] == [0]
    remote.upload_staged_input(admitted, 1, raw[1])
    assert remote.staging_status(admitted)['complete'] is True
    remote.start(admitted)
    host._thread.join(5)
    result = remote.result(admitted)
    assert result.state == 'completed' and verify_receipt(admitted, result, KEY, 1000.0)
    assert driver.loaded == {'inputs/source.json': raw[0], 'inputs/records/second.bin': raw[1]}
    assert driver.calls == 1 and driver.released
    assert not list(host._inbox.root.iterdir())  # Sources moved, no second full copy.
    remote.start(admitted)
    assert driver.calls == 1
    assert all(size < 10_000 for _, _, size in trace)
    with sqlite3.connect(host.control_dir / 'execution.sqlite') as con:
        state = json.loads(con.execute('SELECT data FROM state').fetchone()[0])
        assert 'envelope' not in state and state['staged_envelope'] is True


def test_upload_auth_conflict_quotas_and_expiry_never_admit_native(worker):
    host, driver, api, remote, now, _ = worker
    admitted = envelope([descriptor('one', b'x')])
    path = '/v1/staged-inputs/' + admitted.attempt_id
    assert api.put(path, json=admitted.model_dump()).status_code == 401
    remote.begin_staging(admitted)
    changed = admitted.model_copy(update={'task': {'prompt': 'different'}})
    with pytest.raises(ServiceError):
        remote.begin_staging(changed)
    with pytest.raises(ServiceError):
        remote.upload_staged_input(admitted, 0, b'xx')
    assert not list(host._inbox.root.iterdir())
    now[0] = admitted.lease_expires_at
    with pytest.raises(ServiceError):
        remote.upload_staged_input(admitted, 0, b'x')
    with pytest.raises(ServiceError):
        remote.start(admitted)
    assert host._state is None and driver.calls == 0
    assert host._thread is None


def test_metadata_declared_aggregate_and_file_ceilings_without_large_files(worker):
    host, driver, _, _, _, _ = worker
    declared = [descriptor('file-' + str(index), b'') for index in range(11)]
    declared = [item.model_copy(update={'size': MAX_INPUT_BYTES if index < 10 else 24 * 1024 * 1024})
                for index, item in enumerate(declared)]
    admitted = envelope(declared)
    assert sum(item.size for item in admitted.inputs) == (600 + 64) * 1024 * 1024
    host.begin_staging(admitted)
    excess = declared[:-1] + [declared[-1].model_copy(update={'size': declared[-1].size + 1})]
    with pytest.raises(ServiceError, match='input_size_limit'):
        host._validate_envelope(envelope(excess))
    assert driver.calls == 0 and host._state is None
    refs = [InputRef(input_id=str(UUID(int=index + 1)), sha256='0' * 64) for index in range(MAX_INPUT_FILES)]
    request = JobRequest(profile='workspace-task.v1', profile_revision='1', business_ref='bound',
                         task={'prompt': 'offline'}, inputs=refs)
    assert len(request.inputs) == 65536
    with pytest.raises(ValidationError):
        request.model_copy().model_validate({**request.model_dump(), 'inputs': refs + [
            InputRef(input_id=str(uuid4()), sha256='0' * 64)]})
    with pytest.raises(ValueError):
        replace(policy(), max_artifact_bytes=MAX_ARTIFACT_BYTES + 1)
    with pytest.raises(ValueError):
        replace(policy(), max_artifact_files=MAX_FILES + 1)
    small = replace(policy(), max_input_total_bytes=1024, max_input_files=1)
    with pytest.raises(ServiceError, match='input_quota_exceeded'):
        ProfileRegistry([small]).resolve(Principal('t', 'c', frozenset({small.name})),
                                        request.model_copy(update={'inputs': refs[:2]}))


def test_inline_materialization_decodes_one_file_at_a_time(tmp_path, monkeypatch):
    first = InlineFile.from_bytes('first', b'a')
    second = InlineFile.from_bytes('second', b'b')
    original = InlineFile.content
    attempt = str(uuid4())
    def checked(file, limit):
        if file.name == 'second':
            assert (tmp_path / 'sources' / attempt / 'first').read_bytes() == b'a'
        return original(file, limit)
    monkeypatch.setattr(InlineFile, 'content', checked)
    staged = stage_inputs(tmp_path / 'sources', attempt, [first, second],
                          max_bytes=2, max_files=2, require_root=False)
    staged.cleanup()


def test_legacy_inline_envelope_and_submission_keep_original_wire_hashes():
    # These digests were measured from the unchanged pre-staging contracts.
    admitted = ExecutionEnvelope(job_id=str(UUID(int=1)), attempt_id=str(UUID(int=2)), fence=1,
        engine='pi', profile='workspace-task.v1', profile_revision='1', runtime_revision='r1',
        image_digest='sha256:' + 'a' * 64, deadline_at=1500.0, lease_expires_at=1100.0,
        task={'prompt': 'offline'}, inputs=[InlineFile.from_bytes('inputs/a.txt', b'x')])
    assert admitted.request_sha256 == '09a77c678833bed5765956b250bef360e6e468eafaae4280c3510dae763ac5c2'
    request = JobRequest(profile='workspace-task.v1', profile_revision='1', business_ref='fixed',
        task={'prompt': 'offline'}, inputs=[InputRef(input_id=str(UUID(int=3)), sha256='b' * 64)])
    assert digest(request.model_dump()) == '2f1d51fd74e20f1cc941f2b03844ed782eced24d19eae3aa4ede05503b601489'


def test_routed_preparation_heartbeat_reaches_only_its_frozen_pool():
    from agent_service.routing import RoutedWorkerAdapter
    calls = []
    class Pool:
        provisioning = 'kubernetes_per_attempt'
        def __init__(self, name):
            self.name = name
        def renew_preparing_transport(self, job):
            calls.append((self.name,job['attempt_id']))
    original = policy()
    newer = replace(original, revision='newer')
    routed = RoutedWorkerAdapter([(replace(original,enabled=False),Pool('original')),(newer,Pool('newer'))])
    job = dict(pins=original.pins(), attempt_id=str(uuid4()))
    routed.renew_preparing_transport(job)
    assert calls == [('original',job['attempt_id'])]
    with pytest.raises(ServiceError, match='original_worker_binding_unavailable'):
        routed.renew_preparing_transport(dict(job,pins={**job['pins'],'profile_revision':'foreign'}))
    assert len(calls) == 1


def test_materialized_input_manifest_exceeds_old_output_file_count(tmp_path):
    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    files = [descriptor('records/row-' + str(index) + '.json', b'') for index in range(2050)]
    for file in files:
        (inbox / file.input_id).write_bytes(b'')
    staged = stage_inputs(tmp_path / 'sources', str(uuid4()), files, max_bytes=1,
        max_file_bytes=1, max_files=MAX_INPUT_FILES, require_root=False,
        subtree='inputs', source_root=inbox)
    try:
        assert len(staged.manifest) == 2050
        assert len(list((staged.root / 'inputs' / 'records').iterdir())) == 2050
        assert not list(inbox.iterdir())
        assert len(staged.sha256) == 64
        with pytest.raises(ValidationError):
            WorkerResult(state='completed', artifacts=[InlineFile.from_bytes('a', b'')] * 2049)
    finally:
        staged.cleanup()


def test_direct_staging_cancel_cleans_sources_without_inventing_result(worker):
    host, driver, _, remote, _, _ = worker
    admitted = envelope([descriptor('one', b'x')])
    remote.begin_staging(admitted)
    remote.upload_staged_input(admitted, 0, b'x')
    assert remote.cancel(admitted)['state'] == 'cancelling'
    assert not host._inbox.root.exists()
    with pytest.raises(ServiceError):
        remote.start(admitted)
    with pytest.raises(ServiceError):
        remote.result(admitted)
    assert driver.calls == 0 and host._state is None


def test_corrupted_disk_input_cannot_reach_native_or_signed_success(worker):
    host, driver, _, remote, _, _ = worker
    admitted = envelope([descriptor('one', b'x')])
    remote.begin_staging(admitted)
    remote.upload_staged_input(admitted, 0, b'x')
    target = host._inbox.root / admitted.inputs[0].input_id
    target.chmod(0o600)
    target.write_bytes(b'y')
    remote.start(admitted)
    host._thread.join(5)
    result = remote.result(admitted)
    assert result.state == 'quarantined' and result.stop_receipt is None
    assert driver.calls == 0


def test_staging_restart_is_fenced_without_success_or_stop_proof(tmp_path):
    host = WorkerHost(policy(), InputDriver(), tmp_path / 'control', tmp_path / 'work', KEY,
                      clock=lambda: 1000.0)
    host.initialize()
    admitted = envelope([descriptor('one', b'x')])
    host.begin_staging(admitted)
    host.close()
    restarted = WorkerHost(policy(), InputDriver(), tmp_path / 'control', tmp_path / 'work', KEY,
                           clock=lambda: 1000.0)
    restarted.initialize()
    try:
        assert restarted.capabilities()['ready'] is False
        with pytest.raises(ServiceError):
            restarted.start(admitted)
        assert restarted._state is None and restarted.driver.calls == 0
    finally:
        restarted.close()


@pytest.mark.parametrize('cancel,slow', [(False, False), (True, False), (False, True)])
def test_real_store_provider_batches_and_cancels_exact_capsule(tmp_path, monkeypatch, cancel, slow):
    import agent_service.worker_api as module
    monkeypatch.setattr(module, 'stage_inputs', lambda *args, **kwargs:
                        stage_inputs(*args, **kwargs, require_root=False))
    h = Harness(tmp_path)
    configured = replace(policy(), revision=h.pool.policy.revision)
    h.pool = replace(h.pool, policy=configured, read_only_mounts=True)
    h.kube.host_config()
    h.rebuild_control()
    # This synthetic workspace handler has no catalog-bound input host config.
    # Config/acceptance validation is covered by the real revision-4 catalog
    # suite; the generic test exercises resource/Store/HTTP/native handoff.
    monkeypatch.setattr(h.adapter, '_ensure_host_config', lambda: None)
    hosts, drivers, trace = {}, {}, []
    delayed = [False]
    with ExitStack() as stack:
        def factory(endpoint):
            def forward(request):
                attempt = next(iter(h.kube.objects['pods'].values()))['metadata']['labels'][
                    'agent-service.panghuer.top/attempt']
                if attempt not in hosts:
                    driver = InputDriver()
                    host = WorkerHost(configured, driver, tmp_path / ('control-' + attempt),
                        tmp_path / ('work-' + attempt), endpoint.receipt_key, clock=h.clock)
                    client = stack.enter_context(TestClient(create_worker_app(host, endpoint.token)))
                    hosts[attempt] = (host, client)
                    drivers[attempt] = driver
                host, client = hosts[attempt]
                trace.append((request.method, request.url.path, len(request.content)))
                if slow and not delayed[0] and request.method == 'PUT' and request.url.path.endswith('/0'):
                    delayed[0] = True
                    for _ in range(3):
                        h.clock.now += 25  # Cross the original 60-second inbox lease without sleeping.
                        current = h.store.renew_preparing(job['job_id'], attempt,
                                                          h.current(job)['fence'], 60)
                        assert current is not None
                        h.adapter.renew_preparing_transport(current)
                target = request.url.path + ('?' + request.url.query.decode() if request.url.query else '')
                response = client.request(request.method, target, content=request.content,
                                          headers=dict(request.headers))
                return httpx.Response(response.status_code, content=response.content,
                                      headers=dict(response.headers))
            return RemoteWorkerAdapter(endpoint, client=httpx.Client(transport=httpx.MockTransport(forward)))
        h.adapter._factory = factory
        files = [h.store.put_input('tenant', 'ppt', 'inputs/file-' + str(index), b'x') for index in range(66)]
        request = dict(api_version='1', profile=configured.name, profile_revision=configured.revision,
            business_ref='large-inbox', task={'prompt': 'offline'}, timeout_seconds=600,
            inputs=[dict(input_id=item['id'], sha256=item['sha256']) for item in files])
        job = h.store.submit('tenant', 'ppt', 'one', request,
                             {**configured.pins(), **configured.execution_limits()})[0]
        # Envelope construction must never invoke the eager inline reader.
        monkeypatch.setattr(h.store, '_input_files', lambda *args: pytest.fail('Whole-library inline read'))
        starting = h.dispatcher.dispatch_once()
        attempt = starting['attempt_id']
        host = hosts[attempt][0]
        assert h.allocation(job)['worker_start_claimed'] is False
        assert 0 < len(host._inbox.status(attempt)['received']) <= 64
        assert host._state is None and drivers[attempt].calls == 0
        if cancel:
            h.store.cancel('tenant', 'ppt', job['job_id'])
            final = h.dispatcher.tick()
            assert drivers[attempt].calls == 0 and host._state is None
            assert final['state'] == 'cancelled'
            assert final['outcome']['usage'] is None
            assert final['outcome'].get('_service_not_started') is not True
        else:
            for _ in range(6):
                h.dispatcher.tick()
                if host._thread is not None:
                    host._thread.join(5)
                final = h.current(job)
                if final['state'] in {'completed', 'failed', 'cancelled', 'timed_out', 'quarantined'}:
                    break
            assert final['state'] == 'completed', final['outcome']
            assert drivers[attempt].calls == 1
            puts = [path for method, path, _ in trace if method == 'PUT' and '/v1/executions/' in path]
            assert len(puts) == 1
        assert all(size < 50_000 for _, _, size in trace)
        assert h.store.active() is None
        assert not h.adapter._staging_transfers
        if slow:
            assert delayed[0] is True
    h.store.close()
