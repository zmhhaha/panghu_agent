"""Audio-first durable orchestration, independent of external model providers."""
from copy import deepcopy
import hashlib
import io
import json
from types import SimpleNamespace
from uuid import uuid4
import wave

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError, digest
from video_workbench.app import create_app
from video_workbench.joint_plan_store import JointPlanStore
from video_workbench.motion_store import MotionStore
from video_workbench.production import Production
from video_workbench.production_layers import ProductionLayerStore
from video_workbench.production_references import (SOURCE_IDENTITY_FIELDS,
    ProductionReferenceStore)
from video_workbench.production_run_store import ProductionRunStore
from video_workbench.production_run_workflow import ProductionRunWorkflow
from video_workbench.speech import inspect_wav
from video_workbench.store import Store


OWNER = 'local-developer'


def seed(store, joint, count=2):
    project = store.create_project(OWNER, dict(title='粒子如何扩散', script='先观察整体，再观察粒子。',
        style='同一水杯', production_mode='motion'))
    for i in range(count):
        project = store.save_scene(OWNER, project['id'], dict(title=f'片段{i}', narration=f'第{i}段  原文。',
            visual_description='随粒子运动观察密度变化', duration_seconds=8, format='html'))
    with store.transaction() as db:
        project = store._project(db, OWNER, project['id'])
        project['joint_plan'] = dict(version_id='adopted-plan-1', visual_style='连续水杯')
        for scene in project['scenes']:
            scene['leading_seconds'], scene['trailing_seconds'] = .25, .5
        db.execute('INSERT INTO joint_plan_heads VALUES (?, ?, ?, ?)',
            (OWNER, project['id'], 'adopted-plan-1', joint._binding(project)))
        store._save(db, project)
    return store.project(OWNER, project['id'])


class CandidateMotion:
    """Local admission fake: persistent child keys and exact candidate pairs."""
    def __init__(self, store):
        self.store = store
        self.real = MotionStore(store)

    def start_candidate(self, owner, scene_id, request, idem, *, audio_version_id, film_context=None):
        with self.store.transaction() as db:
            row = db.execute('SELECT document FROM motion_operations WHERE owner=? AND idem=?', (owner, idem)).fetchone()
            if row:
                return json.loads(row[0])
        project_id = self.store.scene_project(owner, scene_id)
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            self.store._revision(project, request['expected_revision'])
            op = dict(id=str(uuid4()), owner=owner, project_id=project_id, scene_id=scene_id,
                status='queued', version_id=None, audio_version_id=audio_version_id, error=None,
                cancel_requested=False, request=request)
            if film_context is not None:
                op.update(film_context=film_context, film_context_sha256=digest(film_context))
            db.execute('INSERT INTO motion_operations VALUES (?, ?, ?, ?, ?, ?, ?)',
                (op['id'], owner, project_id, scene_id, idem, digest(request), json.dumps(op)))
            self.store._save(db, project)
            return op

    def candidate_version(self, owner, version_id, audio_version_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT document FROM motion_versions WHERE id=? AND owner=?', (version_id, owner)).fetchone()
            assert row
            version = json.loads(row[0])
            assert version['audio_version_id'] == audio_version_id
            return version

    def continuity_predecessor(self, owner, version_id, audio_version_id):
        return self.candidate_version(owner, version_id, audio_version_id)['predecessor_export']

    def cancel(self, owner, op_id):
        with self.store.transaction() as db:
            op = self.real._op(db, op_id, owner)
            op['status'], op['cancel_requested'], op['error'] = 'cancelled', True, None
            self.real._write_op(db, op)

    def finish(self, op_id):
        with self.store.transaction() as db:
            op = self.real._op(db, op_id)
            version = dict(id=str(uuid4()), project_id=op['project_id'], scene_id=op['scene_id'],
                audio_version_id=op['audio_version_id'], stale=False)
            if op.get('film_context'):
                context = op['film_context']
                version.update(film_context_sha256=digest(context), predecessor_export=dict(
                    scene_id=op['scene_id'], motion_version_id=version['id'], input_sha256='a' * 64,
                    result_sha256='b' * 64, source_sha256='c' * 64,
                    source_summary=dict(engine='html-svg', strategy=dict(description='Synthetic source', tradeoffs='Fixture only'),
                                        files_sha256={'scene.html': 'd' * 64}),
                    handoff=dict(schema='video.scene-handoff.v1', film_sha256=context['film_sha256'],
                        scene_id=op['scene_id'], objects=[], entry_state='前一状态', exit_state='后一状态',
                        camera='同一相机', transition_intent='继续运动')))
            op.update(status='completed', error=None, version_id=version['id'])
            db.execute('INSERT INTO motion_versions VALUES (?, ?, ?, ?, ?, ?)',
                (version['id'], op['owner'], op['project_id'], op['scene_id'], op_id, json.dumps(version)))
            self.real._write_op(db, op)
            project = self.store._project(db, op['owner'], op['project_id'])
            self.store._save(db, project)


class CandidateProduction:
    def __init__(self, store):
        self.store = store
        self.real = Production(store)

    def start_candidate_render(self, owner, project_id, request, idem):
        with self.store.transaction() as db:
            row = db.execute('SELECT document FROM video_renders WHERE owner=? AND idem=?', (owner, idem)).fetchone()
            if row:
                return json.loads(row[0])
            job = dict(id=str(uuid4()), status='queued', error=None, owner=owner,
                project_id=project_id, purpose='draft', request=request)
            db.execute('INSERT INTO video_renders VALUES (?, ?, ?, ?, ?, ?, ?, NULL)',
                (job['id'], owner, project_id, idem, digest(request), json.dumps(job), json.dumps(request)))
            return job

    def cancel(self, owner, job_id):
        return self.real.cancel(owner, job_id)


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / 'production.db')
    joint = JointPlanStore(store)
    motion, production = CandidateMotion(store), CandidateProduction(store)
    runs = ProductionRunStore(store, joint, motion, production)
    project = seed(store, joint)
    return SimpleNamespace(store=store, joint=joint, motion=motion, production=production, runs=runs, project=project)


def begin(env, key='production-test-key'):
    return env.runs.start(OWNER, env.project['id'], dict(expected_revision=env.project['revision'],
        joint_plan_version_id='adopted-plan-1'), key)


def wav(seconds=1):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(8000)
        stream.writeframes(b'\x01\x00' * round(8000 * seconds))
    return buffer.getvalue()


def finish_audio(env, op_id, seconds=1):
    op = env.store.claim_audio(op_id)
    assert op is not None
    data = wav(seconds)
    env.store.finish_audio(op_id, audio=SimpleNamespace(data=data, sha256=hashlib.sha256(data).hexdigest(),
        input_sha256=op['provider_input_sha256']))


