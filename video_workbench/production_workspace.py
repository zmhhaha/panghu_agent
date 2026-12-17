"""Asynchronously record authorized formal-video inputs and versions in Git."""

import json
import io
import logging
import os
import threading
import time
import zipfile
from hashlib import sha256
from pathlib import Path

from agent_service.contracts import ServiceError, canonical_bytes
from .hyperframes_film_snapshot import decode_film_execution_snapshot
from .production_workspace_git import WorkspaceGit, worktree_path


REPOSITORY = 'https://github.com/zmhhaha/video-production-workspace'
LOG = logging.getLogger(__name__)


def _production_git():
    ssh_key = os.environ.get('VIDEO_PRODUCTION_WORKSPACE_SSH_KEY_FILE')
    known_hosts = os.environ.get('VIDEO_PRODUCTION_WORKSPACE_KNOWN_HOSTS_FILE')
    if not ssh_key and not known_hosts:
        return None
    if not ssh_key or not known_hosts or not Path(ssh_key).is_file() or not Path(known_hosts).is_file():
        raise ValueError('Configure the formal video Git SSH key and host key together')
    return WorkspaceGit('git@github.com:zmhhaha/video-production-workspace.git',
                        ssh_key=ssh_key, known_hosts=known_hosts)


def _archive_files(snapshot):
    return decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'],
        image=snapshot['image'], runtime_fingerprint=snapshot['runtime_fingerprint'],
        trusted_host_sha256=snapshot['trusted_host_sha256'])


def _plan(run):
    frozen = run['frozen']
    plan = dict(title=frozen['title'], script=frozen['script'], style=frozen.get('style', ''),
                adopted_plan=frozen.get('joint_plan'), scenes=frozen['scenes'],
                joint_plan_version_id=run['joint_plan_version_id'], input_sha256=run['binding_sha256'])
    if 'art_lock' in run:
        plan['art_lock'] = run['art_lock']
        plan['art_lock_sha256'] = run['art_lock_sha256']
    return plan


