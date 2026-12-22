"""Prepare disabled new-film roles without changing historical bindings or callers."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re

from agent_service.catalog import CATALOG_KEYS
from agent_service.contracts import digest
from agent_service.deploy.animation_review_catalog import _model, _pool
from agent_service.deploy.video_catalog import append_row, registry, require
from agent_service.input_tools import READ_INPUTS_ENVIRONMENT_NAME, read_inputs_environment_revision
from agent_service.model_proxy import profile_model_call_limit
from agent_service.profiles import implementation
from agent_service.profiles.video_animation_film_module_mixed import (
    PROFILE as FILM_PROFILE, FILM_PREVIEW_PROFILE_REVISION, FILM_PREVIEW_PROFILES,
    FILM_CHARACTER_PROFILE_REVISION, FILM_CHARACTER_TIMEOUT_SECONDS,
    FILM_SHOT_PROFILE_REVISION, FILM_SHOT_TIMEOUT_SECONDS,
)
from agent_service.profiles.video_joint_plan_mixed import (
    PROFILE as JOINT_PLAN_PROFILE, JOINT_PLAN_TIMEOUT_PROFILE_REVISION, JOINT_PLAN_TIMEOUT_SECONDS,
)
from agent_service.skill_tools import (FILM_PREVIEW_ENVIRONMENT_NAME, FILM_REVISION_ENVIRONMENT_NAME,
    JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME, SKILL_TOOLS_ENVIRONMENT_NAME, TOOL_SCOPE, skill_tools_environment_revision)
from agent_service.registry import (CapabilityBundle, ExecutionBinding, TaskContract,
    ToolEnvironment, binding_fingerprint, required_model_capabilities)
from agent_service.worker_entry import HostConfig, PI_ADAPTER_REVISION, host_policy


PROFILES = ('video.joint-plan.v3', 'video.animation-film-module.v2', 'video.resource-plan.v2')
STAGED_PROFILES = ('video.joint-plan-creative.v1', 'video.joint-plan-technical.v1')
SUITES = {'video.joint-plan-creative.v1': 'video.joint-plan-creative-contract.v1',
    'video.joint-plan-technical.v1': 'video.joint-plan-technical-contract.v1',
    'video.joint-plan.v3': 'video.joint-plan-contract.v3',
    'video.animation-film-module.v2': 'video.animation-film-module-contract.v2',
    'video.resource-plan.v2': 'video.resource-plan-contract.v2'}


def role(profile):
    require(profile in PROFILES or profile in STAGED_PROFILES, 'mixed_rendering_profile_invalid')
    if profile == JOINT_PLAN_PROFILE or profile in STAGED_PROFILES:
        from agent_service.profiles import video_joint_plan_mixed as module
    elif profile == 'video.animation-film-module.v2':
        from agent_service.profiles import video_animation_film_module_mixed as module
    else:
        from agent_service.profiles import video_resource_plan_mixed as module
    return module


def measure_mixed_rendering_bundle(profile):
    module = role(profile)
    content = module.verified_bundle()
    raw = (module.BUNDLE_ROOT / 'manifest.json').read_bytes()
    require(hashlib.sha256(raw).hexdigest() == module.BUNDLE_MANIFEST_SHA256,
        'mixed_rendering_bundle_manifest_mismatch')
    return {module.BUNDLE_REVISION: json.loads(raw)}, dict(profile=profile,
        bundle_revision=module.BUNDLE_REVISION, manifest_sha256=module.BUNDLE_MANIFEST_SHA256,
        local_files_verified=True, container_measured=False, model_requests=0,
        files=[dict(path=name, sha256=hashlib.sha256(text.encode()).hexdigest())
            for name, text in sorted(content.items())])


def prepare_mixed_rendering_catalog(current, *, profile, worker_image, resource_manifests,
        source_pool_id, model_policy=None, runtime_revision=None, revision_vision=False,
        profile_revision='1',
        model_proxy_url='http://agent-model-proxy.agent-service.svc.cluster.local:8080/v1'):
    module = role(profile)
    require(type(revision_vision) is bool and (not revision_vision or profile == 'video.animation-film-module.v2'),
        'mixed_rendering_revision_vision_profile_invalid')
    role_name = profile.replace('.', '-')
    bundle_revision = module.BUNDLE_REVISION
    bundle_manifest_sha = module.BUNDLE_MANIFEST_SHA256
    handler = implementation(profile, profile_revision)
    preview = (profile, profile_revision) in FILM_PREVIEW_PROFILES
    skills = 'skill_search' in handler.required_tools
    before = deepcopy(current)
    existing = registry(current)
    require(type(worker_image) is str and re.fullmatch(
        r'[a-z0-9][a-z0-9._:/-]*:latest@sha256:[0-9a-f]{64}', worker_image),
        'animation_production_worker_latest_digest_required')
    manifests, _ = measure_mixed_rendering_bundle(profile)
    require(resource_manifests == manifests, 'animation_production_bundle_manifest_mismatch')
    rows = manifests[bundle_revision]['local_files']
    source_pool, source_binding = _pool(current, existing, source_pool_id)
    source_environment = existing.environment(source_binding.tool_environment.name,
                                               source_binding.tool_environment.revision)
    require(source_environment is not None, 'animation_production_source_environment_required')
    model_capabilities = {'text', 'tool_calls'}
    if revision_vision or preview:
        model_capabilities.add('vision')
        if model_policy is None:
            model_policy = source_binding.model_policy.model_dump(mode='json')
            model_policy['capabilities'] = sorted(set(model_policy['capabilities']) | {'vision'})
    model = _model(source_binding.model_policy if model_policy is None else model_policy,
                   model_capabilities, 'animation_production_model_policy_required')
    max_timeout_seconds = 1200 if profile == 'video.animation-film-module.v2' else 600
    if (profile, profile_revision) == (FILM_PROFILE, FILM_CHARACTER_PROFILE_REVISION):
        max_timeout_seconds = FILM_CHARACTER_TIMEOUT_SECONDS
    if (profile, profile_revision) == (FILM_PROFILE, FILM_SHOT_PROFILE_REVISION):
        max_timeout_seconds = FILM_SHOT_TIMEOUT_SECONDS
    if profile in STAGED_PROFILES or (profile == JOINT_PLAN_PROFILE
            and profile_revision == JOINT_PLAN_TIMEOUT_PROFILE_REVISION):
        max_timeout_seconds = JOINT_PLAN_TIMEOUT_SECONDS
    contract = TaskContract.model_validate(dict(name=profile, revision=profile_revision,
        task_schema=handler.task_schema, output_schema=handler.output_schema,
        required_tools=list(handler.required_tools),
        required_model_capabilities=list(required_model_capabilities(handler)),
        max_timeout_seconds=max_timeout_seconds, **handler.limits.as_dict()))
    # The immutable v7 resource bundle is shared with revision 1. Pin the
    # additional tools in the new task contract and environment only.
    bundle = CapabilityBundle.model_validate(dict(name=role_name,
        revision=bundle_revision, source='original-local-' + bundle_revision,
        license='MIT', required_tools=sorted(TOOL_SCOPE) if preview else list(handler.required_tools),
        resources=[dict(name='manifest.json', sha256=bundle_manifest_sha)]
            + [dict(name=row['path'], sha256=row['sha256']) for row in rows]))
    environment_name = SKILL_TOOLS_ENVIRONMENT_NAME if skills else READ_INPUTS_ENVIRONMENT_NAME
    if preview:
        environment_name = FILM_PREVIEW_ENVIRONMENT_NAME
    elif revision_vision:
        environment_name = FILM_REVISION_ENVIRONMENT_NAME
    elif profile == 'video.joint-plan-technical.v1':
        environment_name = JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME
    environment_data = dict(name=environment_name,
        tools=list(handler.required_tools), capabilities=[handler.output_schema],
        image_digest=worker_image.rsplit('@', 1)[1],
        runtime_revision=runtime_revision or source_environment.runtime_revision)
    environment_data['revision'] = (skill_tools_environment_revision(environment_data) if skills else
                                    read_inputs_environment_revision(environment_data))
    environment = ToolEnvironment.model_validate(environment_data)
    binding_data = dict(id='video-' + role_name + '-pi', revision='v1',
        profile=profile, profile_revision=profile_revision, engine='pi', adapter_revision=PI_ADAPTER_REVISION,
        bundle=dict(name=bundle.name, revision=bundle.revision),
        tool_environment=dict(name=environment.name, revision=environment.revision),
        model_policy=model.model_dump(mode='json'))
    fingerprint = binding_fingerprint(contract, bundle, environment, ExecutionBinding.model_validate(binding_data))
    binding_data['revision'] = 'binding-' + fingerprint[:20]
    binding = ExecutionBinding.model_validate(binding_data)
    route = dict(profile=profile, profile_revision=profile_revision, binding_id=binding.id,
                 binding_revision=binding.revision, enabled=False)
    host_name = role_name + '-pi-' + fingerprint[:20]
    pool = deepcopy(source_pool)
    pool.update(pool_id=host_name, binding_id=binding.id, binding_revision=binding.revision,
                host_config_map=host_name, image=worker_image, enabled=False, uid_start=None)
    merged, selected = deepcopy(current), {}
    for section, value, keys in (
            ('task_contracts', contract, ('name', 'revision')),
            ('capability_bundles', bundle, ('name', 'revision')),
            ('tool_environments', environment, ('name', 'revision')),
            ('execution_bindings', binding, ('id', 'revision'))):
        row = value.model_dump(mode='json', exclude_none=True)
        append_row(merged, section, row, keys)
        selected[section] = [deepcopy(row)]
    selected['routes'] = [route]
    append_row(merged, 'routes', route, ('profile', 'profile_revision'))
    append_row(merged, 'kubernetes_workers', pool, ('pool_id',))
    host = HostConfig.model_validate(dict(schema_version=1, engine='pi',
        binding_id=binding.id, binding_revision=binding.revision,
        profile=dict(name=profile, revision=profile_revision, enabled=False,
            runtime_revision=environment.runtime_revision, image_digest=environment.image_digest,
            max_timeout_seconds=contract.max_timeout_seconds),
        model=dict(model=model.model, provider=model.provider, api='openai-responses',
                   proxy_base_url=model_proxy_url), execution_catalog=selected))
    policy = host_policy(host).execution_binding
    require(policy.combination_sha256 == fingerprint
        and policy == registry(merged).binding_policy(binding.id, binding.revision).execution_binding,
        'animation_production_host_binding_mismatch')
    for key, previous in before.items():
        require(merged[key][:len(previous)] == previous
                if key in {*CATALOG_KEYS, 'kubernetes_workers', 'callers'} else merged[key] == previous,
                'existing_catalog_changed')
    require(current == before, 'current_catalog_mutated')
    return merged, {profile: host.model_dump(mode='json', exclude_none=True)}, dict(
        schema=role_name + '-catalog-preparation.v1', before_sha256=digest(before),
        after_sha256=digest(merged), source_pool_id=source_pool_id,
        combinations=[dict(profile=profile, profile_revision=profile_revision, binding_id=binding.id,
            binding_revision=binding.revision, combination_sha256=fingerprint,
            acceptance_suite=SUITES[profile],
            worker_host_config_map=host_name, worker_pool_id=host_name,
            model_policy_sha256=digest(model.model_dump(mode='json')),
            required_model_capabilities=sorted(model_capabilities),
            max_model_calls_per_attempt=profile_model_call_limit(profile, 128),
            route_enabled=False, pool_enabled=False,
            acceptance_created=False, uid_reserved=False)],
        bundles=[dict(bundle_revision=bundle_revision,
                      manifest_sha256=bundle_manifest_sha)],
        existing_routes_preserved=len(before['routes']), caller_registered=False,
        caller_permission_update_required=True, route_enabled=False, pool_enabled=False,
        acceptance_created=False, uid_reserved=False, production_task_exercised=False,
        model_requests=0, secrets_created=False)


def prepare_film_preview_candidate(current, *, expected_binding_id, expected_binding_revision,
        worker_image, profile_revision=FILM_PREVIEW_PROFILE_REVISION,
        model_proxy_url='http://agent-model-proxy.agent-service.svc.cluster.local:8080/v1'):
    """Append a disabled preview route without modifying an existing contract or binding."""
    require((FILM_PROFILE, profile_revision) in FILM_PREVIEW_PROFILES, 'mixed_rendering_profile_revision_invalid')
    from_preview = profile_revision in (FILM_CHARACTER_PROFILE_REVISION, FILM_SHOT_PROFILE_REVISION)
    source = FILM_PREVIEW_PROFILE_REVISION if from_preview else '1'
    source_env = FILM_PREVIEW_ENVIRONMENT_NAME if from_preview else FILM_REVISION_ENVIRONMENT_NAME
    active = registry(current).profiles().policy(FILM_PROFILE, source)
    selector = expected_binding_id, expected_binding_revision
    require(active is not None and active.enabled and active.execution_binding is not None
        and (active.execution_binding.binding_id, active.execution_binding.binding_revision) == selector
        and active.execution_binding.tool_environment_name == source_env,
        'film_preview_active_vision_binding_required')
    pools = [row for row in current['kubernetes_workers'] if row['enabled']
             and (row.get('binding_id'), row.get('binding_revision')) == selector]
    require(len(pools) == 1, 'film_preview_active_pool_required')
    manifests, _ = measure_mixed_rendering_bundle(FILM_PROFILE)
    candidate, hosts, report = prepare_mixed_rendering_catalog(current, profile=FILM_PROFILE,
        profile_revision=profile_revision, worker_image=worker_image,
        resource_manifests=manifests, source_pool_id=pools[0]['pool_id'], model_proxy_url=model_proxy_url)
    report['caller_permission_update_required'] = not any(
        FILM_PROFILE in row['profiles'] for row in current['callers'])
    return candidate, hosts, report


def prepare_joint_plan_budget_candidate(current, *, expected_binding_id, expected_binding_revision,
        worker_image, model_proxy_url='http://agent-model-proxy.agent-service.svc.cluster.local:8080/v1'):
    """Append the extended planner contract with its own disabled execution binding."""
    previous = registry(current)
    source = previous.profiles().policy(JOINT_PLAN_PROFILE, '1')
    selector = (expected_binding_id, expected_binding_revision)
    require(source is not None and source.enabled and source.execution_binding is not None
        and (source.execution_binding.binding_id, source.execution_binding.binding_revision) == selector,
        'joint_plan_budget_active_binding_mismatch')
    module = role(JOINT_PLAN_PROFILE)
    require(source.execution_binding.bundle_revision == module.BUNDLE_REVISION,
        'joint_plan_budget_source_bundle_mismatch')
    pools = [pool for pool in current['kubernetes_workers'] if pool['enabled']
             and (pool.get('binding_id'), pool.get('binding_revision')) == selector]
    require(len(pools) == 1, 'joint_plan_budget_active_pool_required')
    manifests, _ = measure_mixed_rendering_bundle(JOINT_PLAN_PROFILE)
    candidate, hosts, report = prepare_mixed_rendering_catalog(current, profile=JOINT_PLAN_PROFILE,
        profile_revision=JOINT_PLAN_TIMEOUT_PROFILE_REVISION, worker_image=worker_image,
        resource_manifests=manifests, source_pool_id=pools[0]['pool_id'],
        model_proxy_url=model_proxy_url)
    report['caller_permission_update_required'] = not any(
        JOINT_PLAN_PROFILE in row['profiles'] for row in current['callers'])
    return candidate, hosts, report


def prepare_joint_plan_upgrade_candidate(current, *, expected_binding_id, expected_binding_revision,
                                        worker_image, resource_manifests, runtime_revision=None, profile_revision='1',
                                        model_proxy_url='http://agent-model-proxy.agent-service.svc.cluster.local:8080/v1'):
    return prepare_mixed_rendering_upgrade_candidate(
        current, profile='video.joint-plan.v3', expected_binding_id=expected_binding_id,
        expected_binding_revision=expected_binding_revision, worker_image=worker_image,
        resource_manifests=resource_manifests, runtime_revision=runtime_revision,
        profile_revision=profile_revision, model_proxy_url=model_proxy_url)


def prepare_mixed_rendering_upgrade_candidate(current, *, profile, expected_binding_id,
        expected_binding_revision, worker_image, resource_manifests, runtime_revision=None, revision_vision=False,
        profile_revision='1',
        model_proxy_url='http://agent-model-proxy.agent-service.svc.cluster.local:8080/v1'):
    """Prepare a disabled replacement and retain the active binding's immutable records."""
    role_module = role(profile)
    require(profile_revision == '1'
        or (profile, profile_revision) in FILM_PREVIEW_PROFILES
        or (profile, profile_revision) == (JOINT_PLAN_PROFILE, JOINT_PLAN_TIMEOUT_PROFILE_REVISION),
        'mixed_rendering_profile_revision_invalid')
    previous = registry(current)
    selector = (expected_binding_id, expected_binding_revision)
    original = next((row for row in current['routes']
                     if (row['profile'], row['profile_revision']) == (profile, profile_revision)), None)
    require(original is not None and original['enabled']
            and (original['binding_id'], original['binding_revision']) == selector,
            'joint_plan_upgrade_active_binding_mismatch')
    old_binding = previous.binding(*selector)
    old_bundle = old_binding.bundle.revision
    if (profile, profile_revision) in FILM_PREVIEW_PROFILES:
        source_bundle_valid = (old_bundle == role_module.BUNDLE_REVISION
            and old_binding.tool_environment.name == FILM_PREVIEW_ENVIRONMENT_NAME)
    elif profile == 'video.resource-plan.v2':
        # The shared joint-input validator changes in the worker source. The
        # resource role continues to use its existing prompt and task contract.
        source_bundle_valid = old_bundle == role_module.BUNDLE_REVISION
    elif profile == 'video.joint-plan-technical.v1':
        source_bundle_valid = (old_bundle == role_module.BUNDLE_REVISION
            and old_binding.tool_environment.name in {
                SKILL_TOOLS_ENVIRONMENT_NAME, JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME})
    else:
        source_bundle_valid = old_bundle in role_module.HISTORICAL_BUNDLES and (
            old_bundle != role_module.BUNDLE_REVISION
            or revision_vision and old_binding.tool_environment.name == SKILL_TOOLS_ENVIRONMENT_NAME)
    require(source_bundle_valid,
        'joint_plan_upgrade_source_bundle_invalid')
    pools = [pool for pool in current['kubernetes_workers'] if pool['enabled']
             and (pool.get('binding_id'), pool.get('binding_revision')) == selector]
    require(len(pools) == 1, 'joint_plan_upgrade_active_pool_required')

    # The ordinary preparer refuses to replace routes. Scope its input to this
    # one candidate, retaining every immutable binding and other public record.
    staged = deepcopy(current)
    index = staged['routes'].index(original)
    staged['routes'].pop(index)
    candidate, hosts, report = prepare_mixed_rendering_catalog(
        staged, profile=profile, worker_image=worker_image, resource_manifests=resource_manifests,
        source_pool_id=pools[0]['pool_id'], runtime_revision=runtime_revision,
        revision_vision=revision_vision, profile_revision=profile_revision, model_proxy_url=model_proxy_url)
    replacement = candidate['routes'].pop()
    require(replacement['profile'] == profile and not replacement['enabled']
            and replacement['binding_revision'] != expected_binding_revision, 'joint_plan_upgrade_new_binding_required')
    candidate['routes'].insert(index, replacement)
    registry(candidate)
    caller_ready = any(profile in row['profiles'] for row in current['callers'])
    return candidate, hosts, dict(report, before_sha256=digest(current), after_sha256=digest(candidate),
        replaced_routes=[dict(index=index, before=deepcopy(original), after=deepcopy(replacement))],
        existing_routes_preserved=len(current['routes']) - 1,
        caller_permission_update_required=not caller_ready, old_pools_and_uids_preserved=True)
