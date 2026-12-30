"""Durable source learning, cross-topic validation, and scoped publication."""
from contextlib import closing, contextmanager
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
import unicodedata
from urllib.parse import urlsplit
from uuid import uuid4

from agent_service.contracts import ServiceError, canonical_bytes, digest
from . import narrative_checkpoints as checkpoints
from .remote_reference_media import SOURCE_ACQUISITION_ERRORS, normalize_source_url
from .wikiskill_targets import narrative_production_guidance, target_catalogue, target_ids


LIBRARIES = frozenset({'script', 'storyboard'})
_SOURCE_ACQUISITION_ERRORS = SOURCE_ACQUISITION_ERRORS | {
    'narrative_audio_incomplete',
    'narrative_source_duration_unsupported',
    'narrative_video_incomplete',
    'remote_reference_quality_changed',
}
REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}\Z')
TASK_SECONDS = 60 * 60
MAX_TARGET_ATTEMPTS = 3
_UNSUITABLE = frozenset({'narrative_validation_technique_not_visible',
                         'narrative_validation_needs_distinct_frames',
                         'narrative_validation_source_evidence_required'})
LOGGER = logging.getLogger(__name__)

_STORYBOARD_ANALYSIS_VERSION = 2
_SOURCE_ATTEMPT_INDEX = """
    CREATE UNIQUE INDEX IF NOT EXISTS narrative_live_source
        ON narrative_sources(owner, domain, url)
        WHERE state IN ('queued', 'running') OR (domain='script' AND state='completed')
"""

_SOURCE_WITH_STORYBOARD = """
    SELECT source.*, storyboard.id AS storyboard_source_id,
           json_extract(storyboard.study, '$.source.title') AS storyboard_title
    FROM narrative_sources AS source
    LEFT JOIN narrative_sources AS storyboard
      ON source.domain='script' AND source.state='failed'
     AND storyboard.id=(
        SELECT id FROM narrative_sources
        WHERE owner=source.owner AND domain='storyboard' AND url=source.url AND state='completed'
        ORDER BY completed_sequence DESC LIMIT 1
     )
"""


def _require(condition, code, status=422):
    if not condition:
        raise ServiceError(code, status)


def _text(value, limit, *, empty=False):
    _require(isinstance(value, str) and (empty or value.strip()) and len(value) <= limit,
             'narrative_learning_text_invalid')
    return value.strip()


def _pack(value):
    data = canonical_bytes(value)
    _require(len(data) <= 4 * 1024 * 1024, 'narrative_learning_record_too_large', 413)
    return data.decode()


def _topic_key(text):
    return ''.join(c for c in unicodedata.normalize('NFKC', text).casefold() if c.isalnum())


def _search_terms(text):
    words = re.findall(r'[a-z0-9]+|[\u3400-\u9fff]+', unicodedata.normalize('NFKC', text).casefold())
    return {term for word in words for term in (
        [word[i:i + 2] for i in range(len(word) - 1)] if len(word) > 1 and '\u3400' <= word[0] <= '\u9fff' else [word])}


def _range(row, duration):
    start, end = row.get('start_seconds'), row.get('end_seconds')
    _require(all(type(value) in (int, float) and math.isfinite(value) for value in (start, end))
             and 0 <= start < end <= duration, 'narrative_learning_time_range_invalid')
    return dict(start_seconds=start, end_seconds=end)


def _uses_visual_samples(study):
    return (study.get('coverage') or {}).get('frame_scope') == 'script_visual_samples'


def _has_storyboard_samples(study):
    return (study.get('coverage') or {}).get('frame_scope') == 'cut_start_frames_and_visual_samples'


def _current_storyboard_analysis(study):
    return (study.get('coverage') or {}).get('storyboard_analysis_version') == _STORYBOARD_ANALYSIS_VERSION


def _checked_visual_evidence(study, duration, *, storyboard=False):
    samples = study.get('visual_evidence')
    _require(isinstance(samples, list) and 1 <= len(samples) <= 80
             and not study.get('transcript') and (storyboard or not study.get('shots')),
             'narrative_learning_visual_evidence_invalid')
    evidence = {}
    previous_end = 0
    for sample in samples:
        _require(isinstance(sample, dict), 'narrative_learning_visual_evidence_invalid')
        span = _range(sample, duration)
        identity = _text(sample.get('id'), 160)
        moment, frame_hash = sample.get('evidence_time'), sample.get('frame_sha256')
        _require(identity not in evidence and math.isclose(span['start_seconds'], previous_end, abs_tol=.001)
                 and type(moment) in (int, float) and span['start_seconds'] <= moment <= span['end_seconds']
                 and isinstance(frame_hash, str) and re.fullmatch(r'[0-9a-f]{64}', frame_hash) is not None,
                 'narrative_learning_visual_evidence_invalid')
        evidence[identity] = dict(span, id=identity, evidence_time=moment, frame_sha256=frame_hash,
                                  description=_text(sample.get('description'), 1800))
        if sample.get('onscreen_text'):
            evidence[identity]['onscreen_text'] = _text(sample['onscreen_text'], 1000)
        if storyboard:
            preview = sample.get('preview_image')
            _require(isinstance(preview, str) and len(preview) <= 176000
                     and preview.startswith('data:image/jpeg;base64,'), 'narrative_learning_visual_evidence_invalid')
            evidence[identity]['preview_image'] = preview
        previous_end = span['end_seconds']
    _require(math.isclose(previous_end, duration, abs_tol=.001), 'narrative_learning_visual_evidence_invalid')
    return evidence


def _checked_study(study, url, domain):
    source = study.get('source') or {}
    _require(source.get('request_url', source.get('url')) == url, 'narrative_learning_source_mismatch')
    _require(normalize_source_url(source.get('url')) == source['url']
             and urlsplit(source['url']).hostname == 'www.bilibili.com', 'narrative_learning_source_mismatch')
    duration = source.get('duration_seconds')
    _require(type(duration) in (int, float) and math.isfinite(duration) and 0 < duration <= 21600,
             'narrative_learning_duration_invalid')
    title = _text(source.get('title'), 400)
    topic = _text(study.get('topic'), 240)
    _require(_topic_key(topic), 'narrative_learning_topic_invalid')
    script_samples = domain == 'script' and _uses_visual_samples(study)
    storyboard_samples = domain == 'storyboard' and _has_storyboard_samples(study)
    visual = _checked_visual_evidence(study, duration, storyboard=storyboard_samples) if (
        script_samples or storyboard_samples) else {}
    candidates = []
    for value in study.get('candidates', []):
        evidence = []
        for item in value.get('evidence', []):
            frame = dict(_range(item, duration), description=_text(item.get('description', item.get('label')), 1800))
            if item.get('evidence_id') is not None:
                frame['evidence_id'] = _text(item['evidence_id'], 160)
            if visual:
                sample = visual.get(frame.get('evidence_id'))
                _require(sample and all(frame[key] == sample[key] for key in ('start_seconds', 'end_seconds')),
                         'narrative_learning_visual_evidence_invalid')
                frame.update(evidence_time=sample['evidence_time'], frame_sha256=sample['frame_sha256'])
            evidence.append(frame)
        _require(0 < len(evidence) <= 24, 'narrative_learning_candidate_evidence_missing')
        candidate = dict(id=uuid4().hex, title=_text(value.get('title'), 200),
                         technique=_text(value.get('technique'), 3000),
                         applicability=_text(value.get('applicability'), 3000), evidence=evidence)
        for key in ('evidence_kind', 'goal', 'limitations'):
            if isinstance(value.get(key), str):
                candidate[key] = _text(value[key], 3000)
        if visual:
            candidate['evidence_kind'] = 'storyboard_visual_sample' if storyboard_samples else 'visual_sample'
        candidates.append(candidate)
    _require(len(candidates) <= 40, 'narrative_learning_candidates_limit')
    chapters = []
    for section in study.get('sections', []):
        interval = _range(section, duration)
        ids = [candidate['id'] for candidate in candidates if any(
            frame['start_seconds'] < interval['end_seconds'] and frame['end_seconds'] > interval['start_seconds']
            for frame in candidate['evidence'])]
        chapter = dict(interval, title=_text(section.get('title'), 300),
                       description=_text(section.get('description', section.get('summary')), 4000),
                       candidate_ids=ids)
        for field in ('explanation_ranges', 'demonstration_ranges', 'demonstration_status',
                      'demonstration_evidence_error', 'visual_evidence'):
            if field in section:
                chapter[field] = section[field]
        chapters.append(chapter)
    checked = dict(study, source=dict(source, title=title), topic=topic, candidates=candidates,
                   chapters=sorted(chapters, key=lambda row: row['start_seconds']))
    if visual:
        checked['visual_evidence'] = list(visual.values())
    return checked


