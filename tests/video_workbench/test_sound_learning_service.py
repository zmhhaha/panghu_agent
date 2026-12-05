import sqlite3

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from agent_service.contracts import ServiceError
from video_workbench.sound_learning_http import register_sound_learning_routes
from video_workbench.sound_learning_service import SoundLearningService, TASK_SECONDS


URL = 'https://www.bilibili.com/video/BV1xx411c7mD/'
SOURCES = '/api/v1/sound-learning/sources'


class EvidenceEngine:
    def __init__(self):
        self.calls = []

    def study(self, source_url, targets, *, evidence_dir, deadline_at):
        self.calls.append((source_url, targets))
        (evidence_dir / 'clip.mp4').write_bytes(b'01234')
        (evidence_dir / 'private.wav').write_bytes(b'private')
        return {'title': 'Reference clip', 'results': {
            'narration': {'state': 'insufficient_evidence', 'evidence': [], 'reason': 'No speech'},
            'sound_effects': {'state': 'completed', 'summary': 'Impact follows cut', 'evidence': [
                {'start_seconds': 3, 'end_seconds': 6, 'label': 'Original clip', 'filename': 'clip.mp4'},
                {'start_seconds': 5, 'end_seconds': 7, 'label': 'Time-only evidence', 'filename': '../private.wav'},
            ]},
        }}


def test_sound_study_persists_and_only_selected_targets_are_processed(tmp_path):
    database = tmp_path / 'library.db'
    engine = EvidenceEngine()
    service = SoundLearningService(database, engine)
    queued = service.submit_source('owner', 'first', URL, ['sound_effects', 'narration'])
    retry = service.submit_source('owner', 'first', URL + '?spm_id_from=tracking', ['narration', 'sound_effects'])
    assert retry == queued
    assert queued['state'] == 'queued'

    with pytest.raises(ServiceError, match='sound_learning_request_conflict'):
        service.submit_source('owner', 'first', URL, ['music'])
    with pytest.raises(ServiceError, match='sound_learning_targets_invalid'):
        service.submit_source('owner', 'second', URL, ['music', 'music'])
    assert service.advance() is True
    assert service.advance() is False
    assert engine.calls == [(URL + '?p=1', ['narration', 'sound_effects'])]

    reopened = SoundLearningService(database)
    completed = reopened.get_source('owner', queued['id'])
    assert reopened.list_sources('owner') == [completed]
    assert completed['state'] == 'partial'
    assert completed['results']['narration']['state'] == 'insufficient_evidence'
    assert 'music' not in completed['results']
    evidence = completed['results']['sound_effects']['evidence']
    assert evidence[0]['media_url'] == f"{SOURCES}/{queued['id']}/evidence/clip.mp4"
    assert 'media_url' not in evidence[1]
    assert 'filename' not in evidence[0]
    assert reopened.list_sources('other') == []


def test_interrupted_sound_study_expires_without_replaying_same_request(tmp_path):
    now = 100
    database = tmp_path / 'library.db'
    engine = EvidenceEngine()
    service = SoundLearningService(database, engine, clock=lambda: now)
    source = service.submit_source('owner', 'first', URL, ['narration'])
    assert service._claim()['id'] == source['id']

    now += TASK_SECONDS + 1
    reopened = SoundLearningService(database, engine, clock=lambda: now)
    assert reopened.advance() is False
    replay = reopened.submit_source('owner', 'first', URL, ['narration'])
    assert replay['state'] == 'failed'
    assert replay['error'] == 'sound_learning_timed_out'
    assert not replay.get('source_acquisition_failed')
    assert engine.calls == []


def test_old_sound_database_and_requests_keep_twelve_second_default(tmp_path):
    database = tmp_path / 'library.db'
    original = SoundLearningService(database, EvidenceEngine())
    queued = original.submit_source('owner', 'first', URL, ['narration'])
    with sqlite3.connect(database) as connection:
        connection.execute('ALTER TABLE sound_learning_sources DROP COLUMN sample_seconds')

    reopened = SoundLearningService(database, EvidenceEngine())
    assert reopened.submit_source('owner', 'first', URL, ['narration'], sample_seconds=12) == queued
    assert reopened.advance()
    assert reopened.get_source('owner', queued['id'])['sample_seconds'] == 12


