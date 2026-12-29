from copy import deepcopy
from hashlib import sha256
import json
import time
from types import SimpleNamespace

import pytest

from agent_service.contracts import digest
from video_workbench.production_run_store import ProductionRunStore
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.staged_preview_evidence import freeze_preview_beats
from video_workbench.store import Store


REQUIRED_CHECKS = [
    dict(id='spatial_structure', description='The window and floor read as planes in the same room.'),
    dict(id='lighting', description='The four-pane window casts a legible shadow on the floor.'),
]


@pytest.fixture
def staged_preview(tmp_path):
    store = Store(tmp_path / 'workbench.db')
    choices = {'options': [{'engine': 'canvas2d'}, {'engine': 'svg'}]}
    beats = freeze_preview_beats(dict(scenes=[dict(project_scene_id='scene', segment_id='part',
        shot_ids=['first', 'last'], start_seconds=0, end_seconds=4)]), dict(shots=[
            dict(shot_id='first', segment_id='part', start_seconds=0, end_seconds=2,
                cue=dict(id='reveal', at_seconds=1, excerpt='Show the turning point'), technique_priority='key',
                visual_relation='The arrow changes direction.'),
            dict(shot_id='last', segment_id='part', start_seconds=2, end_seconds=4,
                cue=dict(id='resolve', at_seconds=3, excerpt='Show the result'), technique_priority='ordinary',
                visual_relation='The end position remains visible.')]))
    item = dict(scene_id='scene', module_version_id='module', module_engine='svg',
                module_sha256='d' * 64, module_package_sha256='e' * 64)
    film = dict(scenes=[dict(scene_id='scene', start_seconds=1, end_seconds=5,
                            visual_intent='Show the arrow.', narration='')])
    run = dict(id='run', owner='owner', project_id='project', joint_plan_version_id='candidate',
        film=film, film_sha256=digest(film), items=[item], frozen=dict(scenes=[dict(id='scene')]),
        rendering_route=dict(scenes=[dict(scene_id='scene', choices=choices, choices_sha256=digest(choices))]),
        staged_review=dict(candidate_version_id='candidate', beats=beats), shot_preview_indices=[0])
    previews = ProductionShotPreviews(store, None, None)
    return store, previews, run


def test_preview_freezes_stream_grant_without_changing_existing_reservations(staged_preview):
    _, previews, run = staged_preview
    old = previews.reserve(run, 0, 'module')
    assert old['render_timeout_seconds'] == 600
    assert old['deadline_at'] - old['created_at'] == pytest.approx(1200, abs=1)
    run['film_creation_configuration'] = dict(capture_policy=dict(
        schema='video.film-capture-policy.v1', capture_mode='streaming-png-v2',
        capture_lifecycle='persistent-active-modules-v1', short_timeout_seconds=3600,
        long_timeout_seconds=10800))
    assert previews.reserve(run, 0, 'module') == old
    run['items'][0]['preview_generation'] = 1
    new = previews.reserve(run, 0, 'module')
    assert new['id'] != old['id']
    assert new['render_timeout_seconds'] == 3600
    assert new['deadline_at'] - new['created_at'] == pytest.approx(4200, abs=1)


def test_preview_binding_reuses_the_canonical_timeline_digest(staged_preview):
    store, previews, run = staged_preview
    run['production_timeline_sha256'] = 'f' * 64
    preview = previews.reserve(run, 0, 'module')
    assert preview['staged_review_binding']['production_timeline_sha256'] == 'f' * 64


