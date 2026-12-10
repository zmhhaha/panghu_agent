"""Offline workflow boundaries; no model, Kubernetes or runtime Agent launches."""
import importlib
import json
import os
import sys
from types import SimpleNamespace

import httpx
from pydantic import SecretStr
import pytest

@pytest.fixture
def probe():
    return importlib.import_module('agent_service.deploy.acceptance_probe')


@pytest.fixture
def adapter():
    return importlib.import_module('agent_service.runtime.adapter')


def worker_boundary(probe, monkeypatch, profile, *, failure=None, echo_complete=True, step=None):
    """Only the local workflow boundary is doubled; actual echo gating is used."""
    from agent_service import linux_stop
    from agent_service.runtime import RuntimeExecutionError
    origin = 'http://offline.agent-service.svc.cluster.local:8080'
    events, drivers = [], []
    scope = SimpleNamespace(pod_uid='offline-pod',request_sha256='a'*64,
        execution_binding_sha256='b'*64,attempt_id='offline-attempt',agent_uid=2100000000,preview_uid=2100000001)
    envelope = SimpleNamespace(request_sha256='a' * 64, execution_binding=SimpleNamespace(sha256='b' * 64),
        inputs=[], task={} if step is None else {'step': step})
    steps = ('script', 'narration', 'storyboard') if step is None else (step,)
    step_tokens = ({name: SecretStr('offline-' + name) for name in steps}
                   if profile == 'video.joint-plan-creative.v1' else None)
    secrets = SimpleNamespace(model_proxy_token=SecretStr('offline-unusable'),
        model_proxy_step_tokens=step_tokens, receipt_key_hex=SecretStr('c' * 64))
    policy = SimpleNamespace(name=profile,revision='1',engine='pi')
    config = SimpleNamespace(model=SimpleNamespace(model='offline',proxy_base_url=origin+'/v1'),engine='pi')
    package = dict(config={},scope=scope,envelope=envelope,secrets=secrets,harness_sha256='d'*64)
    validator = SimpleNamespace(model_validate=lambda value:value)
    for name in ['CapsuleScope','ExecutionEnvelope','HostSecrets']:
        monkeypatch.setattr(probe,name,validator)
    monkeypatch.setattr(probe,'candidate_config',lambda value:(config,policy,None))
    monkeypatch.setattr(probe,'ensure_controller_confinement',lambda **kwargs:None)
    monkeypatch.setattr(probe,'credential',lambda path:'offline-unusable')
    monkeypatch.setattr(probe,'harness_sha256',lambda:'d'*64)
    monkeypatch.setattr(probe,'isolation_preflight',lambda scope:{})
    monkeypatch.setenv('AGENT_POD_UID','offline-pod')

    class Stopper:
        def __init__(self,*args,**kwargs):
            pass
        def initialize(self):
            pass
        def stop(self,*args):
            events.append('stop')
    monkeypatch.setattr(linux_stop,'LinuxUidStopController',Stopper)

    class Client:
        def __init__(self,**kwargs):
            pass
        def post(self,url,**kwargs):
            if url.endswith('/probe/register'):
                return SimpleNamespace(raise_for_status=lambda:None,json=lambda:package)
            assert url.endswith('/v1/responses')
            expected_token = 'offline-' + steps[0] if step_tokens else 'offline-unusable'
            assert kwargs['headers']['Authorization'] == 'Bearer ' + expected_token
            events.append('connectivity')
            return httpx.Response(200,json=dict(status='completed' if echo_complete else 'incomplete',
                output=[dict(type='message',content=[dict(type='output_text',text='CANDIDATE_MODEL_OK')])]))
        def close(self):
            events.append('client_closed')
    monkeypatch.setattr(httpx,'Client',Client)

    def construct(config,credentials,scope,stopper,observations):
        events.append('native_readiness')
        if failure is not None:
            raise RuntimeExecutionError('runtime_not_ready',failure)
        driver=SimpleNamespace(runtime=SimpleNamespace(settings=SimpleNamespace(
            model_verified=observations.get('model_round_trip',{}).get('status')==200)))
        drivers.append(driver)
        return driver
    monkeypatch.setattr(probe,'build_candidate_driver',construct)

    class ReachedStart(Exception):
        pass
    class Host:
        def initialize(self):
            events.append('host_initialized')
        def start(self,envelope):
            assert drivers[0].runtime.settings.model_verified is True
            events.append('host_start')
            raise ReachedStart()
        def close(self):
            events.append('host_closed')
    monkeypatch.setattr(probe,'_candidate_worker_host',lambda *args:Host())
    return origin, events, drivers, ReachedStart


