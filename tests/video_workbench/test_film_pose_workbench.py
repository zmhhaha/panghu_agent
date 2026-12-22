from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from test_art_library import SERIES, repository
from test_character_art_handoff import canvas_creation, package as character_package
from test_production_film_runs import current_plan_fixture, env
from test_production_runs import OWNER, children
from video_workbench.canvas_continuity import bind_calls
from video_workbench.film_pose_library import ASSET
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.production_shot_sampling import shot_sampling


@pytest.fixture
def new_issued(env, tmp_path):
    repo = repository(tmp_path)
    manifest, files = character_package()
    lock = repo.lock(SERIES, repo.publish(manifest, files)['commit'])
    creation = canvas_creation(env, repo)
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        project['series_id'] = SERIES
        env.store._save(db, project)
    project = current_plan_fixture(env.store, env.joint, project, engines=('canvas',))
    env.runs.start(OWNER, project['id'], dict(expected_revision=project['revision'],
        joint_plan_version_id='adopted-plan-1', audio_mode='silent', production_scope={'mode': 'trial'},
        art_lock=lock), 'pose-archived-character')
    env.runs.tick()
    op = creation.prepare_module(children(env, 'film_module_operations')[0]['id'], env.adapter)
    return env, op, lock


@pytest.fixture
def issued(new_issued):
    # Simulate the previously issued format as a complete frozen input and
    # persisted operation; never let the new-task path choose the old policy.
    from video_workbench.film_pose_library import freeze_asset
    env, current, lock = new_issued
    op = deepcopy(current)
    op['document']['constraints'].pop('observed_character_calls_required', None)
    op['pose_asset_source'] = freeze_asset()
    op['document']['assets'][ASSET] = sha256(op['pose_asset_source'].encode()).hexdigest()
    op['input_sha256'] = digest(op['document'])
    with env.store.transaction() as db:
        env.creation._write(db, op)
    return env, op, lock


def test_archived_character_task_custodies_exact_asset_for_assembly(issued):
    env, op, _ = issued
    core = op['document']
    assert core['constraints']['online_characters']['required'] is True
    assert sha256(op['pose_asset_source'].encode()).hexdigest() == core['assets'][ASSET]
    with env.store.transaction() as db:
        assets = env.creation._assets_for_operations(db, OWNER, [op['id']])
    assert assets[ASSET] == op['pose_asset_source'].encode()
    for source in (None, op['pose_asset_source'] + '\n// changed'):
        bad = deepcopy(op)
        bad['pose_asset_source'] = source
        with env.store.transaction() as db:
            env.creation._write(db, bad)
            with pytest.raises(ServiceError, match='film_pose_evidence_invalid'):
                env.creation._assets_for_operations(db, OWNER, [op['id']])


def test_new_character_task_does_not_supply_pose_library(new_issued):
    env, op, _ = new_issued
    assert op['document']['constraints']['online_characters']['required'] is True
    assert op['document']['constraints']['observed_character_calls_required'] is True
    assert ASSET not in op['document']['assets']
    assert 'pose_asset_source' not in op
    with env.store.transaction() as db:
        assert ASSET not in env.creation._assets_for_operations(db, OWNER, [op['id']])


def test_new_character_receipt_requires_authentic_nonempty_draws(new_issued):
    _, op, lock = new_issued
    core = op['document']
    sources = core['constraints']['online_characters']['sources']
    module = {'assets': list(sources)}
    package = dict(input_sha256=op['input_sha256'], input_document=core, result=dict(module=module))
    receipt = dict(schema='canvas-character-calls.v1', input_sha256=op['input_sha256'],
        module_sha256=digest(module), calls=[dict(path=path, source_sha256=sha256(source.encode()).hexdigest(),
            frames=[0, 3]) for path, source in sources.items()])
    run, item = dict(art_lock_sha256=digest(lock)), dict(module_version_id='v1')
    bind_calls(run, item, package, receipt)
    assert item['character_calls']['status'] == 'verified'
    for bad in (None, dict(receipt, calls=[]),
                dict(receipt, calls=[dict(receipt['calls'][0], frames=[])]),
                dict(receipt, calls=[dict(receipt['calls'][0], source_sha256='f'*64)])):
        with pytest.raises(ServiceError, match='character_calls_changed'):
            bind_calls(run, item, package, bad)