@pytest.mark.parametrize(('visual', 'technique', 'expected'), [
    ('passed', 'passed', 'insufficient_evidence'),
    ('needs_revision', 'passed', 'needs_revision'),
    ('needs_revision', 'needs_revision', 'technique_infeasible'),
])
def test_staged_preview_persists_actual_sample_and_adjudicates_selected_option(staged_preview, visual, technique, expected):
    store, previews, run = staged_preview
    preview = previews.reserve(run, 0, 'module')
    clip = dict(run_id='run', version_id=preview['id'], sha256='a' * 64,
                source_sha256='b' * 64, offset_seconds=0.75, duration_seconds=4.25)
    manifest = dict(snapshot_sha256='b' * 64, production_run_id='run', film_sha256=run['film_sha256'],
        scene_id='scene', shot_start_frame=24, shot_end_frame=120, frame_window=dict(start_frame=18, end_frame=120),
        incoming_transition=dict(end_frame=31), sources=[dict(scene_id='scene', package_sha256='e' * 64)])
    checks = [dict(id='staged_beat_1', status=visual, frame_ids=['in-range'], reason='The arrow can be observed.'),
        dict(id='staged_beat_2', status='passed', frame_ids=['incoming'], reason='Outside the beat.'),
        dict(id='staged_technique_1', status=technique, frame_ids=['in-range'], reason='Selected method reviewed.')]
    review = dict(state='completed', stop_proven=True, frames=[
        dict(frame_id='incoming', absolute_seconds=1.1, sha256='c' * 64),
        dict(frame_id='in-range', absolute_seconds=1.5, sha256='d' * 64)],
        visual_checks=checks, source=dict(run_id='run', version_id=preview['id'], sha256=clip['sha256']),
        input_sha256='f' * 64, sampling_manifest_sha256='1' * 64, model_frame_receipt_sha256='2' * 64)
    preview.update(status='completed', stop_proven=True, clip=clip, snapshot_sha256='b' * 64,
        snapshot_manifest=manifest, review_progress=dict(clip=review),
        staged_beat_check_ids=dict(staged_beat_1='reveal', staged_beat_2='resolve', staged_technique_1='reveal'))
    with store.transaction() as db:
        previews._save(db, preview)
    persisted = ProductionShotPreviews(store, None, None).get('owner', 'run', preview['id'])
    evidence = persisted['staged_review_evidence']
    decision = persisted['staged_review_assessment']
    assert decision['status'] == expected and decision['evidence_sha256'] == evidence['sha256']
    assert decision['candidate_version_id'] == 'candidate' and decision['scene_id'] == 'scene'
    assert decision['module_version_id'] == 'module' and decision['selected_engine'] == 'svg'
    assert decision['selected_option_sha256'] == digest({'engine': 'svg'})
    assert [frame['frame_id'] for frame in evidence['frames']] == ['in-range']
    assert [beat['sampled'] for beat in decision['beats']] == [True, False]


def test_staged_render_environment_failure_is_persisted_for_retry(staged_preview):
    store, previews, run = staged_preview
    preview = previews.reserve(run, 0, 'module')
    preview.update(status='failed', error='production_workspace_preview_unavailable', stop_proven=True)
    with store.transaction() as db:
        previews._save(db, preview)
    saved = previews.get('owner', 'run', preview['id'])
    assessment = saved['staged_review_assessment']
    assert (assessment['status'], assessment['action'], assessment['error']) == (
        'environment_failure', 'retry_preview', 'production_workspace_preview_unavailable')
    assert saved['staged_review_evidence'] is None


@pytest.mark.parametrize('source', ['frozen', 'legacy_film', 'visual_intent'])
def test_reserve_reads_the_adopted_objective_without_rewriting_film_or_prior_reservation(tmp_path, source):
    previews = ProductionShotPreviews(Store(tmp_path / 'workbench.db'), None, None)
    objective = dict(understanding='Show why the lit edge faces the Sun.',
                     narration_excerpt='Light travels.', visual_relation='The illuminated edge faces the Sun.')
    shot = dict(id='shot', title='Earth', visual_intent='Show a blue sphere in space.', duration_seconds=7)
    item = dict(scene_id='shot', module_version_id='first', audio_status='not_requested',
                audio_seconds=0, audio_operation_id=None, audio_version_id=None, audio_sha256=None)
    run = dict(id='run', owner='owner', project_id='project', joint_plan_version_id='plan',
               audio_mode='silent', continuity_schema='fixture', binding_sha256='b' * 64,
               items=[item], frozen=dict(title='Earth', script='Light travels.', style='diagram', scenes=[shot]))
    if source == 'frozen':
        shot['communication_objective'] = objective
    ProductionRunStore._freeze_film(run)
    assert 'communication_objective' not in run['film']['scenes'][0]
    if source == 'legacy_film':
        run['film']['scenes'][0]['communication_objective'] = objective
        run['film_sha256'] = digest(run['film'])

    before = deepcopy(run)
    reservation = previews.reserve(run, 0, 'first')
    assert reservation['narration'] == ''
    assert reservation['visual_relation'] == (shot['visual_intent'] if source == 'visual_intent'
                                               else objective['visual_relation'])
    assert reservation['original_film_sha256'] == digest(run['film'])
    assert run == before

    shot['communication_objective'] = dict(objective, visual_relation='A different input.')
    assert previews.reserve(run, 0, 'first') == reservation


