"""Run admission copies only matching stopped WAVs to the new adopted scene IDs."""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError
from agent_service.profiles.video_joint_plan_staged_scenes import ADAPTATION_SCHEMA
from video_workbench.staged_production_reuse import verify_receipt
from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot

from test_production_run_audio_reuse import completed_source, snapshot
from test_production_runs import OWNER, children, wav
from test_production_film_runs import env, finish_module, finish_render


def adopt_fixture(env, version_id, *, remap=False, change_narration=False, change_timing=True):
    """Install the production projection saved by the staged adoption path."""
    project_id = env.project['id']
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, project_id)
        if remap:
            for scene in project['scenes']:
                scene.update(id=str(uuid4()), versions=[], head_audio_version_id=None, head_version_id=None)
            project['scenes'][0]['visual_description'] = '调整由相邻镜头承接的画面。'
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


@pytest.mark.parametrize('hard_cut', [True, False])
def test_requested_final_cut_places_the_original_module_in_the_new_draft(env, monkeypatch, hard_cut):
    import test_production_film_runs as film_fixtures
    from video_workbench.production_refinement_driver import ProductionRefinementDriver
    from agent_service.profiles.video_animation_review import REVIEW_PACKED_PROFILE
    from types import SimpleNamespace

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
    assert render['request']['final_cut_placement'] == placement == render['assembly_manifest']['sources'][-1]['cut_placement']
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
    for invalid in ({key: value for key, value in render['request'].items() if key != 'final_cut_placement'},
                    dict(render['request'], final_cut_placement=dict(placement, target_scene_id='different'))):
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
    assert 'final_cut_placement' not in refined_request
    refined = env.creation.start_render(OWNER, project['id'], refined_request, 'staged-refined-draft')
    assert refined['status'] == 'queued'
    after = snapshot(env)
    for table, rows in original.items():
        assert after[table][:len(rows)] == rows
