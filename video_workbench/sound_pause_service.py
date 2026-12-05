"""Persist one-synthesis pause experiments and blinded listening votes."""

from collections import Counter
from contextlib import closing, contextmanager
import json
import logging
import math
from pathlib import Path
import sqlite3
import threading
import time
import unicodedata
from uuid import uuid4

from agent_service.contracts import ServiceError, canonical_bytes, digest

from .sound_pause_audio import MAX_RECIPE_PAUSE_MS, MIN_QUIET_MS, inspect_pause_baseline, render_pause_versions


GROUPS = {'baseline_recipe': 'baseline', 'generic_recipe': 'generic'}
SYNTHESIS_SECONDS = 600
_PREFIX = '/api/v1/sound-learning'
_LOGGER = logging.getLogger(__name__)


def _pack(data):
    return canonical_bytes(data).decode('utf-8')


def _inside(start, end, interval):
    left, right = interval.get('start_seconds'), interval.get('end_seconds')
    return (type(left) in (int, float) and type(right) in (int, float)
            and left <= start < end <= right)


def resolve_source_evidence(sound_learning, owner, source_id, candidate_index, start, end):
    source = sound_learning.get_source(owner, source_id)
    if source.get('archived'):
        raise ServiceError('sound_pause_source_archived', 409)
    narration = source.get('results', {}).get('narration', {})
    candidates = narration.get('candidates', [])
    if narration.get('state') != 'completed' or not 0 <= candidate_index < len(candidates):
        raise ServiceError('sound_pause_candidate_not_found', 404)
    candidate = candidates[candidate_index]
    if not _inside(start, end, candidate):
        raise ServiceError('sound_pause_source_interval_invalid', 422)
    media_prefix = f'{_PREFIX}/sources/{source_id}/evidence/'
    for evidence in narration.get('evidence', []):
        media_url = evidence.get('media_url')
        if (not isinstance(media_url, str) or not media_url.startswith(media_prefix)
                or not _inside(start, end, evidence)):
            continue
        try:
            path, _ = sound_learning.get_evidence(owner, source_id, media_url[len(media_prefix):])
        except ServiceError as error:
            if error.status != 404:
                raise
            continue
        return {'url': source['url'], 'title': source['title'], 'candidate': candidate, 'evidence': evidence}, path
    raise ServiceError('sound_pause_source_evidence_required', 422)


def _match_anchors(text, before, after):
    if not before or not after:
        return False
    matches = 0
    offset = text.find(before)
    while offset >= 0:
        boundary = offset + len(before)
        while boundary <= len(text):
            if text.startswith(after, boundary):
                matches += 1
                break
            if boundary == len(text) or not (text[boundary].isspace()
                    or unicodedata.category(text[boundary]).startswith('P')):
                break
            boundary += 1
        offset = text.find(before, offset + 1)
    return matches == 1


