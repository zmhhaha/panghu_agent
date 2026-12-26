"""The Pi preview host does not serve the renderer's optional font collection."""
from copy import deepcopy
from hashlib import sha256

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import production_terminal_module_retry as retry
from test_production_film_runs import OWNER, env, children, begin, audio_phase
from test_production_terminal_module_retry import failed, retry as retry_operation


FONT = 'assets/NotoSansCJK-Regular.ttc'
RAW = b'ttcf-test-collection'
SHA = sha256(RAW).hexdigest()
SCRIPT = 'assets/film_composition.mjs'


def _font_asset(env, monkeypatch):
    resolve = env.creation._assets_for_operations
    monkeypatch.setattr(env.creation, '_assets_for_operations',
        lambda *args: {**resolve(*args), FONT: RAW})


def test_new_module_hides_only_optional_font_and_keeps_render_assets(env, monkeypatch):
    _font_asset(env, monkeypatch)
    before = deepcopy(env.creation.configuration)
    begin(env)
    audio_phase(env)
    child, = children(env, 'film_module_operations')
    assert FONT not in child['document']['core_task']['assets']
    prepared = env.creation.prepare_module(child['id'], env.adapter)
    assert FONT not in prepared['document']['assets']
    assert env.creation.configuration == before
    with env.store.transaction() as db:
        assert env.creation._assets_for_operations(db, OWNER, [child['id']])[FONT] == RAW


def test_terminal_retry_filters_font_but_retains_frozen_job_and_other_assets(env, monkeypatch):
    _font_asset(env, monkeypatch)
    with monkeypatch.context() as old:
        old.setattr(retry, 'preview_authoring_task', lambda task: task)
        run, original, _ = failed(env, monkeypatch)
    assert original['document']['assets'][FONT] == SHA
    assert env.runs.module_retry_preflight(OWNER, run['id'])['eligible']
    retry_operation(env, run)
    env.runs.tick()
    replacement = children(env, 'film_module_operations')[-1]
    assert replacement['id'] != original['id'] and replacement['request'] == original['request']
    prepared = env.creation.prepare_module(replacement['id'], env.adapter)
    before, after = retry.core(original['document']), retry.core(prepared['document'])
    assert after == retry.preview_authoring_task(before) and FONT not in after['assets']
    assert prepared['document']['skill_catalog']['task_sha256'] == digest(after)
    assert env.creation.operation('module', original['id']) == original


@pytest.mark.parametrize('reference', ('base_module', 'predecessor'))
def test_cannot_remove_font_used_by_a_frozen_reference(reference):
    task = dict(assets={FONT: SHA, SCRIPT: digest('lib')}, constraints={})
    module = dict(assets=[FONT])
    if reference == 'base_module':
        task['base_module'] = module
    else:
        task['film_context'] = dict(predecessor=dict(module=module))
    assert retry.preview_authoring_task(task) is task
    with pytest.raises(ServiceError):
        retry._check_retry_core(dict(task, assets={SCRIPT: digest('lib')}), 'p', digest(task),
                                original_assets=task['assets'])


def test_font_filter_does_not_allow_other_changes_or_mutate_parent():
    character = 'assets/art/project-cast-p/yiming/character.mjs'
    raw = b'export function draw(){}'
    task = dict(scene=dict(instruction='unchanged'), constraints=dict(allowed_engines=['canvas']), art_direction={},
                assets={FONT: SHA, SCRIPT: digest('lib'), 'assets/other.ttc': digest('other'),
                        character: sha256(raw).hexdigest()})
    before = deepcopy(task)
    candidate = retry.preview_authoring_task(retry.inherited_preview_sources(task, 'p', {character: raw}))
    assert task == before and set(candidate['assets']) == set(task['assets']) - {FONT}
    retry._check_retry_core(candidate, 'p', digest(task), original_assets=task['assets'])
    for change in (dict(scene={}), dict(assets={}), dict(assets={**candidate['assets'], SCRIPT: digest('changed')}),
                   dict(assets={**candidate['assets'], FONT: digest('wrong')})):
        with pytest.raises(ServiceError):
            retry._check_retry_core(dict(candidate, **change), 'p', digest(task), original_assets=task['assets'])
