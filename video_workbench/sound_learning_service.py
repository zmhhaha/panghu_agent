"""Persistent sound studies scoped to the authenticated workbench owner."""

from contextlib import closing, contextmanager
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, canonical_bytes, digest
from .remote_reference_media import SOURCE_ACQUISITION_ERRORS, normalize_source_url
from .sound_learning_media import MAX_WINDOW_SECONDS, WINDOW_SECONDS


TARGETS = ('narration', 'music', 'sound_effects')
_SOURCE_ACQUISITION_ERRORS = SOURCE_ACQUISITION_ERRORS | {
    'narrative_source_duration_unsupported',
    'sound_learning_audio_empty',
    'sound_learning_audio_incomplete',
}
TASK_SECONDS = 60 * 60
EVIDENCE_MEDIA_TYPES = {
    '.aac': 'audio/aac',
    '.flac': 'audio/flac',
    '.m4a': 'audio/mp4',
    '.mp3': 'audio/mpeg',
    '.mp4': 'video/mp4',
    '.ogg': 'audio/ogg',
    '.opus': 'audio/ogg',
    '.wav': 'audio/wav',
    '.webm': 'audio/webm',
}
_RESULT_STATES = {'completed', 'insufficient_evidence', 'failed'}
_REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}\Z')
_FILENAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\Z')
_SKILL_ID = re.compile(rf'([a-f0-9]{{32}})-({"|".join(TARGETS)})-(0|[1-9][0-9]{{0,8}})\Z')
_LOGGER = logging.getLogger(__name__)


def _owner_check(owner):
    if not isinstance(owner, str) or not 0 < len(owner) <= 256:
        raise ServiceError('sound_learning_unauthorized', 401)


def _failed_target(reason):
    return {'state': 'failed', 'reason': reason, 'evidence': []}


def _clip_data(value, text_fields):
    if not isinstance(value, dict):
        raise ValueError('Invalid sound learning clip')
    start = value.get('start_seconds')
    end = value.get('end_seconds')
    if not all(type(item) in (int, float) and math.isfinite(item) for item in (start, end)) or not 0 <= start < end:
        raise ValueError('Invalid sound learning clip range')
    clip = {'start_seconds': start, 'end_seconds': end}
    for field in text_fields:
        content = value.get(field)
        if not isinstance(content, str) or not content.strip():
            raise ValueError('Invalid sound learning clip text')
        clip[field] = content
    return clip


def _evidence_path(directory, filename):
    if not isinstance(filename, str) or not _FILENAME.fullmatch(filename):
        return None
    path = directory / filename
    if path.suffix.lower() not in EVIDENCE_MEDIA_TYPES or directory.is_symlink() or path.is_symlink():
        return None
    return path if path.is_file() else None


def _evidence_url(source_id, filename):
    return f'/api/v1/sound-learning/sources/{source_id}/evidence/{filename}'


def _target_result(value, directory):
    if not isinstance(value, dict) or value.get('state') not in _RESULT_STATES:
        raise ValueError('Invalid sound learning result state')
    result = {'state': value['state'], 'evidence': []}
    for field in ('summary', 'reason'):
        if value.get(field) is not None:
            if not isinstance(value[field], str):
                raise ValueError('Invalid sound learning result text')
            result[field] = value[field]
    evidence = value.get('evidence')
    if not isinstance(evidence, list):
        raise ValueError('Invalid sound learning evidence')
    for item in evidence:
        clip = _clip_data(item, ('label',))
        if _evidence_path(directory, item.get('filename')) is not None:
            clip['filename'] = item['filename']
        result['evidence'].append(clip)
    if 'candidates' in value:
        candidates = value['candidates']
        if not isinstance(candidates, list):
            raise ValueError('Invalid sound learning candidates')
        result['candidates'] = [_clip_data(item, ('title', 'description')) for item in candidates]
    return result


