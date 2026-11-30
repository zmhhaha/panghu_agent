"""Owner-scoped Git shot candidates and explicit formal-version registration."""
from hashlib import sha256
import json
import logging
import threading
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from .film_creation_store import ACTIVE, packed
from . import production_git_preview_render
from .production_git_preview_render import build_git_snapshot, supports_git_base
from .production_sequence_store import require

LOG = logging.getLogger(__name__)


class ProductionGitPreviews:
    def __init__(self, workspace):
        self.workspace = workspace
        self.store, self.film, self.sequences = workspace.store, workspace.film, workspace.sequences
        self.worker = None
        with self.store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS production_git_previews (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                request_key TEXT NOT NULL, document TEXT NOT NULL, UNIQUE(owner, request_key))''')
            db.execute('''CREATE TABLE IF NOT EXISTS production_git_preview_clips (
                id TEXT PRIMARY KEY REFERENCES production_git_previews(id),
                snapshot TEXT NOT NULL, data BLOB)''')
            db.execute('''CREATE TABLE IF NOT EXISTS production_git_preview_registrations (
                owner TEXT NOT NULL, request_key TEXT NOT NULL, preview_id TEXT NOT NULL,
                expected_revision INTEGER NOT NULL, PRIMARY KEY(owner, request_key))''')

    @property
    def available(self):
        return (self.film is not None and getattr(self.film, 'enabled', False)
                and getattr(self.film, 'creation', None) is not None
                and callable(getattr(self.film, 'git_render_readiness', None)))

    @staticmethod
    def _scenes(files):
        manifest = json.loads(files['project/manifest.json'])
        modules = {module['module_id']: module for module in manifest['modules']}
        return [
            dict(scene_id=shot['scene_id'], title=shot['title'],
                 source_path='project/' + modules[scene['module_id']]['entry'],
                 start_seconds=scene['active_start_frame'] / 24, end_seconds=scene['active_end_frame'] / 24,
                 frame_window=dict(start_frame=scene['active_start_frame'], end_frame=scene['active_end_frame']))
            for shot, scene in zip(manifest['film']['scenes'], manifest['scenes'], strict=True)
        ]

    @staticmethod
    def _base_row(db, owner, project_id, version_id):
        row = db.execute('''SELECT * FROM production_workspace_publications WHERE
            owner=? AND project_id=? AND kind='versions' AND version_id=? AND commit_sha IS NOT NULL''',
            (owner, project_id, version_id)).fetchone()
        require(row is not None, 'production_workspace_version_not_found', 404)
        return dict(row)

    @staticmethod
    def _row(db, owner, project_id, preview_id):
        row = db.execute('SELECT document FROM production_git_previews WHERE id=? AND owner=? AND project_id=?',
                         (preview_id, owner, project_id)).fetchone()
        require(row is not None, 'production_workspace_preview_not_found', 404)
        return json.loads(row[0])

    @staticmethod
    def _save(db, row):
        db.execute('UPDATE production_git_previews SET document=? WHERE id=?', (packed(row), row['id']))

    def _public(self, db, row):
        visible = {key: row[key] for key in ('id', 'project_id', 'request_key', 'base_version_id', 'scene_id',
            'commit_sha', 'source_path', 'start_seconds', 'end_seconds', 'expected_revision')}
        operation = self._preview_operation(db, row)
        status = operation['status']
        if 'clip' in row:
            visible['media_start_seconds'] = 0
        if row.get('registration_request_key'):
            visible['registration_request_key'] = row['registration_request_key']
        if row.get('registered_version_id'):
            visible.update(status='registered', registered_version_id=row['registered_version_id'])
        elif row.get('registration_request_key'):
            visible['status'] = 'registering'
        elif status == 'queued' or (status == 'completed' and operation['stop_proven']
                                    and operation.get('result') is not None):
            visible['status'] = status
        elif status in {'completed', 'failed', 'timed_out', 'cancelled'} and operation['stop_proven']:
            visible.update(status='failed', error=operation.get('error') or 'production_workspace_preview_failed')
        else:
            visible['status'] = 'running'
        if status == 'completed' and operation['stop_proven'] and operation.get('result') is not None:
            project_id, preview_id = row['project_id'], row['id']
            visible['preview_url'] = f'/api/v1/projects/{project_id}/production-workspace/git-previews/{preview_id}/video'
        if row.get('registration_error'):
            visible.update(registration_error=row['registration_error'], error=row['registration_error'])
            if row.get('registration_error_request_key'):
                visible['registration_error_request_key'] = row['registration_error_request_key']
        return visible

    def _preview_operation(self, db, row):
        if 'clip' in row:
            return row['clip']
        return self.film.creation._read(db, 'render', row['render_id'], row['owner'])

    def catalogue(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            if not self.available:
                return dict(available=False, previews=[], bases=[])
            rows = db.execute('SELECT document FROM production_git_previews WHERE owner=? AND project_id=? ORDER BY rowid DESC',
                              (owner, project_id)).fetchall()
            previews = [self._public(db, json.loads(row[0])) for row in rows]
            if not getattr(self.film, 'git_preview_available', False):
                return dict(available=bool(previews), previews=previews, bases=[])
            candidates = db.execute('''SELECT * FROM production_workspace_publications WHERE owner=? AND project_id=?
                AND kind='versions' AND commit_sha IS NOT NULL ORDER BY rowid DESC LIMIT 32''',
                (owner, project_id)).fetchall()
            bases = []
            for row in candidates:
                try:
                    operation = self.film.creation._read(db, 'render', row['version_id'], owner)
                except ServiceError as error:
                    if error.status == 404:
                        continue
                    raise
                if not supports_git_base(self.film.creation, operation):
                    continue
                scenes = [dict(scene_id=shot['scene_id'], title=shot['title'], source_path=path)
                          for shot, path in zip(operation['request']['film']['scenes'],
                                                self._source_paths(db, operation), strict=True)]
                bases.append(dict(version_id=row['version_id'], commit_sha=row['commit_sha'], scenes=scenes))
        return dict(available=True, previews=previews, bases=bases)

    @staticmethod
    def _source_paths(db, operation):
        if 'git_edit' in operation:
            return operation['git_edit']['source_paths']
        from .production_word_keywords import keyword_entry
        keyword_scenes = {cue['scene_id'] for cue in operation['request'].get('word_keywords', ())}
        paths = []
        for version_id in operation['request']['module_version_ids']:
            row = db.execute("""SELECT json_extract(package, '$.result.module.entry'), scene_id
                FROM film_module_versions WHERE id=? AND owner=? AND project_id=?""",
                (version_id, operation['owner'], operation['project_id'])).fetchone()
            require(row is not None and type(row[0]) is str, 'production_workspace_source_changed', 409)
            entry = keyword_entry(row[0]) if row[1] in keyword_scenes else row[0]
            paths.append('project/' + entry)
        return paths

    def start(self, owner, project_id, request, idem):
        require(self.available, 'production_workspace_preview_unavailable', 503)
        fingerprint = digest(dict(project_id=project_id, request=request))
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            if replay := self._replay(db, owner, idem, fingerprint):
                return replay
            self.store._revision(project, request['expected_revision'])
            base = self._base_row(db, owner, project_id, request['base_version_id'])
        document = json.loads(base['document'])
        source = document['source']
        registered = self.sequences.source_for_run(owner, project_id, source['run_id'], source['version_id'])
        require(registered['source'] == source and registered['sequence']['id'] == document['sequence_id'],
                'production_workspace_source_changed', 409)
        try:
            operation = self.film.operation('render', source['version_id'], owner)
        except ServiceError as error:
            if error.status == 404:
                raise ServiceError('production_workspace_preview_renderer_unsupported', 409) from None
            raise
        require(supports_git_base(self.film.creation, operation), 'production_git_preview_release_unavailable', 409)
        self.film.check_git_preview_readiness()
        files, inputs = self.workspace._version_files(base, document)
        scenes = self._scenes(files)
        index = next((index for index, scene in enumerate(scenes) if scene['scene_id'] == request['scene_id']), None)
        require(index is not None, 'production_workspace_preview_scene_missing', 404)
        scene = scenes[index]
        path = f"projects/{project_id}/versions/{base['version_id']}"
        raw = self.workspace.git.read_shot_edit(base['commit_sha'], request['commit_sha'], path,
            scene['source_path'], dict(files, **{'workspace.json': self.workspace._manifest(base, document, inputs)}))
        preview_id = str(uuid4())
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            if replay := self._replay(db, owner, idem, fingerprint):
                return replay
            self.store._revision(project, request['expected_revision'])
            require(db.execute('SELECT count(*) FROM production_git_previews WHERE project_id=?',
                               (project_id,)).fetchone()[0] < 64, 'film_creation_render_limit', 409)
            snapshot = build_git_snapshot(self.film.creation, db, owner, operation, index,
                                          scene['source_path'], raw, project['revision'])
            release = self.film.git_preview_release
            preview_snapshot = production_git_preview_render.build_git_preview_snapshot(snapshot,
                frame_window=scene['frame_window'], preview_release=release)
            proof = dict(schema='video.formal-git-module-edit.v1', base=source, base_commit=base['commit_sha'],
                base_configuration_sha256=operation['configuration_sha256'],
                candidate_commit=request['commit_sha'], source_path=scene['source_path'], source_sha256=sha256(raw).hexdigest(),
                scene_id=scene['scene_id'], source_paths=[item['source_path'] for item in scenes])
            row = dict(id=preview_id, owner=owner, project_id=project_id,
                request_key=idem, request_sha256=fingerprint, commit_sha=request['commit_sha'],
                expected_revision=project['revision'], sequence_id=document['sequence_id'], base=source,
                base_version_id=source['version_id'], git_edit=proof,
                clip=dict(status='queued', stop_proven=False, result=None,
                    deadline_at=time.time() + preview_snapshot['timeout_seconds'],
                    full_snapshot_sha256=snapshot['sha256'], snapshot_sha256=preview_snapshot['sha256'],
                    release=release), **scene)
            db.execute('INSERT INTO production_git_previews VALUES (?,?,?,?,?)',
                       (preview_id, owner, project_id, idem, packed(row)))
            db.execute('INSERT INTO production_git_preview_clips (id,snapshot) VALUES (?,?)',
                       (preview_id, packed(snapshot)))
            return self._public(db, row)

    def _replay(self, db, owner, idem, fingerprint):
        row = db.execute('SELECT document FROM production_git_previews WHERE owner=? AND request_key=?',
                         (owner, idem)).fetchone()
        if row:
            value = json.loads(row[0])
            require(value['request_sha256'] == fingerprint, 'idempotency_conflict', 409)
            return self._public(db, value)
        return None

    def register(self, owner, project_id, preview_id, expected_revision, idem):
        require(self.available, 'production_workspace_preview_unavailable', 503)
        with self.store.transaction() as db:
            project = self.store._project(db, owner, project_id)
            row = self._row(db, owner, project_id, preview_id)
            prior = db.execute('SELECT preview_id,expected_revision FROM production_git_preview_registrations '
                               'WHERE owner=? AND request_key=?', (owner, idem)).fetchone()
            if prior is not None:
                require(tuple(prior) == (preview_id, expected_revision), 'idempotency_conflict', 409)
            if row.get('registered_version_id'):
                return self._public(db, row)
            require(expected_revision == row['expected_revision'], 'revision_conflict', 409)
            operation = self._preview_operation(db, row)
            require(operation['status'] == 'completed' and operation['stop_proven'] is True
                    and operation.get('result') is not None, 'production_workspace_preview_not_ready', 409)
            active_key = row.get('registration_request_key')
            if prior is not None and active_key != idem:
                return self._public(db, row)
            if active_key:
                require(active_key == idem, 'production_workspace_registration_in_progress', 409)
            else:
                self.store._revision(project, expected_revision)
                if 'clip' in row:
                    self._admit_registration(db, row)
                db.execute('INSERT INTO production_git_preview_registrations VALUES (?,?,?,?)',
                           (owner, idem, preview_id, expected_revision))
                row.update(registration_request_key=idem, registration_error=None)
                row.pop('registration_error_request_key', None)
                self._save(db, row)
        return self._register_intent(owner, project_id, preview_id, idem)

    def _full_snapshot(self, db, row):
        saved = db.execute('SELECT snapshot FROM production_git_preview_clips WHERE id=?', (row['id'],)).fetchone()
        require(saved is not None, 'production_workspace_preview_source_changed', 409)
        snapshot = json.loads(saved[0])
        require(snapshot['sha256'] == row['clip']['full_snapshot_sha256'],
                'production_workspace_preview_source_changed', 409)
        return snapshot

    def _admit_registration(self, db, row):
        owner, project_id = row['owner'], row['project_id']
        base = self.film.creation._read(db, 'render', row['base']['version_id'], owner)
        require(supports_git_base(self.film.creation, base), 'production_git_preview_release_unavailable', 409)
        versions = self.sequences.production_selection(owner, project_id)['versions']
        require(versions and all(versions[0][key] == value for key, value in row['base'].items()),
                'production_workspace_version_head_changed', 409)
        render_id = str(uuid4())
        self.film.creation.admit_git_render(db, base, self._full_snapshot(db, row), row['git_edit'],
                                          render_id, render_id, row['expected_revision'])
        row['render_id'] = render_id

    def _register_intent(self, owner, project_id, preview_id, idem):
        try:
            return self._finish_registration(owner, project_id, preview_id, idem)
        except ServiceError as error:
            if error.status < 500:
                with self.store.transaction() as db:
                    row = self._row(db, owner, project_id, preview_id)
                    if row.get('registration_request_key') == idem and not row.get('registered_version_id'):
                        self._mark_registration_error(db, row, error.code)
            raise

    def _mark_registration_error(self, db, row, error):
        row.update(registration_error_request_key=row['registration_request_key'],
                   registration_request_key=None, registration_error=error)
        self._save(db, row)

    def _finish_registration(self, owner, project_id, preview_id, idem):
        with self.store.transaction() as db:
            row = self._row(db, owner, project_id, preview_id)
            if row.get('registered_version_id') or row.get('registration_request_key') != idem:
                return self._public(db, row)
            operation = self.film.creation._read(db, 'render', row['render_id'], owner)
            if operation['status'] in ACTIVE:
                return self._public(db, row)
            if not (operation['status'] == 'completed' and operation['stop_proven'] is True
                    and operation.get('result') is not None):
                self._mark_registration_error(db, row, operation.get('error') or 'production_workspace_registration_failed')
                return self._public(db, row)
            project = self.store._project(db, owner, project_id)
            media = db.execute('SELECT data FROM film_render_operations WHERE id=?', (row['render_id'],)).fetchone()
            require(media is not None and media[0] is not None and
                    sha256(media[0]).hexdigest() == operation['result']['sha256'],
                    'production_workspace_preview_video_changed', 409)
            source = dict(run_id=row['base']['run_id'], version_id=row['render_id'], sha256=operation['result']['sha256'])
            try:
                existing = self.sequences.source_for_run(owner, project_id, source['run_id'], source['version_id'])
            except ServiceError as error:
                if error.code != 'production_sequence_source_not_found':
                    raise
                self.store._revision(project, row['expected_revision'])
                state = self.sequences.get(owner, project_id, row['sequence_id'])
                self.sequences.bind_next_workspace_source(owner, project_id, row['sequence_id'], row['base'], source,
                    'git-preview:' + preview_id + ':register', expected_revision=state['revision'])
            else:
                require(existing['source'] == source and existing['sequence']['id'] == row['sequence_id'],
                        'production_workspace_source_changed', 409)
            operation['git_registered'] = True
            self.film.creation._write(db, operation)
            row['registered_version_id'] = source['version_id']
            self._save(db, row)
            return self._public(db, row)

    def tick(self):
        if not self.available:
            return
        with self.store.transaction() as db:
            row = db.execute("""SELECT p.owner, p.project_id, p.id,
                json_extract(p.document, '$.registration_request_key') AS request_key FROM production_git_previews p
                JOIN film_render_operations f ON f.id=json_extract(p.document, '$.render_id')
                WHERE json_extract(p.document, '$.registration_request_key') IS NOT NULL
                AND json_extract(p.document, '$.registered_version_id') IS NULL
                AND json_extract(f.document, '$.status') IN ('completed', 'failed', 'cancelled', 'timed_out')
                ORDER BY p.rowid LIMIT 1""").fetchone()
        if row is not None:
            try:
                self._register_intent(row['owner'], row['project_id'], row['id'], row['request_key'])
            except ServiceError as error:
                if error.status >= 500:
                    raise

    def tick_clip(self):
        with self.store.transaction() as db:
            saved = db.execute("""SELECT document FROM production_git_previews
                WHERE json_extract(document, '$.clip.status') IN ('queued', 'running')
                ORDER BY rowid LIMIT 1""").fetchone()
            if saved is None:
                return
            row = json.loads(saved['document'])
            clip = row['clip']
            snapshot = self._full_snapshot(db, row)
            if clip['status'] == 'queued':
                if time.time() >= clip['deadline_at']:
                    clip.update(status='timed_out', error='production_workspace_preview_timed_out', stop_proven=True)
                    self._save(db, row)
                    return
                clip['status'] = 'running'
                self._save(db, row)
        try:
            scoped = production_git_preview_render.build_git_preview_snapshot(snapshot,
                frame_window=row['frame_window'], preview_release=clip['release'])
            require(scoped['sha256'] == clip['snapshot_sha256'], 'production_workspace_preview_source_changed', 409)
            result, raw = self.film.render_git_preview(scoped, owner=row['owner'], operation_id=row['id'],
                deadline_at=clip['deadline_at'], stopping=self.workspace.stopping)
        except ServiceError as error:
            if getattr(error, 'stop_proven', False):
                self._finish_clip(row, error=error.code)
            return
        if type(raw) is not bytes or len(raw) != result.get('bytes') or sha256(raw).hexdigest() != result.get('sha256'):
            self._finish_clip(row, error='production_workspace_preview_video_changed')
        else:
            self._finish_clip(row, result=result, raw=raw)

    def _finish_clip(self, row, *, result=None, raw=None, error=None):
        with self.store.transaction() as db:
            row = self._row(db, row['owner'], row['project_id'], row['id'])
            clip = row['clip']
            if clip['status'] != 'running':
                return
            if result is not None:
                db.execute('UPDATE production_git_preview_clips SET data=? WHERE id=?', (raw, row['id']))
                clip.update(status='completed', result=result, stop_proven=True)
            else:
                clip.update(status='failed', error=error, stop_proven=True)
            self._save(db, row)

    def _run_clips(self):
        while not self.workspace.stopping.is_set():
            try:
                self.tick_clip()
            except Exception:
                LOG.exception('Git preview reconciliation interrupted')
            self.workspace.stopping.wait(2)

    def start_worker(self):
        if self.worker is None and self.available and callable(getattr(self.film, 'render_git_preview', None)):
            self.worker = threading.Thread(target=self._run_clips, daemon=True, name='video-git-preview')
            self.worker.start()

    def join_worker(self):
        if self.worker is not None:
            self.worker.join(timeout=5)

    def video(self, owner, project_id, preview_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            row = self._row(db, owner, project_id, preview_id)
            if 'clip' in row:
                clip = row['clip']
                require(clip['status'] == 'completed', 'production_workspace_preview_not_ready', 409)
                media = db.execute('SELECT data FROM production_git_preview_clips WHERE id=?', (preview_id,)).fetchone()
                require(media is not None and media[0] is not None and sha256(media[0]).hexdigest() == clip['result']['sha256'],
                        'production_workspace_preview_video_changed', 409)
                return bytes(media[0])
        return self.film.video(owner, row['render_id'])