def children(env, table):
    with env.store.transaction() as db:
        return [json.loads(row[0]) for row in db.execute('SELECT document FROM ' + table + ' ORDER BY rowid')]


def complete_audio_phase(env):
    for i in range(len(env.project['scenes'])):
        env.runs.tick()
        assert not children(env, 'motion_operations')
        finish_audio(env, children(env, 'audio_operations')[-1]['id'], seconds=1 + i)
    env.runs.tick()


def seed_storyboard(env, *, estimated=2):
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        first, second = project['scenes']
        first['duration_seconds'] = 1
        second.update(narration='SDK 和 PTY。', duration_seconds=estimated,
                      speech_settings=dict(pronunciation={'SDK': 'S D K。先看'}))
        project['workflow_mode'] = 'manual'
        offset = len(first['narration'])
        mapping = []
        shots = []
        for index, (scene, start, end, source_start) in enumerate((
                (first, 0, 1, 0), (second, 1, 1 + estimated, offset))):
            shot_id = f'shot-{index}'
            mapping.append(dict(project_scene_id=scene['id'], segment_id='segment-a', shot_ids=[shot_id],
                narration_sha256='a' * 64, narration_start=source_start,
                narration_end=source_start + len(scene['narration']), start_seconds=start, end_seconds=end))
            shots.append(dict(segment_id='segment-a', shot_id=shot_id, start_seconds=start, end_seconds=end,
                technique_priority='key', cue=dict(id=f'cue-{index}', start=source_start, end=source_start + 3,
                excerpt=scene['narration'][:3], at_seconds=start + .25)))
        project['joint_plan']['scene_adaptation'] = dict(scenes=mapping, storyboard_shots=shots)
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE owner=? AND project_id=?',
            (env.joint._binding(project), OWNER, project['id']))
        env.store._save(db, project)
    env.project = env.store.project(OWNER, env.project['id'])


def storyboard_alignment(store, item, words, *, onset=.25):
    from video_workbench.word_alignment import build_word_alignment

    version = item['audio_version_id']
    view = store.audio_word_alignment(OWNER, version)
    return build_word_alignment(view['beats'], view['audio_sha256'], item['audio_seconds'],
        [dict(text=word, start_time=onset + index * .2, end_time=onset + .1 + index * .2)
         for index, word in enumerate(words)],
        dict(kind='forced_alignment', provider='fixture', model='alignment', version='1'))


def import_storyboard_alignment(store, item, words):
    return store.import_audio_word_alignment(OWNER, item['audio_version_id'], storyboard_alignment(store, item, words))


def test_staged_narration_checkpoint_waits_for_exact_current_recordings_and_persists_cues(env):
    seed_storyboard(env)
    run_id = begin(env)['id']
    complete_audio_phase(env)
    pending = env.runs.get(OWNER, run_id)
    assert pending['workflow_checkpoint'] == 'audio'
    assert pending['staged_narration']['reason'] == 'production_run_narration_alignment_pending'
    assert not children(env, 'motion_operations')
    with pytest.raises(ServiceError, match='production_run_narration_alignment_pending'):
        env.runs.approve_checkpoint(OWNER, run_id, 'audio')

    for item, words in zip(pending['items'], (['第0段', '原文'], ['SDK', '先看', '和PTY'])):
        assert import_storyboard_alignment(env.store, item, words)['status'] == 'available'
    env.runs = ProductionRunStore(env.store, env.joint, env.motion, env.production)
    env.runs.tick()
    ready = env.runs.get(OWNER, run_id)['staged_narration']
    assert ready['status'] == 'ready'
    assert ready['scenes'][1]['cues'][0]['production_seconds'] == 2.25
    with env.store.transaction() as db:
        records = db.execute('SELECT document FROM production_run_narration_evidence WHERE run_id=?',
                             (run_id,)).fetchall()
        assert len(records) == 2
        documents = [json.loads(row['document']) for row in records]
        assert any(len(row['resolution']['text_map']['spans']) == 2 for row in documents)

    accepted = env.runs.approve_checkpoint(OWNER, run_id, 'audio')
    assert accepted['staged_narration']['approved_sha256'] == digest(ready['scenes'])
    env.runs.tick()
    authored = children(env, 'motion_operations')[0]['request']
    assert '"recording_seconds":0.25' in authored['instruction']
    assert '"shot_id":"shot-0"' in authored['instruction']


def test_staged_recording_duration_deviation_remains_at_audio_checkpoint(env):
    seed_storyboard(env, estimated=8)
    run_id = begin(env)['id']
    complete_audio_phase(env)
    pending = env.runs.get(OWNER, run_id)
    assert pending['status'] == 'running' and pending['workflow_checkpoint'] == 'audio'
    evidence = pending['staged_narration']
    assert evidence['reason'] == 'production_run_narration_out_of_tolerance'
    assert evidence['scenes'][1]['duration']['recorded_seconds'] == 2
    assert evidence['scenes'][1]['duration']['tolerance_seconds'] == 1.2
    with pytest.raises(ServiceError, match='production_run_narration_out_of_tolerance'):
        env.runs.approve_checkpoint(OWNER, run_id, 'audio')
    env.runs.cancel(OWNER, run_id)
    env.runs.tick()
    assert env.runs.get(OWNER, run_id)['status'] == 'cancelled'


