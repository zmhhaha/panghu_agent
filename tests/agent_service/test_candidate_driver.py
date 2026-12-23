"""Offline candidate-factory wiring; synthetic preflights are not acceptance."""
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from pydantic import SecretStr
import pytest

from agent_service.contracts import ServiceError, canonical_bytes
from agent_service.deploy import acceptance_probe as probe
from agent_service.engines import EngineRequest, StopEvidence
from agent_service import resources, runtime, tool_client, worker_entry
from agent_service.pi_cage import ACADEMIC_EXTENSION
from agent_service.registry import DeploymentRegistry, binding_fingerprint, required_model_capabilities
from agent_service.model_timeouts import buffered_model_idle_timeout
from test_acceptance_probe import config as legacy_config
from test_catalog import image_packages
from test_candidate_scenario import synthetic_source_root_owner, write_scenario


def config(profile, engine='pi'):
    # New roles are additive preparations, not additions to the frozen original
    # catalog generator. Use their real preparation path with synthetic pins.
    if profile == 'video.art-studio.v1':
        from test_art_studio import prepare, public_config
        assert engine == 'pi'
        _, hosts, _ = prepare(public_config(vision=True))
        return worker_entry.HostConfig.model_validate(hosts[profile])
    if profile in {'video.animation-wikiskill-compile.v1','video.animation-wikiskill-compile.v2',
                   'video.animation-wikiskill-compile.v3','video.animation-wikiskill-compile.v4'}:
        from test_wikiskill_catalog import prepare
        assert engine == 'pi'
        _, hosts, _ = prepare(profile)
        return worker_entry.HostConfig.model_validate(hosts[profile])
    if profile in {'video.animation-observe.v1', 'video.animation-review.v1', 'video.animation-create.v2',
                   'video.animation-review.v2', 'video.animation-review.v3', 'video.animation-review.v4'}:
        from test_animation_review_catalog import prepare
        assert engine == 'pi'
        _, hosts, _ = prepare(include_sequence_review=profile == 'video.animation-review.v2',
            include_batched_review=profile == 'video.animation-review.v3',
            include_input_review=profile == 'video.animation-review.v4')
        return worker_entry.HostConfig.model_validate(hosts[profile])
    if profile == 'video.animation-experiment.v1':
        from test_animation_experiment_catalog import prepare
        assert engine == 'pi'
        _, host, _ = prepare()
        return worker_entry.HostConfig.model_validate(host)
    return legacy_config(profile, engine)


class OfflineRuntime:
    """No subprocess, academic query, model request or actual kernel preflight."""
    def __init__(self, settings, *, profile):
        self.settings, self.profile = settings, profile

    def _verify_resources(self):
        pass

    def _readiness_versions(self):
        return '0.99.2', '24.21.0'

    def _source_provenance(self):
        return {}

    def execute(self, wire, workspace, emit, cancel):
        pass


class Stopper:
    consumed = False
    def __init__(self, *, proven=True):
        self.proven, self.events = proven, []

    def stop(self, execution_id):
        self.events.append('stop')

    def prove_stopped(self, execution_id):
        self.events.append('proof')
        return StopEvidence(execution_id, self.proven, ('offline-fixture-writer',))