@pytest.fixture
def preview_flow(monkeypatch):
    previews = ProductionShotPreviews.__new__(ProductionShotPreviews)
    saved = {}
    calls = []
    item = dict(scene_id='shot', module_version_id='original')
    run = dict(id='run', owner='owner', project_id='project', shot_preview_indices=[0], items=[item],
               status='running', frozen=dict(scenes=[{}]))
    project = {'revision': 4}
    issue = {'severity': 'major', 'frame_ids': ['frame-01']}
    children = {}

    def reserve(run, index, version, *, baseline=None):
        return saved.setdefault(version, dict(id=version, status='queued', version_id=version))

    def start(run, item, original, request, key):
        assert request['base_module_version_id'] == 'original'
        children[key] = dict(id='correction', version_id='revised', status='completed', stop_proven=True)
        calls.append(key)

    def bind(run, index, child, package, predecessor):
        assert package['ready'] and predecessor is None
        item['module_version_id'] = child['version_id']

    previews.reserve = reserve
    previews.get = lambda owner, run_id, preview_id: saved[preview_id]
    previews._module = lambda owner, key: children.get(key)
    previews._start_correction = start
    previews.film = SimpleNamespace(module_package=lambda owner, version_id: dict(ready=True))
    from video_workbench import creative_film_module_contract
    monkeypatch.setattr(creative_film_module_contract, 'validate_module_package', lambda package: package)
    runs = SimpleNamespace(_save=lambda run: None, _bind_module_result=bind,
                          _film_module_request=lambda run, index, rev: dict(instruction='', expected_revision=rev))
    return SimpleNamespace(worker=previews, children=children, advance=lambda: previews.advance(runs, run, project), saved=saved,
                           calls=calls, item=item, run=run, issue=issue)


def test_next_module_waits_for_review_and_uses_a_verified_correction(preview_flow):
    advance, saved = preview_flow.advance, preview_flow.saved
    item, calls = preview_flow.item, preview_flow.calls

    assert advance() is True
    assert advance() is True
    saved['original'].update(status='completed', clip={}, review_progress=dict(clip=dict(issues=[preview_flow.issue])))
    assert advance() is True
    assert len(calls) == 1
    assert advance() is True
    assert item['module_version_id'] == 'original'
    saved['revised'].update(status='completed', clip={}, review_progress=dict(
        clip=dict(issues=[]), comparison=dict(aligned_frames=['same-time'], baseline=dict(issues=[preview_flow.issue]))))
    assert advance() is False
    assert item['module_version_id'] == 'revised'
    assert item['shot_preview']['selected_version_id'] == 'revised'
    assert advance() is False
    assert len(calls) == 1


