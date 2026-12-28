"""A single private Git catalog. Entries describe navigation, never production authority."""
import json
import logging
import re
import threading
import time

from agent_service.contracts import ServiceError
from .project_catalog_git import read_catalog, sync_catalog
from .production_workspace import REPOSITORY


SCHEMA = 'video.project-catalog.v1'
LOG = logging.getLogger(__name__)


def encode(doc):
    return (json.dumps(doc, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()


def decode(key, raw):
    doc = json.loads(raw)
    if (not isinstance(doc, dict) or doc.get('schema') != SCHEMA or doc.get('id') != key
            or not isinstance(doc.get('title'), str) or not 1 <= len(doc['title']) <= 300
            or doc.get('visibility') not in ('active', 'archived', 'hidden')
            or any(type(doc.get(k)) not in (float, int) or not 0 <= doc[k] < 253402300800
                   for k in ('created_at', 'updated_at'))
            or type(doc.get('version_count', 0)) is not int or not 0 <= doc.get('version_count', 0) <= 1000000
            or doc.get('latest_version') is not None and (not isinstance(doc['latest_version'], str)
                or not re.fullmatch('[a-zA-Z0-9_.-]{1,180}', doc['latest_version']))
            or doc.get('cover_data') is not None and (len(doc['cover_data']) > 150000 or not
                re.fullmatch('data:image/(?:png|jpeg);base64,[a-zA-Z0-9+/]+=*', doc['cover_data']))):
        raise ValueError('invalid project catalog entry')
    encode(doc)
    return doc


def _stage(project, latest, planning):
    if not project.get('workflow_brief_confirmed'):
        return '需求确认'
    if project.get('workflow_needs_plan') or not project.get('joint_plan'):
        if planning and planning[0] in ('confirmed', 'skipped'):
            return '画面策划'
        if planning and planning[0] and planning[0] != 'writing':
            return '配音与对齐'
        return '文稿策划'
    if latest:
        state, phase, checkpoint = latest
        if state in ('completed', 'failed', 'cancelled'):
            return {'completed': '制作完成', 'failed': '制作失败', 'cancelled': '已取消'}[state]
        if state != 'stale':
            key = checkpoint or phase or ''
            if 'preview' in key:
                return '重点预演'
            if key in ('draft', 'review', 'completed', 'scene_space_rendering'):
                return '草稿渲染与审阅'
            return '镜头制作'
    return '镜头制作'


class ProjectCatalog:
    def __init__(self, store, git, owner):
        if not owner or '$(' in owner:
            raise ValueError('project_catalog_owner_missing')
        self.store, self.git, self.owner = store, git, owner
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.head = None
        self.history = None
        self.status = 'pending'
        with store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS project_catalog (
                owner TEXT NOT NULL, project_id TEXT NOT NULL, revision INTEGER NOT NULL,
                document TEXT, base TEXT, pending INTEGER NOT NULL, PRIMARY KEY(owner, project_id))''')
        store.catalog = self

    def _entry(self, db, key):
        return db.execute('SELECT * FROM project_catalog WHERE owner=? AND project_id=?',
                          (self.owner, key)).fetchone()

    def _edit(self, db, key, doc):
        db.execute('''INSERT INTO project_catalog VALUES(?, ?, 1, ?, NULL, 1)
            ON CONFLICT(owner,project_id) DO UPDATE SET revision=revision+1,
            document=excluded.document, pending=1''', (self.owner, key, encode(doc).decode()))
        self.wake.set()

    def created(self, db, owner, project):
        if owner == self.owner:
            self._edit(db, project['id'], dict(schema=SCHEMA, id=project['id'], title=project['title'],
                visibility='active', created_at=project['updated_at'], updated_at=project['updated_at'],
                version_count=0, latest_version=None))

    def change(self, db, owner, key, **patch):
        if owner != self.owner:
            return
        row = self._entry(db, key)
        if row and row['document']:
            self._edit(db, key, dict(json.loads(row['document']), **patch, updated_at=time.time()))
        elif patch.get('visibility') == 'active':
            raise ServiceError('project_catalog_entry_missing', 409)

    def published(self, db, row):
        if row['kind'] != 'versions' or row['owner'] != self.owner:
            return
        versions = db.execute("""SELECT version_id FROM production_workspace_publications
            WHERE project_id=? AND owner=? AND kind='versions' AND commit_sha IS NOT NULL ORDER BY rowid""",
            (row['project_id'], self.owner)).fetchall()
        self.change(db, self.owner, row['project_id'], version_count=len(versions), latest_version=versions[-1][0])

    def archive(self, owner, key, revision, archived):
        with self.store.transaction() as db:
            row = self._entry(db, key)
            if not row or not row['document'] or owner != self.owner:
                raise ServiceError('not_found', 404)
            life = self.store._lifecycle(db, key)
            if (life and life['deleted_at'] is not None or json.loads(row['document'])['visibility'] == 'hidden'
                    or db.execute('SELECT 1 FROM projects WHERE id=? AND owner<>?', (key, owner)).fetchone()):
                raise ServiceError('not_found', 404)
            if row['revision'] != revision:
                raise ServiceError('revision_conflict', 409)
            if archived:
                self.store._project_delete_busy(db, key, allow_paused_production=True)
            self.change(db, owner, key, visibility='archived' if archived else 'active')
            return dict(id=key, archived=archived, catalog_revision=revision+1)

    def history_entry(self, owner, key):
        if owner != self.owner:
            raise ServiceError('not_found', 404)
        with self.store.transaction() as db:
            row = self._entry(db, key)
            doc = json.loads(row['document']) if row and row['document'] else None
            if (not doc or doc['visibility'] == 'hidden'
                    or db.execute('SELECT 1 FROM projects WHERE id=?', (key,)).fetchone()):
                raise ServiceError('not_found', 404)
        record = self.history.projects.get(key) if self.history else None
        return dict(id=key, title=doc['title'], **(record or dict(stage='暂无制作记录', runs=[], script='', style='')))

    def listing(self, owner, *, deleted=False, archived=False):
        if owner != self.owner:
            raise ServiceError('not_found', 404)
        result = []
        with self.store.transaction() as db:
            rows = db.execute('''SELECT c.*, p.document AS local, l.deleted_at
                FROM project_catalog c LEFT JOIN projects p ON c.project_id=p.id
                LEFT JOIN project_lifecycle l ON c.project_id=l.project_id
                WHERE c.owner=? AND (p.owner IS NULL OR p.owner=?)''', (owner, owner)).fetchall()
            pending = any(r['pending'] for r in rows)
            for row in rows:
                key = row['project_id']
                doc = json.loads(row['document'] or '{}')
                if (row['deleted_at'] is not None) != deleted:
                    continue
                if not deleted and (not doc or doc['visibility'] == 'hidden'
                                    or (doc['visibility'] == 'archived') != archived):
                    continue
                if row['local']:
                    project = json.loads(row['local'])
                    summary = self.store._project_summary(db, project)
                    latest = db.execute("""SELECT json_extract(document,'$.status'),
                        json_extract(document,'$.phase'), json_extract(document,'$.workflow_checkpoint')
                        FROM production_runs WHERE project_id=? AND owner=? ORDER BY rowid DESC LIMIT 1""",
                        (key, owner)).fetchone()
                    planning = db.execute("""SELECT json_extract(document,'$.staged.recording_first.status')
                        FROM joint_plan_operations WHERE project_id=? AND owner=?
                        ORDER BY coalesce(json_extract(document,'$.retry_started_at'),
                                          json_extract(document,'$.created_at')) DESC, rowid DESC LIMIT 1""",
                        (key, owner)).fetchone()
                    summary.update(stage=_stage(project, latest, planning))
                else:
                    record = self.history.projects.get(key) if self.history else None
                    summary = dict(id=key, revision=row['revision'], scene_count=0, production_mode='motion',
                                   deleted_at=None, stage=record['stage'] if record else '暂无制作记录',
                                   updated_at=doc['updated_at'])
                summary.update(title=doc.get('title', summary.get('title')), catalog_only=not row['local'],
                    archived=archived, catalog_revision=row['revision'], catalog_pending=bool(row['pending']),
                    version_count=doc.get('version_count', 0), latest_version=doc.get('latest_version'),
                    cover_data=doc.get('cover_data'), repository_url=f'{REPOSITORY}/tree/main/projects/{key}')
                summary['updated_at'] = max(summary['updated_at'], doc.get('updated_at', 0))
                result.append(summary)
        status = 'pending' if pending and self.status == 'synced' else self.status
        return dict(projects=sorted(result, key=lambda item: item['deleted_at'] or item['updated_at'], reverse=True),
                    catalog_enabled=True, catalog_status=status)

    def sync(self):
        # Never hold SQLite locks during remote I/O. A local edit may race the push.
        with self.store.transaction() as db:
            rows = {r['project_id']: r for r in db.execute('SELECT * FROM project_catalog WHERE owner=?',
                                                           (self.owner,))}
        dirty = {k: row for k, row in rows.items() if row['pending']}
        conflicts = set()

        def decide(files):
            remote = {k: decode(k, raw) for k, raw in files.items()}
            updates = {}
            for key, row in dirty.items():
                current = remote.get(key)
                base = json.loads(row['base']) if row['base'] else None
                local = json.loads(row['document'])
                if current == base:
                    merged = local
                elif not current or not base:
                    if current != local:
                        conflicts.add(key)
                    continue
                else:
                    # Git controls navigation; simultaneous edits must not undo a remote removal.
                    merged = current.copy()
                    for field in ('visibility', 'version_count', 'latest_version'):
                        if local.get(field) != base.get(field):
                            if current.get(field) in (base.get(field), local.get(field)):
                                merged[field] = local[field]
                            else:
                                conflicts.add(key)
                    if merged != current:
                        merged['updated_at'] = max(local['updated_at'], current['updated_at'])
                if merged != current:
                    updates[key] = encode(merged)
            return updates

        if dirty:
            head, files = sync_catalog(self.git, decide)
        else:
            head, files = read_catalog(self.git, known_head=self.head)
        if files is not None:
            entries = {key: encode(decode(key, raw)).decode() for key, raw in files.items()}
            with self.store.transaction() as db:
                for key in set(rows) | set(entries):
                    row, text = rows.get(key), entries.get(key)
                    if row is None:
                        db.execute('INSERT OR IGNORE INTO project_catalog VALUES(?,?,1,?,?,0)',
                                   (self.owner, key, text, text))
                    elif row['pending'] or row['document'] != text:
                        # Only a successful push may advance an edit made during network I/O.
                        if not row['pending'] or key in conflicts:
                            db.execute('''UPDATE project_catalog SET base=?, document=?, pending=0,
                                revision=revision+CASE WHEN document IS NOT ? THEN 1 ELSE 0 END
                                WHERE owner=? AND project_id=? AND revision=?''',
                                (text, text, text, self.owner, key, row['revision']))
                            continue
                        db.execute('''UPDATE project_catalog SET base=?,
                            document=CASE WHEN revision=? THEN ? ELSE document END,
                            pending=CASE WHEN revision=? THEN 0 ELSE pending END,
                            revision=revision+CASE WHEN revision=? AND document IS NOT ? THEN 1 ELSE 0 END
                            WHERE owner=? AND project_id=?''',
                            (text, row['revision'], text, row['revision'], row['revision'], text, self.owner, key))
            self.head = head
        self.status = 'conflict' if conflicts else 'synced'

    def _run(self):
        while not self.stop_event.is_set():
            self.wake.clear()
            try:
                self.sync()
            except Exception as exc:
                self.status = 'conflict' if isinstance(exc, ValueError) or getattr(exc, 'status', 0) == 409 else 'offline'
                LOG.warning('Project catalog unavailable: %s', getattr(exc, 'code', type(exc).__name__))
            self.wake.wait(60 if self.status == 'synced' else 30)

    def start(self):
        self.thread = threading.Thread(target=self._run, name='video-project-catalog', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=2)
