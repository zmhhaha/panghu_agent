"""Real candidate SDK/settings and inbox admission; synthetic Linux install only.

All package/source bytes and SDK readiness checks are real. OS ownership and
installed executable probes are explicit offline doubles; no native/model runs.
"""
from dataclasses import replace
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

from agent_service.contracts import ServiceError
from agent_service.deploy import acceptance_probe as probe
from agent_service.deploy.wikiskill_catalog import measure_wikiskill_bundle, prepare_wikiskill_catalog
from agent_service.profiles import video_animation_wikiskill_v4 as bundle
from agent_service.runtime import PiRuntime
from agent_service.runtime import adapter
from agent_service.worker_api import WorkerHost
from agent_service.worker_entry import CapsuleScope, HostConfig, HostSecrets, host_policy
from test_animation_review_catalog import IMAGE, public_config
from test_candidate_scenario import synthetic_source_root_owner
from test_wikiskill_candidate_limits import compiler, authority


class LinuxMetadata:
    def __init__(self, observed, private=False):
        self.observed = observed
        self.st_uid = 0
        self.st_mode = observed.st_mode & ~(0o077 if private else 0o022)

    def __getattr__(self, name):
        return getattr(self.observed, name)


@pytest.fixture
def installed_sdk(tmp_path, monkeypatch):
    """Measure actual package contents with a synthetic root-owned installation."""
    controlled = tmp_path.absolute()
    native = type(Path())
    class InstalledPath(native):
        def stat(self, *args, **kwargs):
            return LinuxMetadata(super().stat(*args, **kwargs), self.is_relative_to(controlled))

        def lstat(self, *args, **kwargs):
            return LinuxMetadata(super().lstat(*args, **kwargs), self.is_relative_to(controlled))

    monkeypatch.setattr(bundle, 'BUNDLE_ROOT', InstalledPath(bundle.BUNDLE_ROOT))
    monkeypatch.setattr(bundle, 'LARGE_BUNDLE_ROOT', InstalledPath(bundle.LARGE_BUNDLE_ROOT))
    monkeypatch.setattr(bundle, 'ERRATA_BUNDLE_ROOT', InstalledPath(bundle.ERRATA_BUNDLE_ROOT))
    monkeypatch.setattr(probe, 'CONTROL', InstalledPath(tmp_path / 'control'))
    monkeypatch.setattr(probe, 'WORK', tmp_path / 'workspace')
    probe.CONTROL.mkdir(mode=0o700)
    class LinuxOS:
        def __getattr__(self, name):
            return getattr(os, name)

        def geteuid(self):
            return 0

    monkeypatch.setattr(adapter, 'os', LinuxOS())
    monkeypatch.setattr(adapter, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(adapter, 'signal', SimpleNamespace(pidfd_send_signal=object()))
    monkeypatch.setattr(adapter.os, 'pidfd_open', object(), raising=False)
    monkeypatch.setattr(PiRuntime, '_verify_pi_cage', lambda self: None)
    monkeypatch.setattr(PiRuntime, '_readiness_versions', lambda self: (self.settings.expected_pi_version, '22.19.0'))


def observations(verified=False):
    result = dict(isolation={name: True for name in (
        'control_unreadable', 'input_write_denied', 'caps_empty', 'no_new_privileges',
        'read_only_mount_measured', 'arbitrary_mount_denied', 'detached_writers_stopped', 'private_kernel_scope')})
    if verified:
        result['model_round_trip'] = dict(status=200)
    return result


def synthetic_identity(policy):
    scope = CapsuleScope(attempt_id=str(uuid4()), pod_uid=str(uuid4()),
        request_sha256='a' * 64, agent_uid=2100000000, preview_uid=2100000001,
        execution_binding_sha256=policy.execution_binding.sha256)
    credentials = HostSecrets(worker_token='offline-worker-' + 'a' * 32, receipt_key_hex='b' * 64,
        model_proxy_token='offline-model-' + 'c' * 32, model_proxy_attempt_id=scope.attempt_id,
        model_proxy_request_sha256=scope.request_sha256, model_proxy_expires_at=probe.time.time() + 3600)
    return scope, credentials, SimpleNamespace(consumed=False)


@pytest.mark.parametrize('revision', ['1', '2', '3', '4'])
def test_real_factory_keeps_old_settings_and_measures_exact_new_package(installed_sdk, revision):
    profile = 'video.animation-wikiskill-compile.v4'
    manifests, _ = measure_wikiskill_bundle(profile, revision)
    _, hosts, _ = prepare_wikiskill_catalog(public_config(), profile=profile, profile_revision=revision,
        worker_image=IMAGE, source_pool_id='existing-pool', resource_manifests=manifests)
    config = HostConfig.model_validate(hosts[profile])
    policy = host_policy(config)
    scope, credentials, stopper = synthetic_identity(policy)
    measured = observations(verified=revision != '4')
    driver = probe.build_candidate_driver(config, credentials, scope, stopper, measured)
    assert type(driver.runtime) is PiRuntime
    assert type(driver.runtime.settings) is adapter.RuntimeSettings
    assert driver.runtime.settings.model_max_tokens == (8192 if revision == '4' else 32768)
    assert driver.runtime._custom_model_definition()['maxTokens'] == (8192 if revision == '4' else 32768)
    assert driver.runtime.settings.bundle_root == (bundle.ERRATA_BUNDLE_ROOT if revision == '4' else bundle.BUNDLE_ROOT)
    assert driver.runtime.settings.model_verified is (revision != '4')
    assert driver.ready is (revision != '4')
    assert ('model_round_trip' in measured) is (revision != '4')
    assert config.profile.enabled is False and policy.enabled is False


def test_actual_factory_stages_before_roundtrip_but_only_then_admits_execution(compiler, installed_sdk, tmp_path, monkeypatch):
    value = authority(compiler, tmp_path / 'authority')
    host = None
    try:
        pod = str(uuid4())
        registered = value.register(pod)
        scope = CapsuleScope.model_validate(registered['scope'])
        credentials = HostSecrets.model_validate(registered['secrets'])
        measured = observations()
        driver = probe.build_candidate_driver(value.config, credentials, scope, SimpleNamespace(consumed=False), measured)
        host = probe._candidate_worker_host(value.policy, driver, value.receipt_key)
        host.initialize()
        assert driver.runtime.settings.model_verified is False
        assert driver.ready is False and host.capabilities()['ready'] is False
        # The ordinary production host and start preserve strict native readiness.
        strict = WorkerHost(replace(value.policy, enabled=True), driver,
            tmp_path / 'strict-control', tmp_path / 'strict-workspace', value.receipt_key)
        with pytest.raises(ServiceError, match='worker_not_ready'):
            strict.begin_staging(value.envelope)
        with pytest.raises(ServiceError, match='worker_not_ready'):
            host.start(value.envelope)
        with TestClient(probe.proxy_app(value)) as app:
            def forward(request):
                assert request.url.path.startswith('/probe/')
                response = app.request(request.method, request.url.path,
                    content=request.content, headers=dict(request.headers))
                return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))
            with httpx.Client(transport=httpx.MockTransport(forward)) as client:
                admitted = probe._stage_candidate_inputs(host, value.envelope, client, 'http://candidate',
                    {'Authorization': 'Bearer ' + value.bootstrap}, pod, measured)
            assert host.staging_status(admitted.attempt_id)['complete']
            assert value.store.get_worker_allocation(admitted.attempt_id)['worker_start_claimed']
            assert driver.runtime.settings.model_verified is False and not driver.ready
            with pytest.raises(ServiceError, match='worker_not_ready'):
                host.start(admitted)
            assert host._state is None and host._thread is None
            failed = httpx.Response(200, json=dict(status='incomplete', output=[]))
            with pytest.raises(ServiceError, match='candidate_model_round_trip_failed'):
                probe._record_candidate_round_trip(driver, measured, failed)
            assert driver.runtime.settings.model_verified is False and 'model_round_trip' not in measured
            provider_calls = []
            value.proxy.client.close()
            def provider(request):
                provider_calls.append(request)
                return httpx.Response(200, json=dict(status='completed', output=[dict(type='message', content=[
                    dict(type='output_text', text='CANDIDATE_MODEL_OK')])],
                    usage=dict(input_tokens=10, output_tokens=1, total_tokens=11)))
            value.proxy.client = httpx.Client(transport=httpx.MockTransport(provider))
            response = app.post('/v1/responses', headers={'Authorization': 'Bearer ' + value.grant},
                json=dict(model='llm-trusted', store=False, max_output_tokens=2048, input='Synthetic connectivity'))
            probe._record_candidate_round_trip(driver, measured, response)
            assert driver.runtime.settings.model_verified is True
            assert driver.ready is True and host.capabilities()['ready'] is True
            assert len(provider_calls) == 1
            executions = []
            def simulated_execution(envelope):
                assert driver.ready and driver.runtime.settings.model_verified
                assert host._inbox.status(envelope.attempt_id)['complete']
                executions.append(envelope.request_sha256)
            monkeypatch.setattr(host, '_execute', simulated_execution)
            host.start(admitted)
            host._thread.join(5)
            host.start(admitted)
            assert executions == [admitted.request_sha256]
    finally:
        if host is not None:
            host.close()
        value.proxy.client.close()
        value.store.close()