@pytest.mark.parametrize('structural', [False, True])
def test_correction_scope_and_author_images_follow_structure_findings(preview_flow, structural):
    from video_workbench.production_revision_evidence import revision_selection
    flow = preview_flow
    assert flow.advance()
    frames = [dict(time_seconds=n/24, frame_id=str(n)) for n in (52, 124, 168, 188, 189, 198, 252)]
    issue = dict(severity='minor', frame_ids=['168', '188', '198'],
                 problem='【人物结构】肩臂连接异常' if structural else '纸的颜色变化')
    sampling = dict(frame_indices=[52, 124, 168, 188, 189, 198, 252], action_cuts=[199],
                    visual_motion_windows=[dict(kind='motion', frame=n) for n in (52, 124, 168, 252)])
    flow.saved['original'].update(status='completed', clip={}, actor_motion_review=True,
        character_motion_review_version='visual-2', review_sampling=sampling,
        review_progress=dict(clip=dict(issues=[issue], frames=frames)))
    requests = []
    flow.worker._start_correction = lambda *args: requests.append(args[3])
    assert flow.advance()
    state = flow.item['shot_preview']
    selected = revision_selection(state['revision_issues'], frames, context_frames=state.get('structure_anchors', ()))
    assert ('124' in selected['frame_ids']) == structural
    assert ('Other action samples' in requests[0]['instruction']) == structural
    assert '188' in selected['frame_ids'] and '252' not in selected['frame_ids']
    assert len(selected['frame_ids']) <= 4


def test_revision_requires_observed_baseline_at_the_same_time():
    root = dict(review_progress=dict(clip=dict(issues=[]), comparison=dict(
        aligned_frames=[], baseline=dict(issues=[dict(severity='major')]))))
    assert ProductionShotPreviews._prefer_revision(root) is False


@pytest.mark.parametrize('lighting', ['passed', 'needs_revision', 'insufficient_evidence'])
def test_spatial_check_never_replaces_ordinary_issues_in_correction(preview_flow, lighting):
    f = preview_flow
    f.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert f.advance()
    first = f.saved['original']
    complete_spatial_review(first, lighting)
    first['review_progress']['clip']['issues'] = [
        dict(issue_id='coat-' + str(i), severity='minor', problem='衣摆露底' + '甲' * 2000,
             change_target='保持遮挡', frame_ids=['frame-01']) for i in range(7)]
    captured = {}
    f.worker._start_correction = lambda run, item, original, request, key: captured.update(request)
    assert f.advance()
    notes = json.loads(captured['instruction'].splitlines()[-1])
    assert [row['id'] for row in notes[:7]] == ['coat-' + str(i) for i in range(7)]
    assert all(row['problem'].startswith('衣摆露底') for row in notes[:7])
    assert len(notes) == 7 + (lighting == 'needs_revision')
    assert len(f.item['shot_preview']['revision_issues']) == len(notes)


def test_shot_sampling_captures_action_then_preserves_poses_and_problem_history():
    from video_workbench.production_shot_sampling import shot_sampling, revision_checks
    row = dict(snapshot_manifest=dict(frame_window=dict(start_frame=12, end_frame=287)),
        diagnostics=dict(motion_peak_frames=[36, 45, 102, 173, 184, 236]),
        staged_review_binding=dict(start_frame=24, end_frame=287, beats=[
            dict(technique_priority='key', start_fraction=0, end_fraction=1, cue_fraction=.5)]))
    sampling = shot_sampling(row)
    assert len(sampling['frame_indices']) == 24
    assert {0, 143, 144, 145, 171, 172, 173, 174, 274} <= set(sampling['frame_indices'])
    prior = dict(review_sampling=sampling, review_progress=dict(clip=dict(
        frames=[dict(frame_id='a', time_seconds=171/24), dict(frame_id='b', time_seconds=35/24)],
        issues=[dict(frame_ids=['a'], problem='手臂伸长')], visual_checks=[
            dict(status='needs_revision', frame_ids=['b'])])))
    revised = shot_sampling(dict(row, diagnostics={}), prior)
    assert revised['pinned'] == [35, 171]
    assert {34, 35, 36, 170, 171, 172} <= set(revised['frame_indices'])
    third = shot_sampling(row, dict(review_sampling=revised, review_progress=dict(clip={})))
    assert third['pinned'] == revised['pinned']
    checks, anchors = revision_checks(third, 2)
    assert anchors == {'revision_pose_1': [171]} and '手臂伸长' in checks[0]['description']