def test_staged_audio_realigns_exact_recording_and_freezes_the_reviewed_result(env):
    seed_storyboard(env)
    run_id = begin(env)['id']
    complete_audio_phase(env)
    first, second = env.runs.get(OWNER, run_id)['items']
    import_storyboard_alignment(env.store, first, ['第0段', '原文'])
    original = import_storyboard_alignment(env.store, second, ['SDK先看和PTY'])
    env.runs.tick()
    version = second['audio_version_id']
    evidence = env.runs.get(OWNER, run_id)['staged_narration']['scenes'][1]
    assert evidence['cues'][0]['reason'] == 'word_anchor_unit_boundary_unsupported'
    corrected = storyboard_alignment(env.store, second, ['SDK', '先看', '和PTY'], onset=.4)
    body = dict(expected_binding_sha256=evidence['binding_sha256'], alignment=corrected)
    with pytest.raises(ServiceError, match='not_found'):
        env.runs.import_staged_word_alignment('another-owner', run_id, version, body)
    with pytest.raises(ServiceError, match='not_found'):
        env.runs.import_staged_word_alignment(OWNER, run_id, str(uuid4()), body)

    app = create_app(db_path=env.store.path, local_mode=True, background=False)
    path = f'/api/v1/production-runs/{run_id}/audio-versions/{version}/word-alignment'
    with TestClient(app, base_url='http://127.0.0.1') as client:
        csrf = client.get('/api/session').json()['csrf_token']
        headers = {'X-CSRF-Token': csrf, 'Origin': 'http://127.0.0.1'}
        assert client.post(path, json=body).status_code == 403
        saved = client.post(path, json=body, headers=headers)
        assert saved.status_code == 200
        assert client.post(path, json=body, headers=headers).json() == saved.json()
        changed = saved.json()['staged_narration']
        assert changed['status'] == 'ready'
        assert changed['scenes'][1]['cues'][0]['production_seconds'] == pytest.approx(2.4)
        assert env.store.audio_word_alignment(OWNER, version) == original

        alternate = storyboard_alignment(env.store, second, ['SDK', '先看', '和PTY'], onset=.5)
        assert client.post(path, json=dict(body, alignment=alternate), headers=headers).status_code == 409
        current = dict(expected_binding_sha256=changed['scenes'][1]['binding_sha256'], alignment=alternate)
        revised = client.post(path, json=current, headers=headers).json()['staged_narration']
        assert revised['scenes'][1]['cues'][0]['production_seconds'] == pytest.approx(2.5)
        assert revised['review_sha256'] != changed['review_sha256']
        approve_path = f'/api/v1/production-runs/{run_id}/workflow/confirm'
        assert client.post(approve_path, json=dict(checkpoint='audio',
            audio_evidence_sha256=changed['review_sha256']), headers=headers).status_code == 409
        accepted = client.post(approve_path, json=dict(checkpoint='audio',
            audio_evidence_sha256=revised['review_sha256']), headers=headers)
        assert accepted.status_code == 200
        assert accepted.json()['staged_narration']['approved_sha256'] == revised['review_sha256']
        assert client.post(path, json=current, headers=headers).status_code == 409

    assert env.store.audio_word_alignment(OWNER, version) == original
    env.runs.tick()
    assert env.runs.get(OWNER, run_id)['staged_narration']['approved_sha256'] == revised['review_sha256']


def test_manual_run_waits_for_each_exact_candidate_across_restart(env):
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        project['workflow_mode'] = 'manual'
        env.store._save(db, project)
    env.project = env.store.project(OWNER, env.project['id'])
    run = begin(env)
    run_id = run['id']
    assert run['workflow_stages'] == ['audio', 'shots', 'draft', 'review']
    complete_audio_phase(env)
    env.runs = ProductionRunStore(env.store, env.joint, env.motion, env.production)
    env.runs.tick()
    assert not children(env, 'motion_operations')
    assert env.runs.get(OWNER, run_id)['workflow_checkpoint'] == 'audio'
    with pytest.raises(ServiceError, match='production_workflow_checkpoint_unavailable'):
        env.runs.approve_checkpoint(OWNER, run_id, 'shots')
    with pytest.raises(ServiceError, match='not_found'):
        env.runs.approve_checkpoint('another-person', run_id, 'audio')

    for _ in range(2):
        accepted = env.runs.approve_checkpoint(OWNER, run_id, 'audio')
        assert accepted['workflow_approved'] == ['audio']
    for _ in env.project['scenes']:
        env.runs.tick()
        env.motion.finish(children(env, 'motion_operations')[-1]['id'])
    env.runs.tick()
    assert not children(env, 'video_renders')
    assert env.runs.get(OWNER, run_id)['workflow_checkpoint'] == 'shots'

    env.runs.approve_checkpoint(OWNER, run_id, 'shots')
    env.runs.tick()
    draft = children(env, 'video_renders')[0]
    draft['status'] = 'completed'
    with env.store.transaction() as db:
        db.execute('UPDATE video_renders SET document=?,data=? WHERE id=?', (json.dumps(draft), b'mp4', draft['id']))
    env.runs.tick()
    env.runs.tick()
    awaiting_draft = env.runs.get(OWNER, run_id)
    assert awaiting_draft['status'] == 'running'
    assert awaiting_draft['workflow_checkpoint'] == 'draft'
    assert awaiting_draft['draft_render_id'] == draft['id']
    assert len(children(env, 'video_renders')) == 1
    env.runs.approve_checkpoint(OWNER, run_id, 'draft')
    env.runs.tick()
    awaiting_review = env.runs.get(OWNER, run_id)
    assert awaiting_review['status'] == 'completed'
    assert awaiting_review['workflow_checkpoint'] == 'review'
    adopted_review = env.runs.approve_checkpoint(OWNER, run_id, 'review')
    assert adopted_review['workflow_checkpoint'] is None
    assert adopted_review['workflow_approved'] == run['workflow_stages']


def test_audio_all_first_then_candidate_motions_and_whole_draft_leave_heads_unchanged(env):
    original = deepcopy(env.store.project(OWNER, env.project['id']))
    run = begin(env)
    complete_audio_phase(env)
    state = env.runs.get(OWNER, run['id'])
    assert state['phase'] == 'motion'
    assert [item['audio_seconds'] for item in state['items']] == [1, 2]
    assert all(item['audio_sha256'] for item in state['items'])
    for i in range(2):
        op = children(env, 'motion_operations')[-1]
        assert op['audio_version_id'] == state['items'][i]['audio_version_id']
        env.motion.finish(op['id'])
        env.runs.tick()
    draft = children(env, 'video_renders')[0]
    assert [pair['scene_id'] for pair in draft['request']['selections']] == [s['id'] for s in original['scenes']]
    with env.store.transaction() as db:
        draft['status'] = 'completed'
        db.execute('UPDATE video_renders SET document=?,data=? WHERE id=?', (json.dumps(draft), b'mp4', draft['id']))
    env.runs.tick()
    result = env.runs.get(OWNER, run['id'])
    assert result['status'] == result['phase'] == 'completed'
    assert result['review_status'] == 'not_reviewed' and result['selection'] == 'draft_only'
    assert result['voice'] == 'zm_yunjian' and result['draft_render_id'] == draft['id']
    current = env.store.project(OWNER, env.project['id'])
    assert [s['head_audio_version_id'] for s in current['scenes']] == [None, None]
    assert [s['narration'] for s in current['scenes']] == [s['narration'] for s in original['scenes']]
    with env.store.transaction() as db:
        assert db.execute('SELECT count(*) FROM motion_heads').fetchone()[0] == 0


