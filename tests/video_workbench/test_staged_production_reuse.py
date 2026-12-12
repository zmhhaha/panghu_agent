"""Run admission copies only matching stopped WAVs to the new adopted scene IDs."""
from copy import deepcopy
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError
from agent_service.profiles.video_animation_review import REVIEW_PACKED_PROFILE
from agent_service.profiles.video_joint_plan_staged_scenes import ADAPTATION_SCHEMA
from video_workbench.production_refinement_driver import ProductionRefinementDriver
from video_workbench.staged_production_reuse import verify_receipt
from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot

from test_production_run_audio_reuse import completed_source, snapshot
from test_production_runs import OWNER, children, finish_audio, seed, wav
from test_production_film_runs import current_plan_fixture, env, finish_module, finish_render


def adopt_fixture(env, version_id, *, remap=False, change_narration=False, change_timing=True, changed_scene=0):
    """Install the production projection saved by the staged adoption path."""
    project_id = env.project['id']
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, project_id)
        if remap:
            for scene in project['scenes']:
                scene.update(id=str(uuid4()), versions=[], head_audio_version_id=None, head_version_id=None)
            project['scenes'][changed_scene]['visual_description'] = '调整由相邻镜头承接的画面。'
            if change_timing:
                project['scenes'][0]['leading_seconds'] = 0.5
        if change_narration:
            project['scenes'][1]['narration'] = '第二段  改稿。'
        rows = []
        for index, scene in enumerate(project['scenes']):
            segment_id = f'segment-{index}'
            scene['joint_plan'].update(version_id=version_id, segment_id=segment_id)
            rows.append(dict(project_scene_id=scene['id'], scene_segment_id=segment_id,
                segment_id=segment_id, order=index, shot_ids=[f'shot-{index}'],
                narration_start=0, narration_end=len(scene['narration'])))
        project['joint_plan'] = dict(version_id=version_id, visual_style='连续水杯',
            scene_adaptation=dict(schema_version=ADAPTATION_SCHEMA, status='ready', scenes=rows))
        db.execute('UPDATE joint_plan_heads SET version_id=?,applied_binding_sha256=? WHERE project_id=?',
            (version_id, env.joint._binding(project), project_id))
        env.store._save(db, project)
    return env.store.project(OWNER, project_id)