@pytest.fixture
def factory(image_packages, monkeypatch, tmp_path):
    monkeypatch.setattr(resources, 'measured_package', lambda *args: (
        tmp_path, tmp_path / 'synthetic-manifest.json', 'c' * 64,
        (tmp_path / 'SKILL.md',), ('d' * 64,)))
    monkeypatch.setattr(runtime, 'PiRuntime', OfflineRuntime)
    monkeypatch.setattr(worker_entry, 'PiRuntime', OfflineRuntime)

    def build(profile, *, stopper=None, production=False):
        value = config(profile)
        if production:
            # An explicit synthetic acceptance exercises the actual enabled
            # host factory; it proves settings wiring, never native readiness.
            wire = value.model_dump(mode='json')
            registry = DeploymentRegistry.from_config(**wire['execution_catalog'])
            binding = registry.binding(value.binding_id, value.binding_revision)
            contract = registry.contract(binding.profile, binding.profile_revision)
            bundle = registry.bundle(binding.bundle.name, binding.bundle.revision)
            environment = registry.environment(binding.tool_environment.name, binding.tool_environment.revision)
            selected = next(row for row in wire['execution_catalog']['execution_bindings']
                            if (row['id'], row['revision']) == (binding.id, binding.revision))
            selected['acceptance'] = dict(combination_sha256=binding_fingerprint(
                contract, bundle, environment, binding), suite=re.sub(r'\.v([0-9]+)$', r'-contract.v\1', profile),
                report_sha256='e' * 64)
            wire['profile']['enabled'] = True
            for row in wire['execution_catalog']['routes']:
                if row['profile'] == profile:
                    row['enabled'] = True
            value = worker_entry.HostConfig.model_validate(wire)
        credentials = SimpleNamespace(model_proxy_token=SecretStr('offline-attempt-only-grant'),
                                      model_proxy_step_tokens=None,
                                      model_proxy_expires_at=time.time() + 300,
                                      model_proxy_request_sha256='f' * 64)
        scope = SimpleNamespace(attempt_id=str(uuid4()), agent_uid=2100000000,
                                preview_uid=2100000001, request_sha256='f' * 64,
                                execution_binding_sha256=worker_entry.host_policy(value).execution_binding.sha256)
        credentials.model_proxy_attempt_id = scope.attempt_id
        observations = dict(model_round_trip={'status': 200}, isolation=dict.fromkeys(
            ('control_unreadable', 'input_write_denied', 'caps_empty', 'no_new_privileges',
             'read_only_mount_measured', 'arbitrary_mount_denied', 'detached_writers_stopped',
             'private_kernel_scope'), True))
        driver = (worker_entry.build_pi_driver(value, credentials, scope, stopper or Stopper(), acceptance=True)
                  if production else probe.build_candidate_driver(
                      value, credentials, scope, stopper or Stopper(), observations))
        return SimpleNamespace(driver=driver, config=value, credentials=credentials,
                               scope=scope, observations=observations)
    return build


@pytest.mark.parametrize('production', [False, True], ids=['candidate', 'production'])
@pytest.mark.parametrize('profile', sorted(probe.PROFILES))
def test_real_factories_preserve_shared_buffered_waits_and_original_deadline_policy(factory, production, profile):
    run = factory(profile, production=production)
    settings = run.driver.runtime.settings
    assert settings.idle_timeout_seconds == buffered_model_idle_timeout(run.config.profile.max_timeout_seconds)
    assert run.driver.runtime.profile.policy.max_timeout_seconds == run.config.profile.max_timeout_seconds


@pytest.mark.parametrize('profile', sorted(probe.PROFILES))
def test_all_candidate_factories_keep_exact_contract_tools_and_capabilities(factory, profile):
    run = factory(profile)
    driver = run.driver
    expected = ('text', 'image') if 'vision' in required_model_capabilities(
        driver.runtime.profile.impl) else ('text',)
    assert driver.runtime.settings.model_input == expected
    assert driver.runtime.settings.model_api == 'openai-responses'
    assert driver.runtime.settings.idle_timeout_seconds == buffered_model_idle_timeout(
        driver.runtime.profile.policy.max_timeout_seconds)
    assert driver.runtime.settings.model_env == {'AGENT_MODEL_API_KEY': 'offline-attempt-only-grant'}
    academic = profile in {'research.generate.v1', 'research.retrieve.v1'}
    input_review = profile in {'video.animation-review.v4', 'video.art-studio.v1'}
    from agent_service.input_tools import READ_INPUTS_EXTENSION
    from agent_service.compilation_input_tools import (COMPILATION_INPUT_EXTENSION,
        COMPILATION_EVIDENCE_EXTENSION, COMPILATION_CHECKED_EXTENSION)
    compilation = profile in {'video.animation-wikiskill-compile.v2','video.animation-wikiskill-compile.v3','video.animation-wikiskill-compile.v4'}
    compiler_extension=(COMPILATION_CHECKED_EXTENSION if profile.endswith('.v4') else
        COMPILATION_EVIDENCE_EXTENSION if profile.endswith('.v3') else COMPILATION_INPUT_EXTENSION)
    assert driver.runtime.profile.extension_paths == (
        (Path(ACADEMIC_EXTENSION),) if academic else (READ_INPUTS_EXTENSION,) if input_review
        else (compiler_extension,) if compilation else ())
    assert callable(getattr(driver, 'academic_observer', None)) is academic
    assert driver.runtime.profile.load_skills is profile.startswith('ppt.')
    if profile.startswith('video.'):
        assert run.config.profile.revision == '1'
        assert driver.runtime.profile.allowed_tools == (('read_inputs', 'write') if input_review
            else ('read_compilation_input', 'write', 'check_compilation_output') if profile.endswith('compile.v4')
            else ('read_compilation_input', 'write') if compilation else ('read', 'write'))
        assert driver.runtime.profile.shared_project is False
    assert driver.runtime.profile.policy.enabled is False
    assert run.config.profile.enabled is False
    assert all(not route['enabled'] for route in run.config.execution_catalog['routes'])
    assert run.observations['capability']['engine'] == 'pi'