@pytest.mark.parametrize('profile', ['video.joint-plan.v3', 'video.animation-film-module.v2', 'video.resource-plan.v2',
                                     'video.joint-plan-creative.v1', 'video.joint-plan-technical.v1'])
@pytest.mark.parametrize('failure',['resource_integrity_failed','version_probe_failed'])
def test_local_readiness_failure_spends_zero_connectivity_calls(probe,monkeypatch,profile,failure):
    from agent_service.runtime import RuntimeExecutionError
    origin,events,drivers,_=worker_boundary(probe,monkeypatch,profile,failure=failure)
    with pytest.raises(RuntimeExecutionError):
        probe.run_worker(origin)
    assert events == ['native_readiness']
    assert drivers == []


@pytest.mark.parametrize('profile', ['video.joint-plan.v3', 'video.animation-film-module.v2', 'video.resource-plan.v2',
                                     'video.joint-plan-creative.v1', 'video.joint-plan-technical.v1'])
def test_completed_echo_upgrades_model_only_after_native_checks(probe,monkeypatch,profile):
    origin,events,drivers,reached=worker_boundary(probe,monkeypatch,profile)
    # _record_candidate_round_trip uses dataclasses.replace on real settings.
    from dataclasses import make_dataclass
    settings=make_dataclass('OfflineSettings',[('model_verified',bool)])
    old=probe.build_candidate_driver
    def construct(*args):
        result=old(*args)
        assert result.runtime.settings.model_verified is False
        result.runtime.settings=settings(False)
        return result
    monkeypatch.setattr(probe,'build_candidate_driver',construct)
    with pytest.raises(reached):
        probe.run_worker(origin)
    assert events[:4] == ['native_readiness','host_initialized','connectivity','host_start']
    assert drivers[0].runtime.settings.model_verified is True
    assert events.count('stop') == 2 and 'host_closed' in events and 'client_closed' in events


def test_independent_creative_echo_uses_only_the_selected_grant(probe, monkeypatch):
    from dataclasses import make_dataclass

    origin, events, drivers, reached = worker_boundary(probe, monkeypatch, 'video.joint-plan-creative.v1',
        step='narration')
    settings = make_dataclass('OfflineSettings', [('model_verified', bool)])
    original = probe.build_candidate_driver

    def construct(*args):
        driver = original(*args)
        driver.runtime.settings = settings(False)
        return driver

    monkeypatch.setattr(probe, 'build_candidate_driver', construct)
    with pytest.raises(reached):
        probe.run_worker(origin)
    assert events[:4] == ['native_readiness', 'host_initialized', 'connectivity', 'host_start']
    assert drivers[0].runtime.settings.model_verified is True


def test_incomplete_echo_cannot_start_or_mark_model_verified(probe,monkeypatch):
    from agent_service.contracts import ServiceError
    origin,events,drivers,_=worker_boundary(probe,monkeypatch,'video.joint-plan.v3',echo_complete=False)
    with pytest.raises(ServiceError,match='candidate_model_round_trip_failed'):
        probe.run_worker(origin)
    assert drivers[0].runtime.settings.model_verified is False
    assert 'host_start' not in events and events.count('stop') == 2


def test_old_profile_keeps_connectivity_before_native_readiness(probe,monkeypatch):
    origin,events,drivers,reached=worker_boundary(probe,monkeypatch,'video.joint-plan.v2')
    with pytest.raises(reached):
        probe.run_worker(origin)
    assert events[:4] == ['connectivity','native_readiness','host_initialized','host_start']
    assert drivers[0].runtime.settings.model_verified is True


def test_runtime_diagnostic_exposes_only_reviewed_code(probe):
    from agent_service.runtime import RuntimeExecutionError
    allowed=probe._candidate_failure(RuntimeExecutionError('runtime_not_ready','private prompt and credential'))
    assert allowed['runtime_error_code'] == 'runtime_not_ready'
    assert 'private' not in json.dumps(allowed) and 'credential' not in json.dumps(allowed)
    unknown=probe._candidate_failure(RuntimeExecutionError('arbitrary-private-value','private detail'))
    assert 'runtime_error_code' not in unknown and 'arbitrary' not in json.dumps(unknown)