def receipt_for(op):
    core = op['document']
    scene = core['film_context']['film']['scenes'][core['film_context']['current_scene_index']]
    start, end = round(scene['start_seconds'] * 24), round(scene['end_seconds'] * 24)
    module = {'assets': [ASSET]}
    receipt = dict(schema='canvas-character-calls.v1', job_id='job', input_sha256=op['input_sha256'],
        module_sha256=digest(module), output_sha256='a'*64, calls=[], pose_report=dict(
            schema='video.film-pose-report.v1', frames=end-start, errors=[], risks=[], events=[],
            output_sha256='a'*64, module_sha256=digest(module), asset_sha256=core['assets'][ASSET],
            fps=24, start_frame=start, end_frame=end))
    return dict(input_sha256=op['input_sha256'], input_document=core, result={'module': module}), receipt


def test_admission_rejects_missing_changed_or_failing_reports(issued):
    _, op, lock = issued
    package, receipt = receipt_for(op)
    run = {'art_lock_sha256': digest(lock)}
    item = {'module_version_id': 'v1'}
    bind_calls(run, item, package, receipt)
    assert item['character_calls']['sha256'] == digest(receipt)
    for field in ('asset_sha256', 'module_sha256', 'output_sha256'):
        bad = deepcopy(receipt)
        bad['pose_report'][field] = 'f'*64
        with pytest.raises(ServiceError, match='film_pose_evidence_invalid'):
            bind_calls(run, item, package, bad)
    for field, value in [('frames', 1), ('start_frame', 999), ('fps', 25),
                         ('errors', [dict(frame=0, code='contact_lost')])]:
        bad = deepcopy(receipt)
        bad['pose_report'][field] = value
        with pytest.raises(ServiceError, match='film_pose_evidence_invalid'):
            bind_calls(run, item, package, bad)
    for bad in (None, dict(receipt, pose_report=None), dict(receipt, input_sha256='f'*64)):
        with pytest.raises(ServiceError):
            bind_calls(run, item, package, bad)


def test_preview_reservation_does_not_reuse_old_revision_receipt(issued):
    env, op, lock = issued
    package, receipt = receipt_for(op)
    item = dict(scene_id='scene', module_version_id='v1')
    run = dict(id='run-pose', owner=OWNER, project_id=env.project['id'], items=[item],
        art_lock_sha256=digest(lock), film=dict(scenes=[dict(narration='', visual_intent='turn book')]),
        film_sha256='c'*64, frozen=dict(scenes=[{}]))
    bind_calls(run, item, package, receipt)
    previews = ProductionShotPreviews(env.store, None, None)
    first = previews.reserve(run, 0, 'v1')
    assert first['pose_binding']['report'] == receipt['pose_report']
    assert '无故换手' in first['visual_relation'] and 'turn book' in first['visual_relation']
    next_preview = previews.reserve(run, 0, 'v2', baseline=first['id'])
    assert 'pose_binding' not in next_preview
    item['character_calls']['receipt']['pose_report']['frames'] += 1
    with pytest.raises(ServiceError, match='character_calls_changed'):
        previews.reserve(run, 0, 'v1', retry=True)


def test_snapshot_reads_host_receipt_and_rechecks_frozen_binding(issued, monkeypatch):
    from video_workbench import production_shot_previews as previews_module
    env, op, _ = issued
    package, receipt = receipt_for(op)
    creation = env.creation
    monkeypatch.setattr(previews_module, 'admit_render_cuts', lambda *args: None)
    monkeypatch.setattr(previews_module, 'assemble_film_shot_preview', lambda **kwargs: kwargs)
    monkeypatch.setattr(creation, '_version', lambda *args: ({'operation_id': op['id']}, package))
    monkeypatch.setattr(creation, '_recordings', lambda *args: [])
    monkeypatch.setattr(creation, '_read', lambda *args: dict(op, job_id='job'))
    calls = []
    client = SimpleNamespace(character_views=lambda job: calls.append(job) or deepcopy(receipt))
    worker = ProductionShotPreviews(env.store, SimpleNamespace(creation=creation,
        gateway=SimpleNamespace(client=client)), None)
    row = dict(owner=OWNER, project_id=env.project['id'], run_id='run', original_film_sha256='f'*64,
        versions=['v1'], version_id='v1', index=0, project_revision=1, release={})
    run = dict(film={}, module_targets=[{}])
    assembled = worker._snapshot(row, run, {})
    assert calls == ['job'] and assembled['assets'][ASSET] == op['pose_asset_source'].encode()
    assert row['pose_binding']['report'] == receipt['pose_report']
    row['pose_character_receipt']['pose_report']['frames'] += 1
    with pytest.raises(ServiceError, match='character_calls_changed'):
        worker._snapshot(row, run, {})
    row.pop('pose_binding')
    receipt['job_id'] = 'other-job'
    with pytest.raises(ServiceError, match='character_calls_changed'):
        worker._snapshot(row, run, {})


