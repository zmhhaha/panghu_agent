import json
import sqlite3
from hashlib import sha256

import pytest
from fastapi import Request

from agent_service.contracts import ServiceError
from video_workbench import history_media
from video_workbench.history_media import media_index, load_media


MP4 = b'\0\0\0\x18ftypisom0000'
WAV = b'RIFF0000WAVEfmt '
CLIP = MP4 + b'preview'


def request(byte_range=None):
    headers = [(b'range', byte_range)] if byte_range else []
    return Request({'type': 'http', 'headers': headers})


@pytest.fixture
def db():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE projects (id,owner);
        CREATE TABLE production_workspace_publications (project_id,owner,kind,version_id,run_id,commit_sha,document);
        CREATE TABLE production_runs (id,project_id,owner,document);
        CREATE TABLE film_render_operations (id,project_id,owner,document,data);
        CREATE TABLE audio_operations (id,project_id,owner,scene_id);
        CREATE TABLE audio_versions (id,project_id,scene_id,operation_id,document,data);
        CREATE TABLE production_shot_previews (id,owner,run_id,document,video);
        INSERT INTO projects VALUES('p','owner');
        INSERT INTO production_workspace_publications VALUES('p','owner','runs','r','r','published','{}');
        INSERT INTO audio_operations VALUES('op','p','owner','scene');
    """)
    digest = sha256(MP4).hexdigest()
    source = dict(run_id='r', version_id='v', sha256=digest)
    db.execute("INSERT INTO production_workspace_publications VALUES('p','owner','versions','v','r','published',?)",
               (json.dumps(dict(source=source)),))
    bound = dict(owner='owner', project_id='p', status='completed', stop_proven=True, created_at=42)
    audio = dict(id='a', audio_bytes=len(WAV), sha256=sha256(WAV).hexdigest(), type='audio/wav', operation_id='op')
    item = dict(scene_id='scene', audio_version_id='a', audio_sha256=audio['sha256'],
                shot_preview=dict(preview_id='shot', revised_preview_id='revision'))
    db.execute("INSERT INTO production_runs VALUES('r','p','owner',?)",
               (json.dumps(dict(bound, id='r', items=[item])),))
    db.execute("INSERT INTO audio_versions VALUES('a','p','scene','op',?,?)", (json.dumps(audio), WAV))
    for key in ('v', 'unpublished'):
        film = dict(bound, id=key, result=dict(sha256=digest, bytes=len(MP4), duration_seconds=3),
                    request=dict(production_run_id='r'))
        db.execute("INSERT INTO film_render_operations VALUES(?,'p','owner',?,?)", (key, json.dumps(film), MP4))
    for key in ('shot', 'revision', 'unlisted'):
        preview = dict(bound, id=key, scene_id='scene', run_id='r',
                       clip=dict(sha256=sha256(CLIP).hexdigest(), run_id='r'))
        db.execute("INSERT INTO production_shot_previews VALUES(?,'owner','r',?,?)", (key, json.dumps(preview), CLIP))
    yield db
    db.close()


def test_index_is_read_only_and_limited_to_published_records(db):
    db.execute('PRAGMA query_only=ON')
    entries = media_index(db, 'p', 'owner')
    assert set(entries) == {'video-v', 'audio-a', 'preview-shot', 'preview-revision'}
    assert entries['video-v']['created_at'] == 42 and entries['video-v']['duration_seconds'] == 3
    assert entries['audio-a']['scene_id'] == 'scene'
    assert media_index(db, 'p', 'other') == media_index(db, 'other', 'owner') == {}
    for token in ('video-unpublished', 'preview-unlisted', '../video-v', 'video-v\n', '/etc/passwd', "video-' OR 1=1"):
        with pytest.raises(ServiceError, match='not_found'):
            load_media(db, 'p', 'owner', token, request())


@pytest.mark.parametrize(('token', 'data', 'mime'), [
    ('video-v', MP4, 'video/mp4'), ('audio-a', WAV, 'audio/wav'), ('preview-shot', CLIP, 'video/mp4'),
])
def test_playback_and_single_range_requests(db, token, data, mime):
    db.execute('PRAGMA query_only=ON')
    response = load_media(db, 'p', 'owner', token, request())
    assert response.status_code == 200 and response.body == data
    assert response.media_type == mime and response.headers['Accept-Ranges'] == 'bytes'
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    for value, start, end in [(b'bytes=4-7', 4, 7), (b'bytes=8-', 8, len(data)-1),
                              (b'bytes=-3', len(data)-3, len(data)-1)]:
        response = load_media(db, 'p', 'owner', token, request(value))
        assert response.status_code == 206 and response.body == data[start:end + 1]
        assert response.headers['Content-Range'] == f'bytes {start}-{end}/{len(data)}'
    for value in (b'bytes=100-', b'bytes=4-1', b'bytes=0-1,3-4'):
        response = load_media(db, 'p', 'owner', token, request(value))
        assert response.status_code == 416 and response.headers['Content-Range'] == f'bytes */{len(data)}'


@pytest.mark.parametrize(('token', 'change'), [
    ('video-v', "UPDATE projects SET owner='other'"),
    ('video-v', "UPDATE production_workspace_publications SET commit_sha=NULL WHERE kind='versions'"),
    ('video-v', "UPDATE production_workspace_publications SET document='{}' WHERE kind='versions'"),
    ('video-v', "UPDATE film_render_operations SET owner='other'"),
    ('video-v', "UPDATE film_render_operations SET document=json_set(document,'$.request.production_run_id','other')"),
    ('video-v', "UPDATE film_render_operations SET document=json_set(document,'$.stop_proven',0)"),
    ('audio-a', "UPDATE production_workspace_publications SET commit_sha=NULL WHERE kind='runs'"),
    ('audio-a', "UPDATE audio_operations SET owner='other'"),
    ('audio-a', "UPDATE audio_versions SET scene_id='other'"),
    ('audio-a', "UPDATE production_runs SET document=json_set(document,'$.items[0].audio_sha256','changed')"),
    ('preview-shot', "UPDATE production_shot_previews SET document=json_set(document,'$.status','failed')"),
    ('preview-shot', "UPDATE production_shot_previews SET document=json_set(document,'$.scene_id','other')"),
    ('preview-shot', "UPDATE production_shot_previews SET run_id='other'"),
])
def test_stale_token_cannot_bypass_binding_check(db, token, change):
    assert token in media_index(db, 'p', 'owner')
    db.execute(change)
    with pytest.raises(ServiceError, match='not_found') as error:
        load_media(db, 'p', 'owner', token, request())
    assert error.value.status == 404


def test_over_limit_or_changed_bytes_never_served_even_as_partial_response(db, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(history_media, '_MAX_BYTES', 4)
        assert not media_index(db, 'p', 'owner')
    db.execute('UPDATE film_render_operations SET data=?', (MP4[:-1] + b'1',))
    db.execute('UPDATE audio_versions SET data=?', (WAV[:-1] + b'1',))
    db.execute('UPDATE production_shot_previews SET video=?', (CLIP[:-1] + b'1',))
    for token in ('video-v', 'audio-a', 'preview-shot'):
        with pytest.raises(ServiceError, match='not_found'):
            load_media(db, 'p', 'owner', token, request(b'bytes=0-3'))