@pytest.mark.parametrize('role', ['joint', 'film', 'resource', 'creative', 'technical'])
def test_real_new_factory_remains_unready_until_completed_echo(probe,monkeypatch,tmp_path,role):
    from dataclasses import replace
    from agent_service import resources, skill_tools
    from agent_service.contracts import ServiceError
    from agent_service.runtime import PiRuntime
    from agent_service.worker_api import WorkerHost
    from agent_service.worker_entry import HostConfig, host_policy
    from test_mixed_rendering_acceptance import prepare
    profile = {'joint': 'video.joint-plan.v3', 'film': 'video.animation-film-module.v2',
        'resource': 'video.resource-plan.v2', 'creative': 'video.joint-plan-creative.v1',
        'technical': 'video.joint-plan-technical.v1'}[role]
    _, hosts, _=prepare(profile)
    config=HostConfig.model_validate(hosts[profile])
    policy=host_policy(config)
    monkeypatch.setattr(probe,'CONTROL',tmp_path)
    monkeypatch.setattr(resources,'measured_package',lambda *args:(tmp_path,tmp_path/'manifest.json','a'*64,
        (tmp_path/'SKILL.md',),('b'*64,)))
    monkeypatch.setattr(skill_tools, 'verified_skill_tools_extensions', lambda _environment: ())
    monkeypatch.setattr(PiRuntime,'_verify_resources',lambda self:None)
    monkeypatch.setattr(PiRuntime,'_readiness_versions',lambda self:('0.99.2','24.22.1'))
    scope=SimpleNamespace(agent_uid=2100000000,preview_uid=2100000001)
    tokens = ({step: SecretStr('offline-' + step) for step in ('script', 'narration', 'storyboard')}
              if role == 'creative' else None)
    credentials = SimpleNamespace(model_proxy_token=SecretStr('offline-unusable'), model_proxy_step_tokens=tokens)
    measured=dict(isolation=dict.fromkeys(('control_unreadable','input_write_denied','caps_empty',
        'no_new_privileges','read_only_mount_measured','arbitrary_mount_denied',
        'detached_writers_stopped','private_kernel_scope'),True))
    driver=probe.build_candidate_driver(config,credentials,scope,SimpleNamespace(consumed=False),measured)
    assert type(driver.runtime) is PiRuntime
    if role == 'creative':
        assert not driver.runtime.settings.model_env
        assert driver.runtime.settings.model_step_tokens == {
            step: token.get_secret_value() for step, token in tokens.items()}
    else:
        assert driver.runtime.settings.model_env == {'AGENT_MODEL_API_KEY': 'offline-unusable'}
        assert not driver.runtime.settings.model_step_tokens
    assert driver.runtime.settings.model_verified is False and not driver.ready
    host=WorkerHost(replace(policy,enabled=True),driver,tmp_path/'control',tmp_path/'work',b'x'*32)
    with pytest.raises(ServiceError,match='worker_not_ready'):
        host.start(object())
    assert host._state is None and host._thread is None
    incomplete=httpx.Response(200,json=dict(status='incomplete',output=[]))
    with pytest.raises(ServiceError,match='candidate_model_round_trip_failed'):
        probe._record_candidate_round_trip(driver,measured,incomplete)
    assert driver.runtime.settings.model_verified is False
    complete=httpx.Response(200,json=dict(status='completed',output=[dict(type='message',content=[
        dict(type='output_text',text='CANDIDATE_MODEL_OK')])]))
    probe._record_candidate_round_trip(driver,measured,complete)
    assert driver.runtime.settings.model_verified is True


def test_probe_keeps_output_bound_and_reaps_hanging_process(adapter,tmp_path,monkeypatch):
    assert adapter.RUNTIME_VERSION_PROBE_TIMEOUT_SECONDS == 60.0
    with pytest.raises(adapter.RuntimeExecutionError,match='Runtime version output exceeds its bound'):
        adapter.PiRuntime._probe((sys.executable,'-c',"print('x'*101)"),dict(os.environ),tmp_path)
    spawned=[]
    original=adapter.subprocess.Popen
    def popen(*args,**kwargs):
        process=original(*args,**kwargs);spawned.append(process);return process
    monkeypatch.setattr(adapter.subprocess,'Popen',popen)
    monkeypatch.setattr(adapter,'RUNTIME_VERSION_PROBE_TIMEOUT_SECONDS',0.15)
    with pytest.raises(adapter.RuntimeExecutionError,match='Runtime version probe failed'):
        adapter.PiRuntime._probe((sys.executable,'-c','import time;time.sleep(30)'),dict(os.environ),tmp_path)
    assert len(spawned)==1 and spawned[0].poll() is not None
