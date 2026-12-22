"""Freeze art direction for new runs; historical author requests stay unchanged."""
from copy import deepcopy

from video_workbench.production_run_store import CHARACTER_AUTHOR_GUIDANCE, ProductionRunStore
from test_production_film_runs import env, begin, OWNER


def run_fixture():
    return dict(film={'scenes': [{}]}, film_sha256='a' * 64,
        items=[{'scene_id': 'scene-1'}], module_targets=[{}],
        film_creation_configuration={'configuration_sha256': 'b' * 64},
        art_lock={'modules': {'actor': {'interface': {'online_character': 'canvas-author.v1'}}}},
        production_scope={'mode': 'trial'})


def test_new_run_freezes_actual_prose_when_reusing_confirmed_plan(env):
    result = begin(env)
    with env.store.transaction() as db:
        run = env.runs._read(db, result['id'], OWNER)
    assert run['character_author_guidance'] == CHARACTER_AUTHOR_GUIDANCE
    assert len(CHARACTER_AUTHOR_GUIDANCE) < 300


def test_new_character_shot_uses_frozen_prose_and_old_shot_replays_unchanged():
    old = run_fixture()
    original = ProductionRunStore._film_module_request(old, 0, 1)
    assert original['require_online_character'] is True
    assert original['instruction'] == ''
    new = deepcopy(old)
    new['character_author_guidance'] = '冻结的作者引导文字'
    request = ProductionRunStore._film_module_request(new, 0, 1)
    assert request['instruction'] == new['character_author_guidance']
    request['instruction'] = ''
    assert request == original
    assert ProductionRunStore._film_module_request(old, 0, 1) == original


def test_available_character_assets_do_not_trigger_guidance():
    run = run_fixture()
    run['character_author_guidance'] = CHARACTER_AUTHOR_GUIDANCE
    run['production_scope']['mode'] = 'batch'
    request = ProductionRunStore._film_module_request(run, 0, 1)
    assert not request.get('require_online_character')
    assert CHARACTER_AUTHOR_GUIDANCE not in request['instruction']


def test_explicit_no_character_shot_gets_no_guidance():
    run = run_fixture()
    run.update(character_author_guidance=CHARACTER_AUTHOR_GUIDANCE, visual_cast='none')
    assert CHARACTER_AUTHOR_GUIDANCE not in ProductionRunStore._film_module_request(run, 0, 1)['instruction']


def test_direction_without_performing_actor_gets_no_guidance(monkeypatch):
    from video_workbench import film_direction
    monkeypatch.setattr(film_direction, 'direction_for', lambda run, index: {})
    run = run_fixture()
    run.update(character_author_guidance=CHARACTER_AUTHOR_GUIDANCE, visual_cast='auto',
               direction={'scenes': [{'actor': None}]})
    request = ProductionRunStore._film_module_request(run, 0, 1)
    assert 'no independent performing character' in request['instruction']
    assert CHARACTER_AUTHOR_GUIDANCE not in request['instruction']