def test_book_and_pen_windows_preserve_original_findings_and_fill_missing_evidence():
    # 275-frame exported clip includes an incoming transition, global F100-F109.
    manifest = dict(frame_window=dict(start_frame=100, end_frame=375), shot_start_frame=104,
        shot_end_frame=375, incoming_transition=dict(end_frame=110))
    report = dict(risks=[dict(frame=n, code='joint_jump_other_arm') for n in range(8, 28)],
        events=[dict(frame=55, code='contact_before_page'), dict(frame=56, code='contact_release_page'),
            dict(frame=57, code='contact_after_page'), dict(frame=185, code='contact_before_pen'),
            dict(frame=186, code='contact_attach_pen'), dict(frame=187, code='contact_after_pen')])
    row = dict(snapshot_manifest=manifest, pose_binding=dict(report=report), diagnostics={})
    first = shot_sampling(row)
    assert len(first['frame_indices']) == 24
    windows = {w['code']: w for w in first['pose_windows'] if w['kind'] == 'events'}
    assert windows['contact_release_page']['frames'] == [59, 60, 61]
    assert windows['contact_attach_pen']['frames'] == [189, 190, 191]
    assert set(windows['contact_release_page']['frames'] + windows['contact_attach_pen']['frames']) <= set(first['frame_indices'])
    prior = dict(review_sampling=first, review_progress=dict(clip=dict(
        frames=[dict(frame_id='page', time_seconds=61/24)],
        issues=[dict(frame_ids=['page'], problem='page contact lost')])) )
    second = shot_sampling(row, prior)
    assert len(second['frame_indices']) == 24
    assert 61 in second['frame_indices'] and second['pinned'] == [61]
    assert set(windows['contact_release_page']['frames'] + windows['contact_attach_pen']['frames']) <= set(second['frame_indices'])
    assert len(set(second['frame_indices']) - set(first['frame_indices'])) > 0
    assert all(0 <= n < 275 for n in second['frame_indices'])


def test_transition_occlusion_excludes_unobservable_action_and_converts_clip_clock():
    row = dict(snapshot_manifest=dict(frame_window=dict(start_frame=100, end_frame=375),
        shot_start_frame=104, shot_end_frame=375, incoming_transition=dict(end_frame=110)),
        pose_binding=dict(report=dict(risks=[], events=[dict(frame=5, code='hidden'),
            dict(frame=6, code='reveal'), dict(frame=270, code='last')])))
    sampling = shot_sampling(row)
    windows = {w['code']: w for w in sampling['pose_windows']}
    assert 'hidden' not in windows
    assert windows['reveal']['frames'] == [10, 11]
    assert windows['last']['frames'] == [273, 274]


def test_cropped_clip_excludes_unobservable_cues_and_clamps_neighbors():
    row = dict(snapshot_manifest=dict(frame_window=dict(start_frame=120, end_frame=160),
        shot_start_frame=104, shot_end_frame=200, incoming_transition=dict(end_frame=110)),
        pose_binding=dict(report=dict(risks=[], events=[dict(frame=15, code='contact_attach_before'),
            dict(frame=16, code='contact_attach_start'), dict(frame=55, code='contact_release_end'),
            dict(frame=56, code='contact_release_after')])))
    windows = {w['code']: w for w in shot_sampling(row)['pose_windows']}
    assert set(windows) == {'contact_attach_start', 'contact_release_end'}
    assert windows['contact_attach_start']['frames'] == [0, 1]
    assert windows['contact_release_end']['frames'] == [38, 39]