class PauseStudyService:
    def __init__(self, path, sound_learning, speech_client, *, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.sound_learning = sound_learning
        self.speech_client = speech_client
        self.clock = clock
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.worker = None
        with self._db(write=True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS pause_studies (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                source_id TEXT NOT NULL, input TEXT NOT NULL, state TEXT NOT NULL, error TEXT,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, deadline_at REAL,
                synthesis TEXT, inspection TEXT, confirmation TEXT, measurements TEXT, decision TEXT,
                baseline BLOB, generic BLOB, recipe BLOB,
                UNIQUE(owner, request_id)
            )''')
            db.execute('CREATE INDEX IF NOT EXISTS pause_study_queue ON pause_studies(state, created_at)')
            db.execute('CREATE INDEX IF NOT EXISTS pause_study_source ON pause_studies(owner, source_id, created_at)')
            db.execute('''CREATE TABLE IF NOT EXISTS pause_trials (
                id TEXT PRIMARY KEY, study_id TEXT NOT NULL REFERENCES pause_studies(id),
                request_id TEXT NOT NULL, comparison_group TEXT NOT NULL,
                recipe_is_a INTEGER NOT NULL, reviewer TEXT, answer TEXT, answered_at REAL,
                vote TEXT, voted_at REAL, created_at REAL NOT NULL,
                UNIQUE(study_id, request_id), UNIQUE(study_id, comparison_group, reviewer)
            )''')

    @property
    def synthesis_available(self):
        return self.speech_client is not None

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def _metadata():
        return ('id, owner, source_id, input, state, error, created_at, updated_at, '
                'synthesis, inspection, confirmation, measurements, decision, baseline IS NOT NULL AS has_baseline')

    def _study_row(self, db, owner, study_id):
        row = db.execute(f'SELECT {self._metadata()} FROM pause_studies WHERE owner=? AND id=?',
                         (owner, study_id)).fetchone()
        if row is None:
            raise ServiceError('sound_pause_study_not_found', 404)
        return row

    @staticmethod
    def _trial_variants(trial):
        other = GROUPS[trial['comparison_group']]
        return {'a': 'recipe', 'b': other} if trial['recipe_is_a'] else {'a': other, 'b': 'recipe'}

    def _organizer_trial(self, trial, *, repeated_listener=False):
        result = dict(id=trial['id'], group=trial['comparison_group'], state='voted' if trial['vote'] else 'pending',
                      review_url=f"/dev/sounds/review/?trial={trial['id']}")
        if trial['vote']:
            result['vote'] = json.loads(trial['vote']) | dict(variants=self._trial_variants(trial),
                voted_at=trial['voted_at'], repeated_listener=repeated_listener)
        return result

    def _public(self, db, row, *, detail):
        document = {key: row[key] for key in ('id', 'source_id', 'state', 'created_at', 'updated_at')}
        document.update(json.loads(row['input']))
        if row['error']:
            document['error'] = row['error']
        if row['has_baseline']:
            document['baseline_url'] = f"{_PREFIX}/pause-studies/{row['id']}/baseline"
        if row['synthesis']:
            document['synthesis'] = json.loads(row['synthesis'])
        if row['inspection']:
            document['quiet_spans'] = json.loads(row['inspection'])['quiet_spans']
        if row['confirmation']:
            document['confirmation'] = {key: value for key, value in json.loads(row['confirmation']).items()
                                        if key != 'request_id'}
        if row['measurements']:
            document['measurements'] = json.loads(row['measurements'])
        if row['decision']:
            document['decision'] = json.loads(row['decision'])
        if detail:
            trials = db.execute('SELECT * FROM pause_trials WHERE study_id=? ORDER BY rowid', (row['id'],)).fetchall()
            participation = Counter(trial['reviewer'] for trial in trials if trial['reviewer'] is not None)
            document['trials'] = [self._organizer_trial(trial, repeated_listener=participation[trial['reviewer']] > 1)
                                  for trial in trials]
        return document

    def list_studies(self, owner, source_id=None):
        with self._db() as db:
            if source_id is None:
                search, arguments = 'owner=?', (owner,)
            else:
                search, arguments = 'owner=? AND source_id=?', (owner, source_id)
            rows = db.execute(f'SELECT {self._metadata()} FROM pause_studies WHERE {search} ORDER BY rowid DESC',
                              arguments)
            return [self._public(db, row, detail=False) for row in rows]

    def get_study(self, owner, study_id):
        with self._db() as db:
            return self._public(db, self._study_row(db, owner, study_id), detail=True)

    def _source_observation(self, owner, source_id, candidate_index, start, end):
        observation, _ = resolve_source_evidence(self.sound_learning, owner, source_id, candidate_index, start, end)
        return observation

    def submit_study(self, owner, *, request_id, source_id, candidate_index, text, source_start_seconds,
                     source_end_seconds, question, expected_answer):
        if not (math.isfinite(source_start_seconds) and math.isfinite(source_end_seconds)
                and 0 <= source_start_seconds < source_end_seconds):
            raise ServiceError('sound_pause_source_interval_invalid', 422)
        duration_ms = (source_end_seconds - source_start_seconds) * 1000
        if not math.isfinite(duration_ms):
            raise ServiceError('sound_pause_source_interval_invalid', 422)
        recipe_ms = math.floor(duration_ms + 0.5)
        if not MIN_QUIET_MS <= recipe_ms <= MAX_RECIPE_PAUSE_MS:
            raise ServiceError('sound_pause_source_interval_invalid', 422)
        inputs = dict(candidate_index=candidate_index, text=text.strip(), source_start_seconds=source_start_seconds,
                      source_end_seconds=source_end_seconds, question=question.strip(),
                      expected_answer=expected_answer.strip(), recipe_total_ms=recipe_ms)
        if not all(inputs[key] for key in ('text', 'question', 'expected_answer')):
            raise ServiceError('sound_pause_input_invalid', 422)
        request_sha256 = digest({'source_id': source_id, **inputs})
        with self._db(write=True) as db:
            prior = db.execute('SELECT id,request_sha256 FROM pause_studies WHERE owner=? AND request_id=?',
                               (owner, request_id)).fetchone()
            if prior:
                if prior['request_sha256'] != request_sha256:
                    raise ServiceError('sound_pause_request_conflict', 409)
                return self._public(db, self._study_row(db, owner, prior['id']), detail=True)
            if not self.synthesis_available:
                raise ServiceError('sound_pause_synthesis_unavailable', 503)
            inputs['source_observation'] = self._source_observation(owner, source_id, candidate_index,
                                                                    source_start_seconds, source_end_seconds)
            study_id, now = uuid4().hex, self.clock()
            db.execute('''INSERT INTO pause_studies(id,owner,request_id,request_sha256,source_id,input,state,
                          created_at,updated_at) VALUES(?,?,?,?,?,?,'queued',?,?)''',
                       (study_id, owner, request_id, request_sha256, source_id, _pack(inputs), now, now))
            result = self._public(db, self._study_row(db, owner, study_id), detail=True)
        self.wake.set()
        return result

    def _claim_synthesis(self):
        with self._db(write=True) as db:
            now = self.clock()
            db.execute("""UPDATE pause_studies SET state='failed', error='sound_pause_synthesis_outcome_unknown',
                deadline_at=NULL, updated_at=? WHERE state='generating' AND deadline_at<=?""", (now, now))
            row = db.execute("SELECT id,input FROM pause_studies WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            deadline = now + SYNTHESIS_SECONDS
            settings = self.speech_client.settings
            synthesis = dict(model=settings.model, voice=settings.voice, speed=1.0)
            db.execute("UPDATE pause_studies SET state='generating', deadline_at=?, updated_at=?, synthesis=? WHERE id=?",
                       (deadline, now, _pack(synthesis), row['id']))
            return row['id'], json.loads(row['input'])['text'], deadline, synthesis

    def advance(self):
        if not self.synthesis_available:
            return False
        job = self._claim_synthesis()
        if job is None:
            return False
        study_id, text, deadline, synthesis = job
        try:
            audio = self.speech_client.synthesize(text, voice=synthesis['voice'], speed=synthesis['speed'])
            wav = audio.data
            synthesis.update(wav_sha256=audio.sha256, input_sha256=audio.input_sha256)
            inspection = _pack(inspect_pause_baseline(wav))
            state, error = 'needs_confirmation', None
        except Exception as exc:
            if not isinstance(exc, ServiceError):
                _LOGGER.warning('Pause study synthesis failed: %s', type(exc).__name__)
            state = 'failed'
            error = exc.code if isinstance(exc, ServiceError) else 'sound_pause_synthesis_failed'
            wav, inspection = None, None
        with self._db(write=True) as db:
            db.execute('''UPDATE pause_studies SET state=?,error=?,baseline=?,inspection=?,synthesis=?,
                deadline_at=NULL,updated_at=? WHERE id=? AND state='generating' AND deadline_at=?''',
                       (state, error, wav, inspection, _pack(synthesis), self.clock(), study_id, deadline))
        return True

    def _confirmed(self, db, row, confirmation):
        if row['confirmation'] is None:
            return None
        if json.loads(row['confirmation']) != confirmation:
            raise ServiceError('sound_pause_confirmation_conflict', 409)
        return self._public(db, row, detail=True)

    def confirm(self, owner, study_id, *, request_id, span_id, before_anchor, after_anchor, boundary_type,
                recipe_total_ms):
        confirmation = dict(request_id=request_id, span_id=span_id, before_anchor=before_anchor.strip(),
                            after_anchor=after_anchor.strip(), boundary_type=boundary_type.strip(),
                            recipe_total_ms=recipe_total_ms)
        with self._db() as db:
            row = self._study_row(db, owner, study_id)
            prior = self._confirmed(db, row, confirmation)
            if prior is not None:
                return prior
            if row['state'] != 'needs_confirmation':
                raise ServiceError('sound_pause_confirmation_unavailable', 409)
            inputs = json.loads(row['input'])
            if recipe_total_ms != inputs['recipe_total_ms']:
                raise ServiceError('sound_pause_recipe_source_mismatch', 422)
            if not confirmation['boundary_type'] or not _match_anchors(inputs['text'], confirmation['before_anchor'],
                                                                        confirmation['after_anchor']):
                raise ServiceError('sound_pause_anchors_invalid', 422)
            if not any(quiet['id'] == span_id for quiet in json.loads(row['inspection'])['quiet_spans']):
                raise ServiceError('sound_pause_span_invalid', 422)
            baseline = db.execute('SELECT baseline FROM pause_studies WHERE id=?', (study_id,)).fetchone()['baseline']
        generic, recipe, measurements = render_pause_versions(baseline, span_id, recipe_total_ms)
        if recipe == baseline:
            raise ServiceError('sound_pause_primary_comparison_identical', 422)
        measurements['generic_recipe_identical'] = generic == recipe
        with self._db(write=True) as db:
            row = self._study_row(db, owner, study_id)
            prior = self._confirmed(db, row, confirmation)
            if prior is not None:
                return prior
            if row['state'] != 'needs_confirmation':
                raise ServiceError('sound_pause_confirmation_unavailable', 409)
            db.execute('''UPDATE pause_studies SET state='ready', confirmation=?, measurements=?, generic=?, recipe=?,
                          updated_at=? WHERE id=?''',
                       (_pack(confirmation), _pack(measurements), generic, recipe, self.clock(), study_id))
            return self._public(db, self._study_row(db, owner, study_id), detail=True)

    def get_baseline(self, owner, study_id):
        with self._db() as db:
            row = db.execute('SELECT baseline FROM pause_studies WHERE owner=? AND id=?', (owner, study_id)).fetchone()
            if row is None or row['baseline'] is None:
                raise ServiceError('sound_pause_media_not_found', 404)
            return row['baseline']

    def create_trial(self, owner, study_id, *, request_id, group):
        if group not in GROUPS:
            raise ServiceError('sound_pause_group_invalid', 422)
        with self._db(write=True) as db:
            study = self._study_row(db, owner, study_id)
            prior = db.execute('SELECT * FROM pause_trials WHERE study_id=? AND request_id=?',
                               (study_id, request_id)).fetchone()
            if prior:
                if prior['comparison_group'] != group:
                    raise ServiceError('sound_pause_request_conflict', 409)
                return self._organizer_trial(prior)
            if study['state'] != 'ready' or (group == 'baseline_recipe' and study['decision'] is not None):
                raise ServiceError('sound_pause_trials_unavailable', 409)
            if group == 'generic_recipe' and json.loads(study['measurements'])['generic_recipe_identical']:
                raise ServiceError('sound_pause_comparison_identical', 409)
            count = db.execute('SELECT count(*) FROM pause_trials WHERE study_id=? AND comparison_group=?',
                               (study_id, group)).fetchone()[0]
            first = int(digest({'study': study_id, 'group': group})[-1], 16) % 2
            trial_id = uuid4().hex
            db.execute('''INSERT INTO pause_trials(id,study_id,request_id,comparison_group,recipe_is_a,created_at)
                          VALUES(?,?,?,?,?,?)''', (trial_id, study_id, request_id, group, (first + count) % 2, self.clock()))
            return self._organizer_trial(db.execute('SELECT * FROM pause_trials WHERE id=?', (trial_id,)).fetchone())

    @staticmethod
    def _listener_row(db, listener, trial_id):
        trial = db.execute('''SELECT t.*,s.input,s.decision FROM pause_trials t JOIN pause_studies s ON s.id=t.study_id
                              WHERE t.id=?''', (trial_id,)).fetchone()
        if trial is None or (trial['reviewer'] is not None and trial['reviewer'] != listener):
            raise ServiceError('sound_pause_trial_not_found', 404)
        return trial

    @staticmethod
    def _trial_closed(trial):
        return trial['comparison_group'] == 'baseline_recipe' and trial['decision'] is not None

    @staticmethod
    def _listener_public(trial):
        prefix = f"{_PREFIX}/pause-trials/{trial['id']}/media"
        state = 'voted' if trial['vote'] else 'closed' if PauseStudyService._trial_closed(trial) else 'pending'
        answered = trial['answer'] is not None
        document = dict(id=trial['id'], state=state, question=json.loads(trial['input'])['question'],
                        a_url=f'{prefix}/a', answered=answered)
        if answered:
            document.update(b_url=f'{prefix}/b', understanding_answer=trial['answer'])
        return document

    def get_trial(self, listener, trial_id):
        with self._db() as db:
            return self._listener_public(self._listener_row(db, listener, trial_id))

    def get_trial_media(self, listener, trial_id, label):
        with self._db() as db:
            trial = self._listener_row(db, listener, trial_id)
            if label == 'b' and trial['answer'] is None:
                raise ServiceError('sound_pause_first_answer_required', 409)
            variant = self._trial_variants(trial).get(label)
            if variant is None:
                raise ServiceError('sound_pause_media_not_found', 404)
            return db.execute(f'SELECT {variant} FROM pause_studies WHERE id=?', (trial['study_id'],)).fetchone()[variant]

    def answer(self, listener, trial_id, *, understanding_answer):
        with self._db(write=True) as db:
            trial = self._listener_row(db, listener, trial_id)
            if trial['answer'] is not None:
                if trial['answer'] != understanding_answer:
                    raise ServiceError('sound_pause_first_answer_conflict', 409)
                return self._listener_public(trial)
            if self._trial_closed(trial):
                raise ServiceError('sound_pause_trial_closed', 409)
            existing = db.execute('''SELECT id FROM pause_trials WHERE study_id=? AND comparison_group=?
                                    AND reviewer=?''', (trial['study_id'], trial['comparison_group'], listener)).fetchone()
            if existing is not None:
                raise ServiceError('sound_pause_group_already_assigned', 409)
            db.execute('UPDATE pause_trials SET reviewer=?, answer=?, answered_at=? WHERE id=?',
                       (listener, understanding_answer, self.clock(), trial_id))
            return self._listener_public(self._listener_row(db, listener, trial_id))

    def vote(self, listener, trial_id, **vote):
        with self._db(write=True) as db:
            trial = self._listener_row(db, listener, trial_id)
            if trial['answer'] is None:
                raise ServiceError('sound_pause_first_answer_required', 409)
            if vote['understanding_answer'] != trial['answer']:
                raise ServiceError('sound_pause_first_answer_conflict', 409)
            if trial['vote']:
                if json.loads(trial['vote']) != vote:
                    raise ServiceError('sound_pause_vote_conflict', 409)
                return self._listener_public(trial)
            if self._trial_closed(trial):
                raise ServiceError('sound_pause_trial_closed', 409)
            db.execute('UPDATE pause_trials SET vote=?, voted_at=? WHERE id=?', (_pack(vote), self.clock(), trial_id))
            return self._listener_public(self._listener_row(db, listener, trial_id))

    def decide(self, owner, study_id, *, decision, reason):
        document = dict(decision=decision, reason=reason.strip())
        if not document['reason']:
            raise ServiceError('sound_pause_decision_reason_required', 422)
        with self._db(write=True) as db:
            study = self._study_row(db, owner, study_id)
            if study['decision']:
                prior = json.loads(study['decision'])
                if any(prior[key] != value for key, value in document.items()):
                    raise ServiceError('sound_pause_decision_conflict', 409)
                return self._public(db, study, detail=True)
            primary_trials = db.execute("""SELECT id FROM pause_trials WHERE study_id=? AND comparison_group='baseline_recipe'
                                          AND vote IS NOT NULL ORDER BY rowid""", (study_id,)).fetchall()
            if not primary_trials:
                raise ServiceError('sound_pause_primary_vote_required', 409)
            now = self.clock()
            document['decided_at'] = now
            document['primary_trial_ids'] = [trial['id'] for trial in primary_trials]
            db.execute('UPDATE pause_studies SET decision=?, updated_at=? WHERE id=?', (_pack(document), now, study_id))
            return self._public(db, self._study_row(db, owner, study_id), detail=True)

    def _run(self):
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                if self.advance():
                    continue
            except sqlite3.Error as exc:
                _LOGGER.warning('Pause study queue temporarily unavailable: %s', type(exc).__name__)
            self.wake.wait(1)

    def start(self):
        if self.synthesis_available and self.worker is None and not self.stopping.is_set():
            self.worker = threading.Thread(target=self._run, name='sound-pause-studies', daemon=True)
            self.worker.start()

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.worker is not None:
            self.worker.join(timeout=3)