class SoundLearningService:
    def __init__(self, path, engine=None, *, evidence_dir=None, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.evidence_dir = Path(evidence_dir) if evidence_dir is not None else self.path.parent / 'evidence'
        self.engine = engine
        self.clock = clock
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.worker = None
        self.engine_closed = False
        with self._db(write=True) as db:
            db.execute(f'''CREATE TABLE IF NOT EXISTS sound_learning_sources (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL,
                request_sha256 TEXT NOT NULL, url TEXT NOT NULL, targets TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '', results TEXT, error TEXT,
                state TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                deadline_at REAL, sample_seconds INTEGER NOT NULL DEFAULT {WINDOW_SECONDS}, archived_at REAL,
                UNIQUE (owner, request_id)
            )''')
            columns = {column['name'] for column in db.execute('PRAGMA table_info(sound_learning_sources)')}
            if 'sample_seconds' not in columns:
                db.execute(f'ALTER TABLE sound_learning_sources '
                           f'ADD COLUMN sample_seconds INTEGER NOT NULL DEFAULT {WINDOW_SECONDS}')
            if 'archived_at' not in columns:
                db.execute('ALTER TABLE sound_learning_sources ADD COLUMN archived_at REAL')
            db.execute('CREATE INDEX IF NOT EXISTS sound_learning_queue '
                       'ON sound_learning_sources(state, created_at)')
            db.execute('CREATE INDEX IF NOT EXISTS sound_learning_owner '
                       'ON sound_learning_sources(owner, created_at)')

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _row(db, owner, source_id):
        row = db.execute('SELECT * FROM sound_learning_sources WHERE owner=? AND id=?',
                         (owner, source_id)).fetchone()
        if row is None:
            raise ServiceError('sound_learning_source_not_found', 404)
        return row

    @staticmethod
    def _public(row):
        targets = json.loads(row['targets'])
        document = {key: row[key] for key in (
            'id', 'url', 'title', 'state', 'created_at', 'updated_at', 'sample_seconds'
        )}
        document['targets'] = targets
        if row['archived_at'] is not None:
            document['archived'] = True
        if row['error']:
            document['error'] = row['error']
        if row['results'] is not None:
            results = json.loads(row['results'])
        elif row['state'] == 'failed':
            if row['error'] in _SOURCE_ACQUISITION_ERRORS:
                document['source_acquisition_failed'] = True
            results = {target: _failed_target(row['error']) for target in targets}
        else:
            return document
        for result in results.values():
            for clip in result['evidence']:
                filename = clip.pop('filename', None)
                if filename:
                    clip['media_url'] = _evidence_url(row['id'], filename)
        document['results'] = results
        return document

    def submit_source(self, owner, request_id, source_url, targets, *, sample_seconds=WINDOW_SECONDS):
        _owner_check(owner)
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise ServiceError('sound_learning_request_id_invalid', 422)
        if (not isinstance(targets, (list, tuple)) or not 1 <= len(targets) <= len(TARGETS)
                or any(target not in TARGETS for target in targets) or len(set(targets)) != len(targets)):
            raise ServiceError('sound_learning_targets_invalid', 422)
        if type(sample_seconds) is not int or not WINDOW_SECONDS <= sample_seconds <= MAX_WINDOW_SECONDS:
            raise ServiceError('sound_learning_sample_seconds_invalid', 422)
        targets = [target for target in TARGETS if target in targets]
        url = normalize_source_url(source_url)
        request = {'url': url, 'targets': targets}
        if sample_seconds != WINDOW_SECONDS:
            request['sample_seconds'] = sample_seconds
        request_sha256 = digest(request)
        with self._db(write=True) as db:
            row = db.execute('SELECT * FROM sound_learning_sources WHERE owner=? AND request_id=?',
                             (owner, request_id)).fetchone()
            if row is not None:
                if row['request_sha256'] != request_sha256:
                    raise ServiceError('sound_learning_request_conflict', 409)
                return self._public(row)
            if self.engine is None:
                raise ServiceError('sound_learning_unavailable', 503)
            source_id = uuid4().hex
            now = self.clock()
            db.execute('''INSERT INTO sound_learning_sources
                (id, owner, request_id, request_sha256, url, targets, state, created_at, updated_at, sample_seconds)
                VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)''',
                (source_id, owner, request_id, request_sha256, url, json.dumps(targets), now, now, sample_seconds))
            document = self._public(self._row(db, owner, source_id))
        self.wake.set()
        return document

    def list_sources(self, owner):
        _owner_check(owner)
        with self._db() as db:
            return [self._public(row) for row in db.execute('''SELECT * FROM sound_learning_sources
                WHERE owner=? AND archived_at IS NULL ORDER BY created_at DESC, rowid DESC''', (owner,))]

    def _skill(self, source, target, result, index):
        candidate = result['candidates'][index]
        source_id = source['id']
        directory = self.evidence_dir / source_id
        clip = next((item for item in result['evidence']
                     if item['start_seconds'] <= candidate['start_seconds']
                     and candidate['end_seconds'] <= item['end_seconds']
                     and _evidence_path(directory, item.get('filename')) is not None), None)
        evidence = None
        if clip is not None:
            evidence = {field: clip[field] for field in ('label', 'start_seconds', 'end_seconds')}
            evidence['media_url'] = _evidence_url(source_id, clip['filename'])
        return dict(candidate, id=f'{source_id}-{target}-{index}', source_id=source_id,
                    source_title=source['title'] or source['url'], source_url=source['url'],
                    target=target, candidate_index=index, evidence=evidence)

    def list_skills(self, owner):
        _owner_check(owner)
        with self._db() as db:
            sources = db.execute('''SELECT id, url, title, targets, results FROM sound_learning_sources
                WHERE owner=? AND archived_at IS NULL AND state IN ('completed', 'partial') AND results IS NOT NULL
                ORDER BY created_at DESC, rowid DESC''', (owner,)).fetchall()

        skills = []
        collected = set()
        for source in sources:
            targets = tuple(sorted(json.loads(source['targets'])))
            results = json.loads(source['results'])
            for target in TARGETS:
                result = results.get(target, {})
                candidates = result.get('candidates', [])
                key = (source['url'], targets, target)
                if key in collected or result.get('state') != 'completed' or not candidates:
                    continue
                collected.add(key)
                skills.extend(self._skill(source, target, result, index) for index in range(len(candidates)))
        return skills

    def get_skill(self, owner, skill_id):
        _owner_check(owner)
        matched = _SKILL_ID.fullmatch(skill_id)
        if matched is None:
            raise ServiceError('sound_learning_skill_not_found', 404)
        source_id, target, ordinal = matched.groups()
        with self._db() as db:
            source = db.execute('''SELECT id, url, title, results FROM sound_learning_sources
                WHERE id=? AND owner=? AND archived_at IS NULL AND state IN ('completed', 'partial')
                  AND results IS NOT NULL''', (source_id, owner)).fetchone()
        if source is not None:
            result = json.loads(source['results']).get(target, {})
            index = int(ordinal)
            if result.get('state') == 'completed' and index < len(result.get('candidates', [])):
                return self._skill(source, target, result, index)
        raise ServiceError('sound_learning_skill_not_found', 404)

    def get_source(self, owner, source_id):
        _owner_check(owner)
        with self._db() as db:
            return self._public(self._row(db, owner, source_id))

    def get_evidence(self, owner, source_id, filename):
        _owner_check(owner)
        with self._db() as db:
            row = self._row(db, owner, source_id)
        results = json.loads(row['results']) if row['results'] is not None else {}
        if any(clip.get('filename') == filename for result in results.values() for clip in result['evidence']):
            path = _evidence_path(self.evidence_dir / row['id'], filename)
            if path is not None:
                return path, EVIDENCE_MEDIA_TYPES[path.suffix.lower()]
        raise ServiceError('sound_learning_evidence_not_found', 404)

    def _claim(self):
        with self._db(write=True) as db:
            now = self.clock()
            db.execute('''UPDATE sound_learning_sources
                SET state='failed', error='sound_learning_timed_out', updated_at=?, deadline_at=NULL
                WHERE state='running' AND deadline_at<=?''', (now, now))
            row = db.execute('''SELECT * FROM sound_learning_sources WHERE state='queued'
                ORDER BY created_at, rowid LIMIT 1''').fetchone()
            if row is None:
                return None
            deadline = now + TASK_SECONDS
            db.execute("UPDATE sound_learning_sources SET state='running', updated_at=?, deadline_at=? WHERE id=?",
                       (now, deadline, row['id']))
        return dict(row, deadline_at=deadline)

    def _study(self, row):
        targets = json.loads(row['targets'])
        directory = self.evidence_dir / row['id']
        directory.mkdir(parents=True, exist_ok=True)
        options = {}
        if row['sample_seconds'] != WINDOW_SECONDS:
            options['sample_seconds'] = row['sample_seconds']
        study = self.engine.study(row['url'], targets, evidence_dir=directory, deadline_at=row['deadline_at'],
                                  **options)
        title = study['title']
        if not isinstance(title, str) or not title.strip():
            raise ValueError('Invalid sound learning source title')
        results = {}
        for target in targets:
            try:
                results[target] = _target_result(study['results'][target], directory)
            except (KeyError, TypeError, ValueError, OverflowError):
                results[target] = _failed_target('sound_learning_result_invalid')
        states = {result['state'] for result in results.values()}
        state = next(iter(states)) if len(states) == 1 else 'partial'
        return title, state, canonical_bytes(results).decode('utf-8')

    def advance(self):
        if self.engine is None:
            return False
        row = self._claim()
        if row is None:
            return False
        try:
            title, state, results = self._study(row)
            error = None
        except Exception as exc:
            if not isinstance(exc, ServiceError):
                _LOGGER.warning('Sound learning job failed: %s', type(exc).__name__)
            error = exc.code if isinstance(exc, ServiceError) else 'sound_learning_worker_failed'
            title, state, results = '', 'failed', None
        with self._db(write=True) as db:
            now = self.clock()
            if now >= row['deadline_at']:
                error = 'sound_learning_timed_out'
                state = 'failed'
                results = None
            db.execute('''UPDATE sound_learning_sources
                SET state=?, title=?, results=?, error=?, updated_at=?, deadline_at=NULL
                WHERE id=? AND state='running' AND deadline_at=?''',
                (state, title, results, error, now, row['id'], row['deadline_at']))
        return True

    def _run(self):
        try:
            while not self.stopping.is_set():
                self.wake.clear()
                try:
                    if self.advance():
                        continue
                except sqlite3.Error as exc:
                    _LOGGER.warning('Sound learning queue temporarily unavailable: %s', type(exc).__name__)
                self.wake.wait(1)
        finally:
            self._close_engine()

    def _close_engine(self):
        if not self.engine_closed:
            self.engine_closed = True
            closer = getattr(self.engine, 'close', None)
            if closer is not None:
                closer()

    def start(self):
        if self.engine is not None and self.worker is None and not self.stopping.is_set():
            self.worker = threading.Thread(target=self._run, name='sound-learning', daemon=True)
            self.worker.start()

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.worker is None:
            self._close_engine()
        else:
            self.worker.join(timeout=3)