@pytest.mark.parametrize('change', ['none', 'narration', 'wav'])
def test_new_adopted_batch_reuses_matching_recording_versions(env, change):
    adopt_fixture(env, 'adopted-plan-1')
    source = completed_source(env)
    old = source['items']
    if change == 'wav':
        with env.store.transaction() as db:
            db.execute('UPDATE audio_versions SET data=? WHERE id=?', (wav(seconds=7), old[1]['audio_version_id']))
    project = adopt_fixture(env, 'adopted-plan-2', remap=True, change_narration=change == 'narration')
    original = snapshot(env)
    payload = dict(expected_revision=project['revision'], joint_plan_version_id='adopted-plan-2',
                   reuse_staged_recordings_from_run_id=source['id'])
    run = env.runs.start(OWNER, project['id'], payload, 'staged-recording-reuse')
    assert env.runs.start(OWNER, project['id'], payload, 'staged-recording-reuse')['id'] == run['id']
    receipt = run['staged_recording_reuse']
    assert receipt['source_version_id'] == 'adopted-plan-1' and receipt['target_version_id'] == 'adopted-plan-2'
    assert receipt['module_reauthor_reason'] == 'production_run_scene_package_context_changed'
    records = receipt['recordings']
    assert len(records) == (2 if change == 'none' else 1)
    for record, before, after in zip(records, old, run['items']):
        assert record['source_audio_version_id'] == before['audio_version_id']
        assert record['target_audio_version_id'] == after['audio_version_id'] != before['audio_version_id']
        assert record['target_scene_id'] == after['scene_id'] != before['scene_id']
        assert after['audio_sha256'] == before['audio_sha256'] and after['audio_operation_id'] is None
        source_audio = env.store.audio_version(OWNER, before['audio_version_id'])
        target_audio = env.store.audio_version(OWNER, after['audio_version_id'])
        assert target_audio['data'] == source_audio['data']
        assert target_audio['settings'] == source_audio['settings'] and target_audio['origin'] == 'reused'
    if change != 'none':
        assert run['items'][1]['audio_version_id'] is None

    with env.store.transaction() as db:
        checked = env.runs._read(db, run['id'])
        verify_receipt(checked)
        tampered = deepcopy(checked)
        tampered['items'][0]['audio_sha256'] = '0' * 64
        with pytest.raises(ServiceError, match='production_run_staged_recording_reuse_invalid'):
            verify_receipt(tampered)
    env.runs.tick()
    operations = children(env, 'audio_operations')
    assert len([op for op in operations if op['kind'] == 'speech']) == (2 if change == 'none' else 3)
    if change != 'none':
        assert operations[-1]['scene_id'] == project['scenes'][1]['id']
    else:
        for index in range(2):
            child = children(env, 'film_module_operations')[-1]
            assert child['request_key'] == f"production-run:{run['id']}:module:{index}"
            finish_module(env, child['id'])
            env.runs.tick()
        render = children(env, 'film_render_operations')[-1]
        assert render['request_key'] == f"production-run:{run['id']}:draft"
        finish_render(env, render['id'])
        env.runs.tick()
        assert env.runs.get(OWNER, run['id'])['status'] == 'completed'
    after = snapshot(env)
    for table, rows in original.items():
        assert after[table][:len(rows)] == rows


def test_prior_candidate_modules_fail_custody_with_identical_visual_inputs_and_clock(env):
    adopt_fixture(env, 'adopted-plan-1')
    source = completed_source(env)
    project = adopt_fixture(env, 'adopted-plan-2')
    target = env.runs.start(OWNER, project['id'], dict(expected_revision=project['revision'],
        joint_plan_version_id='adopted-plan-2', reuse_staged_recordings_from_run_id=source['id']),
        'staged-new-candidate')
    env.runs.tick()
    with env.store.transaction() as db:
        source = env.runs._read(db, source['id'], OWNER)
        target = env.runs._read(db, target['id'], OWNER)

    assert source['rendering_route'] == target['rendering_route']
    assert source['film']['total_seconds'] == target['film']['total_seconds']
    for previous, current in zip(source['film']['scenes'], target['film']['scenes'], strict=True):
        assert dict(previous, audio_version_id=current['audio_version_id']) == current
    assert source['film_sha256'] != target['film_sha256']
    assert source['module_targets'] != target['module_targets']

    before = snapshot(env)
    old_modules = [item['module_version_id'] for item in source['items']]
    module_request = env.runs._film_module_request(target, 1, project['revision'])
    module_request['predecessor_version_id'] = old_modules[0]
    with pytest.raises(ServiceError, match='film_creation_predecessor_mismatch'):
        env.creation.start_module(OWNER, project['id'], target['items'][1]['scene_id'],
            module_request, 'staged-old-predecessor')
    render_request = dict(children(env, 'film_render_operations')[0]['request'],
        expected_revision=project['revision'], production_run_id=target['id'], film=target['film'],
        film_sha256=target['film_sha256'], module_targets=target['module_targets'])
    with pytest.raises(ServiceError, match='film_creation_render_module_mismatch'):
        env.creation.start_render(OWNER, project['id'], render_request, 'staged-old-modules')
    assert snapshot(env) == before


