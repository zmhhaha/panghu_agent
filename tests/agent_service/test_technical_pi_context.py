"""Check the exact Pi model definition shared by admission and production."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_service.contracts import ProfilePolicy
from agent_service.runtime.adapter import PiRuntime, RuntimeExecutionError
from agent_service.runtime.profiles import ExecutionProfile
from agent_service.worker_entry import build_pi_runtime_settings


def settings(name='video.joint-plan-technical.v1', revision='1', **overrides):
    policy = ProfilePolicy(name, revision, 'pi', 'runtime-v1', 'sha256:' + 'b' * 64,
                           max_timeout_seconds=1800)
    options = dict(provider='task-model', model='llm-trusted', model_api='openai-responses',
                   model_max_tokens=65536, model_base_url='http://proxy.invalid',
                   model_env={'AGENT_MODEL_API_KEY': 'fixture'}, fixture_mode=True,
                   skill_paths=(Path('skill'),), skill_hashes=('a' * 64,),
                   skill_bundle_revision='1', runtime_revision='runtime-v1')
    return build_pi_runtime_settings(policy, **{**options, **overrides})


def definition(config):
    runtime = PiRuntime(config, profile=Mock(spec=ExecutionProfile))
    runtime._check_settings()
    return runtime._custom_model_definition()


def test_technical_window_preserves_output_after_large_skill_reads():
    model = definition(settings())
    assert model == {'id': 'llm-trusted', 'maxTokens': 65536, 'contextWindow': 272000}
    # Pi 0.99.2 reserves 4096 tokens when clamping. Replay both observed
    # pre-write context estimates, then allow the full write and receipt.
    for estimate, previous, actual in [(106047, 17857, 22110), (106096, 17808, 21298)]:
        assert 128000 - estimate - 4096 == previous < actual
        assert model['contextWindow'] - estimate - 4096 >= model['maxTokens']
        assert model['contextWindow'] - 126013 - actual - 4096 >= model['maxTokens']


@pytest.mark.parametrize('override', [
    {'name': 'video.joint-plan-creative.v1'}, {'name': 'video.joint-plan-technical.v2'},
    {'name': 'video.animation-film-module.v2'}, {'provider': 'other'},
    {'model': 'other'}, {'model_api': 'openai-completions'}, {'model_max_tokens': 8192},
])
def test_unrelated_profiles_and_routes_keep_native_default(override):
    assert 'contextWindow' not in definition(settings(**override))


@pytest.mark.parametrize('invalid', [True, '272000', 69631, 272001, 272000.0])
def test_untrusted_or_inconsistent_capacity_fails_closed(invalid):
    with pytest.raises(RuntimeExecutionError, match='context window'):
        definition(replace(settings(), model_context_window=invalid))


@pytest.mark.parametrize('limit', [8192, 65536])
def test_current_film_author_preserves_context_and_original_budget(limit):
    model = definition(settings('video.animation-film-module.v2', revision='4', model_max_tokens=limit))
    assert model == {'id': 'llm-trusted', 'maxTokens': limit, 'contextWindow': 272000}
    assert model['contextWindow'] - 116660 - 4096 >= model['maxTokens']


@pytest.mark.parametrize('override', [
    {'revision': '1'}, {'revision': '2'}, {'revision': '3'}, {'revision': '5'},
    {'name': 'video.animation-review.v2'}, {'provider': 'other'}, {'model': 'other'},
    {'model_api': 'openai-completions'}, {'model_max_tokens': 16384},
])
def test_other_film_roles_and_routes_keep_native_default(override):
    options = dict(name='video.animation-film-module.v2', revision='4', model_max_tokens=8192)
    assert 'contextWindow' not in definition(settings(**{**options, **override}))