@pytest.mark.parametrize('production', [False, True], ids=['candidate', 'production'])
def test_complete_input_review_factory_loads_verified_fixed_extension(factory, production):
    from agent_service.input_tools import verified_read_inputs_extension
    run = factory('video.animation-review.v4', production=production)
    assert run.driver.runtime.profile.extension_paths == (verified_read_inputs_extension(),)
    assert run.driver.runtime.profile.allowed_tools == ('read_inputs', 'write')


@pytest.mark.parametrize('production', [False, True], ids=['candidate', 'production'])
def test_modified_input_reader_is_rejected_before_any_runtime_is_created(factory, monkeypatch, production):
    from agent_service import input_tools
    monkeypatch.setattr(input_tools, '_read', lambda *args: b'changed fixed reader')
    monkeypatch.setattr(runtime, 'PiRuntime', lambda *args, **kwargs: pytest.fail('Runtime must not be created'))
    monkeypatch.setattr(worker_entry, 'PiRuntime', lambda *args, **kwargs: pytest.fail('Runtime must not be created'))
    error = worker_entry.WorkerConfigError if production else ServiceError
    expected = 'invalid_worker_configuration' if production else 'candidate_input_reader_integrity_invalid'
    with pytest.raises(error, match=expected):
        factory('video.animation-review.v4', production=production)


@pytest.mark.parametrize('production', [False, True], ids=['candidate', 'production'])
@pytest.mark.parametrize('profile',['video.animation-wikiskill-compile.v2','video.animation-wikiskill-compile.v3','video.animation-wikiskill-compile.v4'])
def test_compilation_factory_loads_only_verified_bounded_input_reader(factory, production, profile):
    from agent_service.compilation_input_tools import verified_compilation_input_extension
    run = factory(profile, production=production)
    environment=run.config.execution_catalog['tool_environments'][0]['name']
    assert run.driver.runtime.profile.extension_paths == (verified_compilation_input_extension(environment),)
    assert run.driver.runtime.profile.allowed_tools == (('read_compilation_input', 'write', 'check_compilation_output')
        if profile.endswith('.v4') else ('read_compilation_input', 'write'))
    assert run.driver.runtime.settings.model_max_tokens == 32768


@pytest.mark.parametrize('production', [False, True], ids=['candidate', 'production'])
@pytest.mark.parametrize('profile',['video.animation-wikiskill-compile.v2','video.animation-wikiskill-compile.v3','video.animation-wikiskill-compile.v4'])
def test_modified_compilation_reader_is_rejected_before_runtime_creation(factory, monkeypatch, production, profile):
    from agent_service import compilation_input_tools
    prepared = config(profile)
    monkeypatch.setitem(globals(), 'config', lambda *args, **kwargs:prepared)
    monkeypatch.setattr(compilation_input_tools, '_read', lambda *args:b'changed fixed reader')
    monkeypatch.setattr(runtime, 'PiRuntime', lambda *args, **kwargs:pytest.fail('Runtime must not be created'))
    monkeypatch.setattr(worker_entry, 'PiRuntime', lambda *args, **kwargs:pytest.fail('Runtime must not be created'))
    error = worker_entry.WorkerConfigError if production else ServiceError
    with pytest.raises(error):
        factory(profile, production=production)