@pytest.mark.parametrize('pattern', ['current', 'legacy', 'continuity_mismatch'])
def test_requested_final_cut_places_the_original_module_in_the_new_draft(env, monkeypatch, pattern):
    import test_production_film_runs as film_fixtures
    from video_workbench import film_cut_placement

    hard_cut = pattern != 'continuity_mismatch'
    if pattern == 'legacy':
        resolve = film_cut_placement.resolve_shot_cut

        def issue_legacy(*args, schema=film_cut_placement.SCHEMA, **kwargs):
            return resolve(*args, schema=schema, **kwargs)

        monkeypatch.setattr(film_cut_placement, 'resolve_shot_cut', issue_legacy)

    original_result = film_fixtures.raw_result

    def cut_result(document):
        result = original_result(document)
        if hard_cut and document['film_context']['current_scene_index'] > 0:
            result['incoming_boundary']['objects'] = []
            result['module']['states']['entry'] = {}
        return result

    monkeypatch.setattr(film_fixtures, 'raw_result', cut_result)
    adopt_fixture(env, 'adopted-plan-1')
    source = completed_source(env)
    original = snapshot(env)
    project = adopt_fixture(env, 'adopted-plan-2', remap=True, change_timing=False)
    target = env.runs.start(OWNER, project['id'], dict(expected_revision=project['revision'],
        joint_plan_version_id='adopted-plan-2', reuse_staged_recordings_from_run_id=source['id'],
        reuse_staged_final_cut_from_run_id=source['id']), 'staged-final-cut')
    env.runs.tick()
    first = children(env, 'film_module_operations')[-1]
    assert first['request_key'] == f"production-run:{target['id']}:module:0"
    finish_module(env, first['id'])
    env.runs.tick()
    target = env.runs.get(OWNER, target['id'])
    if not hard_cut:
        assert 'final_cut_placement' not in target
        assert children(env, 'film_module_operations')[-1]['request_key'] == f"production-run:{target['id']}:module:1"
        return
    placement = target['final_cut_placement']
    assert placement['source_version_id'] == target['items'][-1]['module_version_id'] == source['items'][-1]['module_version_id']
    assert placement['source_scene_id'] != placement['target_scene_id']
    assert len(children(env, 'film_module_operations')) == 3
    env.runs.tick()
    render = children(env, 'film_render_operations')[-1]
    assert render['request_key'] == f"production-run:{target['id']}:draft"
    if pattern == 'legacy':
        assert render['request']['final_cut_placement'] == placement
    else:
        assert render['request']['shot_cut_placements'] == [placement]
    assert render['assembly_manifest']['sources'][-1]['cut_placement'] == placement
    snapshot_value = env.creation.render_snapshot(render['id'])
    files = decode_film_execution_snapshot(snapshot_value, expected_snapshot_sha256=snapshot_value['sha256'],
        runtime_fingerprint=snapshot_value['runtime_fingerprint'], trusted_host_sha256=snapshot_value['trusted_host_sha256'],
        image=snapshot_value['image'])
    manifest = json.loads(files['project/manifest.json'])
    assert manifest['scenes'][-1]['scene_id'] == placement['target_scene_id']
    assert manifest['boundaries'][-1]['objects'] == []
    source_package = env.creation.module_package(OWNER, placement['source_version_id'])
    source_module = source_package['result']['module']
    assert files['project/' + source_module['entry']] == source_module['files'][source_module['entry']].encode()
    field = 'final_cut_placement' if pattern == 'legacy' else 'shot_cut_placements'
    bad_receipt = dict(placement, target_scene_id='different')
    for invalid in ({key: value for key, value in render['request'].items() if key != field},
                    dict(render['request'], **{field: bad_receipt if pattern == 'legacy' else [bad_receipt]})):
        with pytest.raises(ServiceError, match='film_(creation_render_module_mismatch|final_cut_placement_invalid)'):
            env.creation.start_render(OWNER, project['id'], invalid, 'staged-invalid-final-cut')
    finished = finish_render(env, render['id'])
    env.runs.tick()
    assert env.runs.get(OWNER, target['id'])['status'] == 'completed'
    driver = ProductionRefinementDriver(env.store, env.facade,
        SimpleNamespace(profile=REVIEW_PACKED_PROFILE, preflight=lambda _: None), env.path / 'review')
    context = driver.freeze(OWNER, project['id'], dict(run_id=target['id'], version_id=render['id'],
        sha256=finished['result']['sha256']))
    assert context['modules'][-1]['cut_placement'] == placement
    state = dict(children=[dict(stage='module', status='queued', index=1)],
        module_version_ids=context['module_version_ids'], kind='automatic', request={},
        review=dict(issues=[], limitations=[]))
    correction = driver._request('module', context, state)
    assert 'base_module_version_id' not in correction
    assert correction['predecessor_version_id'] == target['items'][0]['module_version_id']
    queued = env.creation.start_module(OWNER, project['id'], target['items'][-1]['scene_id'], correction,
                                       'staged-refine-cut')
    replacement = finish_module(env, queued['id'])
    state['module_version_ids'][-1] = replacement['version_id']
    refined_request = driver._request('render', context, state)
    assert 'final_cut_placement' not in refined_request and 'shot_cut_placements' not in refined_request
    refined = env.creation.start_render(OWNER, project['id'], refined_request, 'staged-refined-draft')
    assert refined['status'] == 'queued'
    after = snapshot(env)
    for table, rows in original.items():
        assert after[table][:len(rows)] == rows