def test_long_sound_request_survives_restart_and_checks_idempotency(tmp_path):
    class LongEvidenceEngine(EvidenceEngine):
        def study(self, source_url, targets, *, evidence_dir, deadline_at, sample_seconds):
            assert sample_seconds == 45
            result = super().study(source_url, targets, evidence_dir=evidence_dir, deadline_at=deadline_at)
            result['results']['sound_effects']['evidence'][0]['end_seconds'] = 48
            return result

    database = tmp_path / 'library.db'
    service = SoundLearningService(database, LongEvidenceEngine())
    queued = service.submit_source('owner', 'long', URL, ['sound_effects'], sample_seconds=45)
    assert queued['sample_seconds'] == 45
    reopened = SoundLearningService(database, LongEvidenceEngine())
    assert reopened.submit_source('owner', 'long', URL, ['sound_effects'], sample_seconds=45) == queued
    with pytest.raises(ServiceError, match='sound_learning_request_conflict'):
        reopened.submit_source('owner', 'long', URL, ['sound_effects'])
    assert reopened.advance()
    completed = reopened.get_source('owner', queued['id'])
    assert completed['sample_seconds'] == 45
    clip = completed['results']['sound_effects']['evidence'][0]
    assert clip['end_seconds'] - clip['start_seconds'] == 45


def test_archived_sound_attempt_stays_available_for_existing_evidence_links(tmp_path):
    database = tmp_path / 'library.db'
    service = SoundLearningService(database, EvidenceEngine())
    older = service.submit_source('owner', 'older', URL, ['sound_effects'])
    assert service.advance()
    with sqlite3.connect(database) as connection:
        connection.execute('UPDATE sound_learning_sources SET archived_at=? WHERE id=?', (123, older['id']))
    newer = service.submit_source('owner', 'newer', URL, ['sound_effects'])

    assert service.list_sources('owner') == [newer]
    assert service.get_source('owner', older['id'])['archived'] is True
    assert service.submit_source('owner', 'older', URL, ['sound_effects'])['id'] == older['id']
    clip, _ = service.get_evidence('owner', older['id'], 'clip.mp4')
    assert clip.read_bytes() == b'01234'
    with pytest.raises(ServiceError, match='sound_learning_source_not_found'):
        service.get_evidence('other', older['id'], 'clip.mp4')


def test_sound_acquisition_failure_remains_available_by_id(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise ServiceError('sound_learning_audio_incomplete', 409)

    engine = EvidenceEngine()
    monkeypatch.setattr(engine, 'study', fail)
    database = tmp_path / 'library.db'
    service = SoundLearningService(database, engine)
    queued = service.submit_source('owner', 'first', URL, ['narration'])
    assert service.advance()
    reopened = SoundLearningService(database)
    source = reopened.get_source('owner', queued['id'])
    assert reopened.list_sources('owner') == [source]
    assert source['state'] == 'failed'
    assert source['source_acquisition_failed'] is True
    assert source['results']['narration']['reason'] == 'sound_learning_audio_incomplete'


def test_sound_http_only_serves_owner_evidence_referenced_by_results(tmp_path):
    app = FastAPI()
    service = SoundLearningService(tmp_path / 'library.db', EvidenceEngine())

    def identity(x_owner: str = Header()):
        return x_owner

    @app.exception_handler(ServiceError)
    async def service_error(_request, exc):
        return JSONResponse({'error': exc.code}, status_code=exc.status)

    register_sound_learning_routes(app, learning=service, identity=identity, mutation=identity)
    client = TestClient(app)
    owner = {'x-owner': 'owner'}
    other = {'x-owner': 'other'}
    body = {'request_id': 'first', 'source_url': URL, 'targets': ['sound_effects']}
    for invalid in (11, 61, True, '45', 45.5, None):
        assert client.post(SOURCES, json={**body, 'sample_seconds': invalid}, headers=owner).status_code == 422
    response = client.post(SOURCES, json=body, headers=owner)
    assert response.status_code == 202
    assert response.json()['sample_seconds'] == 12
    source = f"{SOURCES}/{response.json()['id']}"
    assert service.advance() is True
    assert client.get(SOURCES, headers=other).json()['sources'] == []
    assert client.get(source, headers=other).status_code == 404
    assert client.get(source + '/evidence/clip.mp4', headers=other).status_code == 404
    assert client.get(source + '/evidence/private.wav', headers=owner).status_code == 404

    media_url = client.get(source, headers=owner).json()['results']['sound_effects']['evidence'][0]['media_url']
    clip = client.get(media_url, headers={**owner, 'Range': 'bytes=0-2'})
    assert clip.status_code == 206
    assert clip.headers['content-type'] == 'video/mp4'
    assert clip.headers['cache-control'] == 'private, no-store'
    assert clip.content == b'012'
