"""Short, owner-scoped diagnostics independent of production review and adoption."""
from hashlib import sha256
import json
import logging
import threading
import time
from typing import Literal
from uuid import uuid4

from fastapi import Depends, Header, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_service.contracts import ServiceError, canonical_bytes, digest
from . import gpu_render_client
from .hyperframes_film_limits import FPS, ordinary_render_timeout
from .hyperframes_film_snapshot import decode_film_execution_snapshot, freeze_film_execution_snapshot
from .production_overlays import apply_layers

LOG = logging.getLogger(__name__)
ACTIVE = ('queued', 'rendering', 'cancelling')
MAX_FRAMES = 12 * FPS
PREFIX = '/production-runs/{run_id}/local-previews'


class LocalRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    index: int = Field(ge=0)
    version_id: str = Field(min_length=1, max_length=128)
    mode: Literal['cut', 'range']
    start_frame: int | None = None
    end_frame: int | None = None


def require(condition, code='production_local_preview_changed', status=409):
    if not condition:
        raise ServiceError(code, status)


def window_for(film, request):
    scenes = film['scenes']
    i = request.index
    require(i < len(scenes), 'production_local_preview_scene_invalid', 422)
    start, end = (round(scenes[i][key] * FPS) for key in ('start_seconds', 'end_seconds'))
    earliest = round(scenes[i-1]['start_seconds'] * FPS) if i else start
    a, b = request.start_frame, request.end_frame
    if request.mode == 'cut':
        require(a is None and b is None, 'production_local_preview_window_invalid', 422)
        a = max(earliest, start - 3 * FPS)
        b = min(end, start + (3 if i else 6) * FPS)
    require(a is not None and b is not None and earliest <= a < b <= end
            and b > start and b - a <= MAX_FRAMES, 'production_local_preview_window_invalid', 422)
    return dict(start_frame=a, end_frame=b)


def freeze_window(parent, release, window):
    """Keep all predecessor modules and WAV bytes, including the incoming boundary."""
    files = decode_film_execution_snapshot(parent, expected_snapshot_sha256=parent['sha256'], **release)
    return freeze_film_execution_snapshot(files, expected_bundle_sha256=parent['bundle_sha256'],
        project_revision=parent['project_revision'], production_run_id=parent['production_run_id'],
        timeout_seconds=parent['timeout_seconds'], production_timeline_sha256=parent.get('production_timeline_sha256'),
        frame_window=window, **release)


def public(row):
    result = {key: row.get(key) for key in ('id', 'run_id', 'index', 'scene_id', 'version_id', 'versions', 'mode',
        'status', 'error', 'created_at', 'finished_at', 'frame_window', 'parent_snapshot_sha256',
        'snapshot_sha256', 'sha256', 'bytes', 'stop_proven', 'evidence_scope')}
    result['video_url'] = ('/api/v1' + PREFIX.format(run_id=row['run_id']) + '/' + row['id'] + '/video'
                           if row['status'] == 'completed' else None)
    result.update(gpu_render_client.public_failure(row))
    return result