def test_mandatory_revision_requires_same_pose_verdict_and_no_regression():
    from video_workbench.production_preview_choice import compare
    positions = [170, 171, 172]
    sampling = dict(pinned=[171], frame_indices=positions, incomplete=False, concerns=[dict(frame=171)])
    frames = [dict(time_seconds=n/24, frame_id=str(n)) for n in positions]
    check = dict(id='revision_pose_1', status='passed', frame_ids=['171'])
    latest = dict(visual_checks=[check], frames=frames, issues=[])
    second = dict(review_sampling=sampling, revision_check_frames={'revision_pose_1': [171]},
        review_progress=dict(clip=latest))
    assert not compare(second, mandatory=True)['improved']
    second['review_progress']['comparison'] = dict(baseline=dict(issues=[], frames=frames),
                                                    aligned_frames=deepcopy(frames))
    assert compare(second, mandatory=True)['improved']
    for status, ids in [('passed', ['170']), ('needs_revision', ['171']), ('insufficient_evidence', [])]:
        check.update(status=status, frame_ids=ids)
        assert not compare(second, mandatory=True)['improved']
    check.update(status='passed', frame_ids=['171'])
    second['review_progress']['comparison']['aligned_frames'][1]['time_seconds'] = 160/24
    assert not compare(second, mandatory=True)['improved']


def test_select_includes_every_required_shot_beyond_ordinary_preview_slots():
    run = dict(frozen=dict(scenes=[
        dict(communication_objective=True), dict(communication_objective=True),
        dict(communication_objective=True), dict(spatial_review=REQUIRED_CHECKS),
        dict(spatial_review=REQUIRED_CHECKS),
    ]))
    assert set(ProductionShotPreviews.select(run)) >= {3, 4}


def complete_spatial_review(row, lighting_status, *, lighting_frame=31):
    clip = dict(version_id=row['id'], sha256='a' * 64)
    snapshot_manifest = dict(shot_start_frame=24, shot_end_frame=48, source_clock=dict(fps=24, frame_count=72),
        frame_window=dict(start_frame=21, end_frame=48), incoming_transition=dict(start_frame=21, end_frame=30))
    frames = [dict(frame_id='frame-01', absolute_seconds=31 / 24),
              dict(frame_id='frame-02', absolute_seconds=lighting_frame / 24)]
    checks = [
        dict(id='spatial_structure', status='passed', frame_ids=['frame-01'], reason='Plane relationship is legible.'),
        dict(id='lighting', status=lighting_status, frame_ids=['frame-02'], reason='Observed the cast shadow.'),
    ]
    row.update(status='completed', clip=clip, stop_proven=True, snapshot_manifest=snapshot_manifest,
               review_progress=dict(state='completed', clip=dict(state='completed', issues=[], frames=frames,
                   visual_checks=checks, source=dict(version_id=clip['version_id'], sha256=clip['sha256']))))


@pytest.mark.parametrize('critical', [False, True])
def test_review_worker_failure_can_only_fall_back_for_an_ordinary_shot(preview_flow, critical):
    if critical:
        preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    preview_flow.saved['original'].update(status='failed', error='worker_output_invalid', stop_proven=True)
    preview_flow.advance()
    state = preview_flow.item['shot_preview']
    assert state['selected_version_id'] == (None if critical else 'original')
    assert state.get('spatial_review', {}).get('status') != 'passed'
    assert not preview_flow.calls


def test_successful_generic_review_cannot_replace_the_required_checks(preview_flow):
    preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    preview_flow.saved['original'].update(status='completed', clip={}, review_progress=dict(clip=dict(issues=[])))
    preview_flow.advance()
    state = preview_flow.item['shot_preview']
    assert state['selected_version_id'] is None
    assert state['spatial_review']['status'] == 'insufficient_evidence'
    assert not preview_flow.calls


