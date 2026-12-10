"""Verify real recording ownership, exact import and stale timing exclusion."""

from copy import deepcopy

from fastapi.testclient import TestClient

from video_workbench.app import create_app
from video_workbench.word_alignment import build_word_alignment
from test_audio_store import SCENE, begin, setup as audio_environment, wav_bytes


OWNER = 'local-developer'
SOURCE = dict(kind='forced_alignment', provider='fixture', model='alignment', version='1')


def artifact(view):
    beats = view['beats']
    return build_word_alignment(beats, view['audio_sha256'], 1,
        [dict(text=beats['spoken_text'], start_time=.1, end_time=.9)], SOURCE)


def upload(store, owner, key):
    project = store.create_project(owner, dict(title='词级对齐', script=SCENE['narration']))
    project = store.save_scene(owner, project['id'], dict(SCENE))
    scene = project['scenes'][0]
    project = store.upload_audio(owner, scene['id'], dict(expected_revision=project['revision']), key, wav_bytes())
    return project, project['scenes'][0]['audio_versions'][0]['id']


def test_read_and_import_exact_recording_through_existing_access(tmp_path):
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False)
    store = app.state.store
    project, version = upload(store, OWNER, 'owner-upload')
    _, other_version = upload(store, 'other-owner', 'other-upload')
    path = f'/api/v1/audio-versions/{version}/word-alignment'
    other_path = f'/api/v1/audio-versions/{other_version}/word-alignment'
    with TestClient(app, base_url='http://127.0.0.1') as client:
        csrf = client.get('/api/session').json()['csrf_token']
        headers = {'X-CSRF-Token': csrf, 'Origin': 'http://127.0.0.1'}
        missing = client.get(path)
        assert missing.status_code == 200 and 'no-store' in missing.headers['Cache-Control']
        view = missing.json()
        assert view['status'] == 'unavailable' and view['alignment'] is None
        assert view['audio_version_id'] == version and view['project_id'] == project['id']
        assert view['scene_id'] == project['scenes'][0]['id']
        document = artifact(view)
        assert client.post(path, json=document).status_code == 403
        assert client.get(other_path).status_code == 404
        assert client.post(other_path, json=document, headers=headers).status_code == 404
        assert client.post(path, json=dict(document, audio_sha256='a' * 64), headers=headers).status_code == 409
        assert client.post(path, json=dict(document, spoken_sha256='b' * 64), headers=headers).status_code == 422
        assert client.post(path, json=dict(document, review_status='approved'), headers=headers).status_code == 422
        saved = client.post(path, json=document, headers=headers)
        assert saved.status_code == 200
        assert saved.json() == dict(view, status='available', alignment=document)
        assert client.get(path).json() == client.post(path, json=document, headers=headers).json() == saved.json()
        changed = deepcopy(document)
        changed['units'][0]['start'] = .15
        assert client.post(path, json=changed, headers=headers).status_code == 409
        assert store.project(OWNER, project['id']) == project
        with store.transaction() as db:
            db.execute('UPDATE audio_versions SET data=? WHERE id=?', (b'changed WAV', version))
        stale = client.get(path).json()
        assert stale['status'] == 'stale' and stale['alignment'] is stale['beats'] is None


def test_frozen_tts_candidate_matches_formal_lookup_without_adoption(audio_environment):
    store, project, speech, worker = audio_environment
    owner = 'alice'
    scene_id = project['scenes'][0]['id']
    project = store.save_speech_settings(owner, scene_id,
        dict(expected_revision=project['revision'], pronunciation={'SDK': 'S D K'}))
    begin(store, project)
    worker.tick()
    project = store.project(owner, project['id'])
    scene = project['scenes'][0]
    version = scene['audio_versions'][0]['id']
    assert scene['head_audio_version_id'] is None
    view = store.audio_word_alignment(owner, version)
    assert view['beats']['source_text'] == SCENE['narration']
    assert view['beats']['spoken_text'] == speech.requests[0]['text']
    assert view['beats']['source_text'] != view['beats']['spoken_text']
    document = artifact(view)
    store.import_audio_word_alignment(owner, version, document)
    audio = store.audio_version(owner, version)
    with store.transaction() as db:
        assert store._recording_word_alignment(db, project, scene, audio) == dict(
            audio_version_id=version, audio_sha256=view['audio_sha256'],
            beats=view['beats'], alignment=document)
    updated = store.save_speech_settings(owner, scene_id,
        dict(expected_revision=project['revision'], pronunciation={'SDK': '软件工具包'}))
    with store.transaction() as db:
        assert store._recording_word_alignment(db, updated, updated['scenes'][0], audio) is None
    stale = store.audio_word_alignment(owner, version)
    assert stale['status'] == 'stale' and stale['beats'] is stale['alignment'] is None


def test_adopted_storyboard_alignment_accepts_added_sentence_boundaries(audio_environment):
    store, project, speech, worker = audio_environment
    owner = 'alice'
    scene_id = project['scenes'][0]['id']
    project = store.save_speech_settings(owner, scene_id,
        dict(expected_revision=project['revision'], pronunciation={'SDK': 'S D K。先看'}))
    with store.transaction() as db:
        project = store._project(db, owner, project['id'])
        project['joint_plan'] = dict(scene_adaptation=dict(
            scenes=[dict(project_scene_id=scene_id)], storyboard_shots=[]))
        store._save(db, project)
    begin(store, project)
    worker.tick()
    project = store.project(owner, project['id'])
    scene = project['scenes'][0]
    version = scene['audio_versions'][0]['id']
    view = store.audio_word_alignment(owner, version)
    assert view['status'] == 'unavailable'
    beats = view['beats']
    assert beats['source_text'] == SCENE['narration']
    assert beats['spoken_text'] == speech.requests[0]['text'] == 'S D K。先看 和 PTY 的工作原理。'
    assert len(beats['segments']) == 1
    assert beats['segments'][0]['spoken_text'] == beats['spoken_text']
    document = artifact(view)
    assert store.import_audio_word_alignment(owner, version, document)['status'] == 'available'
    audio = store.audio_version(owner, version)
    with store.transaction() as db:
        assert store._recording_word_alignment(db, project, scene, audio) == dict(
            audio_version_id=version, audio_sha256=view['audio_sha256'], beats=beats, alignment=document)
    project = store.upload_audio(owner, scene_id, dict(expected_revision=project['revision']),
                                 'same-wav-new-version', wav_bytes())
    replacement = next(candidate['id'] for candidate in project['scenes'][0]['audio_versions']
                       if candidate['id'] != version)
    replacement_view = store.audio_word_alignment(owner, replacement)
    assert replacement_view['audio_sha256'] == view['audio_sha256']
    assert replacement_view['status'] == 'unavailable' and replacement_view['alignment'] is None
