"""Prepare an opt-in, disabled art worker using measured Pi input tools.

The selected source pool supplies only runtime settings. No existing caller
gains privileges and no earlier acceptance is imported.
"""
from copy import deepcopy
import json
import re

from agent_service.contracts import digest
from agent_service.deploy.animation_review_catalog import _model, _pool
from agent_service.deploy.video_catalog import append_row, registry, require
from agent_service.input_tools import (READ_INPUTS_ENVIRONMENT_NAME, read_inputs_environment_revision,
                                       verified_read_inputs_extension)
from agent_service.profiles import video_art_studio as studio
from agent_service.registry import (CapabilityBundle, ExecutionBinding, TaskContract, ToolEnvironment,
                                    binding_fingerprint, required_model_capabilities)
from agent_service.worker_entry import HostConfig, PI_ADAPTER_REVISION, host_policy

CALLER = 'video-art-studio'


def measure_art_studio_bundle():
    files = studio.verified_bundle()
    verified_read_inputs_extension()
    manifest = json.loads((studio.BUNDLE_ROOT / 'manifest.json').read_bytes())
    return {studio.BUNDLE_REVISION: manifest}, dict(schema='art-studio-local-measurement.v1',
        manifest_sha256=studio.BUNDLE_MANIFEST_SHA256, bundle_revision=studio.BUNDLE_REVISION,
        local_files=[dict(row, bytes=len(files[row['path']].encode())) for row in manifest['local_files']],
        local_files_verified=True, container_measured=False, model_requests=0, routes_changed=False)


def prepare_art_studio_catalog(current, *, worker_image, source_pool_id, resource_manifests,
        model_policy=None, runtime_revision=None,
        model_proxy_url='http://agent-model-proxy.agent-service.svc.cluster.local:8080/v1'):
    existing = registry(current)
    manifests, receipt = measure_art_studio_bundle()
    require(resource_manifests == manifests, 'art_studio_manifest_changed')
    require(type(worker_image) is str and re.fullmatch(
        r'[a-z0-9][a-z0-9._:/-]*:latest@sha256:[0-9a-f]{64}', worker_image),
        'art_studio_worker_latest_digest_required')
    pool, original = _pool(current, existing, source_pool_id)
    env = existing.environment(original.tool_environment.name, original.tool_environment.revision)
    model = _model(original.model_policy if model_policy is None else model_policy,
                   {'text', 'vision', 'tool_calls'}, 'art_studio_vision_required')
    role = studio.VideoArtStudioProfile(studio.PROFILE_REVISION)
    caller = dict(tenant='internal', caller=CALLER, token_ref=CALLER, profiles=[role.name])
    require(not any(r != caller and (r['token_ref'] == CALLER or role.name in r['profiles'])
                    for r in current['callers']), 'art_studio_dedicated_caller_required')
    contract = TaskContract.model_validate(dict(name=role.name, revision=studio.PROFILE_REVISION,
        task_schema=role.task_schema, output_schema=role.output_schema, required_tools=role.required_tools,
        required_model_capabilities=required_model_capabilities(role),
        max_timeout_seconds=studio.TASK_TIMEOUT_SECONDS, **role.limits.as_dict()))
    bundle = CapabilityBundle.model_validate(dict(name=CALLER, revision=studio.BUNDLE_REVISION,
        source='original-local-' + studio.BUNDLE_REVISION, license='MIT', required_tools=role.required_tools,
        resources=[dict(name='manifest.json', sha256=studio.BUNDLE_MANIFEST_SHA256),
                   *[dict(name=r['path'],sha256=r['sha256']) for r in receipt['local_files']]]))
    tools = dict(name=READ_INPUTS_ENVIRONMENT_NAME, tools=role.required_tools, capabilities=[role.output_schema],
                 image_digest=worker_image.rsplit('@',1)[1], runtime_revision=runtime_revision or env.runtime_revision)
    environment = ToolEnvironment.model_validate(dict(tools, revision=read_inputs_environment_revision(tools)))
    data = dict(id=CALLER + '-pi', revision='candidate', profile=role.name, profile_revision=contract.revision,
        engine='pi', adapter_revision=PI_ADAPTER_REVISION, model_policy=model,
        bundle=dict(name=bundle.name,revision=bundle.revision),
        tool_environment=dict(name=environment.name,revision=environment.revision))
    fingerprint = binding_fingerprint(contract,bundle,environment,ExecutionBinding.model_validate(data))
    binding = ExecutionBinding.model_validate(dict(data, revision='binding-' + fingerprint[:20]))
    name = binding.id + '-' + fingerprint[:20]
    route = dict(profile=role.name, profile_revision=contract.revision, binding_id=binding.id,
                 binding_revision=binding.revision, enabled=False)
    merged = deepcopy(current)
    selected = dict(routes=[route])
    for section, value, keys in (
            ('task_contracts', contract, ('name','revision')),
            ('capability_bundles', bundle, ('name','revision')),
            ('tool_environments', environment, ('name','revision')),
            ('execution_bindings', binding, ('id','revision'))):
        row = value.model_dump(mode='json',exclude_none=True)
        append_row(merged,section,row,keys)
        selected[section] = [row]
    append_row(merged,'routes',route,('profile','profile_revision'))
    append_row(merged,'callers',caller,('tenant','caller'))
    append_row(merged,'kubernetes_workers',dict(pool, pool_id=name, host_config_map=name,
        binding_id=binding.id, binding_revision=binding.revision, image=worker_image,
        enabled=False, uid_start=None),('pool_id',))
    host = HostConfig.model_validate(dict(schema_version=1,engine='pi',binding_id=binding.id,
        binding_revision=binding.revision, profile=dict(name=role.name,revision=contract.revision,
            runtime_revision=environment.runtime_revision, image_digest=environment.image_digest,
            enabled=False,max_timeout_seconds=contract.max_timeout_seconds),
        model=dict(model=model.model,provider=model.provider,api=model.api_mode,proxy_base_url=model_proxy_url),
        execution_catalog=selected))
    policy = host_policy(host).execution_binding
    require(policy.combination_sha256 == fingerprint
            and policy == registry(merged).binding_policy(binding.id,binding.revision).execution_binding,
            'art_studio_worker_binding_mismatch')
    return merged, {role.name: host.model_dump(mode='json',exclude_none=True)}, dict(
        schema='art-studio-catalog-preparation.v1', before_sha256=digest(current), after_sha256=digest(merged),
        required_caller_token_ref=CALLER, route_enabled=False, pool_enabled=False, acceptance_created=False,
        uid_reserved=False, secrets_created=False, model_requests=0, modes=sorted(studio.MODES),
        combinations=[dict(**route, worker_host_config_map=name, worker_pool_id=name,
            required_model_capabilities=sorted(contract.required_model_capabilities),
            combination_sha256=fingerprint, acceptance_suite='video.art-studio-contract.v1')])