def test_replay_after_lost_local_response_and_restart_creates_one_child(env, monkeypatch):
    run = begin(env)
    original = env.store.start_audio
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('response lost after local commit')
    monkeypatch.setattr(env.store, 'start_audio', interrupted)
    env.runs.tick()
    assert len(children(env, 'audio_operations')) == 1
    monkeypatch.setattr(env.store, 'start_audio', original)
    recovered = ProductionRunStore(env.store, env.joint, env.motion, env.production)
    recovered.tick()
    assert len(children(env, 'audio_operations')) == 1
    assert begin(env)['id'] == run['id']
    assert recovered.list(OWNER, env.project['id'])[0]['request_key'] == 'production-test-key'
    finish_audio(env, children(env, 'audio_operations')[0]['id'])
    recovered.tick()
    assert len(children(env, 'audio_operations')) == 2
    with pytest.raises(ServiceError) as error:
        recovered.start(OWNER, env.project['id'], dict(expected_revision=env.project['revision'] + 1,
            joint_plan_version_id='adopted-plan-1'), 'production-test-key')
    assert error.value.code == 'idempotency_conflict'


@pytest.mark.parametrize('change', ['script', 'style', 'order', 'voice', 'pronunciation', 'pause', 'head'])
def test_changed_inputs_stop_new_admission_without_replanning(env, change):
    run = begin(env)
    env.runs.tick()
    with env.store.transaction() as db:
        p = env.store._project(db, OWNER, env.project['id'])
        if change == 'script': p['script'] += '新材料'
        elif change == 'style': p['style'] += '改用线描'
        elif change == 'order': p['scenes'].reverse()
        elif change == 'voice': p['speech_settings'] = dict(voice='zm_yunxi')
        elif change == 'pronunciation': p['scenes'][0]['speech_settings'] = dict(pronunciation={'粒子':'例子'})
        elif change == 'pause': p['scenes'][0]['leading_seconds'] = 1
        else: db.execute('UPDATE joint_plan_heads SET version_id=?', ('new-head',))
        env.store._save(db, p)
    env.runs.tick()
    assert env.runs.get(OWNER, run['id'])['status'] == 'stale'
    assert len(children(env, 'audio_operations')) == 1
    assert children(env, 'audio_operations')[0]['status'] == 'cancelled'
    assert not children(env, 'motion_operations')


def test_cancel_before_admission_and_during_unconfirmed_speech(env):
    run = begin(env)
    result = env.runs.cancel(OWNER, run['id'])
    assert result['status'] == 'cancelled'
    assert not children(env, 'audio_operations')
    env.project = env.store.project(OWNER, env.project['id'])
    run = begin(env, 'production-next-key')
    env.runs.tick()
    op = env.store.claim_audio(children(env, 'audio_operations')[0]['id'])
    result = env.runs.cancel(OWNER, run['id'])
    assert result['status'] == 'running' and result['blocked_reason'] == 'production_run_cancellation_pending'
    env.store.finish_audio(op['id'], interrupted=True)
    env.runs.tick()
    result = env.runs.get(OWNER, run['id'])
    assert result['status'] == 'failed' and result['blocked_reason'] == 'speech_upstream_stop_unconfirmed'
    assert not children(env, 'motion_operations')
    env.project = env.store.project(OWNER, env.project['id'])
    with pytest.raises(ServiceError, match='production_run_in_progress'):
        begin(env, 'production-third-key')


def test_uncertain_speech_is_not_resent_on_restart(env):
    run = begin(env)
    env.runs.tick()
    env.store.claim_audio(children(env, 'audio_operations')[0]['id'])
    env.store.recover_audio_operations()
    recovered = ProductionRunStore(env.store, env.joint, env.motion, env.production)
    recovered.tick()
    recovered.tick()
    result = recovered.get(OWNER, run['id'])
    assert result['status'] == 'failed' and result['error'] == 'speech_submission_uncertain'
    assert len(children(env, 'audio_operations')) == 1 and not children(env, 'motion_operations')


class NarrationPlanner:
    def __init__(self, *, admissible=True, on_plan=None):
        self.admissible = admissible
        self.on_plan = on_plan
        self.calls = []

    def plan(self, text, *, voice, speed):
        self.calls.append((text, voice, speed))
        if self.on_plan is not None:
            self.on_plan()
        return dict(admissible=self.admissible, inference_started=False,
            input_sha256=digest(dict(model='kokoro-rk3588', input=text, voice=voice, speed=speed,
                                     response_format='wav')))


def reject_second_narration(env, *, verified=True):
    run = begin(env)
    env.runs.tick()
    finish_audio(env, children(env, 'audio_operations')[0]['id'])
    env.runs.tick()
    failed = env.store.claim_audio(children(env, 'audio_operations')[1]['id'])
    if verified:
        env.store.finish_audio(failed['id'], error='speech_duration_profile_unsupported',
                              provider_rejection_sha256=failed['provider_input_sha256'])
    else:
        env.store.finish_audio(failed['id'], error='speech_upstream_unavailable')
    env.runs.tick()
    project = env.store.project(OWNER, env.project['id'])
    return env.runs.get(OWNER, run['id']), failed, project


def test_narration_resume_replays_only_stopped_scene_after_restart(env, monkeypatch):
    run, failed, project = reject_second_narration(env)
    assert run['status'] == 'failed'
    completed = run['items'][0]
    revision = project['revision']
    planner = NarrationPlanner()
    queued = env.runs.resume_narration(OWNER, run['id'], revision, 1.04, 'narration-resume', planner)
    assert queued['id'] == run['id'] and queued['status'] == 'queued'
    assert queued['joint_plan_version_id'] == run['joint_plan_version_id']
    assert queued['items'][0] == completed
    assert queued['items'][1]['audio_operation_id'] is None
    assert queued['narration_resumes'][0]['failed_operation_id'] == failed['id']
    assert planner.calls == [(failed['input']['spoken_text'], 'zm_yunjian', 1.04)]
    assert len(children(env, 'audio_operations')) == 2

    original_start = env.store.start_audio

    def lose_response(*args, **kwargs):
        original_start(*args, **kwargs)
        raise RuntimeError('response interrupted after local admission')

    monkeypatch.setattr(env.store, 'start_audio', lose_response)
    env.runs.tick()
    monkeypatch.setattr(env.store, 'start_audio', original_start)
    recovered = ProductionRunStore(env.store, env.joint, env.motion, env.production)
    recovered.tick()
    operations = children(env, 'audio_operations')
    assert len(operations) == 3
    replacement = operations[-1]
    assert replacement['id'] != failed['id'] and replacement['scene_id'] == failed['scene_id']
    assert replacement['provider_speed'] == 1.04
    assert replacement['input_sha256'] == failed['input_sha256']
    assert replacement['provider_input_sha256'] != failed['provider_input_sha256']
    assert recovered.resume_narration(OWNER, run['id'], revision, 1.04, 'narration-resume', planner)['id'] == run['id']
    assert len(planner.calls) == 1
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        recovered.resume_narration(OWNER, run['id'], revision, 1.05, 'narration-resume', planner)

    finish_audio(env, replacement['id'])
    recovered.tick()
    final = recovered.get(OWNER, run['id'])
    assert final['phase'] == 'motion'
    assert final['items'][0]['audio_version_id'] == completed['audio_version_id']
    assert final['items'][1]['audio_version_id'] == children(env, 'audio_operations')[-1]['candidate_id']
    current = env.store.project(OWNER, env.project['id'])
    assert current['scenes'][1]['speech_settings'] == project['scenes'][1]['speech_settings']


