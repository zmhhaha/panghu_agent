"""Audio-first native-module orchestration with real local child stores.

Synthetic stopped Agent output and nonmedia bytes test durable custody only;
these fixtures do not call models, render a browser, or claim human approval.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.animation_skills_contract import bundle_files
from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.engines import StopEvidence
from agent_service.profiles import video_animation_film_module as P
from agent_service.profiles.video_animation_review import REVIEW_PACKED_PROFILE
from video_workbench.animation_skill_production import SkillProductionAdapter
from video_workbench.creative_film_module_contract import predecessor_from_package
from video_workbench.explanation_store import scene_visual_binding
from video_workbench.film_creation_store import FilmCreationStore
from video_workbench.hyperframes_film_browser import HOST_NAMES
from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot
from video_workbench.joint_plan_store import JointPlanStore
from video_workbench.production_run_store import ProductionRunStore
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.store import Store
from test_creative_film_module_contract import raw_result, RUNTIME
from test_production_runs import (OWNER, CandidateMotion, CandidateProduction, NarrationPlanner,
                                  children, finish_audio, reject_second_narration, seed)


class CreationFacade:
    """Local readiness and child-store API; no external admission is asserted."""
    def __init__(self, creation):
        self.creation = creation
        self.ready = True
        self.identity = creation.configuration_sha256
        self.cancel_calls = []

    def __getattr__(self, name):
        return getattr(self.creation, name)

    def readiness(self):
        if not self.ready:
            raise ServiceError('film_creation_not_ready', 503)
        return dict(available=True, renderer_mode='hyperframes-film', configuration_sha256=self.identity,
            max_seconds=60, fps=24)

    def freeze_configuration(self, owner, project_id):
        self.creation.store.project(owner, project_id)
        return self.readiness()

    def cancel_module(self, owner, child_id):
        self.cancel_calls.append(('module', child_id))
        return self.creation.cancel_module(owner, child_id)

    def cancel_render(self, owner, child_id):
        self.cancel_calls.append(('render', child_id))
        return self.creation.cancel_render(owner, child_id)


def current_plan_fixture(store, joint, project, *, engines=('html-svg',), final_shot_checks=None):
    """Synthetic current-plan fixture, never a production migration of old jobs."""
    from video_workbench.mixed_rendering import default_choices
    with store.transaction() as db:
        current = store._project(db, OWNER, project['id'])
        for scene in current['scenes']:
            scene.setdefault('joint_plan', {})['rendering_choices'] = default_choices(list(engines))
        if final_shot_checks is not None:
            last_shot = current['scenes'][-1]
            last_shot['joint_plan'].update(spatial_review=final_shot_checks,
                visual_binding_sha256=scene_visual_binding(last_shot), expression='Show the window shadow.',
                visual_style='Natural light', continuity='Hold the camera.', key_points=['Window panes'],
                visual_steps=['Show the floor.'], delivery_note='Read normally.')
        store._save(db, current)
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE project_id=?',
            (joint._binding(current), project['id']))
        return current


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / 'business.db')
    joint = JointPlanStore(store)
    motion, production = CandidateMotion(store), CandidateProduction(store)
    project = seed(store, joint)
    project = current_plan_fixture(store, joint, project)
    renderer = Path(__file__).resolve().parents[2] / 'video_workbench/motion_renderer'
    hosts = {name: (renderer / name).read_bytes() for name in HOST_NAMES}
    host_sha = {name: hashlib.sha256(raw).hexdigest() for name, raw in hosts.items()}
    caps = dict(schema='video.animation-runtime-capabilities.v1', allowed_engines=['html-svg'], assets={},
        runtime_identity=dict(image_digest=RUNTIME['image_digest'], host_sha256=digest(host_sha),
            engine_runtime_sha256=RUNTIME['engine_runtime_sha256'], admission_id='synthetic-run-fixture'))
    creation = FilmCreationStore(store, runtime_capabilities=caps, runtime_fingerprint=RUNTIME,
        host_files=hosts, trusted_host_sha256=host_sha,
        image='registry.internal/renderer:latest@' + RUNTIME['image_digest'], assets={}, enabled=True)
    facade = CreationFacade(creation)
    runs = ProductionRunStore(store, joint, motion, production, film_creation=facade)
    adapter = SkillProductionAdapter(lambda _: [], None, tmp_path / 'skills.db')
    return SimpleNamespace(store=store, joint=joint, motion=motion, production=production, project=project,
        creation=creation, facade=facade, runs=runs, adapter=adapter, path=tmp_path)


def begin(env, key='native-film-run-test'):
    project = env.store.project(OWNER, env.project['id'])
    return env.runs.start(OWNER, project['id'], dict(expected_revision=project['revision'],
        joint_plan_version_id='adopted-plan-1'), key)


def audio_phase(env, *, seconds=(1, 2)):
    for duration in seconds:
        env.runs.tick()
        assert not children(env, 'film_module_operations')
        finish_audio(env, children(env, 'audio_operations')[-1]['id'], duration)
    env.runs.tick()


def test_narration_resume_preserves_film_inputs_and_advances_to_module(env, monkeypatch):
    run, failed, project = reject_second_narration(env)
    env.runs.resume_narration(OWNER, run['id'], project['revision'], 1.04, 'film-narration-resume', NarrationPlanner())
    original_start = env.store.start_audio

    def fail_before_admission(*args, **kwargs):
        raise RuntimeError('response interrupted before local admission')

    monkeypatch.setattr(env.store, 'start_audio', fail_before_admission)
    env.runs.tick()
    assert len(children(env, 'audio_operations')) == 2
    monkeypatch.setattr(env.store, 'start_audio', original_start)
    recovered = ProductionRunStore(env.store, env.joint, env.motion, env.production, film_creation=env.facade)
    recovered.tick()
    replacement = children(env, 'audio_operations')[-1]
    assert replacement['id'] != failed['id']
    assert replacement['provider_speed'] == 1.04
    finish_audio(env, replacement['id'])
    recovered.tick()
    final = recovered.get(OWNER, run['id'])
    assert final['phase'] == 'module'
    assert final['items'][0]['audio_version_id'] == run['items'][0]['audio_version_id']
    assert len(children(env, 'film_module_operations')) == 1


def test_resume_expired_unregistered_resource_plan_keeps_recordings_and_graph(env):
    run = begin(env)
    for duration in (1, 2):
        env.runs.tick()
        finish_audio(env, children(env, 'audio_operations')[-1]['id'], duration)
    with env.store.transaction() as db:
        stored = env.runs._read(db, run['id'], OWNER)
        stored['resource_plan']['deadline_at'] = time.time() - 1
        original_request = deepcopy(stored['resource_plan'])
        stored['resource_plan_registration']['request_sha256'] = digest(original_request)
        env.runs._write(db, stored)
    env.runs.tick()
    failed = env.runs.get(OWNER, run['id'])
    assert failed['status'] == 'failed' and failed['error'] == 'resource_plan_deadline_expired'
    assert failed['resource_plan_registration']['status'] == 'pending'
    with pytest.raises(ServiceError, match='resource_plan_not_found'):
        env.runs.resource_stage.ledger.get(OWNER, run['id'])

    revision = env.store.project(OWNER, env.project['id'])['revision']
    result = env.runs.resume_resources(OWNER, run['id'], revision, 'resource-resume')
    assert result['id'] == run['id'] and result['status'] == 'queued'
    assert result['items'] == failed['items']
    checkpoint = result['resource_deadline_resumes'][0]
    assert checkpoint['previous_request_sha256'] == digest(original_request)
    assert checkpoint['deadline_at'] > time.time()
    assert env.runs.resume_resources(OWNER, run['id'], revision, 'resource-resume') == result

    env.runs.tick()
    after = env.runs.get(OWNER, run['id'])
    assert after['phase'] == 'module'
    assert len(children(env, 'audio_operations')) == 2
    ledger = env.runs.resource_stage.ledger.get(OWNER, run['id'])
    assert ledger['request_sha256'] == checkpoint['request_sha256']
    assert ledger['budget'] == original_request['budget']
    assert {key: node['definition'] for key, node in ledger['nodes'].items()} == {
        node['id']: node for node in original_request['nodes']}


def test_resume_resources_rejects_existing_ledger_even_if_registration_is_pending(env):
    run = begin(env)
    with env.store.transaction() as db:
        stored = env.runs._read(db, run['id'], OWNER)
        stored.update(status='failed', error='resource_plan_deadline_expired', finished_at=time.time())
        original_request = deepcopy(stored['resource_plan'])
        stored['resource_plan']['deadline_at'] = time.time() - 1
        stored['resource_plan_registration']['request_sha256'] = digest(stored['resource_plan'])
        env.runs._write(db, stored)
    env.runs.resource_stage.ledger.create(OWNER, env.project['id'], run['id'], original_request)
    revision = env.store.project(OWNER, env.project['id'])['revision']
    with pytest.raises(ServiceError, match='production_run_resources_already_started'):
        env.runs.resume_resources(OWNER, run['id'], revision, 'resource-resume')
    assert env.runs.get(OWNER, run['id'])['status'] == 'failed'


def finish_module(env, operation_id):
    pending = env.creation.operation('module', operation_id)
    task = pending['document']['core_task']
    delivery = env.adapter.freeze(OWNER, 'video-film-module:' + operation_id, task,
        task['constraints']['allowed_engines'])
    prepared = env.creation.prepare_module(operation_id, env.adapter)
    document = prepared['document']
    files = [InlineFile.from_bytes(P.INPUT_NAME, canonical_bytes(document)),
        *bundle_files(delivery['catalog'], delivery['packages'])]
    workspace = env.path / ('agent-output-' + operation_id)
    for item in files:
        path = workspace / 'inputs' / item.name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item.content())
    (workspace / 'output.json').write_bytes(canonical_bytes(raw_result(document)))
    attempt = str(uuid4())
    if document.get('schema') == 'video.animation-film-module-input.v2':
        from agent_service.profiles.video_animation_film_module_mixed import VideoAnimationFilmModuleMixedProfile
        handler = VideoAnimationFilmModuleMixedProfile()
    else:
        handler = P.VideoAnimationFilmModuleProfile()
    envelope = SimpleNamespace(profile=handler.name, profile_revision='1', attempt_id=attempt,
        task={'input_sha256': digest(document)}, inputs=files, checkpoint_inputs=[], checkpoint_ref=None)
    proof = StopEvidence(execution_id=attempt, all_writers_stopped=True,
        resource_ids=('synthetic-stopped-module-writer',))
    evidence = handler.create_tool_observer(workspace, envelope.task).finish(attempt)
    artifacts = handler.collect_output_with_host_evidence(workspace, envelope, proof, evidence)
    result, tool_evidence = [json.loads(item.content()) for item in artifacts]
    return env.creation.complete_module(operation_id, dict(result=result, evidence=tool_evidence,
        skill_delivery=delivery))


def module_phase(env):
    for index in range(len(env.project['scenes'])):
        operations = children(env, 'film_module_operations')
        assert len(operations) == index + 1 and not children(env, 'film_render_operations')
        finish_module(env, operations[index]['id'])
        env.runs.tick()


def finish_render(env, operation_id):
    snapshot = env.creation.render_snapshot(operation_id)
    data = b'explicit-nonmedia-whole-film-fixture'
    count = snapshot['clock']['frame_count']
    metadata = dict(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
        snapshot_sha256=snapshot['sha256'], runtime_fingerprint=RUNTIME,
        visual_mode='hyperframes-film', quality='draft', silent=False, subtitles=False,
        audio_sample_rate=48000, audio_channels=2, width=snapshot['width'], height=snapshot['height'],
        fps=24, video_codec='h264', audio_codec='aac', duration_seconds=count / 24,
        expected_duration_seconds=count / 24,
        film_export=dict(bundle_sha256=snapshot['bundle_sha256'], film_sha256=snapshot['film_sha256'],
            project_manifest_sha256=snapshot['project_manifest_sha256'], concatenated_scene_videos=False,
            clock=dict(fps=24, frame_count=count, sample_rate=48000, sample_count=count * 2000),
            **{name: 'b' * 64 for name in ('export_receipt_sha256', 'capture_sha256', 'audio_mix_sha256',
                'job_result_sha256', 'job_binding', 'admission_sha256')},
            **({'production_timeline_sha256': snapshot['production_timeline_sha256']}
               if snapshot.get('production_timeline_sha256') else {})))
    return env.creation.complete_render(operation_id, metadata, data)


def test_all_recordings_then_exact_native_modules_then_one_film_without_old_motion_or_adoption(env):
    before = deepcopy(env.store.project(OWNER, env.project['id']))
    run = begin(env)
    assert run['renderer_mode'] == run['draft_render_source'] == 'hyperframes-film'
    audio_phase(env)
    state = env.runs.get(OWNER, run['id'])
    assert state['phase'] == 'module' and state['voice'] == 'zm_yunjian'
    first = children(env, 'film_module_operations')[0]
    assert first['request']['predecessor_version_id'] is None
    assert len(children(env, 'audio_operations')) == 2
    assert first['request']['film']['total_seconds'] == 4.5
    finish_module(env, first['id'])
    env.runs.tick()
    second = children(env, 'film_module_operations')[1]
    first_done = env.creation.get_module(OWNER, first['id'])
    assert second['request']['predecessor_version_id'] == first_done['version_id']
    assert second['document']['core_task']['film_context']['predecessor'] == predecessor_from_package(
        env.creation.module_package(OWNER, first_done['version_id']))
    assert second['request']['film'] == first['request']['film']
    finish_module(env, second['id'])
    env.runs.tick()
    render = children(env, 'film_render_operations')[0]
    assert render['request']['production_timeline_sha256'] == state['production_timeline_sha256']
    snapshot = env.creation.render_snapshot(render['id'])
    assert snapshot['production_timeline_sha256'] == state['production_timeline_sha256']
    files = decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'],
        runtime_fingerprint=RUNTIME, trusted_host_sha256=env.creation.hosts, image=env.creation.image)
    assert len(snapshot['module_sha256']) == 2 and len(snapshot['recording_sha256']) == 2
    assert not any(name.endswith('.mp4') for name in files)
    for index, version in enumerate(state['items']):
        assert files[f'project/recordings/{index:03d}.wav'] == env.store.audio_version(
            OWNER, version['audio_version_id'])['data']
    finish_render(env, render['id'])
    env.runs.tick()
    result = env.runs.get(OWNER, run['id'])
    completed_render = env.creation.operation('render', render['id'])
    assert completed_render['result']['film_export']['production_timeline_sha256'] == \
        state['production_timeline_sha256']
    assert result['film_export_timeline_sha256'] == state['production_timeline_sha256']
    assert result['status'] == result['phase'] == 'completed'
    assert result['draft_render_id'] == render['id'] and result['review_status'] == 'not_reviewed'
    assert result['selection'] == 'draft_only' and result['progress'] == {'done': 5, 'total': 5}
    assert all(item['module_version_id'] and item['module_status'] == 'completed' for item in result['items'])
    assert all(item['motion_version_id'] is None and item['motion_operation_id'] is None for item in result['items'])
    assert not children(env, 'motion_operations') and not children(env, 'video_renders')
    after = env.store.project(OWNER, env.project['id'])
    assert [scene['head_audio_version_id'] for scene in after['scenes']] == [None, None]
    assert [scene['narration'] for scene in after['scenes']] == [scene['narration'] for scene in before['scenes']]


@pytest.fixture
def spatial_film(env):
    checks = [dict(id='lighting', description='The shadow lands on the floor and follows the window panes.')]
    env.project = current_plan_fixture(env.store, env.joint, env.project, final_shot_checks=checks)
    return env


def test_critical_shot_cannot_start_without_the_preflight_path(spatial_film):
    with pytest.raises(ServiceError, match='production_shot_spatial_review_unavailable'):
        begin(spatial_film)
    assert not children(spatial_film, 'audio_operations')


@pytest.mark.parametrize(('outcome', 'manual'), [
    ('passed', False), ('worker_failed', False), ('stale_version', False), ('passed', True)])
def test_draft_requires_a_passing_spatial_review_of_the_actual_selected_module(spatial_film, outcome, manual):
    env = spatial_film
    if manual:
        with env.store.transaction() as db:
            project = env.store._project(db, OWNER, env.project['id'])
            project['workflow_mode'] = 'manual'
            env.store._save(db, project)
    env.facade.git_preview_available = True
    previews = ProductionShotPreviews(env.store, env.facade, SimpleNamespace(profile=REVIEW_PACKED_PROFILE))
    env.runs.shot_previews = previews
    run = begin(env)
    audio_phase(env)
    if manual:
        assert run['workflow_stages'] == ['audio', 'shots', 'preview', 'draft', 'review']
        env.runs.approve_checkpoint(OWNER, run['id'], 'audio')
        env.runs.tick()
    module_phase(env)
    if manual:
        assert env.runs.get(OWNER, run['id'])['workflow_checkpoint'] == 'shots'
        env.runs.approve_checkpoint(OWNER, run['id'], 'shots')
        env.runs.tick()

    state = env.runs.get(OWNER, run['id'])
    assert state['phase'] == 'shot_preview'
    last_shot = state['items'][-1]
    assert last_shot['module_version_id'] and not children(env, 'film_render_operations')
    preview = previews.get(OWNER, run['id'], last_shot['shot_preview']['preview_id'])
    assert preview['required_visual_checks'] == env.project['scenes'][-1]['joint_plan']['spatial_review']
    if outcome == 'worker_failed':
        preview.update(status='failed', error='worker_output_invalid', stop_proven=True)
    else:
        # Supply a synthetic authoritative review without invoking the renderer or model.
        clip = dict(version_id=preview['id'], sha256='a' * 64)
        snapshot_manifest = dict(shot_start_frame=42, shot_end_frame=108, incoming_transition=None,
            frame_window=dict(start_frame=42, end_frame=108), source_clock=dict(fps=24, frame_count=108))
        preview.update(status='completed', stop_proven=True, clip=clip, snapshot_manifest=snapshot_manifest,
            review_progress=dict(state='completed', clip=dict(state='completed', issues=[], source=clip,
                frames=[dict(frame_id='frame-01', absolute_seconds=2.0)],
                visual_checks=[dict(id='lighting', status='passed', frame_ids=['frame-01'],
                                    reason='The rendered shadow follows the window panes.')])))
        if outcome == 'stale_version':
            preview['version_id'] = 'different-module-version'
    with env.store.transaction() as db:
        previews._save(db, preview)

    env.runs.tick()
    if manual:
        assert env.runs.get(OWNER, run['id'])['workflow_checkpoint'] == 'preview'
        assert not children(env, 'film_render_operations')
        env.runs.approve_checkpoint(OWNER, run['id'], 'preview')
        env.runs.tick()
    current = env.runs.get(OWNER, run['id'])
    renders = children(env, 'film_render_operations')
    if outcome == 'passed':
        assert current['phase'] == 'draft' and len(renders) == 1
    else:
        assert current['status'] == 'failed' and current['phase'] == 'shot_preview'
        assert current['error'] == 'production_shot_spatial_review_required'
        assert not renders


def deadline_cancel_module(env, operation, *, requested=False):
    with env.store.transaction() as db:
        operation = deepcopy(operation)
        operation.update(status='cancelled', stop_proven=True, submit_attempted=True,
            job_id=str(uuid4()), cancel_requested=requested, cancel_attempts=1,
            next_cancel_at=operation['deadline_at'] + 2,
            finished_at=operation['deadline_at'] + 3)
        db.execute('UPDATE film_module_operations SET document=? WHERE id=?',
                   (json.dumps(operation), operation['id']))
    env.runs.tick()


def test_retry_deadline_cancelled_module_preserves_recordings_and_completed_prefix(env):
    run = begin(env)
    audio_phase(env)
    first = children(env, 'film_module_operations')[0]
    finish_module(env, first['id'])
    env.runs.tick()
    second = children(env, 'film_module_operations')[1]
    deadline_cancel_module(env, second)
    failed = env.runs.get(OWNER, run['id'])
    assert failed['error'] == 'production_run_child_cancelled'
    revision = env.store.project(OWNER, env.project['id'])['revision']

    queued = env.runs.retry_module(OWNER, run['id'], revision, 'stopped-module-retry')
    assert queued['status'] == 'queued' and queued['items'][0] == failed['items'][0]
    assert queued['items'][1]['audio_version_id'] == failed['items'][1]['audio_version_id']
    assert queued['module_retries'][0]['previous_operation_id'] == second['id']
    assert env.runs.retry_module(OWNER, run['id'], revision, 'stopped-module-retry') == queued
    env.runs.tick()

    operations = children(env, 'film_module_operations')
    assert len(operations) == 3
    replacement = operations[-1]
    assert replacement['id'] != second['id']
    assert replacement['request'] == second['request']
    assert replacement['request_key'] == queued['module_retries'][0]['replacement_intent_key']
    assert len(children(env, 'audio_operations')) == 2
    deadline_cancel_module(env, replacement)
    with pytest.raises(ServiceError, match='production_run_module_retry_exhausted'):
        env.runs.retry_module(OWNER, run['id'], revision, 'another-module-retry')


def test_retry_module_rejects_explicit_child_cancel(env):
    run = begin(env)
    audio_phase(env)
    first = children(env, 'film_module_operations')[0]
    deadline_cancel_module(env, first, requested=True)
    revision = env.store.project(OWNER, env.project['id'])['revision']
    with pytest.raises(ServiceError, match='production_run_module_deadline_stop_unverified'):
        env.runs.retry_module(OWNER, run['id'], revision, 'stopped-module-retry')
    assert len(children(env, 'film_module_operations')) == 1


@pytest.mark.parametrize('phase', ['module', 'render'])
def test_lost_local_child_response_restart_finds_same_frozen_intent_without_reissue(env, monkeypatch, phase):
    run = begin(env)
    original = env.facade.start_module if phase == 'module' else env.facade.start_render
    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('lost after the local transaction committed')
    if phase == 'module':
        monkeypatch.setattr(env.facade, 'start_module', lost)
    audio_phase(env)
    if phase == 'render':
        monkeypatch.setattr(env.facade, 'start_render', lost)
        module_phase(env)
    table = 'film_module_operations' if phase == 'module' else 'film_render_operations'
    count = len(children(env, table))
    recovered = ProductionRunStore(env.store, env.joint, env.motion, env.production, film_creation=env.facade)
    recovered.tick()
    assert len(children(env, table)) == count
    assert recovered.get(OWNER, run['id'])['status'] == 'running'
    with env.store.transaction() as db:
        document = recovered._read(db, run['id'])
    for intent in document['intents'].values():
        assert set(intent['request']) == {'expected_revision'}
        assert 'film' not in intent and 'module' not in intent


def test_unavailable_start_rejects_before_recordings_and_historical_replay_keeps_mode(env):
    env.facade.ready = False
    with pytest.raises(ServiceError, match='not_ready'):
        begin(env)
    assert not children(env, 'audio_operations')
    env.facade.ready = True
    historical = ProductionRunStore(env.store, env.joint, env.motion, env.production)
    # Create a truthful synthetic historical source before replaying it through
    # the current facade; no production plan is silently migrated.
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        for scene in project['scenes']:
            scene['joint_plan'].pop('rendering_choices')
        env.store._save(db, project)
    project = env.store.project(OWNER, env.project['id'])
    request = dict(expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1')
    old = historical.start(OWNER, env.project['id'], request, 'historical-run-key')
    env.facade.ready = False
    replay = env.runs.start(OWNER, env.project['id'], request, 'historical-run-key')
    assert replay['id'] == old['id'] and replay['renderer_mode'] is None
    env.runs.tick()
    assert not children(env, 'film_module_operations')
    assert len(children(env, 'audio_operations')) == 1


def test_configuration_change_stops_new_module_after_recordings_without_legacy_fallback(env):
    run = begin(env)
    audio_phase(env)
    first = children(env, 'film_module_operations')[0]
    finish_module(env, first['id'])
    env.facade.identity = 'c' * 64
    env.runs.tick()
    state = env.runs.get(OWNER, run['id'])
    assert state['status'] == 'failed' and state['error'] == 'production_run_film_configuration_changed'
    assert len(children(env, 'film_module_operations')) == 1
    assert not children(env, 'motion_operations') and not children(env, 'film_render_operations')


def test_full_film_over_runtime_limit_is_rejected_after_measuring_original_recordings(env):
    run = begin(env)
    audio_phase(env, seconds=(30, 30))
    state = env.runs.get(OWNER, run['id'])
    assert state['status'] == 'failed' and state['error'] == 'production_run_film_too_long'
    assert not children(env, 'film_module_operations') and not children(env, 'motion_operations')


def test_clearly_overlong_confirmed_plan_is_rejected_before_any_paid_child(env):
    env.project = current_plan_fixture(env.store, env.joint, seed(env.store, env.joint, count=13))  # 13 planned scenes * 8s.
    with pytest.raises(ServiceError, match='production_run_film_plan_too_long'):
        begin(env)
    assert not children(env, 'audio_operations')
    assert not children(env, 'film_module_operations') and not children(env, 'film_render_operations')


@pytest.mark.parametrize('phase', ['module', 'render'])
def test_cancel_tracks_unknown_child_until_original_stop_is_proven(env, phase):
    run = begin(env)
    audio_phase(env)
    if phase == 'render':
        module_phase(env)
    table = 'film_module_operations' if phase == 'module' else 'film_render_operations'
    child = children(env, table)[-1]
    env.creation.claim_submission(phase, child['id'])
    state = env.runs.cancel(OWNER, run['id'])
    assert state['status'] == 'running' and state['draining'] is True
    assert state['blocked_reason'] == 'production_run_cancellation_pending'
    assert (phase, child['id']) in env.facade.cancel_calls
    env.runs.tick()
    assert len(children(env, table)) == (1 if phase == 'module' else 1)
    env.creation.update_operation(phase, child['id'], status='cancelled', stop_proven=True)
    env.runs.tick()
    state = env.runs.get(OWNER, run['id'])
    assert state['status'] == 'cancelled' and state['draining'] is False
    assert not children(env, 'motion_operations') and not children(env, 'video_renders')