def start_four_scene_reuse(env, monkeypatch):
    import test_production_film_runs as film_fixtures
    from test_film_production_shot_preview import release_for
    from video_workbench.production_shot_previews import ProductionShotPreviews

    original_result = film_fixtures.raw_result

    def hard_cut(document):
        result = original_result(document)
        if document['film_context']['current_scene_index']:
            result['incoming_boundary']['objects'] = []
            result['module']['states']['entry'] = {}
        return result

    monkeypatch.setattr(film_fixtures, 'raw_result', hard_cut)
    env.project = current_plan_fixture(env.store, env.joint, seed(env.store, env.joint, count=4))
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        for scene in project['scenes']:
            scene['joint_plan']['communication_objective'] = dict(understanding='Compare densities.',
                narration_excerpt=scene['narration'], visual_relation='The density becomes visible.')
        env.store._save(db, project)
    env.project = adopt_fixture(env, 'adopted-plan-1')
    source = env.runs.start(OWNER, env.project['id'], dict(
        expected_revision=env.project['revision'], joint_plan_version_id='adopted-plan-1'),
        'staged-first-middle-source')
    for index in range(4):
        env.runs.tick()
        finish_audio(env, children(env, 'audio_operations')[-1]['id'], 1 + index)
    env.runs.tick()
    for index in range(4):
        operations = children(env, 'film_module_operations')
        assert len(operations) == index + 1
        finish_module(env, operations[-1]['id'])
        env.runs.tick()
    finish_render(env, children(env, 'film_render_operations')[-1]['id'])
    env.runs.tick()
    source = env.runs.get(OWNER, source['id'])
    assert source['status'] == 'completed'

    env.facade.git_preview_available = True
    previews = ProductionShotPreviews(env.store, env.facade, SimpleNamespace())
    release = release_for(dict(runtime_fingerprint=env.creation.runtime, trusted_host_sha256=env.creation.hosts))
    env.runs.shot_previews = previews
    project = adopt_fixture(env, 'adopted-plan-2', remap=True, change_timing=False, changed_scene=2)
    target = env.runs.start(OWNER, project['id'], dict(expected_revision=project['revision'],
        joint_plan_version_id='adopted-plan-2', reuse_staged_recordings_from_run_id=source['id'],
        reuse_staged_final_cut_from_run_id=source['id']), 'staged-first-middle-target')
    return source, project, target, previews, release


def stored_run(env, target):
    with env.store.transaction() as db:
        return env.runs._read(db, target['id'], OWNER)