def test_narration_resume_requires_stop_and_exact_legacy_reconciliation(env):
    run, failed, project = reject_second_narration(env, verified=False)
    planner = NarrationPlanner()

    def resume():
        return env.runs.resume_narration(OWNER, run['id'], project['revision'], 1.04, 'narration-resume', planner)

    with pytest.raises(ServiceError, match='speech_upstream_stop_unconfirmed'):
        resume()
    with env.store.transaction() as db:
        op = json.loads(db.execute('SELECT document FROM audio_operations WHERE id=?', (failed['id'],)).fetchone()[0])
        op['upstream_stop_confirmed'] = True
        db.execute('UPDATE audio_operations SET document=? WHERE id=?', (json.dumps(op), op['id']))
    with pytest.raises(ServiceError, match='production_run_narration_rejection_unverified'):
        resume()
    assert not planner.calls
    with env.store.transaction() as db:
        op['stop_reconciliation'] = dict(kind='provider_restart_and_exact_preflight',
                                         input_sha256=op['provider_input_sha256'])
        db.execute('UPDATE audio_operations SET document=? WHERE id=?', (json.dumps(op), op['id']))
    assert resume()['status'] == 'queued'


def test_narration_resume_rechecks_revision_after_preflight(env):
    run, _, project = reject_second_narration(env)

    def advance_revision():
        with env.store.transaction() as db:
            current = env.store._project(db, OWNER, project['id'])
            env.store._save(db, current)

    planner = NarrationPlanner(on_plan=advance_revision)
    with pytest.raises(ServiceError, match='revision_conflict'):
        env.runs.resume_narration(OWNER, run['id'], project['revision'], 1.04, 'narration-resume', planner)
    assert env.runs.get(OWNER, run['id']) == run
    assert len(children(env, 'audio_operations')) == 2


def test_active_motion_unknown_submit_recovers_same_child_then_continues(env):
    run = begin(env)
    complete_audio_phase(env)
    op = children(env, 'motion_operations')[0]
    with env.store.transaction() as db:
        op.update(status='submitting', error='submission_uncertain')
        db.execute('UPDATE motion_operations SET document=? WHERE id=?', (json.dumps(op), op['id']))
    recovered = ProductionRunStore(env.store, env.joint, env.motion, env.production)
    recovered.tick()
    state = recovered.get(OWNER, run['id'])
    assert state['status'] == 'running' and state['error'] == 'submission_uncertain'
    assert len(children(env, 'motion_operations')) == 1
    env.motion.finish(op['id'])
    recovered.tick()
    assert len(children(env, 'motion_operations')) == 2
    assert recovered.get(OWNER, run['id'])['items'][0]['motion_version_id']


def test_stale_running_audio_remains_tracked_until_upstream_result(env):
    run = begin(env)
    env.runs.tick()
    op = env.store.claim_audio(children(env, 'audio_operations')[0]['id'])
    with env.store.transaction() as db:
        p = env.store._project(db, OWNER, env.project['id'])
        p['script'] += ' changed'
        env.store._save(db, p)
    env.runs.tick()
    state = env.runs.get(OWNER, run['id'])
    assert state['status'] == 'stale' and state['draining'] is True
    env.store.finish_audio(op['id'], interrupted=True)
    env.runs.tick()
    state = env.runs.get(OWNER, run['id'])
    assert state['draining'] is False and state['blocked_reason'] == 'speech_upstream_stop_unconfirmed'
    assert len(children(env, 'audio_operations')) == 1


def test_measured_audio_plus_pauses_rejects_over_sixty_before_motion(env):
    run = begin(env)
    env.runs.tick()
    finish_audio(env, children(env, 'audio_operations')[0]['id'], 59.5)
    env.runs.tick()
    result = env.runs.get(OWNER, run['id'])
    assert result['status'] == 'failed' and result['error'] == 'motion_scene_duration_exceeded'
    assert not children(env, 'motion_operations')
    env.runs.tick()
    result = env.runs.get(OWNER, run['id'])
    assert result['draining'] is False and result['error'] == 'motion_scene_duration_exceeded'


def test_thirteen_segments_admit_and_total_over_sixty_seconds_reaches_motion(env):
    env.project = seed(env.store, env.joint, count=13)
    run = begin(env)
    assert len(run['items']) == 13
    for i in range(13):
        env.runs.tick()
        assert not children(env, 'motion_operations')
        finish_audio(env, children(env, 'audio_operations')[-1]['id'], seconds=5)
    env.runs.tick()
    state = env.runs.get(OWNER, run['id'])
    assert state['status'] == 'running' and state['phase'] == 'motion'
    assert sum(item['audio_seconds'] + .75 for item in state['items']) == 74.75
    assert len(children(env, 'audio_operations')) == 13
    assert len(children(env, 'motion_operations')) == 1


def test_disabled_admission_keeps_existing_journal_draining(env):
    begin(env)
    workflow = ProductionRunWorkflow(env.runs, enabled=False)
    with pytest.raises(ServiceError, match='production_runs_disabled'):
        workflow.require_enabled()
    workflow.tick()
    assert len(children(env, 'audio_operations')) == 1


def test_film_context_is_one_frozen_clock_and_exact_predecessor_survives_restart(env):
    run = begin(env)
    complete_audio_phase(env)
    first = children(env, 'motion_operations')[0]
    context = first['film_context']
    assert context['current_scene_index'] == 0 and context['predecessor'] is None
    film = context['film']
    assert film['script'] == env.project['script']
    assert [row['scene_id'] for row in film['scenes']] == [s['id'] for s in env.project['scenes']]
    assert film['total_seconds'] == 4.5
    env.motion.finish(first['id'])
    recovered = ProductionRunStore(env.store, env.joint, env.motion, env.production)
    recovered.tick()
    second = children(env, 'motion_operations')[1]
    next_context = second['film_context']
    assert next_context['film'] == film and next_context['film_sha256'] == context['film_sha256']
    assert next_context['current_scene_index'] == 1
    predecessor = next_context['predecessor']
    assert predecessor == env.motion.continuity_predecessor(OWNER,
        recovered.get(OWNER, run['id'])['items'][0]['motion_version_id'], first['audio_version_id'])
    assert 'files' not in predecessor['source_summary'] and 'plan' not in predecessor
    recovered.tick()
    assert len(children(env, 'motion_operations')) == 2
    with env.store.transaction() as db:
        journal = recovered._read(db, run['id'])
    assert 'predecessor' not in journal['intents']['motion:1']
    assert journal['intents']['motion:1']['film_context_sha256'] == digest(next_context)


