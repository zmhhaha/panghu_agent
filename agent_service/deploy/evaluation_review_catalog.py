"""Prepare disabled replacements of four original review runtime combinations.

No author, paused evaluator, credentials, model policy, task contract, tools or
existing acceptance is changed. Preparation performs no cluster/model I/O.
"""
from copy import deepcopy
import re

from agent_service.contracts import digest
from agent_service.deploy.evaluation_review_task import REVIEW_SKILLS
from agent_service.deploy.video_catalog import append_row, registry, require
from agent_service.profiles import implementation
from agent_service.registry import ExecutionBinding, ToolEnvironment, binding_fingerprint
from agent_service.worker_entry import HostConfig, PI_ADAPTER_REVISION, host_policy


def _environment_revision(profile, data):
    if profile == 'video.picture-learning-review.v1':
        from agent_service.picture_learning_tools import ENVIRONMENT_NAME, environment_revision
    elif profile == 'video.reference-learning-review.v1':
        from agent_service.reference_learning_tools import ENVIRONMENT_NAME, environment_revision
    else:
        from agent_service.input_tools import (
            READ_INPUTS_ENVIRONMENT_NAME as ENVIRONMENT_NAME,
            read_inputs_environment_revision as environment_revision)
    require(data['name'] == ENVIRONMENT_NAME, 'evaluation_review_source_environment_mismatch')
    return environment_revision(data)