def preview_fixture(env, target, index, previews, release):
    run = stored_run(env, target)
    item = run['items'][index]
    preview = previews.get(OWNER, run['id'], item['shot_preview']['preview_id'])
    project = env.store.project(OWNER, run['project_id'])
    preview.update(release=release, project_revision=project['revision'])
    prepared = previews._snapshot(preview, run, project)
    files = decode_film_execution_snapshot(prepared['snapshot'],
        expected_snapshot_sha256=prepared['snapshot']['sha256'], **release)
    return run, preview, prepared, files


def finish_preview(env, previews, preview, prepared, *, issues=(), comparison=None):
    from hashlib import sha256
    raw = b'synthetic-preview-clip'
    frame = bytes((255, 216, 255)) + b'test-preview-frame' + bytes((255, 217))
    manifest = prepared['manifest']
    sample = dict(frame_id='sample-1', time_seconds=.125, sha256=sha256(frame).hexdigest())
    clip = dict(sha256=sha256(raw).hexdigest(), source_sha256=manifest['snapshot_sha256'])
    preview.update(status='completed', stop_proven=True, clip=clip, snapshot_manifest=manifest,
        snapshot_sha256=manifest['snapshot_sha256'], review_intent={},
        review_progress=dict(state='completed', clip=dict(issues=list(issues), frames=[sample],
            sampling_manifest_sha256='a' * 64), comparison=comparison))
    previews.review.author_frames = lambda *args, **kwargs: [dict(sample, raw=frame)]
    with env.store.transaction() as db:
        previews._save(db, preview)
        db.execute('UPDATE production_shot_previews SET video=? WHERE id=?', (raw, preview['id']))


def test_first_and_middle_reuse_with_formal_preview_successor_and_refined_draft(env, monkeypatch):
    source, project, target, previews, release = start_four_scene_reuse(env, monkeypatch)
    env.runs.tick()  # Place scene 0.
    env.runs.tick()  # Reserve the first formal preview.
    run, first, first_snapshot, files = preview_fixture(env, target, 0, previews, release)
    assert run['shot_preview_indices'] == [0, 1]
    assert len(first['cut_placements']) == 1
    assert first_snapshot['manifest']['frame_window']['start_frame'] == 0
    assert first_snapshot['manifest']['sources'][0]['cut_placement'] == first['cut_placements'][0]
    placed = first['cut_placements'][0]
    source_package = env.creation.module_package(OWNER, placed['source_version_id'])
    author_module = source_package['result']['module']
    assert files['project/' + author_module['entry']] == author_module['files'][author_module['entry']].encode()
    finish_preview(env, previews, first, first_snapshot)
    env.runs.tick()  # Place scene 1.
    env.runs.tick()  # Reserve the middle formal preview.
    run, middle, middle_snapshot, middle_files = preview_fixture(env, target, 1, previews, release)
    assert [receipt['source_version_id'] for receipt in middle['cut_placements']] == [
        item['module_version_id'] for item in source['items'][:2]]
    middle_manifest = json.loads(middle_files['project/manifest.json'])
    assert middle_manifest['boundaries'][0]['at_frame'] == middle_snapshot['manifest']['frame_window']['start_frame']
    assert middle_manifest['boundaries'][0]['objects'] == []
    assert middle_manifest['boundaries'][0]['transition'] is None
    finish_preview(env, previews, middle, middle_snapshot)
    env.runs.tick()
    scene2 = children(env, 'film_module_operations')[-1]
    assert scene2['request_key'] == f"production-run:{target['id']}:module:2"
    assert scene2['request']['predecessor_cut_placement'] == middle['cut_placements'][-1]
    predecessor = scene2['document']['core_task']['film_context']['predecessor']
    assert predecessor['module']['scene_id'] == run['items'][1]['scene_id']
    assert predecessor['input_sha256'] == middle_snapshot['manifest']['sources'][1]['input_sha256']
    finish_module(env, scene2['id'])
    env.runs.tick()
    if (child := children(env, 'film_module_operations')[-1])['id'] != scene2['id']:
        finish_module(env, child['id'])
    env.runs.tick()
    draft = children(env, 'film_render_operations')[-1]
    assert draft['request']['production_run_id'] == target['id']
    assert draft['request']['shot_cut_placements'][:2] == middle['cut_placements']
    final = finish_render(env, draft['id'])
    env.runs.tick()
    assert env.runs.get(OWNER, target['id'])['status'] == 'completed'
    driver = ProductionRefinementDriver(env.store, env.facade,
        SimpleNamespace(profile=REVIEW_PACKED_PROFILE, preflight=lambda _: None), env.path / 'review')
    context = driver.freeze(OWNER, project['id'], dict(run_id=target['id'], version_id=draft['id'],
        sha256=final['result']['sha256']))
    state = dict(children=[dict(stage='module', status='queued', index=3)],
        module_version_ids=context['module_version_ids'], kind='automatic', request={},
        review=dict(issues=[], limitations=[]))
    revise = driver._request('module', context, state)
    child = env.creation.start_module(OWNER, project['id'], run['items'][3]['scene_id'], revise,
                                      'staged-middle-prefix-refine')
    state['module_version_ids'][3] = finish_module(env, child['id'])['version_id']
    refine = driver._request('render', context, state)
    assert refine['shot_cut_placements'] == middle['cut_placements']
    revised = env.creation.start_render(OWNER, project['id'], refine, 'staged-middle-prefix-refined')
    assert revised['status'] == 'queued'


