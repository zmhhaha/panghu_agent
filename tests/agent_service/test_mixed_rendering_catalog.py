"""New schemas get new disabled combinations; former execution pins survive."""
from copy import deepcopy
import hashlib
import json

import pytest

from agent_service.build_image import ANIMATION_RUNTIME_BUNDLES
from agent_service.catalog import CATALOG_KEYS
from agent_service.contracts import ServiceError
from agent_service.deploy.acceptance_probe import candidate_config
from agent_service.deploy.animation_worker_host import project_animation_worker_host
from agent_service.deploy.mixed_rendering_catalog import (
    PROFILES, STAGED_PROFILES, SUITES, measure_mixed_rendering_bundle, prepare_joint_plan_budget_candidate,
    prepare_mixed_rendering_catalog, role,
)
from agent_service.deploy.video_catalog import registry
from agent_service.model_proxy import profile_model_call_limit
from agent_service.profiles import implementation
from agent_service.profiles import video_animation_film_module as previous_module
from agent_service.profiles import video_joint_plan as previous_planner
from agent_service.profiles import video_joint_plan_skills as previous_skills_planner
from agent_service.profiles.video_joint_plan_mixed import (
    PROFILE as JOINT_PLAN_PROFILE, JOINT_PLAN_TIMEOUT_PROFILE_REVISION, JOINT_PLAN_TIMEOUT_SECONDS,
)
from agent_service.registry import TaskContract, required_model_capabilities
from agent_service.skill_tools import (JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME,
    SKILL_TOOLS_ENVIRONMENT_NAME, skill_tools_environment_revision)
from test_animation_review_catalog import IMAGE, public_config


@pytest.mark.parametrize('profile', PROFILES)
def test_distinct_new_task_contract_and_disabled_binding_preserve_all_old_pins(profile):
    current = public_config()
    before = deepcopy(current)
    previous = registry(current)
    manifests, measurement = measure_mixed_rendering_bundle(profile)
    merged, hosts, preparation = prepare_mixed_rendering_catalog(current, profile=profile,
        worker_image=IMAGE, resource_manifests=manifests, source_pool_id='existing-pool')
    assert current == before and merged['callers'] == before['callers']
    for key in {*CATALOG_KEYS, 'kubernetes_workers'}:
        assert merged[key][:len(before[key])] == before[key]
    resolved = registry(merged)
    for binding in before['execution_bindings']:
        assert resolved.binding_policy(binding['id'], binding['revision']).pins() == previous.binding_policy(
            binding['id'], binding['revision']).pins()
    host, policy, binding = candidate_config(hosts[profile])
    assert not host.profile.enabled and not policy.enabled and binding.acceptance is None
    complete = dict(hosts[profile], execution_catalog={key: deepcopy(merged[key]) for key in CATALOG_KEYS})
    assert project_animation_worker_host(complete) == hosts[profile]
    assert preparation['combinations'][0]['acceptance_suite'] == SUITES[profile]
    assert preparation['model_requests'] == 0 and not preparation['acceptance_created']
    assert not measurement['container_measured'] and not preparation['uid_reserved']
    handler = implementation(profile)
    assert handler.output_schema.endswith('.v2') and handler.task_schema.endswith('.v2')
    pins = {revision: sha for revision, sha, _ in ANIMATION_RUNTIME_BUNDLES}
    assert pins[role(profile).BUNDLE_REVISION] == role(profile).BUNDLE_MANIFEST_SHA256
    assert profile_model_call_limit(profile, 128) == (16 if 'film-module' in profile else 8)
    assert profile_model_call_limit(profile, 3) == 3