def test_public_current_status_projects_private_candidates_without_writing_heads(env):
    run = begin(env)
    assert run['current'] is True and run['duration_seconds'] is None
    complete_audio_phase(env)
    env.motion.finish(children(env, 'motion_operations')[0]['id'])
    env.runs.tick()
    state = env.runs.get(OWNER, run['id'])
    assert state['current'] is True and state['duration_seconds'] == 4.5
    assert [item['duration_seconds'] for item in state['items']] == [1.75, 2.75]
    assert [item['candidate_current'] for item in state['items']] == [True, False]
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        project['style'] += '换风格'
        env.store._save(db, project)
        before = env.runs._read(db, run['id'])
    historical = env.runs.list(OWNER, run['project_id'])[0]
    assert historical['current'] is False
    assert all(item['candidate_current'] is False for item in historical['items'])
    with env.store.transaction() as db:
        assert env.runs._read(db, run['id']) == before  # a read never mutates journal state.
        assert db.execute('SELECT count(*) FROM motion_heads').fetchone()[0] == 0


def test_public_duration_accounts_for_frame_padding(env):
    run = begin(env)
    env.runs.tick()
    finish_audio(env, children(env, 'audio_operations')[0]['id'], seconds=1.013)
    env.runs.tick()
    finish_audio(env, children(env, 'audio_operations')[1]['id'], seconds=2.017)
    env.runs.tick()
    first = children(env, 'motion_operations')[0]
    rows = first['film_context']['film']['scenes']
    assert rows[0]['end_seconds'] == 1.7916666666666667
    assert rows[1]['start_seconds'] == rows[0]['end_seconds']
    assert abs(rows[0]['trailing_silence_seconds'] - (rows[0]['end_seconds'] - .25 - 1.013)) < 1e-9
    state = env.runs.get(OWNER, run['id'])
    assert state['duration_seconds'] == first['film_context']['film']['total_seconds']


def test_legacy_frozen_journal_continues_its_original_nonfilm_contract(env):
    run = begin(env)
    with env.store.transaction() as db:
        legacy = env.runs._read(db, run['id'])
        for key in ('continuity_schema', 'film', 'film_sha256'):
            legacy.pop(key)
        legacy['frozen'] = env.runs._freeze(env.project)
        legacy['binding_sha256'] = digest(legacy['frozen'])
        env.runs._write(db, legacy)
    complete_audio_phase(env)
    first = children(env, 'motion_operations')[0]
    assert 'film_context' not in first
    env.motion.finish(first['id'])
    env.runs.tick()
    assert 'film_context' not in children(env, 'motion_operations')[1]
    assert env.runs.get(OWNER, run['id'])['current'] is True


def test_historical_key_replay_after_trash_cannot_admit_or_project_current_work(env):
    run = begin(env)
    env.runs.cancel(OWNER, run['id'])
    project = env.store.project(OWNER, env.project['id'])
    env.store.set_project_deleted(OWNER, project['id'], project['revision'], deleted=True)
    replay = begin(env)
    assert replay['id'] == run['id'] and replay['current'] is False
    assert not children(env, 'audio_operations') and not children(env, 'motion_operations')


def test_three_real_candidates_bind_one_clock_source_handoffs_and_snapshot_chain(tmp_path):
    from video_workbench.motion_timing import MotionTiming
    from video_workbench.creative_snapshot import freeze_snapshot_v4, verify_snapshot_v4
    from test_creative_production import empty_methods, result
    from test_creative_engine_renderer import RUNTIME_V2
    store = Store(tmp_path / 'three-film.db')
    joint, motion = JointPlanStore(store), MotionStore(store)
    production = Production(store, motion_store=motion, motion_timing=MotionTiming(motion),
        motion_enabled=True, motion_renderer=object(), runtime_fingerprint=RUNTIME_V2)
    runs = ProductionRunStore(store, joint, motion, production)
    project = seed(store, joint, count=3)
    local = SimpleNamespace(store=store, joint=joint, motion=motion, production=production, runs=runs, project=project)
    run = begin(local)
    complete_audio_phase(local)
    versions, previous = [], None
    for index in range(3):
        op = motion.active_operations()[0]
        prepared = motion.prepare_creative(op['id'], empty_methods(store))
        context = prepared['document']['film_context']
        assert context['current_scene_index'] == index
        if previous is not None:
            assert context['predecessor'] == previous
            tampered = deepcopy(context)
            tampered['predecessor']['source_sha256'] = 'e' * 64
            with pytest.raises(ServiceError, match='idempotency_conflict'):
                motion.start_candidate(OWNER, op['scene_id'],
                    children(local, 'production_runs')[0]['intents'][f'motion:{index}']['request'],
                    f'production-run:{run["id"]}:motion:{index}', audio_version_id=op['audio_version_id'],
                    film_context=tampered)
            with pytest.raises(ServiceError, match='creative_predecessor_binding_mismatch'):
                motion.start_candidate(OWNER, op['scene_id'],
                    children(local, 'production_runs')[0]['intents'][f'motion:{index}']['request'],
                    f'forged-predecessor-{index}', audio_version_id=op['audio_version_id'], film_context=tampered)
        output = result(prepared['document'])
        output['handoff']['objects'] = [dict(object_id='particle', meaning='同一粒子', appearance='蓝色圆点',
            state=f'第{index}段结束时的位置', source_file='scene.html', source_anchor='id="dot"')]
        output['handoff']['camera'] = '从整体切到局部视角' if index == 1 else '保持对象身份与相机关系'
        completed = motion.complete(op['id'], output)
        version = motion.candidate_version(OWNER, completed['version_id'], op['audio_version_id'])
        assert version['plan']['schema'] == 'video.creative-scene.v4'
        assert version['film_context_sha256'] == digest(context)
        versions.append(version)
        previous = motion.continuity_predecessor(OWNER, version['id'], op['audio_version_id'])
        runs = ProductionRunStore(store, joint, motion, production)  # restart before the next boundary.
        local.runs = runs
        runs.tick()
    state = runs.get(OWNER, run['id'])
    assert state['phase'] == 'draft' and state['duration_seconds'] == 8.25
    with store.transaction() as db:
        snapshot = json.loads(db.execute('SELECT snapshot FROM video_renders WHERE id=?',
                                        (state['draft_render_id'],)).fetchone()[0])
    # Stored snapshots omit WAV payloads; reconstruct the exact records for
    # verification and reject a different first candidate before rendering.
    sources = []
    for version, item, scene in zip(versions, state['items'], project['scenes']):
        timing = production.motion_timing.get_candidate(OWNER, version['id'], item['audio_version_id'])
        sources.append(dict(id=scene['id'], title=scene['title'], narration=scene['narration'],
            visual_mode='creative', audio=store.audio_version(OWNER, item['audio_version_id']),
            leading_seconds=.25, trailing_seconds=.5,
            creative=dict(id=version['id'], package=version['plan'], beats=version['beats'], alignment=timing['alignment'],
                          compiler_version=version['compiler_version'])))
    full = freeze_snapshot_v4(project['id'], snapshot['project_revision'], project['title'], sources,
                              runtime_fingerprint=RUNTIME_V2)
    assert verify_snapshot_v4(full) == full
    changed = deepcopy(sources)
    changed[0]['creative']['id'] = 'unrelated-candidate'
    with pytest.raises(ServiceError, match='creative_film_predecessor_mismatch'):
        freeze_snapshot_v4(project['id'], snapshot['project_revision'], project['title'], changed,
                           runtime_fingerprint=RUNTIME_V2)
    with store.transaction() as db:
        current = store._project(db, OWNER, project['id'])
        current['script'] += '改动总稿'
        store._save(db, current)
        assert db.execute('SELECT count(*) FROM motion_heads').fetchone()[0] == 0
    assert runs.get(OWNER, run['id'])['current'] is False
    assert all(motion.candidate_version(OWNER, version['id'], item['audio_version_id'])['stale']
               for version, item in zip(versions, state['items']))


