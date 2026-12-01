"""New schemas get new disabled combinations; former execution pins survive."""
from copy import deepcopy
import hashlib
import json

import pytest

from agent_service.build_image import ANIMATION_RUNTIME_BUNDLES
from agent_service.catalog import CATALOG_KEYS
from agent_service.deploy.acceptance_probe import candidate_config
from agent_service.deploy.animation_worker_host import project_animation_worker_host
from agent_service.deploy.mixed_rendering_catalog import (
    PROFILES, SUITES, measure_mixed_rendering_bundle, prepare_mixed_rendering_catalog, role,
)
from agent_service.deploy.video_catalog import registry
from agent_service.model_proxy import profile_model_call_limit
from agent_service.profiles import implementation
from agent_service.profiles import video_animation_film_module as previous_module
from agent_service.profiles import video_joint_plan as previous_planner
from agent_service.profiles import video_joint_plan_skills as previous_skills_planner
from agent_service.registry import TaskContract, required_model_capabilities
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
    with pytest.raises(ValueError): implementation(handler.name, '2')