@pytest.mark.parametrize('accept_revision', [True, False])
def test_preview_correction_of_a_placed_middle_scene_keeps_earlier_placement(env, monkeypatch, accept_revision):
    source, project, target, previews, release = start_four_scene_reuse(env, monkeypatch)
    env.runs.tick()
    env.runs.tick()
    _, first, first_snapshot, _ = preview_fixture(env, target, 0, previews, release)
    finish_preview(env, previews, first, first_snapshot)
    env.runs.tick()
    env.runs.tick()
    run, middle, middle_snapshot, _ = preview_fixture(env, target, 1, previews, release)
    issues = [dict(severity='major', frame_ids=['sample-1'], observation='The density overlap is obscured.')]
    finish_preview(env, previews, middle, middle_snapshot, issues=issues)
    env.runs.tick()
    correction = children(env, 'film_module_operations')[-1]
    assert correction['request_key'] == f"shot-preview:{middle['id']}:correction"
    assert 'base_module_version_id' not in correction['request']
    assert issues[0]['observation'] in correction['request']['instruction']
    assert correction['request']['predecessor_cut_placement'] == first['cut_placements'][0]
    new_version = finish_module(env, correction['id'])['version_id']
    env.runs.tick()
    run = stored_run(env, target)
    assert run['items'][1]['module_version_id'] == source['items'][1]['module_version_id']
    second = previews.get(OWNER, run['id'], run['items'][1]['shot_preview']['revised_preview_id'])
    second.update(release=release, project_revision=project['revision'])
    assert second['cut_placements'] == first['cut_placements']
    comparison = previews._snapshot(second, run, project)
    finish_preview(env, previews, second, comparison, issues=[] if accept_revision else issues,
        comparison=dict(aligned_frames=[{'time_seconds': .125}], baseline=dict(issues=issues)))
    env.runs.tick()
    run = stored_run(env, target)
    assert run['items'][0]['cut_placement'] == first['cut_placements'][0]
    selected = new_version if accept_revision else source['items'][1]['module_version_id']
    assert run['items'][1]['module_version_id'] == run['items'][1]['shot_preview']['selected_version_id'] == selected
    assert ('cut_placement' in run['items'][1]) is not accept_revision
    successor = children(env, 'film_module_operations')[-1]['request']
    assert successor['predecessor_version_id'] == selected
    assert ('predecessor_cut_placement' in successor) is not accept_revision