def test_real_candidate_motion_and_multi_scene_render_snapshot_without_adoption(tmp_path):
    from video_workbench.motion_timing import MotionTiming
    from test_creative_production import empty_methods, result
    from test_creative_engine_renderer import RUNTIME_V2 as RUNTIME
    store = Store(tmp_path / 'real-candidates.db')
    joint = JointPlanStore(store)
    motion = MotionStore(store)
    production = Production(store, motion_store=motion, motion_timing=MotionTiming(motion),
        motion_enabled=True, motion_renderer=object(), runtime_fingerprint=RUNTIME)
    runs = ProductionRunStore(store, joint, motion, production)
    project = seed(store, joint)
    env = SimpleNamespace(store=store, joint=joint, motion=motion, production=production, runs=runs, project=project)
    run = begin(env)
    complete_audio_phase(env)
    for i in range(2):
        op = motion.active_operations()[0]
        assert op['audio_version_id'] == runs.get(OWNER, run['id'])['items'][i]['audio_version_id']
        prepared = motion.prepare_creative(op['id'], empty_methods(store))
        motion.complete(op['id'], result(prepared['document']))
        runs.tick()
    state = runs.get(OWNER, run['id'])
    assert state['phase'] == 'draft' and state['draft_render_id']
    with store.transaction() as db:
        row = db.execute('SELECT document,snapshot FROM video_renders WHERE id=?', (state['draft_render_id'],)).fetchone()
        job, snapshot = json.loads(row[0]), json.loads(row[1])
        assert job['purpose'] == 'draft' and job['selection'] == 'draft_only' and job['subtitles'] is False
        assert [s['id'] for s in snapshot['scenes']] == [s['id'] for s in project['scenes']]
        assert [s['audio']['id'] for s in snapshot['scenes']] == [s['audio_version_id'] for s in state['items']]
        assert snapshot['duration_seconds'] == 4.5  # 1+2 seconds WAV plus .75 seconds per scene.
        assert db.execute('SELECT count(*) FROM motion_heads').fetchone()[0] == 0
    current = store.project(OWNER, project['id'])
    assert all(s['head_audio_version_id'] is None for s in current['scenes'])


def test_default_new_admission_requires_motion_gate(tmp_path):
    from test_motion_snapshot import RUNTIME
    speech = SimpleNamespace(settings=SimpleNamespace(model='kokoro-rk3588', voice='zm_yunjian', voice_discovery=False),
                             voice_catalog=[dict(id='zm_yunjian', name='云健')])
    app = create_app(db_path=tmp_path / 'gate.db', background=False, local_mode=True,
        trusted_hosts={'testserver'}, joint_plan_enabled=True, motion_enabled=False, creative_enabled=True,
        speech_client=speech, creative_gateway=object(), method_adapter=object(),
        motion_renderer=object(), motion_runtime=RUNTIME)
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        assert client.get('/api/session').json()['production_runs_enabled'] is False