@pytest.mark.parametrize(('lighting_frame', 'passed'), [(23, False), (29, False), (30, True), (48, False)])
def test_all_required_checks_need_evidence_after_the_transition_in_the_current_shot(preview_flow, lighting_frame, passed):
    preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    complete_spatial_review(preview_flow.saved['original'], 'passed', lighting_frame=lighting_frame)
    preview_flow.advance()
    state = preview_flow.item['shot_preview']
    assert state['selected_version_id'] == ('original' if passed else None)
    assert state['spatial_review']['status'] == ('passed' if passed else 'insufficient_evidence')
    assert not preview_flow.calls


@pytest.mark.parametrize(('key', 'wrong_value'), [('version_id', 'different-preview'), ('sha256', 'b' * 64)])
def test_required_checks_are_bound_to_the_preview_media(preview_flow, key, wrong_value):
    preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    preview = preview_flow.saved['original']
    complete_spatial_review(preview, 'passed')
    preview['review_progress']['clip']['source'][key] = wrong_value
    preview_flow.advance()
    state = preview_flow.item['shot_preview']
    assert state['selected_version_id'] is None
    assert state['spatial_review']['status'] == 'insufficient_evidence'


def test_critical_review_retries_same_preview_once_after_a_stopped_worker_failure(tmp_path):
    store = Store(tmp_path / 'workbench.db')
    raw = b'original-rendered-preview-fixture'
    clip = dict(version_id='preview', sha256=sha256(raw).hexdigest())
    claims = []
    observations = []
    outcomes = iter([
        dict(state='failed', stop_proven=True, error='worker_output_invalid'),
        dict(state='timed_out', stop_proven=True, error='review_timed_out'),
    ])

    def freeze(owner, project_id, operation_id, source, **options):
        intent = dict(operation_id=operation_id, source_sha256=source['sha256'])
        claims.append((intent, deepcopy(source), deepcopy(options['required_visual_checks'])))
        return intent

    def advance(intent, media, *, baseline_media, submit):
        observations.append((intent, media, baseline_media, submit))
        return next(outcomes)

    previews = ProductionShotPreviews(store, None, SimpleNamespace(freeze=freeze, advance=advance))
    row = dict(id='preview', run_id='run', owner='owner', project_id='project', status='reviewing', clip=clip,
               deadline_at=time.time() + 600, required_visual_checks=REQUIRED_CHECKS, baseline_id=None,
               narration='Daylight enters.', visual_relation='The window casts a shadow.')
    original_intent = row['review_intent'] = previews._freeze_review(row, clip, None)
    with store.transaction() as db:
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
                   (row['id'], row['owner'], row['run_id'], json.dumps(row), raw))

    previews._review(row)
    retry, media = previews.get('owner', 'run', 'preview', media=True)
    assert retry['status'] == 'reviewing' and retry['review_retry_error'] == 'worker_output_invalid'
    assert retry['review_intent'] != claims[0][0] and retry['clip'] == clip and media == raw

    previews._review(retry)
    terminal, media = previews.get('owner', 'run', 'preview', media=True)
    assert terminal['status'] == 'timed_out' and terminal['stop_proven'] is True
    assert terminal['error'] == 'review_timed_out' and media == raw
    retry_intent = retry['review_intent']
    assert claims == [(original_intent, clip, REQUIRED_CHECKS), (retry_intent, clip, REQUIRED_CHECKS)]
    assert observations == [(original_intent, raw, None, True), (retry_intent, raw, None, True)]