def test_compiler_large_output_limit_is_bounded_and_legacy_defaults_are_unchanged(factory):
    from dataclasses import replace
    from agent_service.runtime.adapter import PiRuntime, RuntimeExecutionError
    run = factory('video.animation-wikiskill-compile.v2')
    settings = replace(run.driver.runtime.settings, fixture_mode=True)
    runtime = PiRuntime(settings, profile=run.driver.runtime.profile)
    runtime._check_settings()
    assert runtime._custom_model_definition()['maxTokens'] == 32768
    for value in (0, True, 65_537, '32768'):
        with pytest.raises(RuntimeExecutionError):
            PiRuntime(replace(settings, model_max_tokens=value), profile=runtime.profile)._check_settings()
    assert factory('video.storyboard.v1').driver.runtime.settings.model_max_tokens == 8192


@pytest.mark.parametrize('profile', sorted(probe.PROFILES - probe.FIXTURE_PROFILES))
def test_noninitial_stages_require_an_explicit_scenario_instead_of_fabricated_history(profile):
    with pytest.raises(ServiceError) as failure:
        probe.fixture(profile)
    assert failure.value.code == 'candidate_scenario_required'


@pytest.mark.parametrize('profile', ['research.generate.v1', 'research.retrieve.v1', 'research.plan.v1',
                                    'research.outline.v1', 'research.draft.v1', 'research.revise.v1',
                                    'ppt.generate.v1', 'video.storyboard.v1', 'video.scene.v1'])
def test_only_research_generation_proxy_gets_public_https_for_fixed_academic_bridge(image_packages, tmp_path, profile):
    value = config(profile)
    inputs = {}
    if profile.startswith('video.'):
        from test_video_profile import storyboard, scene
        document = storyboard() if profile == 'video.storyboard.v1' else scene()
        raw = canonical_bytes(document)
        path, sources, _ = write_scenario(tmp_path / 'video-network-candidate', profile,
            {'input_sha256': hashlib.sha256(raw).hexdigest()}, {'video-input.json': raw})
        inputs = {'scenario': path, 'source_dir': sources}
    rendered = probe.render_probe(value, name='candidate-academic',
        worker_image='registry.invalid/pi@' + value.profile.image_digest, node='reviewed-node',
        uid_start=2100000000, bootstrap_secret='offline-bootstrap', upstream_secret='offline-upstream', **inputs)
    policy = next(item for item in rendered['items'] if item['kind'] == 'NetworkPolicy')
    public = [destination['ipBlock'] for rule in policy['spec']['egress']
              for destination in rule['to'] if 'ipBlock' in destination]
    if profile in {'research.generate.v1', 'research.retrieve.v1'}:
        assert len(public) == 1 and public[0]['cidr'] == '0.0.0.0/0'
        assert {'10.0.0.0/8', '127.0.0.0/8', '169.254.0.0/16', '192.168.0.0/16'} <= set(public[0]['except'])
        assert policy['spec']['egress'][-1]['ports'] == [{'protocol': 'TCP', 'port': 443}]
    else:
        assert public == []


@pytest.mark.parametrize('proven', [False, True])
def test_candidate_academic_observations_are_saved_only_after_proven_native_stop(factory, monkeypatch, tmp_path, proven):
    stopper = Stopper(proven=proven)
    run = factory('research.generate.v1', stopper=stopper)
    saved = []
    def observe(origin, token, workspace):
        assert stopper.events[-1] == 'proof'
        saved.append((origin, token, workspace))
    monkeypatch.setattr(tool_client, 'save_academic_observations', observe)
    created = datetime.now(timezone.utc)
    deadline = created + timedelta(seconds=30)
    task = dict(schema_version='1', business_task_id=str(uuid4()), topic='Offline research fixture',
        mode='brief', created_at=created.isoformat(), execution_deadline_at=deadline.isoformat(),
        source_policy={'providers': ['crossref'], 'max_results': 1})
    request = EngineRequest(run.scope.attempt_id, 'research.generate.v1', task, 30, deadline)
    result = run.driver.execute_with_context(request, tmp_path / 'workspace', lambda _: None,
        threading.Event(), context=SimpleNamespace(inputs=None, checkpoint=None))
    if proven:
        assert result.status == 'completed' and result.stopped is True
        assert saved == [(run.config.model.proxy_base_url, 'offline-attempt-only-grant', tmp_path / 'workspace')]
    else:
        assert result.status == 'quarantined' and saved == []
