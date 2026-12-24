"""Framing guidance is a frozen, opt-in first-author instruction."""
from copy import deepcopy

import pytest

from agent_service.contracts import canonical_bytes, digest
from video_workbench.film_author_autonomy import FIRST_AUTHOR_GUIDANCE, FRAMING_GUIDANCE, authorize_first_author, attach_first_author_framing
from video_workbench.film_appearance_context import STRUCTURED_GUIDANCE
from test_film_author_autonomy import core
from test_film_creation_workflow import OWNER, env, start_module
from test_film_creation_revision_input import revision_request, revise
from test_production_terminal_module_retry import env as retry_env, failed, retry, children
from video_workbench.production_terminal_module_retry import core as frozen_core

FLAG = 'VIDEO_WORKBENCH_FIRST_AUTHOR_FRAMING'


def authorize(request, **kwargs):
    boundary = {}
    result = authorize_first_author(request, framing_boundary=boundary, **kwargs)
    attach_first_author_framing(result, boundary)
    return result


def set_revision(env):
    config = env.creation.configuration
    config['profile_revision'] = '2'
    if hasattr(env, 'gateway'):
        env.gateway.profile_revision = '2'
    config['sha256'] = digest({k: v for k, v in config.items() if k != 'sha256'})
    if hasattr(env, 'facade'):
        env.facade.identity = config['sha256']


def enabled(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)


@pytest.mark.parametrize('value', [None, '', '0', 'true', 'yes', ' 1', '1 '])
def test_disabled_values_leave_original_author_input_byte_identical(monkeypatch, value):
    enabled(monkeypatch, value)
    result = authorize(core(), profile_revision='4')
    expected = core()
    expected['scene']['instruction'] += '\n\n' + FIRST_AUTHOR_GUIDANCE
    assert canonical_bytes(result) == canonical_bytes(expected)


@pytest.mark.parametrize('instruction', ['Maintain the spoken cue.', '无人物出镜，讲清对象变化。'])
def test_enabled_appends_one_line_without_replacing_constraints(monkeypatch, instruction):
    enabled(monkeypatch, '1')
    request = core()
    request['scene']['instruction'] = instruction
    baseline = deepcopy(request)
    result = authorize(request, profile_revision='4')
    assert result['scene']['instruction'] == instruction + '\n\n' + FIRST_AUTHOR_GUIDANCE + FRAMING_GUIDANCE
    assert '\n' not in FRAMING_GUIDANCE
    result['scene']['instruction'] = instruction
    assert result == baseline
    assert '配音词点' in FIRST_AUTHOR_GUIDANCE and '无人出镜' in FIRST_AUTHOR_GUIDANCE


@pytest.mark.parametrize('case', ['revision', 'drawing', 'base', 'canvas_revision', 'canvas_candidate'])
def test_nonfirst_author_requests_are_unchanged(monkeypatch, case):
    enabled(monkeypatch, '1')
    request, kwargs = core(), {}
    if case == 'revision':
        kwargs['revision_evidence'] = {'frames': []}
    elif case == 'drawing':
        kwargs['character_drawing'] = True
    elif case == 'base':
        request['base_module'] = {'source': 'draft'}
    else:
        request['constraints'][case] = {}
    before = canonical_bytes(request)
    assert canonical_bytes(authorize(request, profile_revision='4', **kwargs)) == before


def test_capacity_reserves_predecessor_guidance_before_adding_framing(monkeypatch):
    enabled(monkeypatch, '1')
    request = core()
    request['film_context'] = {'predecessor': {'id': 'prior'}}
    room = len(STRUCTURED_GUIDANCE) + 2
    request['scene']['instruction'] = 'x' * (16000 - room - 2 - len(FIRST_AUTHOR_GUIDANCE))
    boundary = {}
    result = authorize_first_author(request, profile_revision='4', framing_boundary=boundary)
    result['scene']['instruction'] += '\n\n' + STRUCTURED_GUIDANCE
    evidence = attach_first_author_framing(result, boundary)
    assert FIRST_AUTHOR_GUIDANCE in result['scene']['instruction']
    assert FRAMING_GUIDANCE not in result['scene']['instruction']
    assert result['scene']['instruction'].endswith(STRUCTURED_GUIDANCE)
    assert len(result['scene']['instruction']) == 16000
    assert evidence['reason'] == 'instruction_budget'


def test_frozen_input_reaches_agent_and_revision_is_isolated(env, monkeypatch):
    set_revision(env)
    poll = env.gateway.poll
    def poll_current(job_id):
        result = poll(job_id)
        result['pins']['profile_revision'] = '2'
        return result
    monkeypatch.setattr(env.gateway, 'poll', poll_current)
    enabled(monkeypatch, '1')
    op = start_module(env)
    frozen = env.creation.operation('module', op['id'])['document']['core_task']
    assert FRAMING_GUIDANCE in frozen['scene']['instruction']
    evidence = env.creation.operation('module', op['id'])['first_author_framing']
    assert evidence == dict(applied=True, reason='applied', guidance_sha256=digest(FRAMING_GUIDANCE))
    enabled(monkeypatch, '0')
    env.workflow.tick()
    first = env.workflow.get_module(OWNER, op['id'])
    assert first['status'] == 'completed'
    assert env.gateway.documents[op['id']]['scene']['instruction'] == frozen['scene']['instruction']
    enabled(monkeypatch, '1')
    revision = revise(env, revision_request(env, first))
    revised = env.creation.operation('module', revision['id'])['document']['core_task']
    assert FRAMING_GUIDANCE not in revised['scene']['instruction']