class NarrativeLearningService:
    """Only the injected engine creates studies and comparisons.

    Requests atomically bind idempotency keys to owner-scoped records. Workers
    claim jobs in SQLite and resume checkpoints under fenced leases. The
    original deadline still bounds automatic recovery.
    """

    def __init__(self, path, engine=None, *, clock=time.time, publication_mode='reviewed'):
        if publication_mode not in {'automatic', 'reviewed'}:
            raise ValueError('narrative_learning_publication_mode_invalid')
        self.publication_mode = publication_mode
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = engine
        self.clock = clock
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.worker = None
        self.engine_closed = False
        with self._db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            checkpoints.install(db)
            db.executescript('''
                CREATE TABLE IF NOT EXISTS narrative_sources (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, domain TEXT NOT NULL, url TEXT NOT NULL,
                    state TEXT NOT NULL, stage TEXT NOT NULL, error TEXT, created_at REAL NOT NULL,
                    updated_at REAL NOT NULL, deadline_at REAL, completed_sequence INTEGER, study TEXT
                );
                CREATE TABLE IF NOT EXISTS narrative_validations (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, domain TEXT NOT NULL,
                    source_id TEXT NOT NULL REFERENCES narrative_sources(id), candidate_id TEXT NOT NULL,
                    requested_target_id TEXT REFERENCES narrative_sources(id),
                    target_source_id TEXT REFERENCES narrative_sources(id), selection_reason TEXT,
                    state TEXT NOT NULL, stage TEXT NOT NULL, error TEXT, created_at REAL NOT NULL,
                    updated_at REAL NOT NULL, deadline_at REAL, checked_sequence INTEGER NOT NULL DEFAULT 0,
                    comparison TEXT, decision TEXT, skill_id TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS narrative_active_validation
                    ON narrative_validations(owner, domain, source_id, candidate_id)
                    WHERE state IN ('queued', 'waiting', 'running', 'ready', 'published');
                CREATE TABLE IF NOT EXISTS narrative_target_attempts (
                    validation_id TEXT NOT NULL REFERENCES narrative_validations(id),
                    target_id TEXT NOT NULL REFERENCES narrative_sources(id),
                    cycle INTEGER NOT NULL, error TEXT NOT NULL, reason TEXT NOT NULL,
                    PRIMARY KEY(validation_id,target_id)
                );
                CREATE TABLE IF NOT EXISTS narrative_visual_experiments (
                    validation_id TEXT PRIMARY KEY REFERENCES narrative_validations(id) ON DELETE CASCADE,
                    mode TEXT NOT NULL CHECK(mode IN ('metaphor','camera'))
                );
                CREATE TABLE IF NOT EXISTS narrative_requests (
                    owner TEXT NOT NULL, domain TEXT NOT NULL, operation TEXT NOT NULL, request_id TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL, entity_id TEXT NOT NULL,
                    PRIMARY KEY (owner, domain, operation, request_id)
                );
                CREATE TABLE IF NOT EXISTS narrative_skills (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, domain TEXT NOT NULL,
                    validation_id TEXT UNIQUE REFERENCES narrative_validations(id),
                    created_at REAL NOT NULL, document TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS narrative_transcripts (
                    source_id TEXT NOT NULL REFERENCES narrative_sources(id), revision INTEGER NOT NULL,
                    document TEXT NOT NULL, PRIMARY KEY(source_id, revision)
                );
                CREATE TABLE IF NOT EXISTS narrative_whole_scripts (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, domain TEXT NOT NULL,
                    source_id TEXT NOT NULL REFERENCES narrative_sources(id),
                    transcript_revision INTEGER NOT NULL, transcript_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL, stage TEXT NOT NULL, error TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL, deadline_at REAL, result TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS narrative_live_whole_script
                    ON narrative_whole_scripts(source_id, transcript_revision)
                    WHERE state IN ('queued', 'running', 'completed');
                CREATE INDEX IF NOT EXISTS narrative_whole_script_history
                    ON narrative_whole_scripts(source_id, transcript_revision);
                CREATE INDEX IF NOT EXISTS narrative_whole_script_queue
                    ON narrative_whole_scripts(state, created_at);
                CREATE TABLE IF NOT EXISTS narrative_skill_reviews (
                    sequence INTEGER PRIMARY KEY, skill_id TEXT NOT NULL REFERENCES narrative_skills(id),
                    document TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS narrative_skill_review_history
                    ON narrative_skill_reviews(skill_id, sequence);
                CREATE TABLE IF NOT EXISTS narrative_feedback (
                    id TEXT PRIMARY KEY, validation_id TEXT NOT NULL REFERENCES narrative_validations(id),
                    document TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS narrative_usage_proposals (
                    validation_id TEXT PRIMARY KEY REFERENCES narrative_validations(id),
                    group_skill_id TEXT NOT NULL REFERENCES narrative_skills(id),
                    goal TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS narrative_skill_cases (
                    id TEXT PRIMARY KEY, skill_id TEXT NOT NULL REFERENCES narrative_skills(id),
                    source_id TEXT NOT NULL REFERENCES narrative_sources(id),
                    candidate_id TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE(skill_id, source_id, candidate_id)
                );
                CREATE INDEX IF NOT EXISTS narrative_source_catalogue
                    ON narrative_sources(owner, domain, completed_sequence);
                CREATE INDEX IF NOT EXISTS narrative_validation_catalogue
                    ON narrative_validations(owner, domain, created_at);
                CREATE INDEX IF NOT EXISTS narrative_skill_catalogue
                    ON narrative_skills(owner, domain, created_at);
                CREATE TABLE IF NOT EXISTS narrative_wikiskill_releases (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, domain TEXT NOT NULL,
                    sequence INTEGER NOT NULL, document TEXT NOT NULL,
                    UNIQUE(owner, domain, sequence)
                );
            ''')
        self._migrate_skill_table()
        with self._db(write=True) as db:
            db.execute("""
                CREATE INDEX IF NOT EXISTS narrative_skill_source ON narrative_skills(
                    owner, domain, json_extract(document,'$.source_id')
                )
            """)
            index = db.execute("SELECT sql FROM sqlite_master WHERE name='narrative_live_source'").fetchone()
            if index and "state != 'failed'" in index['sql']:
                db.execute('DROP INDEX narrative_live_source')
            db.execute(_SOURCE_ATTEMPT_INDEX)
            if self.publication_mode == 'automatic':
                self._backfill_skills(db)

    def _migrate_skill_table(self):
        # Keep child tables pointing to narrative_skills while its required validation becomes optional.
        with self._db() as db:
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute('BEGIN IMMEDIATE')
            columns = db.execute('PRAGMA table_info(narrative_skills)').fetchall()
            if next(column for column in columns if column['name'] == 'validation_id')['notnull']:
                db.execute('''
                    CREATE TABLE narrative_skills_new (
                        id TEXT PRIMARY KEY, owner TEXT NOT NULL, domain TEXT NOT NULL,
                        validation_id TEXT UNIQUE REFERENCES narrative_validations(id),
                        created_at REAL NOT NULL, document TEXT NOT NULL
                    )
                ''')
                db.execute('INSERT INTO narrative_skills_new SELECT * FROM narrative_skills')
                db.execute('DROP TABLE narrative_skills')
                db.execute('ALTER TABLE narrative_skills_new RENAME TO narrative_skills')
                db.execute('CREATE INDEX narrative_skill_catalogue ON narrative_skills(owner, domain, created_at)')
                if db.execute('PRAGMA foreign_key_check').fetchone():
                    raise sqlite3.IntegrityError('narrative_learning_skill_migration_invalid')
            db.commit()

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=15, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db
            if write:
                db.commit()

    @staticmethod
    def _scope(owner, domain):
        _require(domain in LIBRARIES, 'narrative_learning_library_not_found', 404)
        _require(isinstance(owner, str) and 0 < len(owner) <= 256, 'narrative_learning_unauthorized', 401)

    @staticmethod
    def _row(db, table, owner, domain, row_id):
        row = db.execute(f'SELECT * FROM narrative_{table} WHERE id=? AND owner=? AND domain=?',
                         (row_id, owner, domain)).fetchone()
        _require(row is not None, 'narrative_learning_record_not_found', 404)
        return row

    @staticmethod
    def _request(db, owner, domain, operation, request_id, payload):
        _require(isinstance(request_id, str) and REQUEST_ID.fullmatch(request_id), 'narrative_learning_request_id_invalid')
        row = db.execute('SELECT request_sha256, entity_id FROM narrative_requests '
                         'WHERE owner=? AND domain=? AND operation=? AND request_id=?',
                         (owner, domain, operation, request_id)).fetchone()
        if row:
            _require(row['request_sha256'] == digest(payload), 'narrative_learning_request_conflict', 409)
            return row['entity_id']
        return None

    @staticmethod
    def _bind(db, owner, domain, operation, request_id, payload, entity):
        db.execute('INSERT INTO narrative_requests VALUES (?,?,?,?,?,?)',
                   (owner, domain, operation, request_id, digest(payload), entity))

    @staticmethod
    def _source_public(row, *, details=False, transcript=None):
        public = {key: row[key] for key in ('id', 'url', 'state', 'stage', 'error', 'created_at', 'updated_at')}
        public.update(title=row['url'], topic=None)
        if row['state'] == 'failed' and not row['study'] and row['error'] in _SOURCE_ACQUISITION_ERRORS:
            public['source_acquisition_failed'] = True
        if 'storyboard_source_id' in row.keys() and row['storyboard_source_id']:
            public['storyboard_source_id'] = row['storyboard_source_id']
            public['title'] = row['storyboard_title'] or row['url']
        if row['study']:
            study = json.loads(row['study'])
            public.update(title=study['source']['title'], topic=study['topic'],
                          duration_seconds=study['source']['duration_seconds'], source_url=study['source']['url'])
            if details:
                public.update({key: study[key] for key in ('chapters', 'candidates')}, coverage=study.get('coverage'),
                              summary=study.get('summary'),
                              shots=[{key: shot[key] for key in ('id', 'start_seconds', 'end_seconds', 'description',
                                                               'cut_confidence', 'cut_score')
                                      if key in shot} for shot in study.get('shots', [])])
                if transcript is not None:
                    public['transcript'] = transcript
                if _uses_visual_samples(study) or _has_storyboard_samples(study):
                    public['visual_evidence'] = [{key: value for key, value in sample.items()
                                                  if key != 'preview_image'} for sample in study['visual_evidence']]
            if row['domain'] == 'storyboard' and row['state'] == 'completed':
                public['can_reanalyze'] = not _current_storyboard_analysis(study)
        return public

    @staticmethod
    def _validation_public(row, *, details=True):
        public = {key: row[key] for key in ('id', 'source_id', 'candidate_id', 'target_source_id', 'selection_reason',
                                           'state', 'stage', 'error', 'created_at', 'updated_at', 'skill_id')}
        if row['comparison'] and details:
            public.update(json.loads(row['comparison']))
        if row['decision']:
            public['decision'] = json.loads(row['decision'])
        return public

    def list_sources(self, owner, domain):
        self._scope(owner, domain)
        with self._db() as db:
            rows = db.execute("""
                WITH ranked_sources AS (
                    SELECT rowid AS source_rowid, row_number() OVER (
                        PARTITION BY url ORDER BY CASE state
                            WHEN 'queued' THEN 0 WHEN 'running' THEN 0 WHEN 'completed' THEN 1 ELSE 2 END,
                            created_at DESC, rowid DESC
                    ) AS attempt_rank
                    FROM narrative_sources WHERE owner=? AND domain=?
                )
            """ + _SOURCE_WITH_STORYBOARD + """
                JOIN ranked_sources ON source.rowid=ranked_sources.source_rowid
                WHERE ranked_sources.attempt_rank=1
                ORDER BY source.created_at DESC, source.rowid DESC
            """, (owner, domain))
            return [self._source_public(row) for row in rows]

    def get_source(self, owner, domain, source_id):
        self._scope(owner, domain)
        with self._db() as db:
            db.execute('BEGIN')
            row = self._public_source_row(db, owner, domain, source_id)
            return self._source_detail(db, row)

    @staticmethod
    def _public_source_row(db, owner, domain, source_id):
        row = db.execute(_SOURCE_WITH_STORYBOARD + ' WHERE source.id=? AND source.owner=? AND source.domain=?',
                         (source_id, owner, domain)).fetchone()
        _require(row is not None, 'narrative_learning_record_not_found', 404)
        return row

    def _source_detail(self, db, row, *, transcript=None):
        if transcript is None and row['study'] and row['domain'] == 'script':
            transcript = self._transcript(db, row, allow_visual=True)
        source = self._source_public(row, details=True, transcript=transcript)
        if row['domain'] == 'script':
            source['whole_script'] = None
            source['previous_whole_script'] = None
            if transcript and transcript['segments']:
                analysis = db.execute("""
                    SELECT rowid AS sequence, * FROM narrative_whole_scripts
                    WHERE source_id=? AND transcript_revision=?
                    AND transcript_revision=coalesce(
                        (SELECT max(revision) FROM narrative_transcripts WHERE source_id=?), 1)
                    ORDER BY rowid DESC LIMIT 1
                """, (row['id'], transcript['revision'], row['id'])).fetchone()
                if analysis and analysis['transcript_sha256'] == digest(transcript['segments']):
                    source['whole_script'] = self._whole_script_public(analysis)
                    previous = db.execute("""
                        SELECT * FROM narrative_whole_scripts
                        WHERE source_id=? AND transcript_revision=? AND transcript_sha256=?
                          AND state IN ('completed', 'superseded') AND rowid<?
                        ORDER BY rowid DESC LIMIT 1
                    """, (row['id'], analysis['transcript_revision'],
                          analysis['transcript_sha256'], analysis['sequence'])).fetchone()
                    if previous is not None:
                        source['previous_whole_script'] = self._whole_script_public(previous)
        if source.get('candidates'):
            skills = {skill['candidate_id']: skill['id'] for skill in self._source_skills(db, row)}
            for candidate in source['candidates']:
                if candidate['id'] in skills:
                    candidate['published_skill_id'] = skills[candidate['id']]
        return source

    @staticmethod
    def _source_skills(db, source):
        return db.execute("""
            SELECT id, validation_id, json_extract(document,'$.candidate_id') AS candidate_id,
                   json_extract(document,'$.group_skill_id') AS group_skill_id
            FROM narrative_skills WHERE owner=? AND domain=? AND json_extract(document,'$.source_id')=?
            ORDER BY group_skill_id IS NULL, validation_id IS NOT NULL, created_at
        """, (source['owner'], source['domain'], source['id'])).fetchall()

    @staticmethod
    def _transcript(db, source, revision=None, *, allow_visual=False):
        _require(source['state'] == 'completed' and source['study'], 'narrative_learning_source_not_completed', 409)
        study = json.loads(source['study'])
        if _uses_visual_samples(study):
            if allow_visual:
                return None
            raise ServiceError('narrative_learning_transcript_not_available', 404)
        entry = db.execute('SELECT document FROM narrative_transcripts WHERE source_id=? '
                           'AND (? IS NULL OR revision=?) ORDER BY revision DESC LIMIT 1',
                           (source['id'], revision, revision)).fetchone()
        if entry:
            return json.loads(entry['document'])
        _require(revision in (None, 1), 'narrative_learning_transcript_revision_not_found', 404)
        return dict(revision=1, segments=study.get('transcript', []), affected_skill_ids=[])

    def get_transcript(self, owner, domain, source_id, *, revision=None):
        self._scope(owner, domain)
        _require(domain == 'script', 'narrative_learning_library_not_found', 404)
        with self._db() as db:
            return self._transcript(db, self._row(db, 'sources', owner, domain, source_id), revision)

    @staticmethod
    def _whole_script_public(row):
        status = 'completed' if row['state'] == 'superseded' else row['state']
        return {**{key: row[key] for key in ('id', 'transcript_revision', 'created_at', 'updated_at',
                                            'deadline_at', 'error')},
                'status': status, 'result': json.loads(row['result']) if row['result'] else None}

    def submit_whole_script(self, owner, domain, request_id, source_id, *, rerun=False):
        self._scope(owner, domain)
        _require(domain == 'script', 'narrative_learning_library_not_found', 404)
        payload = {'source_id': source_id}
        if rerun:
            payload['rerun'] = True
        with self._db(write=True) as db:
            entity = self._request(db, owner, domain, 'whole-script', request_id, payload)
            source = self._row(db, 'sources', owner, domain, source_id)
            transcript = self._transcript(db, source, allow_visual=True)
            _require(transcript and transcript['segments'], 'narrative_whole_script_requires_transcript', 409)
            revision = transcript['revision']
            checksum = digest(transcript['segments'])
            if entity is None:
                existing = db.execute("""
                    SELECT id,state FROM narrative_whole_scripts WHERE source_id=? AND transcript_revision=?
                    ORDER BY rowid DESC LIMIT 1
                """, (source_id, revision)).fetchone()
                reuse = existing is not None and (existing['state'] in ('queued', 'running')
                    or existing['state'] == 'completed' and not rerun)
                if reuse:
                    entity = existing['id']
                else:
                    _require(callable(getattr(self.engine, 'analyze_whole_script', None)),
                             'narrative_whole_script_unavailable', 503)
                    if existing is not None and existing['state'] == 'completed':
                        db.execute("UPDATE narrative_whole_scripts SET state='superseded' WHERE id=?",
                                   (existing['id'],))
                    entity, now = uuid4().hex, self.clock()
                    db.execute("""
                        INSERT INTO narrative_whole_scripts(
                            id,owner,domain,source_id,transcript_revision,transcript_sha256,
                            state,stage,created_at,updated_at
                        ) VALUES (?,?,?,?,?,?,'queued','queued',?,?)
                    """, (entity, owner, domain, source_id, revision, checksum, now, now))
                self._bind(db, owner, domain, 'whole-script', request_id, payload, entity)
            row = self._row(db, 'whole_scripts', owner, domain, entity)
            _require(row['transcript_revision'] == revision and row['transcript_sha256'] == checksum,
                     'narrative_whole_script_transcript_changed', 409)
            result = self._whole_script_public(row)
        self.wake.set()
        return result

    @staticmethod
    def _cites_segment(candidate, segment, segment_ids):
        for citation in candidate['evidence']:
            evidence_id = citation.get('evidence_id')
            if evidence_id in segment_ids:
                if evidence_id == segment['id']:
                    return True
            elif citation['start_seconds'] < segment['end_seconds'] and citation['end_seconds'] > segment['start_seconds']:
                return True
        return False

    @staticmethod
    def _draft_cites_segment(draft, segment):
        ids = list(draft.get('paragraph_ids', []))
        for shot in draft.get('shots', []):
            ids.extend(shot.get('evidence_ids', []))
        if ids:
            return segment['id'] in ids
        ranges = draft.get('passages') or [draft]
        spans = [(item.get('start_seconds'), item.get('end_seconds')) for item in ranges]
        spans = [(start, end) for start, end in spans if start is not None and end is not None]
        if spans:
            return any(start < segment['end_seconds'] and end > segment['start_seconds'] for start, end in spans)
        # Early drafts stored text without reference IDs. Match their original words.
        return bool(segment['text'] and segment['text'] in draft.get('text', ''))

    def _target_evidence_changed(self, db, source, draft, revision):
        if source['domain'] != 'script' or revision is None:
            return False
        changed = db.execute("SELECT json_extract(document,'$.segment_id') AS segment_id "
                             "FROM narrative_transcripts WHERE source_id=? AND revision>? "
                             "AND json_extract(document,'$.impact')='meaning'",
                             (source['id'], revision)).fetchall()
        if not changed:
            return False
        ids = {row['segment_id'] for row in changed}
        return any(segment['id'] in ids and self._draft_cites_segment(draft, segment)
                   for segment in self._transcript(db, source, revision)['segments'])

    @staticmethod
    def _fail_stale_comparison(db, validation_id, now):
        db.execute("UPDATE narrative_validations SET state='failed',stage='failed',updated_at=?,deadline_at=NULL,"
                   "error='narrative_learning_transcript_changed' WHERE id=?", (now, validation_id))

    def _pause_evidence(self, db, source, segment, revised, revision, now):
        study = json.loads(source['study'])
        segment_ids = {row['id'] for row in study.get('transcript', [])}
        candidates = {candidate['id'] for candidate in study['candidates']
                      if self._cites_segment(candidate, segment, segment_ids)}
        affected = []
        for skill in self._source_skills(db, source):
            if skill['candidate_id'] not in candidates:
                continue
            previous = self._last_skill_review(db, skill['id'])
            if previous and previous.get('validation_decision') == 'reject':
                continue
            pause = dict(status='paused', source_id=source['id'], segment_id=segment['id'],
                         transcript_revision=revision, previous_text=segment['text'], current_text=revised,
                         changed_at=now)
            db.execute('INSERT INTO narrative_skill_reviews(skill_id,document) VALUES (?,?)',
                       (skill['id'], _pack(pause)))
            affected.append(skill['id'])
        rows = db.execute("SELECT id,candidate_id FROM narrative_validations WHERE source_id=? "
                          "AND state IN ('running','ready')", (source['id'],)).fetchall()
        for row in rows:
            if row['candidate_id'] in candidates:
                self._fail_stale_comparison(db, row['id'], now)
        target_rows = db.execute("SELECT id,comparison FROM narrative_validations WHERE target_source_id=? "
                                 "AND state='ready'", (source['id'],)).fetchall()
        for row in target_rows:
            original = json.loads(row['comparison'])['original']
            if self._draft_cites_segment(original, segment):
                self._fail_stale_comparison(db, row['id'], now)
        return affected

    def correct_transcript(self, owner, domain, request_id, source_id, expected_revision, segment_id, text, *, impact='meaning'):
        self._scope(owner, domain)
        _require(domain == 'script', 'narrative_learning_library_not_found', 404)
        text = _text(text, 4000)
        _require(impact in {'meaning', 'wording'}, 'narrative_learning_transcript_impact_invalid')
        payload = dict(expected_revision=expected_revision, segment_id=segment_id, text=text, impact=impact)
        operation = 'transcript:' + source_id
        with self._db(write=True) as db:
            replay = self._request(db, owner, domain, operation, request_id, payload)
            source = self._row(db, 'sources', owner, domain, source_id)
            transcript = self._transcript(db, source, int(replay) if replay else None)
            if replay is None:
                _require(type(expected_revision) is int and transcript['revision'] == expected_revision,
                         'narrative_learning_transcript_revision_changed', 409)
                selected = next((item for item in transcript['segments'] if item['id'] == segment_id), None)
                _require(selected is not None, 'narrative_learning_transcript_segment_not_found', 404)
                _require(selected['text'] != text, 'narrative_learning_transcript_unchanged', 409)
                revision = expected_revision + 1
                now = self.clock()
                affected = self._pause_evidence(db, source, selected, text, revision, now) if impact == 'meaning' else []
                transcript = dict(revision=revision, segments=[dict(segment, text=text) if segment['id'] == segment_id
                                                               else segment for segment in transcript['segments']],
                                  affected_skill_ids=affected, impact=impact, segment_id=segment_id, changed_at=now)
                db.execute('INSERT INTO narrative_transcripts VALUES (?,?,?)', (source_id, revision, _pack(transcript)))
                db.execute("""
                    UPDATE narrative_whole_scripts
                    SET state='failed',stage='failed',error='narrative_whole_script_transcript_changed',
                        updated_at=?,deadline_at=NULL
                    WHERE source_id=? AND transcript_revision<? AND state IN ('queued','running')
                """, (now, source_id, revision))
                db.execute('UPDATE narrative_sources SET updated_at=? WHERE id=?', (now, source_id))
                self._bind(db, owner, domain, operation, request_id, payload, str(revision))
                source = self._row(db, 'sources', owner, domain, source_id)
            return self._source_detail(db, source, transcript=transcript) | {
                'affected_skill_ids': transcript['affected_skill_ids']}

    def submit_source(self, owner, domain, request_id, url, *, reanalyze=False):
        self._scope(owner, domain)
        url = normalize_source_url(url)
        _require(urlsplit(url).hostname == 'www.bilibili.com', 'narrative_learning_provider_unsupported')
        payload = {'url': url}
        if reanalyze:
            _require(domain == 'storyboard', 'narrative_learning_reanalysis_not_supported')
            payload['reanalyze'] = True
        with self._db(write=True) as db:
            entity = self._request(db, owner, domain, 'source', request_id, payload)
            if entity is None:
                found = db.execute("""SELECT id, state, study FROM narrative_sources
                    WHERE owner=? AND domain=? AND url=? AND state IN ('queued', 'running', 'completed')
                    ORDER BY state='completed', completed_sequence DESC, rowid DESC LIMIT 1
                """, (owner, domain, url)).fetchone()
                if (reanalyze and found and found['state'] == 'completed'
                        and not _current_storyboard_analysis(json.loads(found['study']))):
                    found = None
                entity = found['id'] if found else uuid4().hex
                if found is None:
                    _require(self.engine is not None, 'narrative_learning_unavailable', 503)
                    now = self.clock()
                    db.execute('INSERT INTO narrative_sources(id, owner, domain, url, state, stage, created_at, updated_at) '
                               "VALUES (?,?,?,?,'queued','queued',?,?)", (entity, owner, domain, url, now, now))
                self._bind(db, owner, domain, 'source', request_id, payload, entity)
            row = self._public_source_row(db, owner, domain, entity)
            result = self._source_detail(db, row)
        self.wake.set()
        return result

    def list_validations(self, owner, domain):
        self._scope(owner, domain)
        with self._db() as db:
            rows = db.execute("""
                SELECT v.*, (SELECT json_extract(c.value, '$.title')
                   FROM json_each(s.study, '$.candidates') c
                   WHERE json_extract(c.value, '$.id')=v.candidate_id) AS candidate_title
                FROM narrative_validations v JOIN narrative_sources s ON s.id=v.source_id
                WHERE v.owner=? AND v.domain=? ORDER BY v.created_at DESC
            """, (owner, domain))
            return [dict(self._validation_public(row, details=False), candidate_title=row['candidate_title'])
                    for row in rows]

    def get_validation(self, owner, domain, validation_id):
        self._scope(owner, domain)
        with self._db() as db:
            row = self._row(db, 'validations', owner, domain, validation_id)
            feedback = db.execute('SELECT document FROM narrative_feedback WHERE validation_id=? ORDER BY rowid',
                                  (validation_id,))
            result = self._validation_public(row) | {'feedback': [json.loads(item['document']) for item in feedback]}
            result['target_pinned'] = bool(row['requested_target_id'])
            mode = self._visual_mode(db, validation_id)
            if mode:
                result['visual_experiment'] = mode
            result['skipped_targets'] = [dict(item) for item in db.execute(
                'SELECT target_id,error,reason FROM narrative_target_attempts WHERE validation_id=? ORDER BY rowid',
                (validation_id,))]
            source = self._row(db, 'sources', owner, domain, row['source_id'])
            result['candidate_title'] = self._candidate(json.loads(source['study']), row['candidate_id'])['title']
            if row['target_source_id']:
                cite = db.execute('SELECT study FROM narrative_sources WHERE id=? AND owner=?',
                                  (row['target_source_id'], owner)).fetchone()
                if cite and cite['study']:
                    result['target_source_url'] = json.loads(cite['study'])['source']['url']
            usage = db.execute('SELECT group_skill_id, goal FROM narrative_usage_proposals WHERE validation_id=?',
                               (validation_id,)).fetchone()
            if usage:
                result.update(group_skill_id=usage['group_skill_id'], new_use_goal=usage['goal'])
            else:
                skill = next((skill for skill in self._source_skills(db, source)
                              if skill['candidate_id'] == row['candidate_id'] and not skill['group_skill_id']), None)
                if skill:
                    result['published_skill_id'] = skill['id']
            return result

    def record_feedback(self, owner, domain, request_id, validation_id, item_id, *, reason=''):
        self._scope(owner, domain)
        reason = _text(reason, 2000, empty=True)
        payload = dict(item_id=item_id, reason=reason)
        operation = 'feedback:' + validation_id
        with self._db(write=True) as db:
            entity = self._request(db, owner, domain, operation, request_id, payload)
            row = self._row(db, 'validations', owner, domain, validation_id)
            if entity:
                return json.loads(db.execute('SELECT document FROM narrative_feedback WHERE id=?', (entity,)).fetchone()[0])
            comparison = json.loads(row['comparison']) if row['comparison'] else {}
            review = comparison.get('evaluation') or {}
            item = next((entry for entry in review.get('items', []) if entry['id'] == item_id), None)
            _require(item is not None, 'narrative_learning_review_item_not_found', 404)
            entity = uuid4().hex
            result = dict(payload, id=entity, review_item=item, created_at=self.clock())
            db.execute('INSERT INTO narrative_feedback VALUES (?,?,?)', (entity, validation_id, _pack(result)))
            self._bind(db, owner, domain, operation, request_id, payload, entity)
            return result

    @staticmethod
    def _candidate(study, candidate_id):
        candidate = next((item for item in study['candidates'] if item['id'] == candidate_id), None)
        _require(candidate is not None, 'narrative_learning_candidate_not_found', 404)
        return candidate

    @staticmethod
    def _visual_mode(db, validation_id):
        row = db.execute('SELECT mode FROM narrative_visual_experiments WHERE validation_id=?',
                         (validation_id,)).fetchone()
        return row[0] if row else None

    def begin_validation(self, owner, domain, request_id, source_id, candidate_id, *, target_source_id=None,
                         group_skill_id=None, new_use_goal=None, replace_pinned_id=None, visual_experiment=None):
        self._scope(owner, domain)
        payload = dict(source_id=source_id, candidate_id=candidate_id, target_source_id=target_source_id)
        if visual_experiment is not None:
            _require(visual_experiment == {'script': 'metaphor', 'storyboard': 'camera'}[domain],
                     'narrative_learning_usage_request_invalid')
            payload['visual_experiment'] = visual_experiment
        if replace_pinned_id is not None:
            _require(target_source_id is None, 'narrative_learning_target_selection_invalid')
            payload['replace_pinned_id'] = replace_pinned_id
        _require((group_skill_id is None) == (new_use_goal is None), 'narrative_learning_usage_request_invalid')
        if group_skill_id is not None:
            _require(domain == 'script', 'narrative_learning_usage_request_invalid')
            new_use_goal = _text(new_use_goal, 1200)
            payload.update(group_skill_id=group_skill_id, new_use_goal=new_use_goal)
        with self._db(write=True) as db:
            entity = self._request(db, owner, domain, 'validation', request_id, payload)
            if entity is None:
                source = self._row(db, 'sources', owner, domain, source_id)
                _require(source['state'] == 'completed', 'narrative_learning_source_not_completed', 409)
                study = json.loads(source['study'])
                self._candidate(study, candidate_id)
                if group_skill_id is not None:
                    parent = json.loads(self._row(db, 'skills', owner, domain, group_skill_id)['document'])
                    group_skill_id = parent.get('group_skill_id') or parent['id']
                    _require(_topic_key(new_use_goal) != _topic_key(parent['goal']),
                             'narrative_learning_usage_goal_unchanged', 409)
                found = db.execute("SELECT * FROM narrative_validations WHERE owner=? AND domain=? AND source_id=? "
                                   "AND candidate_id=? AND state IN ('queued','waiting','running','ready','published')",
                                   (owner, domain, source_id, candidate_id)).fetchone()
                now = self.clock()
                if found:
                    _require(visual_experiment == self._visual_mode(db, found['id']),
                             'narrative_learning_validation_active', 409)
                    usage = db.execute('SELECT group_skill_id, goal FROM narrative_usage_proposals WHERE validation_id=?',
                                       (found['id'],)).fetchone()
                    if group_skill_id is not None or usage is not None:
                        _require(usage and (usage['group_skill_id'], usage['goal']) == (group_skill_id, new_use_goal),
                                 'narrative_learning_usage_validation_conflict', 409)
                if replace_pinned_id is not None:
                    _require(found and found['id'] == replace_pinned_id and found['requested_target_id']
                             and found['state'] == 'waiting', 'narrative_learning_validation_active', 409)
                    db.execute("UPDATE narrative_validations SET state='rejected',stage='superseded',updated_at=? "
                               "WHERE id=?", (now, found['id']))
                    found = None
                if target_source_id is not None:
                    target = next((row for row in self._targets(db, source, study, only_id=target_source_id)), None)
                    _require(target is not None, 'narrative_learning_target_not_found', 404)
                    if found and found['state'] in {'waiting', 'ready'} and (
                            found['requested_target_id'] or found['target_source_id']) != target_source_id:
                        db.execute("UPDATE narrative_validations SET state='rejected',stage='superseded',updated_at=? WHERE id=?",
                                   (now, found['id']))
                        found = None
                    _require(not found or found['state'] not in {'running', 'queued'}
                             or found['requested_target_id'] == target_source_id, 'narrative_learning_validation_active', 409)
                entity = found['id'] if found else uuid4().hex
                if found is None:
                    _require(self.engine is not None, 'narrative_learning_unavailable', 503)
                    db.execute('INSERT INTO narrative_validations(id,owner,domain,source_id,candidate_id,requested_target_id,'
                               "state,stage,created_at,updated_at) VALUES (?,?,?,?,?,?,'waiting','waiting',?,?)",
                               (entity, owner, domain, source_id, candidate_id, target_source_id, now, now))
                    if visual_experiment:
                        db.execute('INSERT INTO narrative_visual_experiments VALUES (?,?)', (entity, visual_experiment))
                    if group_skill_id is not None:
                        db.execute('INSERT INTO narrative_usage_proposals VALUES (?,?,?)',
                                   (entity, group_skill_id, new_use_goal))
                self._bind(db, owner, domain, 'validation', request_id, payload, entity)
            row = self._row(db, 'validations', owner, domain, entity)
        self.wake.set()
        return self._validation_public(row)

    def review_validation(self, owner, domain, request_id, validation_id, decision, *, reason=''):
        self._scope(owner, domain)
        _require(decision in {'approve', 'reject'}, 'narrative_learning_decision_invalid')
        reason = _text(reason, 2000, empty=True)
        payload = dict(decision=decision, reason=reason)
        operation = 'review:' + validation_id
        with self._db(write=True) as db:
            entity = self._request(db, owner, domain, operation, request_id, payload)
            row = self._row(db, 'validations', owner, domain, validation_id)
            if entity is None:
                _require(row['state'] == 'ready' and row['comparison'], 'narrative_learning_validation_not_ready', 409)
                now = self.clock()
                approval = dict(payload, decided_at=now)
                skill_id = None
                if decision == 'approve':
                    skill_id = self._publish(db, row, approval)
                else:
                    self._pause_rejected_candidate(db, row, approval)
                state = 'published' if skill_id else 'rejected'
                db.execute('UPDATE narrative_validations SET state=?,stage=?,decision=?,skill_id=?,updated_at=? WHERE id=?',
                           (state, state, _pack(approval), skill_id, now, validation_id))
                self._bind(db, owner, domain, operation, request_id, payload, validation_id)
                row = self._row(db, 'validations', owner, domain, validation_id)
        return self._validation_public(row)

    @staticmethod
    def _target_domains(domain):
        # A storyboard draft may be validated using a scene from a learned script.
        return ('storyboard', 'script') if domain == 'storyboard' else ('script', 'script')

    def _targets(self, db, source, study, *, only_id=None, after_sequence=0):
        topic = _topic_key(study['topic'])
        seen = set()
        for row in db.execute('SELECT * FROM narrative_sources WHERE owner=? AND domain IN (?,?) '
                              "AND state='completed' AND url != ? AND completed_sequence>? "
                              'AND (? IS NULL OR id=?) ORDER BY completed_sequence DESC',
                              (source['owner'], *self._target_domains(source['domain']), source['url'],
                               after_sequence, only_id, only_id)):
            target_study = self._effective_study(db, row)
            key = (row['domain'], target_study['source']['url'])
            if key in seen:
                continue
            seen.add(key)
            if (not _uses_visual_samples(target_study) and target_study['source']['url'] != study['source']['url']
                    and _topic_key(target_study['topic']) != topic):
                yield dict(id=row['id'], domain=row['domain'], study=target_study)

    def _effective_study(self, db, row):
        study = json.loads(row['study'])
        if row['domain'] == 'script' and not _uses_visual_samples(study):
            transcript = self._transcript(db, row)
            study.update(transcript=transcript['segments'], transcript_revision=transcript['revision'])
        return study

    def _backfill_skills(self, db):
        sources = db.execute("""
            WITH latest AS (
                SELECT rowid AS source_rowid, row_number() OVER (
                    PARTITION BY owner, domain, coalesce(json_extract(study,'$.source.url'),url)
                    ORDER BY completed_sequence DESC, rowid DESC
                ) AS rank
                FROM narrative_sources WHERE state='completed' AND study IS NOT NULL
            )
            SELECT s.* FROM latest JOIN narrative_sources s ON s.rowid=latest.source_rowid
            WHERE latest.rank=1
        """)
        for source in sources:
            self._publish_study(db, source, self._effective_study(db, source))

    def _publish_study(self, db, source, study):
        if not study['candidates']:
            return
        excluded = {skill['candidate_id'] for skill in self._source_skills(db, source)}
        excluded.update(row['candidate_id'] for row in db.execute(
            "SELECT v.candidate_id FROM narrative_validations v WHERE v.owner=? AND v.domain=? AND v.source_id=? "
            "AND v.state='rejected' AND json_extract(v.decision,'$.decision')='reject' "
            "AND NOT EXISTS (SELECT 1 FROM narrative_usage_proposals u WHERE u.validation_id=v.id)",
            (source['owner'], source['domain'], source['id'])))
        changes = {row['segment_id'] for row in db.execute(
            "SELECT json_extract(document,'$.segment_id') AS segment_id FROM narrative_transcripts "
            "WHERE source_id=? AND json_extract(document,'$.impact')='meaning'", (source['id'],))}
        if changes:
            segments = study.get('transcript', [])
            segment_ids = {segment['id'] for segment in segments}
            excluded.update(candidate['id'] for candidate in study['candidates'] if any(
                self._cites_segment(candidate, segment, segment_ids) for segment in segments
                if segment['id'] in changes))
        candidates = [candidate for candidate in study['candidates'] if candidate['id'] not in excluded]
        if not candidates:
            return
        source_sha256 = digest(study)
        now = self.clock()
        for candidate in candidates:
            skill_id = uuid4().hex
            document = self._skill_document(skill_id, source, study, candidate, candidate.get('goal') or candidate['title'])
            document.update(publication_mode='automatic', published_at=now, source_study_sha256=source_sha256)
            document['sha256'] = digest(document)
            db.execute('INSERT INTO narrative_skills VALUES (?,?,?,NULL,?,?)',
                       (skill_id, source['owner'], source['domain'], now, _pack(document)))

    @staticmethod
    def _skill_document(skill_id, source, study, candidate, goal):
        domain = source['domain']
        scope = 'video-script-writing' if domain == 'script' else 'video-storyboard-editing'
        return dict(candidate, id=skill_id, library=domain, schema='video.narrative-wikiskill.v1',
                    skill_scope=scope, goal=goal, source_id=source['id'], source_url=study['source']['url'],
                    source_title=study['source']['title'], candidate_id=candidate['id'])

    def _pause_rejected_candidate(self, db, row, decision):
        if db.execute('SELECT 1 FROM narrative_usage_proposals WHERE validation_id=?', (row['id'],)).fetchone():
            return
        source = self._row(db, 'sources', row['owner'], row['domain'], row['source_id'])
        automatic = next((skill for skill in self._source_skills(db, source)
                          if skill['candidate_id'] == row['candidate_id'] and skill['validation_id'] is None), None)
        if automatic:
            pause = dict(status='paused', source_id=row['source_id'], validation_id=row['id'],
                         validation_decision='reject', reason=decision['reason'], changed_at=decision['decided_at'])
            db.execute('INSERT INTO narrative_skill_reviews(skill_id,document) VALUES (?,?)',
                       (automatic['id'], _pack(pause)))

    def _publish(self, db, row, approval):
        source = self._row(db, 'sources', row['owner'], row['domain'], row['source_id'])
        target = db.execute("SELECT * FROM narrative_sources WHERE id=? AND owner=? AND state='completed'",
                            (row['target_source_id'], row['owner'])).fetchone()
        _require(target is not None, 'narrative_learning_comparison_missing', 409)
        study, comparison = self._effective_study(db, source), json.loads(row['comparison'])
        candidate = self._candidate(study, row['candidate_id'])
        binding = comparison.get('study_binding') or dict(source_study_sha256=digest(study),
                                                          target_study_sha256=digest(self._effective_study(db, target)))
        _require(not self._target_evidence_changed(db, target, comparison['original'],
                                                   binding.get('target_transcript_revision')),
                 'narrative_learning_transcript_changed', 409)
        proposal = db.execute('SELECT group_skill_id FROM narrative_usage_proposals WHERE validation_id=?',
                              (row['id'],)).fetchone()
        automatic = None if proposal else next((skill for skill in self._source_skills(db, source)
                                                if skill['candidate_id'] == candidate['id']
                                                and skill['validation_id'] is None), None)
        skill_id = automatic['id'] if automatic else uuid4().hex
        document = self._skill_document(skill_id, source, study, candidate, comparison['goal'])
        document.update(validation_id=row['id'], target_source_id=target['id'], selection_reason=row['selection_reason'],
                        comparison_sha256=digest(comparison), approval=approval, **binding)
        if proposal:
            document['group_skill_id'] = proposal['group_skill_id']
        document['sha256'] = digest(document)
        if automatic:
            db.execute('UPDATE narrative_skills SET validation_id=?, document=? WHERE id=?',
                       (row['id'], _pack(document), skill_id))
            previous = self._last_skill_review(db, skill_id)
            if previous and previous.get('validation_decision') == 'reject':
                db.execute("INSERT INTO narrative_skill_reviews(skill_id,document) VALUES (?,?)",
                           (skill_id, _pack(dict(status='active', validation_id=row['id'],
                                                 validation_decision='approve', reviewed_at=approval['decided_at']))))
        else:
            db.execute('INSERT INTO narrative_skills VALUES (?,?,?,?,?,?)',
                       (skill_id, row['owner'], row['domain'], row['id'], approval['decided_at'], _pack(document)))
        return skill_id

    @staticmethod
    def _last_skill_review(db, skill_id):
        row = db.execute('SELECT document FROM narrative_skill_reviews WHERE skill_id=? ORDER BY sequence DESC LIMIT 1',
                         (skill_id,)).fetchone()
        return json.loads(row['document']) if row else None

    def review_skill_evidence(self, owner, domain, request_id, skill_id, decision, expected_transcript_revision, *, reason=''):
        self._scope(owner, domain)
        _require(decision in {'restore', 'keep_paused'}, 'narrative_learning_decision_invalid')
        reason = _text(reason, 2000, empty=True)
        payload = dict(decision=decision, expected_transcript_revision=expected_transcript_revision, reason=reason)
        operation = 'recheck:' + skill_id
        with self._db(write=True) as db:
            replay = self._request(db, owner, domain, operation, request_id, payload)
            skill = self._row(db, 'skills', owner, domain, skill_id)
            if replay:
                receipt = db.execute('SELECT document FROM narrative_skill_reviews WHERE sequence=? AND skill_id=?',
                                     (int(replay), skill_id)).fetchone()
                review = json.loads(receipt['document'])
            else:
                last = self._last_skill_review(db, skill_id)
                _require(last and last['status'] == 'paused' and last.get('transcript_revision') is not None,
                         'narrative_learning_skill_not_paused', 409)
                source = self._row(db, 'sources', owner, domain, last['source_id'])
                transcript = self._transcript(db, source)
                _require(type(expected_transcript_revision) is int and expected_transcript_revision == last['transcript_revision'],
                         'narrative_learning_transcript_revision_changed', 409)
                review = dict(last, status='active' if decision == 'restore' else 'paused', decision=decision,
                              reason=reason, reviewed_at=self.clock(), reviewed_transcript_revision=transcript['revision'],
                              transcript_sha256=digest(transcript['segments']))
                key = db.execute('INSERT INTO narrative_skill_reviews(skill_id,document) VALUES (?,?)',
                                 (skill_id, _pack(review))).lastrowid
                self._bind(db, owner, domain, operation, request_id, payload, str(key))
            return self._skill_public(json.loads(skill['document']), review)

    @staticmethod
    def _skill_public(document, review, *, superseded=False):
        status = review['status'] if review else 'active'
        return dict(document, publication_mode=document.get('publication_mode', 'reviewed'),
                    status='superseded' if superseded else status, pause=review if status == 'paused' else None,
                    evidence_recheck=review if review and status == 'active' else None)

    def _skill_rows(self, owner, domain):
        self._scope(owner, domain)
        with self._db() as db:
            db.execute('BEGIN')
            return self._skill_rows_in(db, owner, domain)

    def _skill_rows_in(self, db, owner, domain):
        superseded = '0'
        if domain == 'storyboard':
            superseded = """
                    validation_id IS NULL AND EXISTS (
                        SELECT 1 FROM narrative_sources old JOIN narrative_sources newer
                          ON newer.owner=old.owner AND newer.domain=old.domain AND newer.state='completed'
                          AND newer.completed_sequence>old.completed_sequence
                          AND coalesce(json_extract(newer.study,'$.source.url'),newer.url)
                              =coalesce(json_extract(old.study,'$.source.url'),old.url)
                        WHERE old.id=json_extract(narrative_skills.document,'$.source_id')
                    )
                """
        rows = db.execute(f'SELECT id,document,({superseded}) AS superseded FROM narrative_skills '
                          'WHERE owner=? AND domain=? ORDER BY created_at DESC, id', (owner, domain)).fetchall()
        return [(json.loads(row['document']), self._last_skill_review(db, row['id']), row['superseded'])
                for row in rows]

    def list_skills(self, owner, domain):
        entries = [self._skill_public(doc, review, superseded=superseded)
                   for doc, review, superseded in self._skill_rows(owner, domain)]
        if domain != 'script':
            return entries
        with self._db() as db:
            cases = db.execute('SELECT c.skill_id,c.document FROM narrative_skill_cases c '
                               'JOIN narrative_skills s ON s.id=c.skill_id WHERE s.owner=? AND s.domain=?',
                               (owner, domain)).fetchall()
        groups = {}
        for entry in entries:
            group_id = entry.get('group_skill_id') or entry['id']
            groups.setdefault(group_id, []).append(entry)
        by_skill = {}
        for case in cases:
            by_skill.setdefault(case['skill_id'], []).append(json.loads(case['document']))
        for entry in entries:
            group_id = entry.get('group_skill_id') or entry['id']
            entry['related_uses'] = [dict(id=usage['id'], goal=usage['goal'], status=usage['status'])
                                     for usage in groups[group_id] if usage['id'] != entry['id']]
            entry['cases'] = by_skill.get(entry['id'], [])
        return entries

    def link_skill_case(self, owner, domain, request_id, skill_id, source_id, candidate_id):
        self._scope(owner, domain)
        _require(domain == 'script', 'narrative_learning_usage_request_invalid')
        payload = dict(source_id=source_id, candidate_id=candidate_id)
        operation = 'skill-case:' + skill_id
        with self._db(write=True) as db:
            entity = self._request(db, owner, domain, operation, request_id, payload)
            skill = json.loads(self._row(db, 'skills', owner, domain, skill_id)['document'])
            if entity is None:
                source = self._row(db, 'sources', owner, domain, source_id)
                _require(source['state'] == 'completed', 'narrative_learning_source_not_completed', 409)
                study = json.loads(source['study'])
                _require(study['source']['url'] != skill['source_url'], 'narrative_learning_case_source_unchanged', 409)
                candidate = self._candidate(study, candidate_id)
                existing = db.execute('SELECT id FROM narrative_skill_cases WHERE skill_id=? AND source_id=? AND candidate_id=?',
                                      (skill_id, source_id, candidate_id)).fetchone()
                entity = existing['id'] if existing else uuid4().hex
                if existing is None:
                    case = dict(id=entity, source_id=source_id, source_url=study['source']['url'],
                                source_title=study['source']['title'], candidate_id=candidate_id,
                                title=candidate['title'], applicability=candidate['applicability'],
                                evidence=candidate['evidence'], recorded_at=self.clock())
                    db.execute('INSERT INTO narrative_skill_cases VALUES (?,?,?,?,?)',
                               (entity, skill_id, source_id, candidate_id, _pack(case)))
                self._bind(db, owner, domain, operation, request_id, payload, entity)
            return json.loads(db.execute('SELECT document FROM narrative_skill_cases WHERE id=?', (entity,)).fetchone()['document'])

    @staticmethod
    def _skill_target_relations(domain, skill):
        relations = {}
        for field in ('goal', 'applicability', 'title', 'technique'):
            for identity in target_ids(domain, skill[field], evidence=True):
                relations.setdefault(identity, dict(target_id=identity, field=field, excerpt=skill[field]))
        return relations

    @staticmethod
    def _release_from(db, owner, domain, release_id=None):
        if release_id is not None:
            row = db.execute('SELECT document FROM narrative_wikiskill_releases WHERE owner=? AND domain=? AND id=?',
                             (owner, domain, release_id)).fetchone()
            _require(row is not None, 'narrative_wikiskill_release_not_found', 404)
        else:
            row = db.execute('SELECT document FROM narrative_wikiskill_releases WHERE owner=? AND domain=? '
                             'ORDER BY sequence DESC LIMIT 1', (owner, domain)).fetchone()
        return json.loads(row['document']) if row else None

    @staticmethod
    def _release_public(release, *, metadata=False):
        if release is None:
            return None
        return {key: value for key, value in release.items()
                if key != 'frozen_skills' and (not metadata or key not in {'content', 'targets', 'excluded'})}

    def get_wikiskill_release(self, owner, domain, release_id=None):
        self._scope(owner, domain)
        with self._db() as db:
            return self._release_public(self._release_from(db, owner, domain, release_id))

    def list_wikiskill_releases(self, owner, domain):
        self._scope(owner, domain)
        with self._db() as db:
            rows = db.execute('SELECT document FROM narrative_wikiskill_releases WHERE owner=? AND domain=? '
                              'ORDER BY sequence DESC', (owner, domain))
            return [self._release_public(json.loads(row['document']), metadata=True) for row in rows]

    def narrative_snapshots(self, owner, domains):
        for domain in domains:
            self._scope(owner, domain)
        with self._db() as db:
            db.execute('BEGIN')
            return {domain: self._frozen_skill_rows_in(db, owner, domain, None) for domain in domains}

    def planning_release_metadata(self, owner):
        self._scope(owner, 'script')
        releases = {}
        try:
            with self._db() as db:
                db.execute('PRAGMA busy_timeout=100')
                db.execute('BEGIN')
                for domain in ('script', 'storyboard'):
                    release = db.execute("""
                        SELECT id, sequence,
                               json_extract(document,'$.technique_count') AS technique_count,
                               coalesce(json_extract(document,'$.whole_script_count'),0) AS whole_script_count
                        FROM narrative_wikiskill_releases WHERE owner=? AND domain=?
                        ORDER BY sequence DESC LIMIT 1
                    """, (owner, domain)).fetchone()
                    releases[domain] = dict(release) if release else None
        except sqlite3.Error as exc:
            LOGGER.debug('Narrative release metadata temporarily unavailable: %s', type(exc).__name__)
            return None
        return releases

    def _whole_script_release_cases(self, db, owner):
        from .narrative_release_content import freeze_whole_script_case

        sources = db.execute("""
            WITH latest AS (
                SELECT rowid AS source_rowid, row_number() OVER (
                    PARTITION BY coalesce(json_extract(study,'$.source.url'),url)
                    ORDER BY completed_sequence DESC, rowid DESC
                ) AS rank
                FROM narrative_sources WHERE owner=? AND domain='script' AND state='completed' AND study IS NOT NULL
            )
            SELECT s.* FROM latest JOIN narrative_sources s ON s.rowid=latest.source_rowid
            WHERE latest.rank=1 AND EXISTS (
                SELECT 1 FROM narrative_whole_scripts WHERE source_id=s.id
                    AND state IN ('completed', 'superseded') AND result IS NOT NULL
            )
            ORDER BY s.completed_sequence DESC, s.rowid DESC
        """, (owner,)).fetchall()
        cases = []
        for source in sources:
            transcript = self._transcript(db, source, allow_visual=True)
            if not transcript or not transcript['segments']:
                continue
            analysis = db.execute("""
                SELECT id,transcript_revision,transcript_sha256,result
                FROM narrative_whole_scripts
                WHERE source_id=? AND transcript_revision=? AND transcript_sha256=?
                    AND state IN ('completed', 'superseded') AND result IS NOT NULL
                ORDER BY rowid DESC LIMIT 1
            """, (source['id'], transcript['revision'], digest(transcript['segments']))).fetchone()
            if analysis is not None:
                result = json.loads(analysis['result'])
                case = freeze_whole_script_case(source['id'], json.loads(source['study'])['source'], analysis, result)
                if case is not None:
                    cases.append(case)
        return cases

    def publish_wikiskill(self, owner, domain, request_id):
        from .narrative_release_content import (
            build_narrative_content, narrative_production_scope, source_evidence_kind, validate_narrative_content,
        )

        self._scope(owner, domain)
        operation = 'wikiskill-full-release'
        input_doc = {'mode': 'full', 'design': 'production-goals-v1'}
        with self._db(write=True) as db:
            old = self._request(db, owner, domain, operation, request_id, input_doc)
            if old:
                return self._release_public(self._release_from(db, owner, domain, old), metadata=True)
            previous = self._release_from(db, owner, domain)
            eligible, excluded, frozen, cards = [], [], [], []
            for skill, review, superseded in self._skill_rows_in(db, owner, domain):
                if superseded or (review and review['status'] == 'paused'):
                    excluded.append(dict(id=skill['id'], version=skill['sha256'],
                                         reason='superseded' if superseded else 'paused'))
                    continue
                source = self._row(db, 'sources', owner, domain, skill['source_id'])
                study = json.loads(source['study'])
                linked = db.execute('SELECT document FROM narrative_skill_cases WHERE skill_id=? ORDER BY id',
                                    (skill['id'],))
                context = dict(coverage=study.get('coverage', {}), shots=study.get('shots', []),
                               cases=[json.loads(item['document']) for item in linked])
                relations = self._skill_target_relations(domain, skill)
                card = self._skill_target_card(domain, skill, relations)
                evidence_kind = source_evidence_kind(domain, skill, context['coverage'] or {})
                scope = narrative_production_scope(skill, evidence_kind, card['limitation'])
                guidance = narrative_production_guidance(domain, relations)
                skill = dict(skill, production_scope=scope)
                if guidance:
                    skill['production_guidance'] = guidance
                    card['production_guidance'] = guidance
                skill['source_skill_sha256'] = skill.pop('sha256')
                skill['sha256'] = digest(skill)
                card.update(version=skill['sha256'], production_scope=scope,
                            source_skill_sha256=skill['source_skill_sha256'])
                eligible.append((dict(skill, _release_source=context), review))
                frozen.append([skill, review])
                cards.append(card)
            whole_scripts = self._whole_script_release_cases(db, owner) if domain == 'script' else []
            _require(bool(frozen or whole_scripts), 'narrative_wikiskill_no_eligible_skills', 409)
            content = build_narrative_content(domain, eligible, cards)
            validate_narrative_content(domain, content, frozen)
            release_id = uuid4().hex
            sequence = previous['sequence'] + 1 if previous else 1
            release = dict(schema='video.narrative-wikiskill-release.v1', id=release_id, domain=domain,
                           sequence=sequence, created_at=self.clock(), previous_id=previous['id'] if previous else None,
                           design=input_doc['design'], mode='full', technique_count=len(frozen),
                           case_count=len(content['cases']), goal_count=len(content['objectives']),
                           targets=[{key: value for key, value in objective.items() if key != 'links'}
                                    for objective in content['objectives']],
                           content=content, excluded=excluded,
                           sources_sha256=digest(frozen), frozen_skills=frozen)
            if domain == 'script':
                content['whole_scripts'] = whole_scripts
                release['whole_script_count'] = len(whole_scripts)
            release['sha256'] = digest(self._release_public(release))
            db.execute('INSERT INTO narrative_wikiskill_releases VALUES (?,?,?,?,?)',
                       (release_id, owner, domain, sequence, _pack(release)))
            self._bind(db, owner, domain, operation, request_id, input_doc, release_id)
            return self._release_public(release, metadata=True)

    def _frozen_skill_rows(self, owner, domain, release_id):
        with self._db() as db:
            db.execute('BEGIN')
            return self._frozen_skill_rows_in(db, owner, domain, release_id)

    def _frozen_skill_rows_in(self, db, owner, domain, release_id):
        release = self._release_from(db, owner, domain, release_id)
        live = self._skill_rows_in(db, owner, domain)
        if not release:
            return None, live
        # A post-publication evidence pause remains effective for new plans.
        blocked = {skill['id'] for skill, review, _ in live if review and review['status'] == 'paused'}
        rows = [(skill, review, False) for skill, review in release['frozen_skills'] if skill['id'] not in blocked]
        return release, rows

    def _matching_skills(self, owner, domain, query, *, primary_goal=None, target=None, snapshot=None):
        terms, query_key = _search_terms(query), _topic_key(query)
        intent = query if primary_goal is None else primary_goal
        intent_terms, intent_key = _search_terms(intent), _topic_key(intent)
        release, rows = snapshot if snapshot is not None else self._frozen_skill_rows(owner, domain, None)
        requested = set(target_ids(domain, intent, catalogue=release['targets'] if release else None))
        if target is not None:
            requested.intersection_update({target})
        ranked = []
        frozen_relations = {item['id']: {relation['target_id']: relation for relation in item['target_relations']}
                            for item in release['content']['techniques']} if release else {}
        for skill, review, superseded in rows:
            if superseded or (review and review['status'] == 'paused'):
                continue
            relations = frozen_relations[skill['id']] if release else self._skill_target_relations(domain, skill)
            if target is not None and target not in relations:
                continue
            shared_targets = requested.intersection(relations)
            skill_goal = _topic_key(skill['goal'])
            fit = _search_terms(' '.join(skill[key] for key in ('title', 'applicability', 'goal')))
            exact = bool(skill_goal and skill_goal in query_key)
            lexical_match = len(terms & fit)
            if query and not (shared_targets or exact or lexical_match):
                continue
            rank = (
                len(shared_targets),
                sum(relations[identity]['field'] in {'goal', 'applicability'} for identity in shared_targets),
                bool(skill_goal and skill_goal in intent_key),
                len(intent_terms & fit),
                exact,
                lexical_match,
            )
            ranked.append((rank, skill, review, relations))
        ranked.sort(key=lambda entry: entry[0], reverse=True)
        return ranked

    def search_skills(self, owner, domain, goal, *, limit=5, primary_goal=None, target=None, snapshot=None):
        """Read published techniques scoped to the formal production owner and goal."""
        self._scope(owner, domain)
        goal = _text(goal, 4000)
        if primary_goal is not None:
            primary_goal = _text(primary_goal, 4000, empty=True)
        _require(type(limit) is int and 1 <= limit <= 20, 'narrative_learning_search_limit')
        result = []
        matches = self._matching_skills(owner, domain, goal, primary_goal=primary_goal, target=target, snapshot=snapshot)
        for _, skill, review, _ in matches[:limit]:
            if review:
                skill = dict(skill, evidence_recheck=review, previous_sha256=skill['sha256'])
                del skill['sha256']
                skill['sha256'] = digest(skill)
            result.append(skill)
        return result

    @staticmethod
    def _skill_target_card(domain, skill, relations):
        page = '/dev/scripts/' if domain == 'script' else '/dev/storyboards/'
        evidence = skill['evidence']
        coverage = {
            'visual_sample': ('原片画面抽样', '画面抽样支持所见表达顺序。旁白和精确切点待验证。'),
            'storyboard_visual_sample': ('原片画面抽样', '画面抽样支持所见顺序和构图。连续节奏和精确切点待验证。'),
        }.get(skill.get('evidence_kind'))
        if coverage is None:
            coverage = (
                ('原片转写区段', '结论覆盖所引转写。跨题材效果和观众理解待验证。') if domain == 'script' else
                ('原片镜头区段', '结论覆盖所引镜头。未观察的剪辑段落和音画关系待验证。')
            )
        evidence_kind, evidence_limit = coverage
        positions = []
        for item in evidence[:3]:
            if 'evidence_time' in item:
                positions.append(f"{item['evidence_time']:g} 秒")
            else:
                positions.append(f"{item['start_seconds']:g}–{item['end_seconds']:g} 秒")
        evidence_summary = f"{evidence_kind}共 {len(evidence)} 条，包括{'、'.join(positions)}。"
        limitations = [skill.get('limitations'), evidence_limit]
        validation_id = skill.get('validation_id')
        approved = validation_id and (skill.get('approval') or {}).get('decision') == 'approve'
        if approved:
            evidence_summary += '另有已获人工审核批准的换题对照记录。'
        else:
            limitations.append('换题验证待完成。')
        match = {key: skill[key] for key in ('id', 'title', 'goal', 'technique', 'applicability',
                                             'source_url', 'source_title')}
        match.update(
            version=skill['sha256'], status='active',
            publication_mode=skill.get('publication_mode', 'reviewed'),
            publication_label='自动收录' if skill.get('publication_mode') == 'automatic' else '人工复核发布',
            target_ids=list(relations), target_relations=list(relations.values()),
            limitation=' '.join(part for part in limitations if part),
            evidence_summary=evidence_summary, href=f"{page}?view=skills&id={skill['id']}",
            validation_id=validation_id,
        )
        if approved:
            match['validation_href'] = f"{page}?view=validations&id={validation_id}"
        return match

    def skill_targets(self, owner, domain, *, q='', target=None, release_id=None):
        self._scope(owner, domain)
        q = _text(q, 4000, empty=True)
        snapshot = self._frozen_skill_rows(owner, domain, release_id)
        release, _ = snapshot
        catalogue = release['targets'] if release else target_catalogue(domain)
        _require(target is None or any(row['id'] == target for row in catalogue),
                 'narrative_learning_target_invalid')
        ranked = self._matching_skills(owner, domain, q, target=target, snapshot=snapshot)
        if release:
            cards = {row['id']: row for row in release['content']['techniques']}
            matches = [{key: value for key, value in cards[skill['id']].items() if key != 'files'}
                       for _, skill, _, _ in ranked]
        else:
            matches = [self._skill_target_card(domain, skill, relations) for _, skill, _, relations in ranked]
        result = dict(targets=catalogue, matches=matches)
        if release:
            result['release'] = self._release_public(release, metadata=True)
            result['entrypoint'] = release['content']['entrypoint']
        return result

    def published_markdown(self, owner, domain, skill_id):
        from .narrative_production import skill_markdown
        self._scope(owner, domain)
        with self._db() as db:
            db.execute('BEGIN')
            skill = self._row(db, 'skills', owner, domain, skill_id)
            review = self._last_skill_review(db, skill_id)
            _require(not review or review['status'] == 'active', 'narrative_learning_skill_paused', 409)
            return skill_markdown(json.loads(skill['document']))

    def resume_interrupted(self, owner, domain, request_id, kind, job):
        """Retry an unacknowledged model call only after a user explicitly asks."""
        self._scope(owner, domain)
        _require(kind in ('sources', 'validations', 'whole_scripts'), 'narrative_learning_record_not_found', 404)
        _require(self.engine is not None, 'narrative_learning_unavailable', 503)
        payload = dict(kind=kind, job=job)
        with self._db(write=True) as db:
            row = self._row(db, kind, owner, domain, job)
            if not self._request(db, owner, domain, 'resume', request_id, payload):
                now = self.clock()
                lease = db.execute("SELECT expires FROM narrative_leases WHERE kind=? AND job=? AND token=''",
                                   (kind, job)).fetchone()
                _require(row['state'] == 'failed' and row['error'] == checkpoints.UNKNOWN and lease
                         and now < lease['expires'], 'narrative_learning_resume_unavailable', 409)
                # Return to the regular queue. Its uniqueness constraints also fence newer attempts.
                state = 'waiting' if kind == 'validations' else 'queued'
                try:
                    db.execute(f"UPDATE narrative_{kind} SET state=?,stage='resuming',error=NULL,updated_at=? WHERE id=?",
                               (state, now, job))
                except sqlite3.IntegrityError:
                    raise ServiceError('narrative_learning_resume_unavailable', 409) from None
                self._bind(db, owner, domain, 'resume', request_id, payload, job)
        self.wake.set()
        return dict(id=job, kind=kind)

    def _claim(self):
        now = self.clock()
        deadline = now + TASK_SECONDS
        with self._db(write=True) as db:
            for table in ('sources', 'validations', 'whole_scripts'):
                db.execute(f"UPDATE narrative_{table} SET state='failed',stage='failed',error='narrative_learning_timed_out',"
                           "updated_at=? WHERE state='running' AND deadline_at<=?", (now, now))
            takeover = checkpoints.recover(db, now)
            if takeover:
                return takeover
            source = db.execute("SELECT * FROM narrative_sources WHERE state='queued' ORDER BY created_at LIMIT 1").fetchone()
            validation = db.execute('''SELECT v.* FROM narrative_validations v WHERE v.state='waiting' AND EXISTS (
                    SELECT 1 FROM narrative_sources s WHERE s.owner=v.owner AND s.state='completed'
                    AND (s.domain=v.domain OR (v.domain='storyboard' AND s.domain='script'))
                    AND (v.requested_target_id IS NULL OR s.id=v.requested_target_id)
                    AND s.completed_sequence > v.checked_sequence)
                ORDER BY v.created_at LIMIT 1''').fetchone()
            analysis = db.execute("SELECT * FROM narrative_whole_scripts WHERE state='queued' "
                                  "ORDER BY created_at,rowid LIMIT 1").fetchone()
            pending = ((table, row, stage) for table, row, stage in (
                ('sources', source, 'learning'), ('validations', validation, 'matching'),
                ('whole_scripts', analysis, 'analyzing')) if row is not None)
            selected = min(pending, key=lambda item: item[1]['created_at'], default=None)
            if selected is None:
                return None
            table, row, stage = selected
            db.execute(f"UPDATE narrative_{table} SET state='running',stage=?,updated_at=?,deadline_at=? WHERE id=?",
                       (stage, now, deadline, row['id']))
            return checkpoints.claim(db, table, row, now, deadline)

    def _finish(self, db, table, row, *, state, stage, error=None, selection_reason=None):
        if not checkpoints.owns(db, table, row):
            return False
        if state != 'failed' and self.clock() >= row['deadline_at']:
            state, stage, error = 'failed', 'failed', 'narrative_learning_timed_out'
        finished = db.execute(f'UPDATE narrative_{table} SET state=?,stage=?,error=?,updated_at=?,deadline_at=NULL '
                              "WHERE id=? AND state='running' AND deadline_at=?",
                              (state, stage, error, self.clock(), row['id'], row['deadline_at']))
        if finished.rowcount == 1 and selection_reason is not None:
            db.execute('UPDATE narrative_validations SET selection_reason=? WHERE id=?', (selection_reason, row['id']))
        db.execute('DELETE FROM narrative_leases WHERE token=?', (row['token'],))
        return finished.rowcount == 1 and state != 'failed'

    def _progress(self, table, row, stage):
        if stage not in {'source', 'analysis', 'selection', 'validation'}:
            return
        with self._db(write=True) as db:
            checkpoints._guard(db, self, table, row)
            db.execute(f"UPDATE narrative_{table} SET stage=?,updated_at=? WHERE id=? AND state='running' AND deadline_at=?",
                       (stage, self.clock(), row['id'], row['deadline_at']))

    def _learn(self, row):
        study = _checked_study(self.engine.analyze(row['owner'], row['domain'], row['url'],
                             deadline_at=row['deadline_at'], progress=lambda stage: self._progress('sources', row, stage)),
                             row['url'], row['domain'])
        packed = _pack(study)
        with self._db(write=True) as db:
            if self._finish(db, 'sources', row, state='completed', stage='completed'):
                db.execute('UPDATE narrative_sources SET study=?,completed_sequence='
                           '(SELECT coalesce(max(completed_sequence),0)+1 FROM narrative_sources) WHERE id=?',
                           (packed, row['id']))
                if self.publication_mode == 'automatic':
                    source = self._row(db, 'sources', row['owner'], row['domain'], row['id'])
                    self._publish_study(db, source, self._effective_study(db, source))

    def _analyze_whole_script(self, row):
        with self._db() as db:
            db.execute('BEGIN')
            source = self._row(db, 'sources', row['owner'], row['domain'], row['source_id'])
            transcript = self._transcript(db, source)
            _require(transcript['revision'] == row['transcript_revision']
                     and digest(transcript['segments']) == row['transcript_sha256'],
                     'narrative_whole_script_transcript_changed', 409)
        analyze = getattr(self.engine, 'analyze_whole_script', None)
        _require(callable(analyze), 'narrative_whole_script_unavailable', 503)

        def stopping():
            if self.stopping.is_set():
                return True
            with self._db() as db:
                active = db.execute("""
                    SELECT 1 FROM narrative_whole_scripts
                    WHERE id=? AND state='running' AND deadline_at=?
                """, (row['id'], row['deadline_at'])).fetchone()
            return active is None

        result = analyze(json.loads(source['study']), transcript,
                         deadline_at=row['deadline_at'], stopping=stopping)
        _require(isinstance(result, dict), 'narrative_whole_script_result_invalid')
        packed = _pack(result)
        with self._db(write=True) as db:
            if self._finish(db, 'whole_scripts', row, state='completed', stage='completed'):
                db.execute('UPDATE narrative_whole_scripts SET result=? WHERE id=?', (packed, row['id']))

    def _validate(self, row):
        owner, domain = row['owner'], row['domain']
        with self._db() as db:
            db.execute('BEGIN')
            source = self._row(db, 'sources', owner, domain, row['source_id'])
            study = self._effective_study(db, source)
            sequence = db.execute('SELECT coalesce(max(completed_sequence),0) FROM narrative_sources '
                                  'WHERE owner=? AND domain IN (?,?)', (owner, *self._target_domains(domain))).fetchone()[0]
            targets = list(self._targets(db, source, study, only_id=row['requested_target_id'],
                                         after_sequence=row['checked_sequence']))
            skipped = {entry[0] for entry in db.execute(
                'SELECT target_id FROM narrative_target_attempts WHERE validation_id=? AND cycle=?',
                (row['id'], row['checked_sequence']))}
        candidate = self._candidate(study, row['candidate_id'])
        with self._db() as db:
            mode = self._visual_mode(db, row['id'])
            if mode:
                candidate = dict(candidate, visual_experiment=mode)
            usage = db.execute('SELECT goal FROM narrative_usage_proposals WHERE validation_id=?',
                               (row['id'],)).fetchone()
        if usage:
            candidate = dict(candidate, goal=usage['goal'])
        options = dict(deadline_at=row['deadline_at'], progress=lambda stage: self._progress('validations', row, stage))
        while len(skipped) < MAX_TARGET_ATTEMPTS:
            available = [t for t in targets if t['id'] not in skipped]
            if not available:
                break
            # A saved selection remains bound to the same studies even if the library grows during a restart.
            selection = checkpoints.checkpoint('selection', sorted(skipped),
                lambda: self.engine.select_target(owner, domain, study, candidate, available, **options))
            excerpts = getattr(self.engine, 'select_from_excerpts', None)
            if selection is None and not row['requested_target_id'] and callable(excerpts):
                selection = checkpoints.checkpoint('excerpts', sorted(skipped), lambda:
                    excerpts(domain, study, candidate, available, deadline_at=row['deadline_at']))
            if selection is None:
                break
            target = next((t for t in available if t['id'] == selection.get('target_id')), None)
            _require(target is not None, 'narrative_learning_target_selection_invalid')
            reason = _text(selection.get('reason'), 4000)
            binding = digest([study, target['study'], candidate])
            _require(checkpoints.checkpoint('binding', target['id'], lambda: binding) == binding,
                     'narrative_learning_transcript_changed', 409)
            with self._db(write=True) as db:
                checkpoints._guard(db, self, 'validations', row)
                db.execute("UPDATE narrative_validations SET target_source_id=?,selection_reason=?,stage='validating',"
                           "updated_at=? WHERE id=?", (target['id'], reason, self.clock(), row['id']))
            try:
                result = checkpoints.checkpoint('comparison', binding, lambda: self.engine.validate_case(
                    owner, domain, study, candidate, target['study'], **options))
            except ServiceError as exc:
                if row['requested_target_id'] or exc.code not in _UNSUITABLE:
                    raise
                skipped.add(target['id'])
                reason = getattr(exc, 'selection_reason', None) or '现有片段缺少必要的对照证据。'
                with self._db(write=True) as db:
                    checkpoints._guard(db, self, 'validations', row)
                    db.execute('INSERT INTO narrative_target_attempts VALUES(?,?,?,?,?)',
                               (row['id'], target['id'], row['checked_sequence'], exc.code, _text(reason, 4000)))
                    db.execute("UPDATE narrative_validations SET target_source_id=NULL,selection_reason=NULL,"
                               "stage='matching',updated_at=? WHERE id=?", (self.clock(), row['id']))
                continue
            return self._save_comparison(row, study, target, result, reason, usage)

        with self._db(write=True) as db:
            if self._finish(db, 'validations', row, state='waiting', stage='waiting'):
                db.execute('UPDATE narrative_validations SET checked_sequence=? WHERE id=?', (sequence, row['id']))

    def _save_comparison(self, row, study, target, result, reason, usage):
        domain, owner = row['domain'], row['owner']
        if usage:
            _require(result.get('goal') == usage['goal'], 'narrative_learning_usage_goal_unverified', 409)
        comparison = self._comparison(domain, result, calibrated=getattr(self.engine, 'review_calibrated', False))
        comparison['study_binding'] = dict(source_study_sha256=digest(study), target_study_sha256=digest(target['study']))
        target_revision = target['study'].get('transcript_revision')
        if target_revision is not None:
            comparison['study_binding']['target_transcript_revision'] = target_revision
        packed = _pack(comparison)
        with self._db(write=True) as db:
            current_target = db.execute('SELECT * FROM narrative_sources WHERE id=? AND owner=?',
                                        (target['id'], owner)).fetchone()
            _require(not self._target_evidence_changed(db, current_target, comparison['original'], target_revision),
                     'narrative_learning_transcript_changed', 409)
            if self._finish(db, 'validations', row, state='ready', stage='ready'):
                grounded_reason = result.get('selection_reason') if domain == 'storyboard' else None
                db.execute('UPDATE narrative_validations SET comparison=?,selection_reason=? WHERE id=?',
                           (packed, _text(grounded_reason, 4000) if grounded_reason is not None else reason, row['id']))

    @staticmethod
    def _comparison(domain, result, *, calibrated=False):
        goal = _text(result.get('goal'), 3000)
        review = None
        if calibrated and result.get('review') is not None:
            supplied = result['review']
            _require(isinstance(supplied, dict), 'narrative_learning_evaluation_invalid')
            notes = supplied.get('items', [])
            _require(isinstance(notes, list) and len(notes) <= 24, 'narrative_learning_evaluation_invalid')
            review = dict(summary=_text(supplied.get('summary'), 3000), items=[
                dict(id=uuid4().hex, location=_text(note.get('location'), 240), comment=_text(note.get('comment'), 2000),
                     kind=_text(note.get('kind', 'observation'), 80)) for note in notes])
            if supplied.get('fidelity') is not None:
                review['fidelity'] = _text(supplied['fidelity'], 2400)
        changes = result.get('changes', [])
        _require(type(changes) is list and bool(changes), 'narrative_learning_changes_missing')
        original, revised = result.get('original'), result.get('revised')
        _require(isinstance(original, dict) and isinstance(revised, dict), 'narrative_learning_comparison_invalid')
        for draft in (original, revised):
            _text(draft.get('title'), 400)
        if domain == 'script':
            original_text = _text(original.get('text'), 250000)
            revised_text = _text(revised.get('text'), 250000)
            _require(original_text != revised_text, 'narrative_learning_comparison_unchanged')
        else:
            original_shots, revised_shots = (draft.get('shots') for draft in (original, revised))
            _require(all(isinstance(shots, list) and 0 < len(shots) <= 100 for shots in (original_shots, revised_shots))
                     and original_shots != revised_shots, 'narrative_learning_storyboard_invalid')
            for shots in (original_shots, revised_shots):
                for shot in shots:
                    _range(shot, 21600)
                    _text(shot.get('description'), 4000)
        return dict(goal=goal, original=original, revision=revised, changes=changes, evaluation=review)

    def advance(self):
        if self.engine is None:
            return False
        claim = self._claim()
        if claim is None:
            return False
        table, row = claim
        try:
            handlers = {'sources': self._learn, 'validations': self._validate,
                        'whole_scripts': self._analyze_whole_script}
            with checkpoints.worker(self, table, row):
                handlers[table](row)
        except checkpoints.Suspended:
            return True
        except Exception as exc:
            if self.stopping.is_set() and isinstance(exc, ServiceError) and exc.code == 'narrative_learning_cancelled':
                return True
            if not isinstance(exc, ServiceError):
                LOGGER.error('Narrative learning job failed: %s', type(exc).__name__)
            error = exc.code if isinstance(exc, ServiceError) else 'narrative_learning_worker_failed'
            reason = (getattr(exc, 'selection_reason', None)
                      if table == 'validations' and error == 'narrative_validation_technique_not_visible' else None)
            with self._db(write=True) as db:
                self._finish(db, table, row, state='failed', stage='failed', error=error, selection_reason=reason)
        return True

    def _run(self):
        try:
            while not self.stopping.is_set():
                self.wake.clear()
                try:
                    if self.advance():
                        continue
                except sqlite3.Error as exc:
                    LOGGER.warning('Narrative learning queue temporarily unavailable: %s', type(exc).__name__)
                self.wake.wait(1)
        finally:
            self._close_engine()

    def _close_engine(self):
        if self.engine_closed:
            return
        self.engine_closed = True
        closer = getattr(self.engine, 'close', None)
        if closer is not None:
            closer()

    def start(self):
        if self.engine is not None and self.worker is None and not self.stopping.is_set():
            self.worker = threading.Thread(target=self._run, name='narrative-learning', daemon=True)
            self.worker.start()

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.worker is not None:
            self.worker.join(timeout=3)
        else:
            self._close_engine()