@pytest.mark.parametrize('profile', STAGED_PROFILES)
def test_staged_planning_prepares_two_independently_admitted_roles(profile):
    current = public_config()
    manifests, _ = measure_mixed_rendering_bundle(profile)
    merged, hosts, report = prepare_mixed_rendering_catalog(current, profile=profile,
        worker_image=IMAGE, resource_manifests=manifests, source_pool_id='existing-pool')
    host = hosts[profile]
    assert project_animation_worker_host(host) == host
    assert host['profile']['enabled'] is False
    assert host['profile']['max_timeout_seconds'] == JOINT_PLAN_TIMEOUT_SECONDS
    assert merged['routes'][:-1] == current['routes']
    assert report['combinations'][0]['max_model_calls_per_attempt'] == (24 if 'creative' in profile else 8)
    environment = host['execution_catalog']['tool_environments'][0]
    if profile == 'video.joint-plan-technical.v1':
        assert environment['name'] == JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME


def test_legacy_technical_tool_binding_keeps_historical_tasks_only():
    from agent_service.profiles.video_joint_plan_staged_contract import MULTI_SHOT_INSTRUCTION_REVISION

    profile = 'video.joint-plan-technical.v1'
    manifests, _ = measure_mixed_rendering_bundle(profile)
    merged, _, _ = prepare_mixed_rendering_catalog(public_config(), profile=profile, worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool')
    task = dict(input_sha256='a' * 64, planning_input_sha256='b' * 64)
    current = dict(task, instruction_revision=MULTI_SHOT_INSTRUCTION_REVISION)
    registry(merged).profiles().policy(profile, '1').task_validator(current)

    environment = merged['tool_environments'][-1]
    environment['name'] = SKILL_TOOLS_ENVIRONMENT_NAME
    environment['revision'] = skill_tools_environment_revision(environment)
    merged['execution_bindings'][-1]['tool_environment'] = {
        key: environment[key] for key in ('name', 'revision')}
    validate = registry(merged).profiles().policy(profile, '1').task_validator
    validate(task)
    validate(dict(task, instruction_revision='joint-plan-staged-instructions-2'))
    with pytest.raises(ServiceError, match='technical_tool_environment_required'):
        validate(current)


def test_historical_bundles_and_actual_baseline_prompts_retain_exact_identities():
    assert previous_module.BUNDLE_REVISION == 'animation-film-module-v4'
    assert previous_module.BUNDLE_MANIFEST_SHA256 == '9fc299416f12a0a32f5e5eecfe375be3b013c8bcd420fe92146a00fbb937a380'
    assert previous_module.verified_bundle() and previous_planner.verified_bundle() and previous_skills_planner.verified_bundle()
    # These are the actual runtime060a baseline prompts, including its already
    # present communication-objective instruction. Older tests predate that line.
    for handler, expected in [
        (previous_planner.VideoJointPlanProfile, '5d8ae54b3b43ebcf0453005861ff6b7499a4e847c96a026d7c5a56afd48fb284'),
        (previous_skills_planner.VideoJointPlanSkillsProfile, 'e674c71a9475d501c0e8e86b93385bdab574424d4ec3238425e94f871b2e0ac7'),
    ]:
        assert hashlib.sha256(handler().build_prompt({'input_sha256': 'a' * 64}).encode()).hexdigest() == expected


def test_new_task_contract_cannot_reuse_an_old_output_schema_or_profile_revision():
    handler = implementation('video.animation-film-module.v2')
    fields = dict(name=handler.name, revision='1', task_schema=handler.task_schema,
        output_schema='video-animation-film-module-output.v1', required_tools=list(handler.required_tools),
        required_model_capabilities=list(required_model_capabilities(handler)), max_timeout_seconds=1200,
        **handler.limits.as_dict())
    with pytest.raises(ValueError): TaskContract.model_validate(fields)
    with pytest.raises(ValueError): implementation(handler.name, '5')
    for revision in ('2', '3', '4'):
        with pytest.raises(ValueError):
            TaskContract.model_validate(dict(fields, revision=revision, output_schema=handler.output_schema))


def test_extended_joint_plan_budget_adds_a_binding_without_changing_the_current_route():
    profile = JOINT_PLAN_PROFILE
    manifests, _ = measure_mixed_rendering_bundle(profile)
    live, _, _ = prepare_mixed_rendering_catalog(public_config(), profile=profile, worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool')
    binding = live['execution_bindings'][-1]
    selector = (binding['id'], binding['revision'])
    existing = registry(live).binding_policy(*selector)
    binding['acceptance'] = dict(suite=SUITES[profile], report_sha256='c' * 64,
        combination_sha256=existing.execution_binding.combination_sha256)
    live['routes'][-1]['enabled'] = True
    live['kubernetes_workers'][-1].update(enabled=True, uid_start=12000000, uid_count=65536)
    baseline = deepcopy(live)

    candidate, hosts, _ = prepare_joint_plan_budget_candidate(live, expected_binding_id=selector[0],
        expected_binding_revision=selector[1], worker_image=IMAGE)

    assert live == baseline
    assert candidate['routes'][:-1] == baseline['routes']
    assert candidate['kubernetes_workers'][:-1] == baseline['kubernetes_workers']
    resolved = registry(candidate)
    assert resolved.binding_policy(*selector).pins() == registry(live).binding_policy(*selector).pins()
    assert resolved.profiles().policy(profile, '1').max_timeout_seconds == 600
    _, policy, new_binding = candidate_config(hosts[profile])
    assert policy.revision == JOINT_PLAN_TIMEOUT_PROFILE_REVISION
    assert policy.max_timeout_seconds == JOINT_PLAN_TIMEOUT_SECONDS
    assert not policy.enabled and new_binding.revision != selector[1] and new_binding.acceptance is None


@pytest.mark.parametrize(('profile', 'profile_revision', 'archived'), [
    ('video.joint-plan.v3', '1', 'video-joint-plan-v3'),
    ('video.joint-plan.v3', '2', 'video-joint-plan-v8'),
    ('video.animation-film-module.v2', '1', 'animation-film-module-v6'),
    ('video.resource-plan.v2', '1', None),
])
def test_staging_upgrade_preserves_old_pins_and_pool(monkeypatch, profile, profile_revision, archived):
    from agent_service.deploy.mixed_rendering_catalog import (
        prepare_joint_plan_upgrade_candidate, prepare_mixed_rendering_upgrade_candidate,
    )
    from agent_service.deploy.video_catalog import VideoCatalogError

    module = role(profile)
    with monkeypatch.context() as patch:
        if archived is not None:
            verify = module.verified_bundle
            patch.setattr(module, 'BUNDLE_REVISION', archived)
            patch.setattr(module, 'BUNDLE_ROOT', module.BUNDLE_ROOT.parent / archived)
            patch.setattr(module, 'BUNDLE_MANIFEST_SHA256', module.HISTORICAL_BUNDLES[archived][1])
            patch.setattr(module, 'verified_bundle', lambda: verify(archived))
        manifests, _ = measure_mixed_rendering_bundle(profile)
        live, _, _ = prepare_mixed_rendering_catalog(public_config(), profile=profile, worker_image=IMAGE,
            resource_manifests=manifests, source_pool_id='existing-pool', profile_revision=profile_revision)
    route = live['routes'][-1]
    binding = live['execution_bindings'][-1]
    selector = (binding['id'], binding['revision'])
    policy = registry(live).binding_policy(*selector)
    binding['acceptance'] = dict(suite=SUITES[profile], report_sha256='c' * 64,
                                 combination_sha256=policy.execution_binding.combination_sha256)
    route['enabled'] = True
    pool = live['kubernetes_workers'][-1]
    pool.update(enabled=True, uid_start=12000000, uid_count=65536)
    before = deepcopy(live)
    new_image = IMAGE.split('@', 1)[0] + '@sha256:' + 'd' * 64
    args = dict(worker_image=new_image, resource_manifests=measure_mixed_rendering_bundle(profile)[0],
                profile_revision=profile_revision)
    with pytest.raises(VideoCatalogError, match='existing_catalog_identity_conflict'):
        prepare_mixed_rendering_catalog(live, profile=profile, source_pool_id=pool['pool_id'], **args)
    if profile == 'video.joint-plan.v3':
        stage = prepare_joint_plan_upgrade_candidate
    else:
        from functools import partial
        stage = partial(prepare_mixed_rendering_upgrade_candidate, profile=profile)
    with pytest.raises(VideoCatalogError, match='active_binding_mismatch'):
        stage(live, expected_binding_id=selector[0], expected_binding_revision='stale', **args)
    staged, hosts, report = stage(
        live, expected_binding_id=selector[0], expected_binding_revision=selector[1], **args)
    assert live == before and staged['callers'] == live['callers']
    for key in ('task_contracts', 'capability_bundles', 'tool_environments', 'execution_bindings', 'kubernetes_workers'):
        assert staged[key][:len(live[key])] == live[key]
    assert staged['routes'][:-1] == live['routes'][:-1]
    assert report['replaced_routes'] == [dict(index=len(live['routes']) - 1, before=route, after=staged['routes'][-1])]
    assert registry(staged).binding_policy(*selector).pins() == registry(live).binding_policy(*selector).pins()
    assert pool['enabled'] and not staged['kubernetes_workers'][-1]['enabled']
    assert staged['kubernetes_workers'][-1]['uid_start'] is None
    host, candidate_policy, candidate_binding = candidate_config(hosts[profile])
    assert not candidate_policy.enabled and candidate_binding.acceptance is None
    assert candidate_policy.execution_binding.bundle_revision == module.BUNDLE_REVISION
    assert candidate_policy.revision == profile_revision
    if profile_revision == JOINT_PLAN_TIMEOUT_PROFILE_REVISION:
        assert candidate_policy.max_timeout_seconds == JOINT_PLAN_TIMEOUT_SECONDS
    if profile == 'video.resource-plan.v2':
        assert staged['capability_bundles'] == live['capability_bundles']
        assert candidate_policy.image_digest == new_image.split('@', 1)[1]


def test_vision_upgrade_keeps_v7_prompt_bundle_and_previous_environment():
    from agent_service.deploy.mixed_rendering_catalog import prepare_mixed_rendering_upgrade_candidate
    from agent_service.profiles import implementation_for_binding
    from agent_service.skill_tools import FILM_REVISION_ENVIRONMENT_NAME

    profile = 'video.animation-film-module.v2'
    manifests, _ = measure_mixed_rendering_bundle(profile)
    live, _, _ = prepare_mixed_rendering_catalog(public_config(), profile=profile, worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool')
    route = live['routes'][-1]
    raw_binding = live['execution_bindings'][-1]
    selector = (raw_binding['id'], raw_binding['revision'])
    old_policy = registry(live).binding_policy(*selector)
    raw_binding['acceptance'] = dict(suite=SUITES[profile], report_sha256='c' * 64,
        combination_sha256=old_policy.execution_binding.combination_sha256)
    route['enabled'] = True
    live['kubernetes_workers'][-1].update(enabled=True, uid_start=12000000, uid_count=65536)
    baseline = deepcopy(live)
    staged, hosts, _ = prepare_mixed_rendering_upgrade_candidate(live, profile=profile,
        expected_binding_id=selector[0], expected_binding_revision=selector[1], worker_image=IMAGE,
        resource_manifests=manifests, revision_vision=True)
    _, candidate, binding = candidate_config(hosts[profile])
    assert live == baseline and not staged['routes'][-1]['enabled']
    assert candidate.execution_binding.bundle_revision == old_policy.execution_binding.bundle_revision
    assert candidate.execution_binding.tool_environment_name == FILM_REVISION_ENVIRONMENT_NAME
    assert 'vision' in binding.model_policy.capabilities
    assert registry(staged).binding_policy(*selector).pins() == registry(live).binding_policy(*selector).pins()
    task = {'input_sha256': '1' * 64}
    assert implementation_for_binding(candidate).build_prompt(task) == implementation_for_binding(old_policy).build_prompt(task)
    revision_task = dict(task, revision_evidence_sha256='2' * 64)
    assert candidate.task_validator(revision_task) is None
    from agent_service.contracts import ServiceError
    with pytest.raises(ServiceError):
        old_policy.task_validator(revision_task)