@pytest.mark.parametrize('initial,subsequent', [('0', '1'), ('1', '0')])
def test_terminal_retry_reuses_frozen_input_across_toggle(retry_env, monkeypatch, initial, subsequent):
    set_revision(retry_env)
    enabled(monkeypatch, initial)
    source, old, _ = failed(retry_env, monkeypatch)
    old_core = frozen_core(old['document'])
    assert (FRAMING_GUIDANCE in old_core['scene']['instruction']) == (initial == '1')
    enabled(monkeypatch, subsequent)
    retry(retry_env, source)
    retry_env.runs.tick()
    replacement = children(retry_env, 'film_module_operations')[-1]
    prepared = retry_env.creation.prepare_module(replacement['id'], retry_env.adapter)
    assert canonical_bytes(frozen_core(prepared['document'])) == canonical_bytes(old_core)





@pytest.mark.parametrize('revision', [None, '1', '3', '5'])
def test_other_worker_bindings_do_not_get_new_guidance(monkeypatch, revision):
    enabled(monkeypatch, '1')
    boundary = {}
    result = authorize_first_author(core(), profile_revision=revision, framing_boundary=boundary)
    assert attach_first_author_framing(result, boundary) == {}
    assert FRAMING_GUIDANCE not in result['scene']['instruction']


def test_capacity_decline_is_recorded_without_displacing_grant(monkeypatch):
    enabled(monkeypatch, '1')
    request = core()
    request['scene']['instruction'] = 'x' * (16000 - 2 - len(FIRST_AUTHOR_GUIDANCE))
    boundary = {}
    authorize_first_author(request, profile_revision='4', framing_boundary=boundary)
    evidence = attach_first_author_framing(request, boundary)
    assert evidence['applied'] is False and evidence['reason'] == 'instruction_budget'
    assert evidence['guidance_sha256'] == digest(FRAMING_GUIDANCE)
    assert request['scene']['instruction'].endswith(FIRST_AUTHOR_GUIDANCE)



def test_input_byte_budget_declines_new_text_and_preserves_existing_input(monkeypatch):
    from agent_service.animation_skills_contract import MAX_CATALOG_BYTES
    from agent_service.profiles.video_animation_film_module_mixed_contract import STRUCTURED_INPUT_MAX_BYTES
    enabled(monkeypatch, '1')
    request = core()
    request['padding'] = 'x' * (STRUCTURED_INPUT_MAX_BYTES - MAX_CATALOG_BYTES)
    boundary = {}
    authorize_first_author(request, profile_revision='4', framing_boundary=boundary)
    baseline = canonical_bytes(request)
    evidence = attach_first_author_framing(request, boundary)
    assert evidence['applied'] is False and evidence['reason'] == 'input_budget'
    assert canonical_bytes(request) == baseline



def test_real_character_study_does_not_receive_framing(monkeypatch):
    enabled(monkeypatch, '1')
    request = core()
    request['art_direction'] = {'assets': [{'kind': 'character'}]}
    result = authorize(request, profile_revision='4')
    assert FRAMING_GUIDANCE not in result['scene']['instruction']


def test_continuity_capacity_exact_fit_inserts_before_predecessor(monkeypatch):
    enabled(monkeypatch, '1')
    request = core()
    request['film_context'] = {'predecessor': {'id': 'prior'}}
    room = len(STRUCTURED_GUIDANCE) + 2
    request['scene']['instruction'] = 'x' * (16000 - room - 2 - len(FIRST_AUTHOR_GUIDANCE) - len(FRAMING_GUIDANCE))
    boundary = {}
    authorize_first_author(request, profile_revision='4', framing_boundary=boundary)
    prefix = request['scene']['instruction']
    request['scene']['instruction'] += '\n\n' + STRUCTURED_GUIDANCE
    assert attach_first_author_framing(request, boundary)['applied'] is True
    assert request['scene']['instruction'] == prefix + FRAMING_GUIDANCE + '\n\n' + STRUCTURED_GUIDANCE
    assert len(request['scene']['instruction']) == 16000


@pytest.mark.parametrize('extra,applied', [(0, True), (1, False)])
def test_input_byte_budget_exact_boundary(monkeypatch, extra, applied):
    from agent_service.animation_skills_contract import MAX_CATALOG_BYTES
    from agent_service.profiles import video_animation_film_module_mixed_contract as contract
    enabled(monkeypatch, '1')
    request = core()
    boundary = {}
    authorize_first_author(request, profile_revision='4', framing_boundary=boundary)
    candidate = deepcopy(request)
    candidate['scene']['instruction'] += FRAMING_GUIDANCE
    size = len(canonical_bytes(dict(schema=contract.INPUT_SCHEMA, **candidate, skill_catalog={})))
    monkeypatch.setattr(contract, 'STRUCTURED_INPUT_MAX_BYTES', size - 2 + MAX_CATALOG_BYTES - extra)
    baseline = canonical_bytes(request)
    evidence = attach_first_author_framing(request, boundary)
    assert evidence['applied'] is applied
    if not applied:
        assert evidence['reason'] == 'input_budget'
        assert canonical_bytes(request) == baseline