def test_legacy_and_no_character_do_not_require_a_pose_report():
    run = {'art_lock_sha256': 'a'*64}
    item = {'module_version_id': 'v'}
    legacy = dict(input_sha256='i', input_document=dict(constraints=dict(
        online_characters=dict(required=True))), result=dict(module={}))
    bind_calls(run, item, legacy, None)
    assert item['character_calls']['status'] == 'unknown'
    bind_calls(run, item, dict(input_sha256='i', input_document={'constraints': {}}), None)
    assert item['character_calls']['status'] == 'not_referenced'


def test_full_film_goal_requests_observed_handoff_without_claiming_continuous_playback():
    from video_workbench.production_refinement_driver import ProductionRefinementDriver
    driver = ProductionRefinementDriver.__new__(ProductionRefinementDriver)
    context = dict(film=dict(understanding_goal='翻本后取笔'), pose_character_shots=[
        dict(index=1, start_seconds=4, end_seconds=15.5)])
    goal = driver._timeline_goal(context)
    assert '未指定时' not in goal  # A pre-policy review retains its original sampling intent.
    assert '第2镜 4.000–15.500秒' in goal
    assert '持物手和道具归属' in goal and '接触或放手' in goal
    assert '证据不足' in goal and '不能声称连续播放' in goal
    del context['pose_character_shots']
    assert '人物姿态镜头' not in driver._timeline_goal(context)


def test_visual_motion_review_without_pose_report_scopes_character_and_revision(env):
    from video_workbench.character_motion_review import VISUAL_MOTION_REVIEW
    from video_workbench.production_refinement_driver import ProductionRefinementDriver
    receipt = dict(schema='canvas-character-calls.v1', calls=[dict(path='actor', frames=[0, 5])])
    calls = dict(status='verified', module_version_id='v1', receipt=receipt, sha256=digest(receipt))
    item = dict(scene_id='scene', module_version_id='v1', character_calls=calls)
    run = dict(id='visual-motion', owner=OWNER, project_id=env.project['id'], items=[item],
        film=dict(scenes=[dict(narration='', visual_intent='turn book')]), film_sha256='c'*64,
        frozen=dict(scenes=[{}]))
    captured = {}
    def freeze(*args, **kwargs):
        captured.update(kwargs)
        return kwargs
    previews = ProductionShotPreviews(env.store, None, SimpleNamespace(freeze=freeze))
    row = previews.reserve(run, 0, 'v1')
    assert row['actor_motion_review'] == VISUAL_MOTION_REVIEW and 'pose_binding' not in row
    previews._freeze_review(row, {}, None)
    assert VISUAL_MOTION_REVIEW in captured['visual_relation']
    assert 'actor_motion_review' not in previews.reserve(run, 0, 'v2', baseline=row['id'])
    run['id'] = 'empty-shot'
    run['visual_cast'] = 'none'
    assert 'actor_motion_review' not in previews.reserve(run, 0, 'v1')
    driver = ProductionRefinementDriver.__new__(ProductionRefinementDriver)
    context = dict(film=dict(understanding_goal='翻本后取笔'), actor_motion_review=VISUAL_MOTION_REVIEW,
        performance_character_shots=[dict(index=1, start_seconds=4, end_seconds=15.5)])
    goal = driver._timeline_goal(context)
    assert VISUAL_MOTION_REVIEW in goal and '第2镜 4.000–15.500秒' in goal
    assert '混剪中的空镜不做人体专项' in goal and '不能声称连续播放' in goal
    context['verification_findings'] = [dict(issue_id='one', problem='握笔接触丢失')]
    revision = driver._timeline_goal(context)
    assert all(word in revision for word in ('仅复核', '握笔接触丢失', '关节连接', '接触碰撞', '遮挡层次', '证据不足'))


def test_reportless_motion_sampling_prioritizes_uncovered_windows_within_budget():
    row = dict(actor_motion_review='visual guidance',
        snapshot_manifest=dict(frame_window=dict(start_frame=100, end_frame=375),
            shot_start_frame=104, shot_end_frame=375, incoming_transition=dict(end_frame=110)),
        directed_cuts=[.6], diagnostics=dict(motion_peak_frames=[25, 55, 85, 115, 145, 175, 205, 235]))
    first = shot_sampling(row)
    assert len(first['frame_indices']) == 24
    assert first['uncovered_motion_windows']
    prior = dict(review_sampling=first, review_progress=dict(clip=dict(
        frames=[dict(frame_id='issue', time_seconds=55/24)],
        issues=[dict(frame_ids=['issue'], problem='contact')])) )
    second = shot_sampling(row, prior)
    assert len(second['frame_indices']) == 24 and 55 in second['frame_indices']
    assert any(set(window['frames']) <= set(second['frame_indices'])
               for window in first['uncovered_motion_windows'])
    assert all(min(window['frames']) >= 10 for window in second['visual_motion_windows'])


