"""Offline author binding, admission, and exact upstream image transport."""
from copy import deepcopy
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service import skill_tools as tools
from agent_service.contracts import ServiceError
from agent_service.deploy import acceptance_probe as probe, mixed_rendering_acceptance as admission
from agent_service.deploy.mixed_rendering_catalog import (
    SUITES, measure_mixed_rendering_bundle, prepare_film_preview_candidate, prepare_mixed_rendering_catalog,
)
from agent_service.deploy.video_catalog import registry, VideoCatalogError
from agent_service.profiles import implementation_for_binding
from agent_service.profiles.video_animation_film_module_mixed import (
    PROFILE, FILM_PREVIEW_PROFILE_REVISION, BUNDLE_REVISION,
)
from agent_service.registry import ToolEnvironment
from agent_service.worker_entry import HostConfig, build_pi_driver
from test_animation_review_catalog import IMAGE, public_config
from test_binding_host import approve, fake_runtime, scope, secrets
from test_candidate_scenario import synthetic_source_root_owner
from test_mixed_rendering_acceptance import capture, captures


def test_preview_binding_keeps_original_bundle_revision_and_vision_route():
    manifests, _ = measure_mixed_rendering_bundle(PROFILE)
    live, _, _ = prepare_mixed_rendering_catalog(public_config(), profile=PROFILE, worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool', revision_vision=True)
    binding = live['execution_bindings'][-1]
    selector = (binding['id'], binding['revision'])
    existing = registry(live).binding_policy(*selector)
    binding['acceptance'] = dict(suite=SUITES[PROFILE], report_sha256='c' * 64,
        combination_sha256=existing.execution_binding.combination_sha256)
    live['routes'][-1]['enabled'] = True
    live['kubernetes_workers'][-1].update(enabled=True, uid_start=12000000, uid_count=65536)
    before = deepcopy(live)
    with pytest.raises(VideoCatalogError, match='active_vision_binding_required'):
        prepare_film_preview_candidate(live, expected_binding_id=selector[0],
            expected_binding_revision='stale', worker_image=IMAGE)
    staged, hosts, report = prepare_film_preview_candidate(live, expected_binding_id=selector[0],
        expected_binding_revision=selector[1], worker_image=IMAGE)
    assert before == live and staged['routes'][:-1] == live['routes']
    assert staged['capability_bundles'] == live['capability_bundles']
    assert registry(staged).binding_policy(*selector).pins() == registry(live).binding_policy(*selector).pins()
    _, policy, new_binding = probe.candidate_config(hosts[PROFILE])
    assert policy.revision == FILM_PREVIEW_PROFILE_REVISION and not policy.enabled
    assert policy.execution_binding.bundle_revision == BUNDLE_REVISION
    assert new_binding.tool_environment.name == tools.FILM_PREVIEW_ENVIRONMENT_NAME
    assert report['combinations'][0]['max_model_calls_per_attempt'] == 16
    assert probe._native_readiness_before_model(policy)
    handler = implementation_for_binding(policy)
    assert set(handler.required_tools) == tools.TOOL_SCOPE.union(tools.FILM_PREVIEW_TOOLS)
    assert 'vision' in handler.required_model_capabilities and 'vision' in new_binding.model_policy.capabilities
    assert set(implementation_for_binding(existing).required_tools) == tools.TOOL_SCOPE
    for task in [dict(input_sha256='a'*64), dict(input_sha256='a'*64, revision_evidence_sha256='b'*64)]:
        policy.task_validator(task)
        assert probe._bounded_review_candidate(PROFILE, task, profile_revision=policy.revision,
            bundle_revision=BUNDLE_REVISION)
        assert 'render_preview' in handler.build_prompt(task)
    for invalid in ('hermes', 'text'):
        changed = deepcopy(staged)
        if invalid == 'hermes':
            changed['execution_bindings'][-1]['engine'] = invalid
        else:
            changed['execution_bindings'][-1]['model_policy']['capabilities'].remove('vision')
        with pytest.raises(VideoCatalogError, match='invalid_public_catalog'):
            registry(changed)


def test_preview_tools_are_separately_pinned_and_not_admitted_on_other_roles(monkeypatch):
    monkeypatch.setattr(tools, '_read', lambda path, limit: path.read_bytes())
    paths = tools.verified_skill_tools_extensions(tools.FILM_PREVIEW_ENVIRONMENT_NAME)
    assert [path.name for path in paths] == ['skill_tools_extension.mjs',
        'read_film_revision_extension.mjs', 'film_preview_extension.mjs']
    data = dict(name=tools.FILM_PREVIEW_ENVIRONMENT_NAME, tools=sorted(tools.TOOL_SCOPE.union(tools.FILM_PREVIEW_TOOLS)),
        capabilities=['video-animation-film-module-output.v2'], image_digest=IMAGE.split('@')[1],
        runtime_revision='1')
    for mutation in [dict(name=tools.FILM_REVISION_ENVIRONMENT_NAME),
                     dict(tools=data['tools'][:-1]), dict(capabilities=['video-animation-film-module-output.v1'])]:
        altered = dict(data, **mutation)
        with pytest.raises(ValueError):
            ToolEnvironment.model_validate(dict(altered, revision=tools.skill_tools_environment_revision(altered)))
    monkeypatch.setattr(tools, '_read', lambda path, limit:
        b'changed' if path == paths[-1] else path.read_bytes())
    with pytest.raises(ValueError, match='extension_integrity'):
        tools.verified_skill_tools_extensions(tools.FILM_PREVIEW_ENVIRONMENT_NAME)
    assert tools.verified_skill_tools_extensions(tools.FILM_REVISION_ENVIRONMENT_NAME) == paths[:-1]


@pytest.mark.parametrize('revision', ['2', '4'])
def test_preview_worker_and_candidate_have_the_same_scoped_tools(tmp_path, monkeypatch, revision):
    from agent_service.runtime import PiRuntime
    from agent_service import resources

    manifests, _ = measure_mixed_rendering_bundle(PROFILE)
    _, hosts, _ = prepare_mixed_rendering_catalog(public_config(), profile=PROFILE, worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool', profile_revision=revision)
    host = hosts[PROFILE]
    c = HostConfig.model_validate(host)
    monkeypatch.setattr(probe, 'CONTROL', tmp_path)
    monkeypatch.setattr(tools, '_read', lambda path, limit: path.read_bytes())
    monkeypatch.setattr(resources, 'measured_package',
        lambda *args: (tmp_path, tmp_path / 'manifest.json', 'a' * 64, (), ()))
    monkeypatch.setattr(PiRuntime, '_verify_resources', lambda self: None)
    monkeypatch.setattr(PiRuntime, '_readiness_versions', lambda self: ('0.99.2', '24.22.1'))
    stopper = SimpleNamespace(consumed=False)
    measured = dict(isolation=dict(detached_writers_stopped=True, read_only_mount_measured=True))
    driver = probe.build_candidate_driver(c, secrets(), scope(c), stopper, measured)
    candidate = driver.runtime.profile
    assert measured['film_previews'] is candidate.film_preview_receipts
    assert candidate.preview_denied_paths == (probe.BOOTSTRAP, tmp_path / 'private-sentinel')
    assert set(candidate.allowed_tools) == tools.TOOL_SCOPE.union(tools.FILM_PREVIEW_TOOLS)
    assert driver.runtime.settings.model_input == ('text', 'image')

    approve(host['execution_catalog'])
    host['execution_catalog']['execution_bindings'][0]['acceptance']['suite'] = SUITES[PROFILE]
    host['profile']['enabled'] = True
    c = HostConfig.model_validate(host)
    observed = fake_runtime(monkeypatch)
    build_pi_driver(c, secrets(), scope(c), stopper, acceptance=True, now=lambda: 100)
    settings, production = observed[0]
    assert production.allowed_tools == candidate.allowed_tools
    assert production.extension_paths == candidate.extension_paths
    assert production.preview_denied_paths == (Path('/run/agent-secrets/worker.json'),)
    assert settings.model_input == ('text', 'image')


@pytest.mark.parametrize('revision', ['2', '3', '4'])
def test_preview_admission_requires_image_delivery(tmp_path, monkeypatch, synthetic_source_root_owner, revision):
    directory, root, _, _ = capture(tmp_path, monkeypatch, PROFILE, revision)
    source = Path(admission.__file__).parents[1]
    record = captures.read(root / 'candidate-evidence.json')
    result = captures.read(root / 'candidate-result.json')
    receipt = dict(schema='agent-model-image-evidence.v1', evidence_scope='completed_upstream_transport', images=[],
        **{key: record[key] for key in ('job_id', 'attempt_id', 'request_sha256')})
    record['model_image_evidence'] = receipt
    observation = record['observations']
    observation['capability']['allowed_tools'] += list(tools.FILM_PREVIEW_TOOLS)
    result['observations'] = observation
    def review():
        captures.save(root / 'candidate-evidence.json', record)
        captures.save(root / 'candidate-result.json', result)
        return admission.assess_candidate(directory, source_root=source)[1]
    with pytest.raises(ServiceError, match='preview_required'):
        review()
    jpeg = b'\xff\xd8\xfftest\xff\xd9'
    observation['film_previews'] = [dict(output_sha256='a' * 64, frames=[18, 19],
        image_sha256s=[hashlib.sha256(jpeg).hexdigest()] * 2)]
    receipt['images'].append(dict(sha256=hashlib.sha256(jpeg).hexdigest(), byte_length=len(jpeg),
        media_type='image/jpeg', input_item_index=3, part_index=2, model_request_completed=True,
        model_request_sha256=record['model_calls'][0]['body_sha256']))
    with pytest.raises(ServiceError, match='delivery_incomplete'):
        review()
    receipt['images'].append(dict(receipt['images'][0], part_index=4))
    report = review()
    assert report['checks']['preview_model_deliveries'][0]['delivery']['image_parts'] == 2
    assert not report['rendering_verified'] and not report['production_routes_enabled']


@pytest.mark.parametrize('revision', ['3', '4'])
def test_extended_budget_preserves_the_existing_preview_contract_and_envelope(revision):
    manifests, _ = measure_mixed_rendering_bundle(PROFILE)
    live, _, _ = prepare_mixed_rendering_catalog(public_config(), profile=PROFILE, worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool', profile_revision='2')
    binding = live['execution_bindings'][-1]
    selector = (binding['id'], binding['revision'])
    old = registry(live).binding_policy(*selector)
    binding['acceptance'] = dict(suite=SUITES[PROFILE], report_sha256='d' * 64,
        combination_sha256=old.execution_binding.combination_sha256)
    live['routes'][-1]['enabled'] = True
    live['kubernetes_workers'][-1].update(enabled=True, uid_start=12000000, uid_count=65536)
    if revision == '4':
        live, _, _ = prepare_film_preview_candidate(live, expected_binding_id=selector[0],
            expected_binding_revision=selector[1], worker_image=IMAGE, profile_revision='3')
    with pytest.raises(VideoCatalogError, match='active_vision_binding_required'):
        prepare_film_preview_candidate(live, expected_binding_id=selector[0],
            expected_binding_revision='stale', worker_image=IMAGE, profile_revision=revision)
    staged, hosts, report = prepare_film_preview_candidate(live, expected_binding_id=selector[0],
        expected_binding_revision=selector[1], worker_image=IMAGE, profile_revision=revision)
    assert staged['routes'][:-1] == live['routes'] and not staged['routes'][-1]['enabled']
    assert staged['task_contracts'][:-1] == live['task_contracts']
    assert registry(staged).binding_policy(*selector).pins() == registry(live).binding_policy(*selector).pins()
    assert registry(staged).binding_policy(*selector).max_timeout_seconds == 1200
    _, candidate, _ = probe.candidate_config(hosts[PROFILE])
    assert candidate.max_timeout_seconds == 3600 and candidate.revision == revision
    assert report['combinations'][0]['max_model_calls_per_attempt'] == 16
    handler = implementation_for_binding(candidate)
    assert handler.preview and handler.profile_revision == revision
    assert handler.required_tools == implementation_for_binding(old).required_tools
    if revision == '4':
        task = dict(input_sha256='a' * 64, revision_evidence_sha256='b' * 64)
        candidate.task_validator(task)
        assert handler.build_prompt(task) == implementation_for_binding(old).build_prompt(task)
        assert probe._bounded_review_candidate(PROFILE, task, profile_revision=revision,
            bundle_revision=BUNDLE_REVISION)
    with pytest.raises(ServiceError, match='film_module_profile_binding_mismatch'):
        from agent_service.engines import StopEvidence
        proof = StopEvidence(execution_id='a', resource_ids=('b',), all_writers_stopped=True)
        wrong = SimpleNamespace(profile=PROFILE, profile_revision='2', attempt_id='a')
        handler.collect_output_with_host_evidence(None, wrong, proof, {})