@pytest.mark.parametrize('blocked', ['disabled', 'storage', 'staging', 'cancel', 'pins', 'clock'])
def test_candidate_staging_retains_existing_static_guards(compiler, installed_sdk, tmp_path, blocked):
    value = authority(compiler, tmp_path / 'authority')
    host = None
    try:
        registered = value.register(str(uuid4()))
        driver = probe.build_candidate_driver(value.config, HostSecrets.model_validate(registered['secrets']),
            CapsuleScope.model_validate(registered['scope']), SimpleNamespace(consumed=False), observations())
        host = probe._candidate_worker_host(value.policy, driver, value.receipt_key)
        host.initialize()
        envelope = value.envelope
        if blocked == 'disabled':
            host.policy = replace(host.policy, enabled=False)
        elif blocked == 'storage':
            host._storage_failed = True
        elif blocked == 'staging':
            host._staging_blocked = True
        elif blocked == 'cancel':
            host._cancel.set()
        elif blocked == 'pins':
            envelope = envelope.model_copy(update={'runtime_revision': 'wrong'})
        else:
            host.clock = lambda: envelope.deadline_at
        with pytest.raises(ServiceError):
            host.begin_staging(envelope)
        assert host._thread is None and host._state is None and not driver.ready
    finally:
        if host is not None:
            host.close()
        value.proxy.client.close()
        value.store.close()