def test_legacy_pose_terminal_retry_reconstructs_exact_task(env, tmp_path, monkeypatch):
    import time
    from uuid import uuid4
    from agent_service.profiles import video_animation_film_module_mixed as mixed
    from video_workbench.production_terminal_module_retry import core, guard_child, native_evidence
    from test_production_terminal_module_retry import job_for, retry
    from test_production_module_preparation_resume import journal
    from test_production_film_runs import audio_phase
    from video_workbench.film_pose_library import freeze_asset

    repo = repository(tmp_path)
    manifest, files = character_package()
    lock = repo.lock(SERIES, repo.publish(manifest, files)['commit'])
    creation = canvas_creation(env, repo)
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        project['series_id'] = SERIES
        env.store._save(db, project)
    project = current_plan_fixture(env.store, env.joint, project, engines=('canvas',))
    env.runs.start(OWNER, project['id'], dict(expected_revision=project['revision'],
        joint_plan_version_id='adopted-plan-1', art_lock=lock,
        production_scope={'mode': 'automatic'}), 'legacy-pose-retry')
    audio_phase(env, seconds=(1, 2))
    old = creation.prepare_module(children(env, 'film_module_operations')[0]['id'], env.adapter)
    old['document']['constraints'].pop('observed_character_calls_required', None)
    old['pose_asset_source'] = freeze_asset()
    old['document']['assets'][ASSET] = sha256(old['pose_asset_source'].encode()).hexdigest()
    # Reconstruct the pre-staging instruction used by the historical release.
    text = old['document']['scene']['instruction']
    prefix = text.split('\nFirst-shot character trial. ')[0] + '\nFirst-shot character trial. '
    call = 'draw(ctx, frame, options)' if old['document']['constraints']['online_characters'].get('authored') else 'drawCharacter'
    old['document']['scene']['instruction'] = prefix + (
        'Select Canvas and draw every locked Canvas character in the active scene. '
        f'Call {call} in renderAt with the shot pose. Preview frames showing the characters before submission. '
        'Use only character and built-in preview assets. Stage the whole composition before animating. '
        'Define a readable silhouette for each shot, with separate blocking for locomotion, interactions and '
        'reaction close-ups when needed. Compose the set around reachable marks. Keep the actor model and the '
        'object contact across cuts. Inspect the anticipation, contact and release in context.')
    catalog = old['document']['skill_catalog']
    catalog['task_sha256'] = digest({k: v for k, v in old['document'].items() if k not in ('schema', 'skill_catalog')})
    catalog['sha256'] = digest({k: v for k, v in catalog.items() if k != 'sha256'})
    old['input_sha256'] = digest(old['document'])
    old.update(status='failed', error='agent_failed', stop_proven=True, submit_attempted=True,
        job_id=str(uuid4()), finished_at=time.time())
    with env.store.transaction() as db:
        env.creation._write(db, old)
    env.runs.tick()
    run, = children(env, 'production_runs')
    source = journal(env, run['id'])
    assert source['status'] == 'failed'
    job = job_for(old, profile=mixed.PROFILE, bundle_name=mixed.PROFILE.replace('.', '-'),
                  bundle_revision=mixed.BUNDLE_REVISION)
    monkeypatch.setattr(env.facade, 'module_retry_failure_evidence',
        lambda owner, operation_id: native_evidence(old, job, {'items': []}), raising=False)
    retry(env, source)
    retained = journal(env, source['id'])
    changed = deepcopy(core(old['document']))
    changed['scene']['instruction'] += ' altered'
    with env.store.transaction() as db:
        with pytest.raises(ServiceError, match='terminal_module_retry_unverified'):
            guard_child(db, OWNER, source['project_id'], old['scene_id'], old['request'],
                retained['module_retries'][-1]['replacement_intent_key'], task=changed)
    env.runs.tick()
    replacement = children(env, 'film_module_operations')[-1]
    prepared = env.creation.prepare_module(replacement['id'], env.adapter)
    assert core(prepared['document']) == core(old['document'])
    assert prepared['pose_asset_source'] == old['pose_asset_source']
