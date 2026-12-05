"""Store same-text source and synthesized speech comparisons."""

from contextlib import closing, contextmanager
import hashlib
import json
import logging
import math
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, canonical_bytes, digest
from .sound_learning_service import _REQUEST_ID, _owner_check
from .sound_pause_service import SYNTHESIS_SECONDS, resolve_source_evidence
from .speech import inspect_wav


MAX_REFERENCE_SECONDS = 60
MAX_REFERENCE_TEXT = 4000
SUBTITLE_SOURCES = frozenset({'platform_subtitles', 'video_subtitles'})
TRANSCRIPT_SOURCES = SUBTITLE_SOURCES | {'audio_asr'}
PREFIX = '/api/v1/sound-learning/reference-comparisons'
METADATA = ('id, owner, source_id, input, state, error, created_at, updated_at, synthesis, '
            'differences, speech IS NOT NULL AS has_speech')
_LOGGER = logging.getLogger(__name__)


def _pack(data):
    return canonical_bytes(data).decode('utf-8')


class ReferenceComparisonService:
    def __init__(self, path, sound_learning, speech_client, *, audio_diagnostics=None, subtitle_reader=None,
                 clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.sound_learning = sound_learning
        self.speech_client = speech_client
        self.audio_diagnostics = audio_diagnostics
        self.subtitle_reader = subtitle_reader
        self.clock = clock
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.worker = None
        with self._db(write=True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS sound_reference_comparisons (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                source_id TEXT NOT NULL, input TEXT NOT NULL, state TEXT NOT NULL, error TEXT,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, deadline_at REAL,
                synthesis TEXT, differences TEXT, speech BLOB, UNIQUE(owner, request_id)
            )''')
            db.execute('CREATE INDEX IF NOT EXISTS sound_reference_comparison_queue '
                       'ON sound_reference_comparisons(state, created_at)')
            db.execute('CREATE INDEX IF NOT EXISTS sound_reference_comparison_owner '
                       'ON sound_reference_comparisons(owner, created_at)')

    @property
    def synthesis_available(self):
        return self.speech_client is not None

    @property
    def transcript_available(self):
        return self.subtitle_reader is not None or bool(getattr(self.audio_diagnostics, 'transcript_available', False))

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _public(row):
        public = {key: row[key] for key in ('id', 'source_id', 'state', 'created_at', 'updated_at')}
        public.update(json.loads(row['input']))
        for key in ('synthesis', 'differences'):
            if row[key]:
                public[key] = json.loads(row[key])
        if row['has_speech']:
            public['speech_url'] = f"{PREFIX}/{row['id']}/speech"
        if row['error']:
            public['error'] = row['error']
        return public

    @staticmethod
    def _row(db, owner, comparison_id):
        row = db.execute(f'SELECT {METADATA} FROM sound_reference_comparisons WHERE id=? AND owner=?',
                         (comparison_id, owner)).fetchone()
        if row is None:
            raise ServiceError('sound_reference_comparison_not_found', 404)
        return row

    @staticmethod
    def _interval(candidate_index, start, end):
        if (type(candidate_index) is not int or candidate_index < 0
                or any(type(value) not in (int, float) or not math.isfinite(value) for value in (start, end))
                or not 0 <= start < end or round(end - start, 6) > MAX_REFERENCE_SECONDS):
            raise ServiceError('sound_reference_interval_invalid', 422)

    @staticmethod
    def _offsets(start, end, observation):
        offset = start - observation['evidence']['start_seconds']
        return dict(offset_seconds=offset, duration_seconds=end - start)

    def list_comparisons(self, owner):
        _owner_check(owner)
        with self._db() as db:
            rows = db.execute(f'SELECT {METADATA} FROM sound_reference_comparisons WHERE owner=? '
                              'ORDER BY created_at DESC, rowid DESC', (owner,))
            return [self._public(row) for row in rows]

    def get_comparison(self, owner, comparison_id):
        _owner_check(owner)
        with self._db() as db:
            return self._public(self._row(db, owner, comparison_id))

    def get_speech(self, owner, comparison_id):
        _owner_check(owner)
        with self._db() as db:
            row = db.execute('SELECT speech FROM sound_reference_comparisons WHERE id=? AND owner=?',
                             (comparison_id, owner)).fetchone()
        if row is None or row['speech'] is None:
            raise ServiceError('sound_reference_speech_not_found', 404)
        return row['speech']

    def transcript(self, owner, *, source_id, candidate_index, source_start_seconds, source_end_seconds):
        _owner_check(owner)
        self._interval(candidate_index, source_start_seconds, source_end_seconds)
        observation, path = resolve_source_evidence(self.sound_learning, owner, source_id, candidate_index,
                                                   source_start_seconds, source_end_seconds)
        text, origin = '', None
        if self.subtitle_reader is not None:
            try:
                found, found_origin = self.subtitle_reader.read(
                    observation['url'], source_start_seconds, source_end_seconds,
                )
                if found_origin in SUBTITLE_SOURCES and isinstance(found, str) and 0 < len(found.strip()) <= MAX_REFERENCE_TEXT:
                    text, origin = found.strip(), found_origin
            except Exception as error:
                _LOGGER.warning('Sound reference subtitle retrieval failed: %s', type(error).__name__)
        offsets = self._offsets(source_start_seconds, source_end_seconds, observation)
        if not text and getattr(self.audio_diagnostics, 'transcript_available', False):
            try:
                found = self.audio_diagnostics.transcript(path, **offsets)
                if isinstance(found, str) and 0 < len(found.strip()) <= MAX_REFERENCE_TEXT:
                    text, origin = found.strip(), 'audio_asr'
            except Exception as error:
                _LOGGER.warning('Sound reference transcription failed: %s', type(error).__name__)
        return dict(text=text, source_observation=observation, needs_review=True,
                    transcript_available=self.transcript_available, transcript_source=origin)

    def submit_comparison(self, owner, *, request_id, source_id, candidate_index, text, source_start_seconds,
                          source_end_seconds, transcript_source=None):
        _owner_check(owner)
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise ServiceError('sound_reference_request_id_invalid', 422)
        if not isinstance(text, str) or not 0 < len(text.strip()) <= MAX_REFERENCE_TEXT:
            raise ServiceError('sound_reference_text_invalid', 422)
        self._interval(candidate_index, source_start_seconds, source_end_seconds)
        inputs = dict(candidate_index=candidate_index, text=text.strip(),
                      source_start_seconds=source_start_seconds, source_end_seconds=source_end_seconds)
        if transcript_source is not None:
            if not isinstance(transcript_source, str) or transcript_source not in TRANSCRIPT_SOURCES:
                raise ServiceError('sound_reference_transcript_source_invalid', 422)
            inputs['transcript_source'] = transcript_source
        fingerprint = digest(dict(source_id=source_id, **inputs))
        with self._db(write=True) as db:
            prior = db.execute(f'SELECT {METADATA}, request_sha256 FROM sound_reference_comparisons '
                               'WHERE owner=? AND request_id=?', (owner, request_id)).fetchone()
            if prior is not None:
                if prior['request_sha256'] != fingerprint:
                    raise ServiceError('sound_reference_request_conflict', 409)
                return self._public(prior)
            if not self.synthesis_available:
                raise ServiceError('sound_reference_synthesis_unavailable', 503)
            observation, _ = resolve_source_evidence(self.sound_learning, owner, source_id, candidate_index,
                                                    source_start_seconds, source_end_seconds)
            inputs['source_observation'] = observation
            comparison_id, now = uuid4().hex, self.clock()
            db.execute('''INSERT INTO sound_reference_comparisons
                (id, owner, request_id, request_sha256, source_id, input, state, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)''',
                       (comparison_id, owner, request_id, fingerprint, source_id, _pack(inputs), now, now))
            result = self._public(self._row(db, owner, comparison_id))
        self.wake.set()
        return result

    def _claim(self):
        now = self.clock()
        with self._db(write=True) as db:
            db.execute('''UPDATE sound_reference_comparisons SET
                state=CASE WHEN speech IS NULL THEN 'failed' ELSE 'completed' END,
                error=CASE WHEN speech IS NULL THEN 'sound_reference_synthesis_outcome_unknown' END,
                differences=CASE WHEN speech IS NOT NULL THEN ? END, deadline_at=NULL, updated_at=?
                WHERE state='generating' AND deadline_at<=?''', (_pack({'state': 'unavailable'}), now, now))
            row = db.execute('SELECT id, owner, source_id, input FROM sound_reference_comparisons '
                             "WHERE state='queued' ORDER BY created_at, rowid LIMIT 1").fetchone()
            if row is None:
                return None
            settings = self.speech_client.settings
            synthesis = dict(model=settings.model, voice=settings.voice, speed=1.0)
            deadline = now + SYNTHESIS_SECONDS
            db.execute("UPDATE sound_reference_comparisons SET state='generating', synthesis=?, "
                       'deadline_at=?, updated_at=? WHERE id=?', (_pack(synthesis), deadline, now, row['id']))
            return dict(row, deadline=deadline, synthesis=synthesis)

    def _finish(self, job, *, state, error=None, differences=None):
        with self._db(write=True) as db:
            db.execute('UPDATE sound_reference_comparisons SET state=?, error=?, differences=?, '
                       "deadline_at=NULL, updated_at=? WHERE id=? AND deadline_at=? AND state='generating'",
                       (state, error, _pack(differences) if differences is not None else None, self.clock(),
                        job['id'], job['deadline']))

    def _source_path(self, job, observation):
        media_url = observation['evidence']['media_url']
        filename = media_url.rsplit('/', 1)[1]
        return self.sound_learning.get_evidence(job['owner'], job['source_id'], filename)[0]

    def _measure(self, job, inputs, speech):
        if self.audio_diagnostics is None:
            return {'state': 'unavailable'}
        try:
            observation = inputs['source_observation']
            path = self._source_path(job, observation)
            offsets = self._offsets(inputs['source_start_seconds'], inputs['source_end_seconds'], observation)
            differences = self.audio_diagnostics.compare(path, speech, text=inputs['text'], **offsets)
            if not isinstance(differences, dict):
                raise ValueError('Invalid sound reference measurements')
            _pack(differences)
            return differences
        except Exception as error:
            _LOGGER.warning('Sound reference comparison measurements failed: %s', type(error).__name__)
            return {'state': 'unavailable'}

    def advance(self):
        if not self.synthesis_available or self.stopping.is_set():
            return False
        job = self._claim()
        if job is None:
            return False
        inputs = json.loads(job['input'])
        synthesis = job['synthesis']
        try:
            speech = self.speech_client.synthesize(inputs['text'], voice=synthesis['voice'],
                                                   speed=synthesis['speed'], cancel_event=self.stopping).data
            info = inspect_wav(speech)
            synthesis.update(wav_sha256=hashlib.sha256(speech).hexdigest(), duration_seconds=info.duration_seconds)
        except Exception as error:
            if not isinstance(error, ServiceError):
                _LOGGER.warning('Sound reference synthesis failed: %s', type(error).__name__)
            code = error.code if isinstance(error, ServiceError) else 'sound_reference_synthesis_failed'
            self._finish(job, state='failed', error=code)
            return True
        with self._db(write=True) as db:
            saved = db.execute('UPDATE sound_reference_comparisons SET speech=?, synthesis=?, updated_at=? '
                               "WHERE id=? AND deadline_at=? AND state='generating'",
                               (speech, _pack(synthesis), self.clock(), job['id'], job['deadline']))
        if saved.rowcount == 1:
            differences = self._measure(job, inputs, speech)
            self._finish(job, state='completed', differences=differences)
        return True

    def _run(self):
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                if self.advance():
                    continue
            except sqlite3.Error as error:
                _LOGGER.warning('Sound reference comparison queue temporarily unavailable: %s', type(error).__name__)
            self.wake.wait(1)

    def start(self):
        if self.synthesis_available and self.worker is None and not self.stopping.is_set():
            self.worker = threading.Thread(target=self._run, name='sound-reference-comparisons', daemon=True)
            self.worker.start()

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.worker is not None:
            self.worker.join(timeout=3)
