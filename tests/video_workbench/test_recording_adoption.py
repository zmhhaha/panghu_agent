"""Transactional promotion and production admission without a second voice job."""
import hashlib
from unittest.mock import Mock

import pytest

from agent_service.contracts import ServiceError
from agent_service.profiles.video_joint_plan_staged_scenes import ADAPTATION_SCHEMA
from video_workbench import recording_adoption
from video_workbench.audio_store import narration_document, speech_options
from video_workbench.staged_narration_cues import staged_recording_alignment_beats
from video_workbench.word_alignment import build_word_alignment
from test_production_film_runs import begin, env
from test_production_runs import OWNER, children, wav


TIMELINE = 'b' * 64


def adopt(env, *, change=None):
    store, project_id = env.store, env.project['id']
    with store.transaction() as db:
        project = store._project(db, OWNER, project_id)
        project['workflow_mode'] = 'manual'
        joint = project['joint_plan']
        version = dict(id=joint['version_id'], project_id=project_id)
        shots, rows, recordings = [], [], []
        for i, scene in enumerate(project['scenes']):
            segment, shot = 'segment-' + str(i), 'shot-' + str(i)
            scene['joint_plan'].update(segment_id=segment, version_id=version['id'])
            seconds = 1.125 + i
            scene.update(speech_settings=speech_options(1.2), duration_seconds=seconds)
            audio_input = narration_document(scene, store._project_speech_provider(project))
            recording = wav(seconds=seconds)
            text = audio_input['narration']
            alignment = build_word_alignment(staged_recording_alignment_beats(audio_input),
                hashlib.sha256(recording).hexdigest(), seconds,
                [dict(text=text, start_time=.25, end_time=seconds)],
                dict(kind='forced_alignment', provider='test', model='fixture', version='1'))
            rows.append(dict(segment_id=segment, scene_segment_id=segment, project_scene_id=scene['id'],
                order=i, recording_mode='independent', shot_ids=[shot], start_seconds=0, end_seconds=seconds,
                narration_start=0, narration_end=len(text), narration_sha256='c' * 64))
            shots.append(dict(segment_id=segment, shot_id=shot, start_seconds=0, end_seconds=seconds,
                cue=dict(id='cue-' + str(i), start=0, end=len(text), excerpt=text, at_seconds=.25),
                technique_priority='key'))
            recordings.append(dict(segment_id=segment, unit_id='unit-' + str(i), audio_input=audio_input,
                wav=recording, alignment=alignment, estimated_seconds=8, leading_seconds=.25, trailing_seconds=.1))
            scene['speech_settings'] = speech_options()
        joint['scene_adaptation'] = dict(schema_version=ADAPTATION_SCHEMA, status='ready', scenes=rows,
                                         storyboard_shots=shots)
        if change:
            change(recordings, shots, rows)
        recording_adoption.adopt_recordings(store, db, OWNER, project, version, TIMELINE, recordings)
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE project_id=?',
                   (env.joint._binding(project), project_id))
        store._save(db, project)
    return store.project(OWNER, project_id)


@pytest.fixture
def current(monkeypatch):
    check = Mock()
    monkeypatch.setattr('video_workbench.candidate_recording.require_active_timeline', check)
    return check


def test_enabled_recording_first_rejects_legacy_adoption_and_production(env, monkeypatch):
    env.joint.recording_first_enabled = True
    project = env.store.project(OWNER, env.project['id'])
    version_id = project['joint_plan']['version_id']
    # The production fixture seeds the head but not the prior candidate document.
    monkeypatch.setattr(env.joint, '_version', lambda *_: dict(
        id=version_id, project_id=project['id'], result=dict(schema_version='video-joint-plan.v2')))
    with pytest.raises(ServiceError, match='candidate_recording_required'):
        env.joint.adopt(OWNER, project['id'], dict(expected_revision=project['revision'],
            version_id=version_id, expected_head_version_id=version_id))
    with pytest.raises(ServiceError, match='candidate_recording_required'):
        begin(env)
    assert not children(env, 'audio_operations')


