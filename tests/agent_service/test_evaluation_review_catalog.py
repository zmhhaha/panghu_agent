"""Offline preparation of visual and editorial reviews never grants readiness."""
from copy import deepcopy

import pytest

from agent_service.contracts import digest
from agent_service.deploy.evaluation_review_catalog import prepare_evaluation_review_catalog
from agent_service.deploy.evaluation_review_task import REVIEW_SKILLS
from agent_service.deploy.video_catalog import VideoCatalogError, registry
from agent_service.worker_entry import HostConfig, host_policy
from test_animation_review_catalog import prepare as prepare_formal
from test_animation_skill_method_catalog import prepare as prepare_effect
from test_joint_plan_editorial import prepare_editorial
from test_picture_learning_catalog import prepare as prepare_picture
from test_reference_learning_catalog import prepare as prepare_video
from test_picture_review_v2_catalog import prepare as prepare_paused


IMAGE = 'registry.internal/evaluation-pi:latest@sha256:' + 'd' * 64
RUNTIME = 'evaluation-skill-runtime-synthetic-v1'


def source():
    config, _, _ = prepare_formal(include_input_review=True)
    for prepare in (prepare_effect, prepare_picture, prepare_video, prepare_paused, prepare_editorial):
        config, _, _ = prepare(config)
    return config


def prepare(current=None, **changes):
    return prepare_evaluation_review_catalog(source() if current is None else current,
        **dict(dict(worker_image=IMAGE, runtime_revision=RUNTIME), **changes))


def test_only_review_routes_replaced_and_all_previous_author_paused_and_acceptance_bytes_preserved():
    current = source()
    # Existing readiness belongs only to its original combination, even when
    # synthetic acceptance is present in this offline preservation fixture.
    from agent_service.registry import binding_fingerprint
    resolved = registry(current)
    for route in current['routes']:
        if route['profile'] in REVIEW_SKILLS:
            row = next(row for row in current['execution_bindings'] if
                (row['id'], row['revision']) == (route['binding_id'], route['binding_revision']))
            binding = resolved.binding(row['id'], row['revision'])
            row['acceptance'] = dict(combination_sha256=binding_fingerprint(
                resolved.contract(route['profile'], '1'),
                resolved.bundle(binding.bundle.name, binding.bundle.revision),
                resolved.environment(binding.tool_environment.name, binding.tool_environment.revision), binding),
                suite=route['profile'].rsplit('.v', 1)[0] + '-contract.v' + route['profile'].rsplit('.v', 1)[1],
                report_sha256='e' * 64)
    before = deepcopy(current)
    candidate, hosts, summary = prepare(current)
    assert current == before
    assert set(hosts) == set(REVIEW_SKILLS)
    assert candidate['task_contracts'] == before['task_contracts']
    assert candidate['capability_bundles'] == before['capability_bundles']
    assert candidate['callers'] == before['callers']
    for section in ('execution_bindings', 'tool_environments', 'kubernetes_workers'):
        assert candidate[section][:len(before[section])] == before[section]
    assert [row for row in candidate['routes'] if row['profile'] not in REVIEW_SKILLS] == [
        row for row in before['routes'] if row['profile'] not in REVIEW_SKILLS]
    assert next(row for row in candidate['routes'] if row['profile'] == 'video.picture-learning-review.v2')['enabled'] is False
    new_registry, old_registry = registry(candidate), registry(before)
    for profile, host_value in hosts.items():
        host = HostConfig.model_validate(host_value)
        binding = new_registry.binding(host.binding_id, host.binding_revision)
        original_route = next(row for row in before['routes'] if row['profile'] == profile)
        original = old_registry.binding(original_route['binding_id'], original_route['binding_revision'])
        assert binding.acceptance is None and not host.profile.enabled
        assert binding.model_policy == original.model_policy
        env = new_registry.environment(binding.tool_environment.name, binding.tool_environment.revision)
        original_env = old_registry.environment(original.tool_environment.name, original.tool_environment.revision)
        assert env.tools == original_env.tools and env.capabilities == original_env.capabilities
        assert env.image_digest == IMAGE.split('@')[1] and env.runtime_revision == RUNTIME
        pool = next(row for row in candidate['kubernetes_workers'] if row['binding_id'] == binding.id
            and row['binding_revision'] == binding.revision)
        assert pool['enabled'] is False and pool['uid_start'] is None
        assert len(pool['pool_id']) <= 63
        assert host_policy(host).execution_binding.combination_sha256 == next(row for row in summary['combinations']
            if row['profile'] == profile)['combination_sha256']
    assert summary['model_requests'] == summary['agent_tasks'] == 0
    assert summary['acceptance_created'] is summary['deployment_performed'] is summary['uid_reserved'] is False
    assert summary['before_sha256'] == digest(before)


def test_exact_pool_revision_selected_and_preparation_is_deterministic():
    current = source()
    # Same binding ID across historical revisions is normal. Produce an earlier
    # candidate then use it as the source, retaining the old original pool too.
    earlier, _, _ = prepare(current)
    later, _, summary = prepare(earlier, runtime_revision=RUNTIME + '-next')
    for combination in summary['combinations']:
        route = next(row for row in earlier['routes'] if row['profile'] == combination['profile'])
        assert combination['source_binding_revision'] == route['binding_revision']
        assert combination['source_pool_id'].startswith('eval-')
    assert prepare(current) == prepare(current)
    assert len(later['kubernetes_workers']) == len(current['kubernetes_workers']) + 2 * len(REVIEW_SKILLS)


@pytest.mark.parametrize('changes,code', [
    ({'worker_image': 'registry.internal/eval:v1@sha256:' + 'a' * 64}, 'latest_digest'),
    ({'worker_image': 'registry.internal/eval:latest'}, 'latest_digest'),
    ({'runtime_revision': ''}, 'runtime_revision'),
    ({'runtime_revision': 'bad revision'}, 'runtime_revision'),
])
def test_invalid_candidate_identity_rejected(changes, code):
    with pytest.raises(VideoCatalogError, match=code):
        prepare(**changes)


def test_missing_or_ambiguous_exact_source_pool_fails():
    current = source()
    route = next(row for row in current['routes'] if row['profile'] == next(iter(REVIEW_SKILLS)))
    pool = next(row for row in current['kubernetes_workers'] if
        (row['binding_id'], row['binding_revision']) == (route['binding_id'], route['binding_revision']))
    current['kubernetes_workers'].remove(pool)
    with pytest.raises(VideoCatalogError, match='exact_source_pool'):
        prepare(current)