@pytest.mark.parametrize('revised_lighting', ['passed', 'needs_revision', 'insufficient_evidence', 'review_failed'])
def test_required_lighting_must_pass_on_the_selected_revision(preview_flow, revised_lighting):
    preview_flow.run['frozen']['scenes'][0]['spatial_review'] = REQUIRED_CHECKS
    assert preview_flow.advance() is True
    complete_spatial_review(preview_flow.saved['original'], 'needs_revision')
    assert preview_flow.advance() is True
    assert len(preview_flow.calls) == 1
    assert preview_flow.advance() is True
    revised = preview_flow.saved['revised']
    if revised_lighting == 'review_failed':
        revised.update(status='failed', error='worker_output_invalid', stop_proven=True)
    else:
        complete_spatial_review(revised, revised_lighting)
        revised['review_progress']['comparison'] = dict(aligned_frames=['first', 'second'],
            baseline=preview_flow.saved['original']['review_progress']['clip'])
    preview_flow.advance()

    item = preview_flow.item
    state = item['shot_preview']
    assert state['spatial_review']['version_id'] == 'revised'
    assert state['spatial_review']['status'] == revised_lighting
    if revised_lighting == 'passed':
        assert state['selected_version_id'] == item['module_version_id'] == 'revised'
    else:
        assert state['selected_version_id'] is None
        assert item['module_version_id'] == 'original'
    preview_flow.advance()
    assert len(preview_flow.calls) == 1


def test_scoped_review_stores_independent_observation_before_releasing_notes(tmp_path):
    store = Store(tmp_path / 'two-pass.db')
    raw = b'preview'
    calls = []
    def freeze(*args, **options):
        calls.append(options)
        return options
    def advance(intent, data, **options):
        assert data == raw
        return dict(state='completed', clip=dict(summary='first impression',review_id='observation',
            sampling_manifest_sha256='a' * 64))
    previews = ProductionShotPreviews(store, None, SimpleNamespace(freeze=freeze, advance=advance))
    row = dict(id='preview', run_id='run', owner='owner', project_id='project',
        status='reviewing', clip=dict(sha256=sha256(raw).hexdigest()), review_stage='independent',
        review_intent=dict(narration=''), baseline_id=None, deadline_at=time.time()+600,
        narration='answer', visual_relation='intent')
    with store.transaction() as db:
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
            ('preview', 'owner', 'run', json.dumps(row), raw))
    previews._review(row)
    stored = previews.get('owner', 'run', 'preview')
    assert stored['review_stage'] == 'recall_saved' and not calls
    assert not stored['independent_report']['continuous_playback_reviewed']
    previews._review(stored)
    assert calls[0]['narration'] == 'answer'
    assert 'first impression' in calls[0]['visual_relation']
    assert previews.get('owner', 'run', 'preview')['review_stage'] == 'professional'


def test_paused_worker_skips_even_expired_queued_preview(tmp_path):
    store = Store(tmp_path / 'pause.db')
    previews = ProductionShotPreviews(store, None, None)
    row = dict(id='preview', run_id='run', owner='owner', project_id='project',
               status='queued', deadline_at=0)
    with store.transaction() as db:
        db.execute('CREATE TABLE IF NOT EXISTS production_runs(id TEXT, owner TEXT, document TEXT)')
        db.execute('INSERT INTO production_runs(id,owner,document) VALUES(?,?,?)',
            ('run', 'owner', json.dumps(dict(status='running', production_scope=dict(paused=True)))))
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
            ('preview', 'owner', 'run', json.dumps(row), None))
        assert previews._paused(db, row)
    previews.tick()
    assert previews.get('owner', 'run', 'preview')['status'] == 'queued'


def test_budgeted_second_round_keeps_best_preceding_module(preview_flow):
    flow = preview_flow
    attempts = []
    def reserve(*args):
        attempts.append(args[-1])
        return dict(status='started', attempt=dict(id=str(len(attempts))),
                    budget=dict(remaining=dict(rounds=2-len(attempts),cost_micros=2-len(attempts))))
    flow.worker.budgets = SimpleNamespace(
        get=lambda *args: dict(limits=dict(reservation_micros=1), remaining=dict(rounds=2,cost_micros=2)),
        begin=reserve, finish=lambda *args: None)
    def start(run,item,first,request,key):
        assert request['base_module_version_id'] == first['version_id']
        flow.children[key] = dict(id='child',version_id='v'+str(len(attempts)+1),
                                  status='completed',stop_proven=True)
    flow.worker._start_correction = start
    assert flow.advance()
    def complete(key, issues, prior):
        flow.saved[key].update(status='completed',clip={},review_progress=dict(clip=dict(issues=issues),
            comparison=dict(aligned_frames=['same-time'],baseline=dict(issues=prior))))
    minor = dict(severity='minor',frame_ids=['frame-01'])
    complete('original',[flow.issue],[])
    assert flow.advance() and flow.advance()
    complete('v2',[minor],[flow.issue])
    assert flow.advance() and flow.advance() and flow.advance()
    complete('v3',[flow.issue],[minor])
    assert not flow.advance()
    assert len(attempts)==2 and flow.item['shot_preview']['selected_version_id']=='v2'