class LocalPreviews:
    def __init__(self, runs, shots):
        self.runs, self.shots, self.store = runs, shots, shots.store
        self.lock = threading.Lock()
        self.events = {}
        self.worker = None
        with self.store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS production_local_previews (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, run_id TEXT NOT NULL,
                cache_key TEXT NOT NULL, status TEXT NOT NULL, document TEXT NOT NULL,
                snapshot BLOB, video BLOB)''')
            db.execute('''CREATE TABLE IF NOT EXISTS production_local_preview_keys (
                owner TEXT NOT NULL, run_id TEXT NOT NULL, idem TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                preview_id TEXT NOT NULL, PRIMARY KEY(owner,run_id,idem))''')

    def _source(self, db, owner, run_id, request):
        run = self.runs._read(db, run_id, owner)
        project = self.store._project(db, owner, run['project_id'])
        i = request.index
        require(run.get('film') and not run.get('cancel_requested') and i < len(run['items'])
                and self.runs._matches(run, project, db))
        authorized = (run.get('production_scope') or {}).get('authorized_indices')
        require(authorized is None or i in authorized, 'production_local_preview_not_authorized')
        prefix = run['items'][:i+1]
        versions = [item.get('module_version_id') for item in prefix]
        require(all(versions) and versions[-1] == request.version_id, 'production_local_preview_version_changed')
        identity = dict(owner=owner, project_id=run['project_id'], run_id=run_id, index=i,
            scene_id=prefix[-1]['scene_id'], version_id=versions[-1], versions=versions,
            project_revision=project['revision'], original_film_sha256=run['film_sha256'],
            cut_placements=[item['cut_placement'] for item in prefix if item.get('cut_placement')],
            release=self.shots.film.git_preview_release,
            render_timeout_seconds=ordinary_render_timeout(1, run.get('film_creation_configuration', {}).get('capture_policy')))
        state = prefix[-1].get('shot_preview') or {}
        for key in ('revised_preview_id', 'preview_id'):
            saved = db.execute('SELECT document FROM production_shot_previews WHERE owner=? AND run_id=? AND id=?',
                               (owner, run_id, state.get(key))).fetchone()
            if not saved:
                continue
            source = json.loads(saved[0])
            if source['version_id'] != versions[-1] or source.get('versions') != versions:
                continue
            for name in ('pose_binding', 'pose_character_receipt', 'render_timeout_seconds',
                         'cut_placements', 'prepared_overlay'):
                if name in source:
                    identity[name] = source[name]
            if source.get('snapshot_sha256'):
                identity['expected_parent'] = source['snapshot_sha256']
            break
        overlays = [item.get('overlay') for item in prefix]
        if identity.get('prepared_overlay'):
            overlays[-1] = identity.pop('prepared_overlay')
        window = window_for(run['film'], request)
        identity['overlays'] = [o for o in overlays if o and o['start_frame'] < window['end_frame']
                                and o['end_frame'] > window['start_frame']]
        return run, project, identity, window

    def create(self, owner, run_id, request, idem=None):
        fingerprint = digest(request.model_dump())
        with self.store.transaction() as db:
            run, project, source, window = self._source(db, owner, run_id, request)
            if idem:
                replay = db.execute('SELECT request_sha256,preview_id FROM production_local_preview_keys '
                    'WHERE owner=? AND run_id=? AND idem=?', (owner, run_id, idem)).fetchone()
                if replay:
                    require(replay[0] == fingerprint, 'idempotency_conflict')
                    return public(self._row(db, owner, run_id, replay[1]))
        self.shots.film.check_git_preview_readiness()
        binding = digest(source)
        parent = self.shots._snapshot(source, run, project)['snapshot']
        require(source.get('expected_parent', parent['sha256']) == parent['sha256'])
        snapshot = freeze_window(parent, source['release'], window)
        cache = digest([binding, parent['sha256'], snapshot['sha256'], request.mode])
        with self.store.transaction() as db:
            require(digest(self._source(db, owner, run_id, request)[2]) == binding)
            cached = db.execute("""SELECT document FROM production_local_previews
                WHERE owner=? AND run_id=? AND cache_key=? AND status IN ('completed','queued','rendering')
                ORDER BY rowid DESC LIMIT 1""", (owner, run_id, cache)).fetchone()
            if cached:
                row = json.loads(cached[0])
            else:
                count = db.execute("""SELECT count(*) FROM production_local_previews
                    WHERE status IN ('queued','rendering','cancelling')""").fetchone()[0]
                require(count < 4, 'production_local_preview_queue_full', 429)
                row = dict(source, id='local-' + uuid4().hex, status='queued', created_at=time.time(),
                    mode=request.mode, frame_window=window, parent_snapshot_sha256=parent['sha256'],
                    snapshot_sha256=snapshot['sha256'], evidence_scope='local_preview_only',
                    deadline_at=time.time()+snapshot['timeout_seconds']+600)
                db.execute('INSERT INTO production_local_previews VALUES(?,?,?,?,?,?,?,NULL)',
                    (row['id'], owner, run_id, cache, 'queued', json.dumps(row), canonical_bytes(snapshot)))
            if idem:
                db.execute('INSERT OR IGNORE INTO production_local_preview_keys VALUES(?,?,?,?,?)',
                           (owner, run_id, idem, fingerprint, row['id']))
                require(db.execute('SELECT preview_id FROM production_local_preview_keys WHERE owner=? '
                    'AND run_id=? AND idem=?', (owner, run_id, idem)).fetchone()[0] == row['id'], 'idempotency_conflict')
            return public(row)

    def _row(self, db, owner, run_id, preview_id):
        record = db.execute('SELECT document FROM production_local_previews WHERE owner=? AND run_id=? AND id=?',
                            (owner, run_id, preview_id)).fetchone()
        require(record, 'production_local_preview_not_found', 404)
        row = json.loads(record[0])
        self.store._project(db, owner, row['project_id'])
        return row

    def listing(self, owner, run_id):
        with self.store.transaction() as db:
            run = self.runs._read(db, run_id, owner)
            self.store._project(db, owner, run['project_id'])
            rows = db.execute('SELECT document FROM production_local_previews WHERE owner=? AND run_id=? '
                              'ORDER BY rowid DESC LIMIT 100', (owner, run_id))
            return dict(items=[public(json.loads(r[0])) for r in rows])

    def get(self, owner, run_id, preview_id, *, video=False):
        with self.store.transaction() as db:
            row = self._row(db, owner, run_id, preview_id)
            if not video:
                return public(row)
            require(row['status'] == 'completed', 'production_local_preview_not_ready')
            raw = db.execute('SELECT video FROM production_local_previews WHERE id=?', (preview_id,)).fetchone()[0]
            require(raw and len(raw) == row['bytes'] and sha256(raw).hexdigest() == row['sha256'])
            return raw

    @staticmethod
    def _save(db, row, video=None):
        done = row['status'] not in ACTIVE
        if done:
            row.update(stop_proven=True, finished_at=time.time())
        db.execute('''UPDATE production_local_previews SET status=?, document=?, video=?,
            snapshot=CASE WHEN ? THEN NULL ELSE snapshot END WHERE id=?''',
            (row['status'], json.dumps(row), video, done, row['id']))

    def cancel(self, owner, run_id, preview_id):
        with self.store.transaction() as db:
            row = self._row(db, owner, run_id, preview_id)
            if row['status'] in ACTIVE:
                row['status'] = 'cancelled' if row['status'] == 'queued' else 'cancelling'
                if preview_id in self.events:
                    self.events[preview_id].set()
                self._save(db, row)
            return public(row)

    def tick(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            self._tick()
        finally:
            self.lock.release()

    def _tick(self):
        with self.store.transaction() as db:
            saved = db.execute("""SELECT document,snapshot FROM production_local_previews
                WHERE status IN ('queued','rendering','cancelling') ORDER BY rowid LIMIT 1""").fetchone()
            if not saved:
                return
            row, snapshot = json.loads(saved[0]), json.loads(saved[1])
            first = row['status'] == 'queued'
            cancel = self.events.setdefault(row['id'], threading.Event())
            if row['status'] == 'cancelling':
                cancel.set()
            if first:
                if row['deadline_at'] <= time.time():
                    row.update(status='failed', error='production_local_preview_timed_out')
                    self._save(db, row)
                    self.events.pop(row['id'], None)
                    return
                row['status'] = 'rendering'
                gpu_render_client.plan(row, snapshot)
                self._save(db, row)

        def persist(status=None, raw=None):
            with self.store.transaction() as db:
                current = db.execute('SELECT status FROM production_local_previews WHERE id=?',
                                     (row['id'],)).fetchone()[0]
                if current not in ACTIVE:
                    return
                if current == 'cancelling':
                    cancel.set()
                    row['status'] = 'cancelled' if status else current
                    raw = None
                elif status:
                    row['status'] = status
                self._save(db, row, raw)
                if status:
                    self.events.pop(row['id'], None)

        stopped = False
        try:
            require(snapshot['sha256'] == row['snapshot_sha256'] and snapshot['frame_window'] == row['frame_window']
                    and digest({k:v for k,v in snapshot.items() if k != 'sha256'}) == row['snapshot_sha256'])
            result, raw = self.shots.render_window(row, snapshot, first, cancel, persist)
            stopped = True
            require(len(raw) == result.get('bytes') and sha256(raw).hexdigest() == result.get('sha256'))
            row['render_receipt'] = result
            if not cancel.is_set():
                raw = apply_layers(self.store, row['owner'], row['project_id'], raw, row['overlays'],
                                   row['frame_window']['start_frame'], trim_started=True)
                row.update(sha256=sha256(raw).hexdigest(), bytes=len(raw))
            persist('completed', raw)
        except ServiceError as error:
            if stopped or getattr(error, 'stop_proven', False) or error.status < 500:
                row['error'] = error.code
                persist('failed')

    def start(self):
        def reconcile():
            while not self.shots.stopping.is_set():
                try:
                    self.tick()
                except Exception:
                    LOG.exception('Local preview reconciliation interrupted')
                self.shots.stopping.wait(2)
        self.worker = threading.Thread(target=reconcile, name='video-local-preview', daemon=True)
        self.worker.start()

    def stop(self):
        self.shots.stopping.set()
        if self.worker:
            self.worker.join(12)


def register_routes(app, service, *, identity, mutation, media_response):
    def available():
        require(service is not None, 'production_local_preview_unavailable', 503)
        return service

    @app.post('/api/v1' + PREFIX, status_code=202)
    @app.post('/api' + PREFIX, status_code=202)
    def create(run_id: str, body: LocalRequest, owner=Depends(mutation),
               key: str | None = Header(default=None, alias='Idempotency-Key', min_length=1, max_length=128)):
        return available().create(owner, run_id, body, key)

    @app.get('/api/v1' + PREFIX)
    @app.get('/api' + PREFIX)
    def listing(run_id: str, owner=Depends(identity)):
        return available().listing(owner, run_id)

    @app.get('/api/v1' + PREFIX + '/{preview_id}')
    @app.get('/api' + PREFIX + '/{preview_id}')
    def get(run_id: str, preview_id: str, owner=Depends(identity)):
        return available().get(owner, run_id, preview_id)

    @app.get('/api/v1' + PREFIX + '/{preview_id}/video')
    @app.get('/api' + PREFIX + '/{preview_id}/video')
    def video(request: Request, run_id: str, preview_id: str, owner=Depends(identity)):
        raw = available().get(owner, run_id, preview_id, video=True)
        return media_response(raw, request, 'video/mp4', f'local-preview-{preview_id}.mp4')

    @app.post('/api/v1' + PREFIX + '/{preview_id}/cancel')
    @app.post('/api' + PREFIX + '/{preview_id}/cancel')
    def cancel(run_id: str, preview_id: str, owner=Depends(mutation)):
        return available().cancel(owner, run_id, preview_id)