def test_confirmed_voice_goes_directly_to_modules_with_measured_timing(env, current):
    env.joint.recording_first_enabled = True
    project = adopt(env)
    ids = [s['head_audio_version_id'] for s in project['scenes']]
    assert len(set(ids)) == 2 and all(ids)
    for audio_id in ids:
        assert env.store.audio_version(OWNER, audio_id)['settings']['speed'] == 1.2
        assert env.store.audio_word_alignment(OWNER, audio_id)['alignment']['source']['model'] == 'fixture'
    run = begin(env)
    current.assert_called_once()
    assert current.call_args.args[1:] == (OWNER, project['id'], TIMELINE)
    assert begin(env)['id'] == run['id']
    assert run['workflow_approved'] == ['audio'] and run['workflow_checkpoint'] is None
    assert [row['audio_version_id'] for row in run['items']] == ids
    evidence = run['staged_narration']
    assert evidence['status'] == 'ready' and evidence['review_sha256'] == evidence['approved_sha256']
    assert evidence['timeline_sha256'] == TIMELINE
    assert all(row['duration']['status'] == 'out_of_tolerance' for row in evidence['scenes'])
    assert [row['cues'][0]['production_seconds'] for row in evidence['scenes']] == [.5, 2]
    env.runs.tick()
    assert [op['kind'] for op in children(env, 'audio_operations')] == ['recording_adoption'] * 2
    assert len(children(env, 'film_module_operations')) == 1


def test_tail_adds_exactly_four_seconds_before_the_next_scene(env, current):
    def pause(recordings, shots, rows):
        env.joint._apply_recording_tails(dict(binding={}, recording_first=dict(duration_policy=None)),
                                         recordings, {'segment-0': 4})
    adopt(env, change=pause)
    run = begin(env)
    current.assert_called_once()
    assert [row['cues'][0]['production_seconds'] for row in run['staged_narration']['scenes']] == [.5, 5.875]
    assert all(op['kind'] == 'recording_adoption' for op in children(env, 'audio_operations'))


@pytest.mark.parametrize('change', [
    lambda units, shots, rows: units[1].update(unit_id=units[0]['unit_id']),
    lambda units, shots, rows: units[1].update(wav=wav(seconds=3)),
    lambda units, shots, rows: units[1]['audio_input']['settings'].update(voice='unrelated'),
    lambda units, shots, rows: rows[1].update(recording_mode='shared'),
    lambda units, shots, rows: rows[1].update(narration_start=1),
    lambda units, shots, rows: shots[1]['cue'].update(at_seconds=.4),
    lambda units, shots, rows: shots[1].update(end_seconds=.25),
])
def test_failed_second_recording_rolls_back_all_scene_writes(env, change):
    before = env.store.project(OWNER, env.project['id'])
    with pytest.raises(ServiceError):
        adopt(env, change=change)
    assert env.store.project(OWNER, env.project['id']) == before
    with env.store.transaction() as db:
        for table in ('audio_operations', 'audio_versions', 'audio_word_alignments'):
            assert db.execute('SELECT count(*) FROM ' + table).fetchone()[0] == 0


@pytest.mark.parametrize('change', ['wav', 'words', 'authorization', 'timing'])
def test_admission_rejects_changed_evidence_without_synthesis(env, current, change):
    project = adopt(env)
    audio_id = project['scenes'][0]['head_audio_version_id']
    with env.store.transaction() as db:
        if change == 'wav':
            db.execute('UPDATE audio_versions SET data=? WHERE id=?', (wav(seconds=1.5), audio_id))
        elif change == 'words':
            db.execute('UPDATE audio_word_alignments SET document=? WHERE audio_version_id=?', ('{}', audio_id))
        elif change == 'authorization':
            current.side_effect = ServiceError('recording_not_current', 409)
        else:
            raw = env.store._project(db, OWNER, project['id'])
            raw['scenes'][0]['leading_seconds'] = .5
            env.store._save(db, raw)
    with pytest.raises(ServiceError):
        begin(env)
    assert env.runs.list(OWNER, project['id']) == []
    assert all(op['kind'] != 'speech' for op in children(env, 'audio_operations'))


def test_damaged_item_must_not_trigger_synthesis_on_resume(env, current):
    adopt(env)
    run = begin(env)
    with env.store.transaction() as db:
        journal = env.runs._read(db, run['id'], OWNER)
    journal['items'][0]['audio_version_id'] = None
    with pytest.raises(ServiceError, match='joint_plan_recording_handoff_invalid'):
        env.runs._step(journal)
    assert all(op['kind'] != 'speech' for op in children(env, 'audio_operations'))


def test_cross_version_reuse_cannot_take_private_candidate_audio(env, current):
    from video_workbench.staged_production_reuse import plan_recording_reuse
    adopt(env)
    run = begin(env)
    with env.store.transaction() as db:
        journal = env.runs._read(db, run['id'], OWNER)
    with pytest.raises(ServiceError, match='production_run_recording_adoption_conflict'):
        plan_recording_reuse(journal, {})