def test_owner_csrf_request_key_and_gate_api(tmp_path, monkeypatch):
    monkeypatch.setenv('SERVICE_AUTH_ISSUER', 'https://issuer.test')
    app = create_app(db_path=tmp_path / 'api.db', local_mode=False, background=False,
        production_runs_enabled=True, trusted_hosts={'testserver'})
    project = seed(app.state.store, app.state.joint_plan_store)
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['x-forwarded-user'] = OWNER
        session_response = client.get('/api/session')
        assert session_response.status_code == 200
        session = session_response.json()
        assert session['production_runs_enabled'] is True
        url = f'/api/projects/{project["id"]}/production-runs'
        request = dict(expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1')
        assert client.post(url, json=request, headers={'Idempotency-Key':'api-production-key'}).status_code == 403
        client.headers['x-csrf-token'] = session['csrf_token']
        response = client.post(url, json=request, headers={'Idempotency-Key':'api-production-key'})
        assert response.status_code == 202
        run = response.json()
        assert client.get(url).json()['runs'][0]['request_key'] == 'api-production-key'
        assert client.get('/api/production-runs/' + run['id']).status_code == 200
        client.headers['x-forwarded-user'] = 'other-owner'
        assert client.get('/api/production-runs/' + run['id']).status_code == 404
        client.headers['x-csrf-token'] = client.get('/api/session').json()['csrf_token']
        assert client.post('/api/production-runs/' + run['id'] + '/cancel').status_code == 404
    disabled = create_app(db_path=tmp_path / 'default.db', background=False, local_mode=True,
        trusted_hosts={'testserver'})
    with TestClient(disabled, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        assert client.get('/api/session').json()['production_runs_enabled'] is False


def test_selected_animatic_beats_are_frozen_and_reach_the_module_instruction(env):
    handoff = dict(selection_id='selection-1', shot_id='shot-0', variant_id='B',
        problem='show the drop', selected_beats=['beat-1'],
        selected_beat_details=[dict(beat_id='beat-1', start_frame=0, end_frame=12,
            description='the drop lands', pose_id='pose-1')],
        canvas=dict(width=960, height=540, font_size_px=40),
        holds=[dict(event_id='hold-1', start_frame=6, end_frame=12)],
        acceptance_conditions=['the drop lands before the sentence'],
        review_ref='review-1', review_kind='human')
    env.runs.animatic_store = SimpleNamespace(
        selected_with_db=lambda db, owner, project_id: [deepcopy(handoff)])
    run = begin(env)
    assert run['animatic_handoffs'] == [handoff]
    run.update(film=dict(scenes=[dict(id=run['items'][0]['scene_id'])]),
        film_sha256='a' * 64, module_targets=[{}],
        film_creation_configuration=dict(configuration_sha256='b' * 64))
    run.setdefault('frozen', {}).setdefault('joint_plan', {})['scene_adaptation'] = dict(
        scenes=[dict(project_scene_id=run['items'][0]['scene_id'], shot_ids=['shot-0'])])
    request = ProductionRunStore._film_module_request(run, 0, 1)
    assert 'beat-1' in request['instruction']
    assert 'the drop lands before the sentence' in request['instruction']
    assert 'pose-1' in request['instruction']
    assert '"width":960' in request['instruction']
    assert 'hold-1' in request['instruction']


def reference_request(project_id):
    return dict(mode='frame_replay',
        source=dict(project_id=project_id, run_id='source-run',
            version_id='source-module', segment_id='segment-a',
            shot_id='shot-source', input_sha256='a' * 64,
            approval=dict(status='approved', ref='selection-1'),
            source_range=dict(start_frame=0, end_frame=24, clock='shot'),
            mode_data=dict(clip_sha256='b' * 64, crop=None)),
        target=dict(project_id=project_id, segment_id='segment-a', shot_id='shot-0',
            target_range=dict(start_frame=0, end_frame=24, clock='shot'),
            event_mapping=[dict(source_frame=0, target_frame=0),
                dict(source_frame=12, target_frame=12)]),
        bounds=dict(source_frame_count=48, target_frame_count=48),
        authorization=dict(cross_project=False, grant_id=None))


def test_cross_shot_references_are_frozen_into_the_matching_scene_request(env):
    references = ProductionReferenceStore(env.store)
    reference = references.create(OWNER, env.project['id'],
        reference_request(env.project['id']), 'reference-run-1')
    env.runs.reference_store = references
    seed_storyboard(env)
    run = begin(env)
    assert list(run['cross_shot_references']) == [run['items'][0]['scene_id']]
    run.update(film=dict(scenes=[dict(id=item['scene_id']) for item in run['items']]),
        film_sha256='a' * 64, module_targets=[{} for _ in run['items']],
        film_creation_configuration=dict(configuration_sha256='b' * 64))
    run.pop('staged_narration', None)
    first = ProductionRunStore._film_module_request(run, 0, 1)
    second = ProductionRunStore._film_module_request(run, 1, 1)
    assert first['cross_shot_references'][0]['id'] == reference['id']
    assert first['cross_shot_references'][0]['mode'] == 'frame_replay'
    assert reference['id'] in first['instruction']
    assert 'cross_shot_references' not in second
    assert reference['id'] not in second['instruction']


def layer_request(run, shot_id='shot-0', version_id='module-v1'):
    return dict(shot=dict(run_id=run['id'],
        scene_id=run['items'][0]['scene_id'], shot_id=shot_id,
        version_id=version_id, input_sha256='a' * 64),
        layer=dict(layer_id='role',
            frame_range=dict(start_frame=0, end_frame=24, clock='shot'),
            coordinate_system=dict(name='screen',
                viewport=dict(width=1080, height=1920)),
            anchors=[dict(id='eye', space='screen', point=[100.0, 200.0])],
            occlusion_order=1, masks=['mask-1'], dependencies=[]),
        shot_frame_count=96)


def test_layer_manifests_reach_the_matching_scene_module_request(env):
    layers = ProductionLayerStore(env.store)
    env.runs.layer_store = layers
    run = begin(env)
    run['owner'] = OWNER
    run['items'][0]['module_version_id'] = 'module-v1'
    layers.create(OWNER, env.project['id'], layer_request(run), 'layer-run-1')
    env.runs._refresh_layer_manifests(run, 0)
    run.update(film=dict(scenes=[dict(id=item['scene_id']) for item in run['items']]),
        film_sha256='a' * 64, module_targets=[{} for _ in run['items']],
        film_creation_configuration=dict(configuration_sha256='b' * 64))
    first = ProductionRunStore._film_module_request(run, 0, 1)
    second = ProductionRunStore._film_module_request(run, 1, 1)
    assert first['layer_manifests'][0]['scope']['shot_id'] == 'shot-0'
    assert first['layer_manifests'][0]['layers'][0]['layer_id'] == 'role'
    assert 'shot-0' in first['instruction']
    assert 'layer_manifests' not in second


def test_reference_follow_up_plan_lists_affected_runs_and_continuity_seams(env):
    references = ProductionReferenceStore(env.store)
    reference = references.create(OWNER, env.project['id'],
        reference_request(env.project['id']), 'reference-reopen-plan-1')
    source = {key: reference['source'][key] for key in SOURCE_IDENTITY_FIELDS}
    follow_up = references.follow_up(OWNER, env.project['id'], dict(
        source=source, new_input_sha256='f' * 64,
        reason='Review approved the new source.'), 'reference-reopen-plan-follow-up')
    env.runs.reference_store = references
    seed_storyboard(env)
    run = begin(env)
    plan = env.runs.reference_follow_up_plan(OWNER, env.project['id'],
        follow_up)
    assert plan['schema'] == 'video.production-reference-reopen-plan.v1'
    assert plan['reopen_required'] is True
    assert plan['reopen_allowed'] is False
    row, = plan['runs']
    assert row['run_id'] == run['id']
    assert row['affected_scenes'][0]['scene_id'] == run['items'][0]['scene_id']
    assert row['affected_scenes'][0]['shot_ids'] == ['shot-0']
    assert row['references'][0]['reference_id'] == reference['id']
    assert row['reference_seams'][0]['shot_id'] == 'shot-0'
    assert row['continuity_seams'][0]['from_shot'] == 'shot-0'
    assert row['continuity_seams'][0]['status'] == 'pending'
