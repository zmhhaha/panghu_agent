"""Trial and batch authorization without new workflow stages."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError
from video_workbench import production_shot_scope as scope
from video_workbench.production_run_store import ProductionRunStore
from test_production_film_runs import current_plan_fixture, env, finish_module
from test_production_runs import OWNER, children


class SuccessfulPreviews:
    available = True

    def select(self, run):
        return []

    def advance(self, runs, run, project):
        for i in run['shot_preview_indices']:
            item = run['items'][i]
            if item['module_version_id']:
                item['shot_preview'] = dict(status='completed', preview_media_ready=True,
                    selected_version_id=item['module_version_id'],
                    original_version_id=item['module_version_id'])
        return False

    def extend_queued_deadlines(self, db, run_id, elapsed):
        pass


def start_scoped(env, key='scoped-silent-run', *, previews=True, **extra):
    if previews:
        env.runs.shot_previews = SuccessfulPreviews()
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
    assert expanded['batches'][0]['state'] == 'continued'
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


def test_scope_advances_one_to_five_to_twelve_without_redispatched_modules(env):
    project = env.store.create_project(OWNER, dict(title='十二段范围', script='范围测试。',
        style='同一水杯', production_mode='motion'))
    for index in range(12):
        project = env.store.save_scene(OWNER, project['id'], dict(title=f'片段{index}',
            narration=f'第{index}段。', visual_description='随粒子运动观察密度变化',
            duration_seconds=4, format='html'))
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, project['id'])
        project['joint_plan'] = dict(version_id='adopted-plan-1', visual_style='连续水杯')
        for scene in project['scenes']:
            scene['leading_seconds'], scene['trailing_seconds'] = .25, .5
        db.execute('INSERT INTO joint_plan_heads VALUES (?, ?, ?, ?)',
            (OWNER, project['id'], 'adopted-plan-1', env.joint._binding(project)))
        env.store._save(db, project)
    env.project = current_plan_fixture(env.store, env.joint,
        env.store.project(OWNER, project['id']))
    run = start_scoped(env)
    assert run['production_scope']['authorized_indices'] == [0]
    env.runs.tick()
    first, = children(env, 'film_module_operations')
    assert first['request']['current_scene_index'] == 0
    finish_module(env, first['id'])
    env.runs.tick()
    stopped = env.runs.get(OWNER, run['id'])
    assert stopped['production_scope']['awaiting_decision'] is True
    stopped = env.runs.scope_action(OWNER, run['id'], dict(action='continue',
        expected_sha256=stopped['production_scope']['sha256'], through_index=5), 'scope-1-to-5')
    assert stopped['production_scope']['authorized_indices'] == [0, 1, 2, 3, 4]
    for index in range(1, 5):
        env.runs.tick()
        pending, = [row for row in children(env, 'film_module_operations')
            if row['status'] != 'completed']
        assert pending['request']['current_scene_index'] == index
        finish_module(env, pending['id'])
        env.runs.tick()
    stopped = env.runs.get(OWNER, run['id'])
    assert stopped['production_scope']['awaiting_decision'] is True
    assert len(children(env, 'film_module_operations')) == 5
    stopped = env.runs.scope_action(OWNER, run['id'], dict(action='continue',
        expected_sha256=stopped['production_scope']['sha256'], through_index=12), 'scope-5-to-12')
    assert stopped['production_scope']['authorized_indices'] == list(range(12))
    env.runs.tick()
    current, = [row for row in children(env, 'film_module_operations')
        if row['status'] != 'completed']
    assert current['request']['current_scene_index'] == 5
    assert sorted(row['request']['current_scene_index']
        for row in children(env, 'film_module_operations')) == [0, 1, 2, 3, 4, 5]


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
    waiting = env.runs.get(OWNER, run['id'])
    assert waiting['production_scope']['awaiting_decision']
    assert not children(env, 'film_render_operations')
    env.runs.scope_action(OWNER, run['id'], dict(action='adopt',
        expected_sha256=waiting['production_scope']['sha256']), 'scope-final-adopt')
    env.runs.tick()
    assert children(env, 'film_render_operations')


def test_missing_preview_cannot_be_adopted(env):
    run = start_scoped(env, previews=False)
    env.runs.tick()
    finish_module(env, children(env, 'film_module_operations')[0]['id'])
    env.runs.tick()
    scope = env.runs.get(OWNER, run['id'])['production_scope']
    assert scope['blockers'][0]['reason'] == 'shot_preview_missing'
    with pytest.raises(ServiceError, match='blockers_unresolved'):
        env.runs.scope_action(OWNER, run['id'], dict(action='adopt',
            expected_sha256=scope['sha256']), 'scope-no-preview')
    assert not children(env, 'film_render_operations')
    env.runs.shot_previews = SuccessfulPreviews()
    env.runs.scope_action(OWNER, run['id'], dict(action='retry_preview',
        expected_sha256=scope['sha256']), 'retry-preview-only')
    env.runs.tick()
    recovered = env.runs.get(OWNER, run['id'])
    assert recovered['production_scope']['awaiting_decision']
    assert not recovered['production_scope']['blockers']
    assert len(children(env, 'film_module_operations')) == 1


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

    def start_visual_planning(owner, operation, token, style, *, transaction):
        assert transaction.in_transaction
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


def test_replan_retires_only_after_success_and_keeps_failed_beat(env, monkeypatch):
    trial = start_scoped(env)
    with env.store.transaction() as db:
        run = env.runs._read(db, trial['id'], OWNER)
        run['status'] = 'running'
        run['shot_preview_indices'] = [0]
        run['items'][0]['shot_preview'] = dict(staged_review=dict(action='refine_plan',
            beats=[dict(beat_status='technique_infeasible', beat_id='beat-9')]))
        blockers = env.runs._scope_preview_blockers(run, [0])
        assert blockers[0]['reason'] == 'production_visual_replan_required'
        run['production_scope'] = scope.awaiting(run['production_scope'], blockers, now=12)
        env.runs._write(db, run)
        db.execute('INSERT INTO joint_plan_versions VALUES (?, ?, ?, ?, ?)',
            ('adopted-plan-1', OWNER, env.project['id'], 'source-operation',
                json.dumps({'operation_id': 'source-operation'})))
    monkeypatch.setattr(env.joint, '_op', lambda *args: {})
    monkeypatch.setattr(env.joint, '_visual_planning',
        lambda *args: {'token': 'a' * 64, 'style': 'watercolor'})
    calls = []
    def replan(owner, operation, token, style, *, transaction):
        env.store._project_delete_busy(transaction, env.project['id'])
        assert 'beat-9' in style and 'watercolor' in style
        calls.append(style)
        if len(calls) == 1:
            raise ServiceError('failed_fork', 409)
        return dict(id='new-visual-operation')
    monkeypatch.setattr(env.joint, 'start_visual_planning', replan)
    request = dict(action='replan_visuals', expected_sha256=scope.scope_sha256(run['production_scope']))
    with pytest.raises(ServiceError, match='failed_fork'):
        env.runs.scope_action(OWNER, run['id'], request, 'retry-replan')
    with env.store.transaction() as db:
        assert env.runs._read(db, run['id'], OWNER)['status'] == 'running'
    result = env.runs.scope_action(OWNER, run['id'], request, 'retry-replan')
    assert result['status'] == 'stale'
    assert result['production_scope']['decisions'][-1]['action'] == 'replan_visuals'


def test_batch_seam_recheck():
    from video_workbench.production_run_store import ProductionRunStore
    check = ProductionRunStore._batch_continuity
    scenes = [dict(project_scene_id='a',shot_continuity=[dict(shot_id='first',exit_state={'gaze':'left'})]),
              dict(project_scene_id='b',shot_continuity=[dict(shot_id='next',entry_state={'gaze':'right'})])]
    run = dict(frozen=dict(joint_plan=dict(scene_adaptation=dict(scenes=scenes))),
               items=[dict(scene_id='a',module_version_id='v1'),dict(scene_id='b')])
    assert check(run)[0]['status']=='pending'
    run['items'][1]['module_version_id']='v2'
    assert check(run)[0]['status']=='failed'
    scenes[1]['shot_continuity'][0]['entry_state']['gaze']='left'
    assert check(run)[0]['status']=='passed'


def test_authorized_layer_apply_reopens_one_preview_and_rejects_repeat(env,monkeypatch):
    from video_workbench.production_overlays import attach
    from video_workbench.production_shot_previews import ProductionShotPreviews
    from types import SimpleNamespace
    trial = start_scoped(env)
    env.runs.tick()
    module, = children(env,'film_module_operations')
    finish_module(env,module['id'])
    env.runs.tick()
    ProductionShotPreviews(env.store,None,None)
    with env.store.transaction() as db:
        run = env.runs._read(db,trial['id'],OWNER)
        item=run['items'][0]
        item['shot_preview']['preview_id']='original'
        env.runs._write(db,run)
        proof=dict(version_id=item['module_version_id'],snapshot_manifest=dict(shot_start_frame=12,shot_end_frame=48))
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
                   ('original',OWNER,run['id'],json.dumps(proof),None))
    env.runs.layer_store=SimpleNamespace(composition=lambda *args:dict(layers=[]))
    monkeypatch.setattr('video_workbench.production_compositor.render',lambda *args,**kwargs:b'overlay')
    req=dict(shot=dict(run_id=run['id'],scene_id=item['scene_id'],version_id=item['module_version_id'],
        input_sha256=item['module_sha256']),expected_sha256=scope.scope_sha256(run['production_scope']),
        start_frame=2,end_frame=12)
    updated=attach(env.runs,OWNER,trial['id'],req)
    assert not updated['production_scope']['awaiting_decision']
    assert updated['items'][0]['overlay']['start_frame']==14
    assert not updated['items'][0].get('shot_preview')
    with pytest.raises(ServiceError,match='production_shot_scope_changed'):
        attach(env.runs,OWNER,trial['id'],req)