def prepare_evaluation_review_catalog(current, *, worker_image, runtime_revision,
        model_proxy_url='http://agent-model-proxy.agent-service.svc.cluster.local:8080/v1'):
    """Return (disabled public catalog, hosts by profile, local preparation receipt).

Source selection uses the exact current route's binding ID AND revision. New
combinations inherit confinement and original review contracts, never acceptance.
The result is local candidate material; it is not a production cutover config.
"""
    before = deepcopy(current)
    existing = registry(current)
    require(type(worker_image) is str and re.fullmatch(
        r'[a-z0-9][a-z0-9._:/-]*:latest@sha256:[0-9a-f]{64}', worker_image),
        'evaluation_review_worker_latest_digest_required')
    require(type(runtime_revision) is str and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', runtime_revision),
        'evaluation_review_runtime_revision_required')
    merged, hosts, combinations = deepcopy(current), {}, []
    for profile in REVIEW_SKILLS:
        routes = [row for row in current['routes'] if row['profile'] == profile]
        require(len(routes) == 1 and routes[0]['profile_revision'] == '1',
            'evaluation_review_exact_source_route_required')
        original_route = routes[0]
        original = existing.binding(original_route['binding_id'], original_route['binding_revision'])
        require(original is not None and original.profile == profile and original.engine == 'pi'
            and original.adapter_revision == PI_ADAPTER_REVISION,
            'evaluation_review_source_pi_binding_required')
        pools = [row for row in current['kubernetes_workers']
            if (row['binding_id'], row['binding_revision']) == (original.id, original.revision)]
        require(len(pools) == 1 and pools[0]['engine'] == 'pi',
            'evaluation_review_exact_source_pool_required')
        source_pool = pools[0]
        contract = existing.contract(profile, '1')
        handler = implementation(profile)
        require(contract is not None and contract.task_schema == handler.task_schema
            and contract.output_schema == handler.output_schema
            and set(contract.required_tools) == set(handler.required_tools),
            'evaluation_review_original_contract_mismatch')
        bundle = existing.bundle(original.bundle.name, original.bundle.revision)
        source_environment = existing.environment(original.tool_environment.name,
            original.tool_environment.revision)
        require(bundle is not None and source_environment is not None
            and source_pool['image'].rsplit('@', 1)[-1] == source_environment.image_digest,
            'evaluation_review_source_environment_mismatch')
        environment_data = source_environment.model_dump(mode='json')
        environment_data.update(image_digest=worker_image.rsplit('@', 1)[1],
            runtime_revision=runtime_revision)
        environment_data['revision'] = _environment_revision(profile, environment_data)
        environment = ToolEnvironment.model_validate(environment_data)
        binding_data = original.model_dump(mode='json', exclude_none=True)
        binding_data.pop('acceptance', None)
        binding_data.update(tool_environment=dict(name=environment.name, revision=environment.revision))
        fingerprint = binding_fingerprint(contract, bundle, environment,
            ExecutionBinding.model_validate(binding_data))
        binding_data['revision'] = 'binding-' + fingerprint[:20]
        binding = ExecutionBinding.model_validate(binding_data)
        require(binding.revision != original.revision, 'evaluation_review_new_combination_required')
        route = dict(original_route, binding_revision=binding.revision, enabled=False)
        host_name = 'eval-' + profile.removeprefix('video.').replace('.', '-') + '-' + fingerprint[:20]
        require(len(host_name) <= 63, 'evaluation_review_pool_name_too_long')
        pool = dict(deepcopy(source_pool), pool_id=host_name, binding_revision=binding.revision,
            host_config_map=host_name, image=worker_image, enabled=False, uid_start=None)
        append_row(merged, 'tool_environments', environment.model_dump(mode='json'), ('name', 'revision'))
        append_row(merged, 'execution_bindings', binding.model_dump(mode='json', exclude_none=True), ('id', 'revision'))
        append_row(merged, 'kubernetes_workers', pool, ('pool_id',))
        merged['routes'][current['routes'].index(original_route)] = route
        selected = dict(task_contracts=[contract.model_dump(mode='json')],
            capability_bundles=[bundle.model_dump(mode='json')],
            tool_environments=[environment.model_dump(mode='json')],
            execution_bindings=[binding.model_dump(mode='json', exclude_none=True)], routes=[route])
        model = binding.model_policy
        host = HostConfig.model_validate(dict(schema_version=1, engine='pi',
            binding_id=binding.id, binding_revision=binding.revision,
            profile=dict(name=profile, revision='1', enabled=False,
                runtime_revision=runtime_revision, image_digest=environment.image_digest,
                max_timeout_seconds=contract.max_timeout_seconds),
            model=dict(model=model.model, provider=model.provider, api='openai-responses',
                proxy_base_url=model_proxy_url), execution_catalog=selected))
        require(host_policy(host).execution_binding.combination_sha256 == fingerprint,
            'evaluation_review_host_binding_mismatch')
        hosts[profile] = host.model_dump(mode='json', exclude_none=True)
        combinations.append(dict(profile=profile, skill_id=REVIEW_SKILLS[profile],
            binding_id=binding.id, binding_revision=binding.revision,
            combination_sha256=fingerprint, source_binding_revision=original.revision,
            source_pool_id=source_pool['pool_id'], worker_pool_id=host_name,
            worker_host_config_map=host_name, model_policy_sha256=digest(model.model_dump(mode='json')),
            route_enabled=False, pool_enabled=False, acceptance_created=False, uid_reserved=False))
    registry(merged)
    additive = {'tool_environments', 'execution_bindings', 'kubernetes_workers'}
    for section, value in before.items():
        if section == 'routes':
            require([row for row in merged[section] if row['profile'] not in REVIEW_SKILLS]
                == [row for row in value if row['profile'] not in REVIEW_SKILLS],
                'evaluation_review_unselected_route_changed')
        else:
            require(merged[section][:len(value)] == value if section in additive else merged[section] == value,
                'evaluation_review_existing_catalog_changed')
    require(current == before, 'evaluation_review_current_catalog_mutated')
    return merged, hosts, dict(schema='evaluation-review-runtime-preparation.v1',
        before_sha256=digest(before), after_sha256=digest(merged), combinations=combinations,
        nonselected_routes_preserved=True, original_contracts_preserved=True,
        original_model_policies_preserved=True, original_tools_preserved=True,
        candidate_only=True, acceptance_created=False, uid_reserved=False,
        model_requests=0, agent_tasks=0, deployment_performed=False)