@pytest.mark.parametrize("better", [True,False])
@pytest.mark.parametrize("spatial", [True,False])
def test_same_module_overlay_choice(preview_flow, better, spatial, monkeypatch):
    from video_workbench.production_layer_revision import target
    f=preview_flow
    assert f.advance()
    span=dict(start_frame=0,end_frame=12)
    overlay=dict(sha256='a',start_frame=24,layer_request=span,reusable={'hero':dict(track={},frame_range=span)})
    issue=dict(f.issue,change_target='{"layer_id":"hero","keys":[[0,20,0,1,0,1]]}',
               frames=[dict(frame_id='frame-01',absolute_seconds=1)])
    first=f.saved['original']
    first.update(status='completed',clip={'id':'original'},prepared_overlay=overlay,overlay_sha256='a',
                 review_progress=dict(clip=dict(issues=[issue])))
    assert not target(overlay,first,[dict(issue,frame_ids=[])])
    assert not target(overlay,first,[dict(issue,change_target=issue['change_target'].replace('hero','other'))])
    assert not target(overlay,first,[dict(issue,change_target=issue['change_target'].replace('[0,','[12,'))])
    if spatial:
        f.run['frozen']['scenes'][0]['spatial_review'] = [{'id':'hand'}]
        def inspect(preview, required):
            return dict(status='passed' if preview['id']=='local' and better else 'needs_revision',
                        checks=[],version_id='original')
        monkeypatch.setattr('video_workbench.production_shot_previews._spatial_review',inspect)
    second=dict(id='local',status='queued')
    def reserve(run,index,version,*,baseline,repair):
        assert baseline==version=='original' and repair['layer_id']=='hero'
        return second
    f.worker.reserve=reserve
    assert f.advance() and f.item['overlay']==overlay
    second.update(status='completed',clip={},prepared_overlay=dict(overlay,sha256='b'),
                  review_progress=dict(clip=dict(issues=[] if better else [issue]),
                      comparison=dict(aligned_frames=['same'],baseline=dict(issues=[issue]))))
    assert not f.advance() and not f.calls
    assert f.item['overlay']['sha256']==('b' if better else 'a')
    assert f.item['shot_preview']['preview_id']==('local' if better else 'original')
    if spatial and not better:
        assert f.item['shot_preview']['selected_version_id'] is None
    else:
        assert not f.advance()


def test_choice_rejects_visual_regression():
    from video_workbench.production_preview_choice import compare
    old=dict(issues=[dict(kind='motion',severity='major')],aesthetics=dict(style=dict(status='advisory')))
    new=dict(issues=[],aesthetics=dict(style=dict(status='positive')))
    second=dict(review_progress=dict(clip=new,comparison=dict(baseline=old,aligned_frames=['same'])))
    assert compare(second)['improved']
    for status in ['visible_harm','insufficient_evidence']:
        new['aesthetics']['style']['status']=status
        assert not compare(second)['improved']
    new.update(issues=[dict(kind='clarity',severity='major')],aesthetics=old['aesthetics'])
    assert not compare(second)['improved']


def test_planned_layers_always_get_preview():
    from video_workbench.production_shot_previews import ProductionShotPreviews
    scene=dict(project_scene_id='s2', layer_program=[{'role':'prop'}])
    run=dict(items=[dict(scene_id='s1'),dict(scene_id='s2')],
             frozen=dict(scenes=[{},{}],joint_plan=dict(scene_adaptation=dict(scenes=[scene]))))
    assert ProductionShotPreviews.select(run)==[1]
