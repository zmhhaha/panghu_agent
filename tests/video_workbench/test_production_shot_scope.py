"""Trial and batch authorization without new workflow stages."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError
from video_workbench import production_shot_scope as scope
from video_workbench.production_run_store import ProductionRunStore
from test_production_film_runs import env, finish_module
from test_production_runs import OWNER, children


def start_scoped(env, key='scoped-silent-run', **extra):
    project = env.store.project(OWNER, env.project['id'])
    return env.runs.start(OWNER, project['id'], dict(
        expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1',
        audio_mode='silent', production_scope={'mode': 'trial'}, **extra), key)


def test_scope_initial_expand_and_public_digest():
    value = scope.initial({'mode': 'trial'}, 4)
    assert value['authorized_indices'] == [0]
    assert value['batches'][0]['indices'] == [0]
    assert not scope.complete(value, 4)
    public = scope.public(value)
    assert public['sha256'] == scope.scope_sha256(value)
    assert 'sha256' not in value
    expanded, indices = scope.expand(scope.awaiting(value, [], now=11), 4, count=2, now=12)
    assert indices == [1, 2]
    assert expanded['authorized_indices'] == [0, 1, 2]
    assert expanded['batches'][0]['state'] == 'accepted'
    assert expanded['batches'][1]['state'] == 'serving'
    with pytest.raises(ServiceError, match='production_shot_scope_count_exceeds_remaining'):
        scope.expand(expanded, 4, count=2, now=13)
    with pytest.raises(ServiceError, match='production_shot_scope_continuation_range_required'):
        scope.expand(value, 4, now=13)


def test_scope_awaiting_adopt_and_pause_are_separate_decisions():
    value = scope.initial({'mode': 'trial'}, 3)
    served = scope.awaiting(value, [], now=10)
    assert served['awaiting_decision'] is True
    adopted = scope.adopt(served, [dict(scene_id='scene-0', module_version_id='module-0',
        module_sha256='a' * 64, module_package_sha256='b' * 64)], now=11)
    assert adopted['adopted']['scene-0']['module_version_id'] == 'module-0'
    assert adopted['awaiting_decision'] is True
    decision = dict(id='decision-1', action='adopt', idempotency_key='adopt-key-1',
        request_sha256='c' * 64, owner='owner', at=11,
        before_sha256=scope.scope_sha256(value), authorized_indices=[0], adopted=['scene-0'])
    recorded = scope.append_decision(adopted, decision)
    assert recorded['decisions'][0]['action'] == 'adopt'
    assert recorded['decisions'][0]['adopted'] == ['scene-0']


def test_first_shot_trial_stops_without_dispatching_the_second_shot(env):
    run = start_scoped(env)
    assert run['production_scope']['authorized_indices'] == [0]
    assert run['production_scope']['awaiting_decision'] is False
    env.runs.tick()
    module, = children(env, 'film_module_operations')
    assert module['request']['current_scene_index'] == 0
    finish_module(env, module['id'])
    env.runs.tick()
    stopped = env.runs.get(OWNER, run['id'])
    assert stopped['production_scope']['awaiting_decision'] is True
    assert stopped['production_scope']['blockers'] == []
    assert len(children(env, 'film_module_operations')) == 1
    assert not children(env, 'film_render_operations')

    restarted = ProductionRunStore(env.store, env.joint, env.motion, env.production,
        film_creation=env.facade)
    restarted.tick()
    assert restarted.get(OWNER, run['id'])['production_scope']['awaiting_decision'] is True
    assert len(children(env, 'film_module_operations')) == 1
    assert not children(env, 'film_render_operations')


def test_batch_choice_preview_lists_segments_and_resource_cost(env):
    run = start_scoped(env)
    options = {row['value']: row for row in run['production_scope_options']}
    assert set(options) == {'count:1', 'through:2', 'all'}
    assert options['count:1']['segments'] == [2]
    assert options['count:1']['module_count'] == 1
    assert options['count:1']['estimated_frames'] == 192
    assert options['count:1']['resource_jobs'] == 0
    fake = dict(run, resource_plan=dict(nodes=[
        dict(id='audio-second', producer='verified-recording', dependencies=[]),
        dict(id='sun-second', producer='manim', placement=dict(scene_id=run['items'][1]['scene_id']),
            local_timing=dict(frame_count=48), dependencies=['audio-second'])]))
    fake_options = {row['value']: row
        for row in ProductionRunStore._scope_batch_options(fake)}
    assert fake_options['count:1']['resource_jobs'] == 1
    assert fake_options['count:1']['resource_frames'] == 48
    assert fake_options['count:1']['resource_ids'] == ['sun-second']
    assert fake_options['count:1']['dependencies'] == ['audio-second']


def test_continue_adds_only_the_requested_batch_and_does_not_adopt(env):
    run = start_scoped(env)
    env.runs.tick()
    module, = children(env, 'film_module_operations')
    finish_module(env, module['id'])
    env.runs.tick()
    stopped = env.runs.get(OWNER, run['id'])
    before = stopped['production_scope']['sha256']
    request = dict(action='continue', expected_sha256=before, count=1)
    continued = env.runs.scope_action(OWNER, run['id'], request, 'scope-continue-1')
    assert continued['production_scope']['authorized_indices'] == [0, 1]
    assert continued['production_scope']['adopted'] == {}
    assert env.runs.scope_action(OWNER, run['id'], request, 'scope-continue-1') == continued
    assert env.runs.get(OWNER, run['id'])['production_scope']['decisions'][-1]['action'] == 'continue'
    env.runs.tick()
    second = children(env, 'film_module_operations')[-1]
    assert second['request']['current_scene_index'] == 1
    assert len(children(env, 'film_module_operations')) == 2


def test_adopt_and_continue_records_two_scoped_decisions_and_finishes_chapter(env):
    run = start_scoped(env)
    env.runs.tick()
    module, = children(env, 'film_module_operations')
    finish_module(env, module['id'])
    env.runs.tick()
    stopped = env.runs.get(OWNER, run['id'])
    request = dict(action='adopt_and_continue', expected_sha256=stopped['production_scope']['sha256'],
        through_index=2)
    result = env.runs.scope_action(OWNER, run['id'], request, 'scope-adopt-continue-1')
    decision = result['production_scope']['decisions'][-1]
    assert decision['action'] == 'adopt_and_continue'
    assert decision['adopted'] == [stopped['items'][0]['scene_id']]
    assert result['production_scope']['adopted'][stopped['items'][0]['scene_id']]['module_version_id'] == \
        stopped['items'][0]['module_version_id']
    assert result['production_scope']['authorized_indices'] == [0, 1]
    env.runs.tick()
    second = children(env, 'film_module_operations')[-1]
    assert second['request']['current_scene_index'] == 1
    finish_module(env, second['id'])
    env.runs.tick()
    assert children(env, 'film_render_operations')


def test_pause_survives_restart_and_resume_restores_the_same_scope(env):
    run = start_scoped(env)
    paused = env.runs.scope_action(OWNER, run['id'], dict(action='pause',
        expected_sha256=run['production_scope']['sha256']), 'scope-pause-1')
    assert paused['production_scope']['paused'] is True
    env.runs.tick()
    assert not children(env, 'film_module_operations')
    restarted = ProductionRunStore(env.store, env.joint, env.motion, env.production,
        film_creation=env.facade)
    restarted.tick()
    assert restarted.get(OWNER, run['id'])['production_scope']['paused'] is True
    assert not children(env, 'film_module_operations')
    resumed = restarted.scope_action(OWNER, run['id'], dict(action='resume',
        expected_sha256=restarted.get(OWNER, run['id'])['production_scope']['sha256']), 'scope-resume-1')
    assert resumed['production_scope']['paused'] is False
    restarted.tick()
    assert len(children(env, 'film_module_operations')) == 1


def test_scoped_trial_requires_confirmed_audio_for_narration(env):
    project = env.store.project(OWNER, env.project['id'])
    with pytest.raises(ServiceError, match='production_run_scope_requires_confirmed_audio'):
        env.runs.start(OWNER, project['id'], dict(
            expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1',
            production_scope={'mode': 'trial'}), 'scope-needs-audio')
    assert not children(env, 'production_runs')
    assert not children(env, 'audio_operations')


def test_style_change_fails_cleanly_when_no_linked_planning_source_exists(env):
    run = start_scoped(env)
    with pytest.raises(ServiceError, match='production_shot_scope_style_change_unavailable'):
        env.runs.scope_action(OWNER, run['id'], dict(action='change_style',
            expected_sha256=run['production_scope']['sha256'], style='手绘水彩'), 'scope-style-change')
    unchanged = env.runs.get(OWNER, run['id'])
    assert unchanged['production_scope']['paused'] is False
    assert unchanged['production_scope']['decisions'] == []


def test_style_change_delegates_to_stage_four_and_pauses_the_old_trial(env, monkeypatch):
    run = start_scoped(env)
    with env.store.transaction() as db:
        db.execute('INSERT INTO joint_plan_versions VALUES (?, ?, ?, ?, ?)',
            ('adopted-plan-1', OWNER, env.project['id'], 'source-operation',
                json.dumps({'operation_id': 'source-operation'})))
    calls = {}
    monkeypatch.setattr(env.joint, '_op', lambda db, operation, owner: {'id': operation})
    monkeypatch.setattr(env.joint, '_visual_planning',
        lambda db, project, operation, binding, head: {'token': 'a' * 64})

    def start_visual_planning(owner, operation, token, style):
        calls.update(owner=owner, operation=operation, token=token, style=style)
        return {'id': 'new-visual-operation', 'status': 'running'}

    monkeypatch.setattr(env.joint, 'start_visual_planning', start_visual_planning)
    result = env.runs.scope_action(OWNER, run['id'], dict(action='change_style',
        expected_sha256=run['production_scope']['sha256'], style=' 手绘水彩 '), 'scope-style-success')
    assert calls == dict(owner=OWNER, operation='source-operation', token='a' * 64, style='手绘水彩')
    assert result['production_scope']['paused'] is True
    decision = result['production_scope']['decisions'][-1]
    assert decision['action'] == 'change_style'
    assert decision['style'] == '手绘水彩'
    assert decision['style_change_operation_id'] == 'new-visual-operation'