class ProductionWorkspace:
    @classmethod
    def configured(cls, store, sequences, film, scene_space):
        git = _production_git()
        return cls(store, sequences, film, scene_space, git) if git else None

    def __init__(self, store, sequences, film, scene_space, git):
        self.store, self.sequences, self.film, self.scene_space = store, sequences, film, scene_space
        self.git = git
        self.stopping = threading.Event()
        self.thread = None
        with store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS production_workspace_publications (
                project_id TEXT NOT NULL, owner TEXT NOT NULL, kind TEXT NOT NULL, version_id TEXT NOT NULL,
                run_id TEXT NOT NULL, document TEXT NOT NULL, commit_sha TEXT, error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(project_id, kind, version_id))''')
            db.execute('''CREATE INDEX IF NOT EXISTS production_workspace_ready
                ON production_workspace_publications(commit_sha,retry_at)''')
            db.execute('''CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY, value TEXT NOT NULL)''')
            db.execute('''INSERT OR IGNORE INTO metadata(key, value) VALUES('production_workspace_source_cursor', ?)''',
                       (str(sequences.workspace_source_position()),))
        from .production_git_previews import ProductionGitPreviews
        self.git_previews = ProductionGitPreviews(self)

    def admit(self, db, run):
        self._enqueue(db, run['owner'], run['project_id'], 'runs', run['id'], run['id'], _plan(run))

    @staticmethod
    def _enqueue(db, owner, project_id, kind, version_id, run_id, document):
        path = worktree_path(f'projects/{project_id}/{kind}/{version_id}')
        if len(path.split('/')) != 4:
            raise ServiceError('production_workspace_path_invalid', 422)
        db.execute('''INSERT OR IGNORE INTO production_workspace_publications
            (project_id,owner,kind,version_id,run_id,document) VALUES(?,?,?,?,?,?)''',
            (project_id, owner, kind, version_id, run_id, canonical_bytes(document).decode()))

    def _collect_versions(self):
        with self.store.transaction() as db:
            position = int(db.execute('SELECT value FROM metadata WHERE key=?',
                                      ('production_workspace_source_cursor',)).fetchone()[0])
        sources = self.sequences.workspace_sources_after(position)
        if not sources:
            return
        with self.store.transaction() as db:
            for row in sources:
                enrolled = db.execute('''SELECT 1 FROM production_workspace_publications
                    WHERE project_id=? AND owner=? AND kind='runs' LIMIT 1''',
                    (row['project_id'], row['owner'])).fetchone()
                if enrolled:
                    source = row['source']
                    self._enqueue(db, row['owner'], row['project_id'], 'versions', source['version_id'],
                        source['run_id'], dict(source=source, sequence_id=row['sequence_id']))
            db.execute('UPDATE metadata SET value=? WHERE key=?',
                       (str(sources[-1]['position']), 'production_workspace_source_cursor'))

    def _version_files(self, row, document, *, full=False):
        owner, project_id, run_id = row['owner'], row['project_id'], row['run_id']
        with self.store.transaction() as db:
            saved = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
                (run_id, owner, project_id)).fetchone()
        if saved is None:
            raise ServiceError('production_workspace_source_missing', 409)
        run = json.loads(saved[0])
        source = document['source']
        if run['renderer_mode'] == 'scene-space':
            return self.scene_space.workspace_files(run, source, full=full)
        operation = self.film.operation('render', source['version_id'], owner)
        if (operation['status'] != 'completed' or operation.get('stop_proven') is not True
                or operation['project_id'] != project_id or operation['request']['production_run_id'] != run_id
                or operation['result']['sha256'] != source['sha256']):
            raise ServiceError('production_workspace_source_changed', 409)
        snapshot = self.film.render_snapshot(operation['id'])
        files = _archive_files(snapshot)
        inputs = dict(snapshot_sha256=snapshot['sha256'], runtime=snapshot['runtime_fingerprint'],
                      image=snapshot['image'], release_hosts=snapshot['trusted_host_sha256'],
                      plan=_plan(run), render_id=operation['id'])
        if operation.get('git_edit') is not None:
            inputs['git_edit'] = operation['git_edit']
        return self._project_files(files, inputs, full=full)

    @staticmethod
    def _project_files(files, inputs, *, full=False):
        manifest = {
            name: dict(sha256=sha256(raw).hexdigest(), bytes=len(raw))
            for name, raw in sorted(files.items())
        }
        tracked = {name: raw for name, raw in files.items()
                   if name == 'project/manifest.json' or name.startswith('project/modules/')}
        inputs = dict(inputs, files=manifest, stored_in_service=sorted(set(files) - set(tracked)))
        return (files if full else tracked), inputs

    @staticmethod
    def _manifest(row, document, inputs):
        manifest = dict(schema='video.production-workspace.v1', project_id=row['project_id'],
                        run_id=row['run_id'], version_id=row['version_id'], kind=row['kind'], inputs=inputs)
        if row['kind'] == 'versions':
            manifest.update(document)
        return canonical_bytes(manifest) + b'\n'

    def _publish(self, row):
        path = f"projects/{row['project_id']}/{row['kind']}/{row['version_id']}"
        document = json.loads(row['document'])
        files, inputs = self._version_files(row, document) if row['kind'] == 'versions' else ({}, document)
        return self.git.publish(path, dict(files, **{'workspace.json': self._manifest(row, document, inputs)}))

    def tick(self):
        self.git_previews.tick()
        self._collect_versions()
        with self.store.transaction() as db:
            row = db.execute('''SELECT * FROM production_workspace_publications
                WHERE commit_sha IS NULL AND retry_at<=? ORDER BY retry_at,rowid LIMIT 1''',
                (time.time(),)).fetchone()
        if row is None:
            return
        try:
            commit, error = self._publish(row), None
        except (ServiceError, OSError) as problem:
            commit = None
            error = problem.code if isinstance(problem, ServiceError) else 'production_workspace_source_unavailable'
        delay = min(300, 2 ** min(row['attempts'] + 1, 9)) if error else 0
        with self.store.transaction() as db:
            db.execute('''UPDATE production_workspace_publications
                SET commit_sha=?, error=?, attempts=attempts+1, retry_at=?
                WHERE project_id=? AND kind=? AND version_id=? AND commit_sha IS NULL''',
                (commit, error, time.time() + delay, row['project_id'], row['kind'], row['version_id']))
            if commit and self.store.catalog:
                self.store.catalog.published(db, row)

    def status(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = db.execute('''SELECT kind, version_id, run_id, commit_sha, error
                FROM production_workspace_publications WHERE project_id=? AND owner=? ORDER BY rowid''',
                (project_id, owner))
            records = [dict(row) for row in rows]
        for row in records:
            row['path'] = f"projects/{project_id}/{row['kind']}/{row['version_id']}"
        return dict(repository=REPOSITORY, project_id=project_id, versions=records)

    def restore(self, owner, project_id, version_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            row = db.execute('''SELECT * FROM production_workspace_publications
                WHERE owner=? AND project_id=? AND kind='versions' AND version_id=? AND commit_sha IS NOT NULL''',
                (owner, project_id, version_id)).fetchone()
        if row is None:
            raise ServiceError('production_workspace_version_not_found', 404)
        document = json.loads(row['document'])
        originals, inputs = self._version_files(row, document, full=True)
        path = f'projects/{project_id}/versions/{version_id}'
        tracked = self.git.read_files(row['commit_sha'], path)
        manifest = self._manifest(row, document, inputs)
        expected = {name: raw for name, raw in originals.items() if name not in inputs['stored_in_service']}
        if tracked != dict(expected, **{'workspace.json': manifest}):
            raise ServiceError('production_workspace_source_changed', 409)
        output = io.BytesIO()
        with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for name, raw in sorted(dict(originals, **tracked).items()):
                archive.writestr(name, raw)
        return output.getvalue()

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True, name='video-production-workspace')
            self.thread.start()
        self.git_previews.start_worker()

    def _run(self):
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception:
                LOG.error('Formal-video Git publication interrupted; durable state retained')
            self.stopping.wait(2)

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.git_previews.join_worker()
