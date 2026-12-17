"""Cross-library visual reference search and bounded use provenance."""
from copy import deepcopy
import json
import re
from uuid import uuid4

from agent_service.contracts import ServiceError, digest


SEARCH_SCHEMA = 'video.visual-reference-search.v1'
USE_SCHEMA = 'video.visual-reference-use.v1'
KINDS = frozenset({'picture', 'video', 'effect', 'wikiskill'})
DECISIONS = frozenset({'used', 'rejected', 'original'})
USE_SCOPES = frozenset({'learning'})
_SHA = re.compile(r'[0-9a-f]{64}')


def require(value, code='visual_reference_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _text(value, maximum, *, empty=False):
    require(type(value) is str and len(value) <= maximum and (empty or value.strip()),
        'visual_reference_text_invalid')
    return value


def _json(value, maximum, code='visual_reference_invalid'):
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
            separators=(',', ':')).encode('utf-8')
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ServiceError(code, 422) from None
    require(len(raw) <= maximum, code, 413)
    return deepcopy(value)


def _reference(value):
    require(type(value) is dict and set(value) == {'kind', 'source_id', 'version',
        'range', 'authorization', 'use_scope', 'adopted_experience'},
        'visual_reference_reference_invalid')
    require(value['kind'] in KINDS, 'visual_reference_kind_invalid')
    _text(value['source_id'], 200)
    if value['version'] is not None:
        _text(value['version'], 200)
    if value['range'] is not None:
        _json(value['range'], 4096, 'visual_reference_range_invalid')
    require(value['version'] is not None or value['range'] is not None,
        'visual_reference_version_or_range_required')
    _text(value['authorization'], 500)
    require(value['use_scope'] in USE_SCOPES, 'visual_reference_use_scope_not_admitted', 409)
    _text(value['adopted_experience'], 4000, empty=True)
    return deepcopy(value)


def validate_use_request(value):
    require(type(value) is dict and set(value) == {'problem', 'target', 'decision',
        'reference', 'reason'}, 'visual_reference_use_invalid')
    _text(value['problem'], 2000)
    if value['target'] is not None:
        require(type(value['target']) is dict, 'visual_reference_target_invalid')
        _json(value['target'], 4096, 'visual_reference_target_invalid')
    require(value['decision'] in DECISIONS, 'visual_reference_decision_invalid')
    _text(value['reason'], 4000)
    if value['decision'] == 'original':
        require(value['reference'] is None, 'visual_reference_original_has_source')
    else:
        require(value['reference'] is not None, 'visual_reference_source_required')
        _reference(value['reference'])
        if value['decision'] == 'used':
            require(value['reference']['adopted_experience'].strip(),
                'visual_reference_adopted_experience_required')
    return deepcopy(value)


def _candidate(kind, row, *, title_key='title', summary_keys=('summary',), url_key='url'):
    source_id = row.get('id', row.get('source_id'))
    require(type(source_id) is str and source_id, 'visual_reference_catalogue_invalid', 502)
    version = row.get('sha256') or row.get('version') or row.get('content_sha256')
    title = row.get(title_key) or row.get('title') or row.get('file_name') or source_id
    summary = next((row[key] for key in summary_keys if row.get(key)), '')
    return dict(kind=kind, source_id=source_id,
        version=version if type(version) is str else None,
        title=title if type(title) is str else str(title),
        summary=summary if type(summary) is str else '',
        range=None, authorization=None,
        url=row.get(url_key) if type(row.get(url_key)) is str else None)


class VisualReferenceSearch:
    def __init__(self, *, method_client=None, narrative_learning=None):
        self.method_client = method_client
        self.narrative_learning = narrative_learning

    @staticmethod
    def _error(error):
        return getattr(error, 'code', None) or getattr(error, 'status', None) or 'unavailable'

    def _call(self, source, kind, function, limit, normalize):
        try:
            rows = normalize(function())
        except Exception as error:  # transport and service failures are per source
            source[kind] = dict(available=True, error=self._error(error))
            return []
        result = [row for row in rows if isinstance(row, dict)][:limit]
        source[kind] = dict(available=True, count=len(result))
        return result

    def search(self, owner, query, *, limit=5):
        _text(query, 4000)
        require(type(limit) is int and 1 <= limit <= 20, 'visual_reference_limit_invalid')
        sources, candidates = {}, []
        client = self.method_client
        if client is None:
            for kind in ('picture', 'video', 'effect'):
                sources[kind] = dict(available=False, reason='method_lab_unavailable')
        else:
            def catalogue(view, key):
                def read():
                    method = getattr(client, 'picture_catalogue' if key == 'picture'
                        else 'video_catalogue', None)
                    require(callable(method), 'visual_reference_source_unavailable', 503)
                    result = method(owner, view=view, q=query, limit=limit)
                    return (result or {}).get('references', [])
                return read
            candidates.extend(self._call(sources, 'picture', catalogue('references', 'picture'),
                limit, lambda rows: [_candidate('picture', row, title_key='file_name')
                    for row in rows]))
            candidates.extend(self._call(sources, 'video', catalogue('references', 'video'),
                limit, lambda rows: [_candidate('video', row, title_key='file_name')
                    for row in rows]))
            def effects():
                method = getattr(client, 'published_catalog', None)
                require(callable(method), 'visual_reference_source_unavailable', 503)
                result = method(owner)
                terms = query.casefold().split()
                rows = []
                for row in (result or {}).get('methods', []):
                    searchable = ' '.join(str(row.get(key, '')) for key in
                        ('title', 'problem', 'applicability')).casefold()
                    if all(term in searchable for term in terms):
                        rows.append(row)
                return rows
            candidates.extend(self._call(sources, 'effect', effects, limit,
                lambda rows: [_candidate('effect', row, summary_keys=('problem', 'applicability'))
                    for row in rows]))
        animation_skills = (getattr(client, 'wikiskill_active', None)
            if client is not None else None)
        if callable(animation_skills):
            def skills():
                release = animation_skills(owner)
                terms = query.casefold().split()
                rows = []
                for package in (release or {}).get('packages', []):
                    searchable = ' '.join(str(package.get(key, '')) for key in
                        ('name', 'description', 'kind')).casefold()
                    if all(term in searchable for term in terms):
                        rows.append(dict(package, id=package.get('skill_id')))
                return rows
            candidates.extend(self._call(sources, 'wikiskill', skills, limit,
                lambda rows: [_candidate('wikiskill', row, title_key='name',
                    summary_keys=('description',)) for row in rows]))
        elif self.narrative_learning is not None:
            def skills():
                method = getattr(self.narrative_learning, 'search_skills', None)
                require(callable(method), 'visual_reference_source_unavailable', 503)
                return method(owner, 'storyboard', query, limit=limit)
            candidates.extend(self._call(sources, 'wikiskill', skills, limit,
                lambda rows: [_candidate('wikiskill', row, summary_keys=('goal', 'applicability'))
                    for row in rows]))
        else:
            sources['wikiskill'] = dict(available=False, reason='skill_library_unavailable')
        return dict(schema=SEARCH_SCHEMA, query=query, sources=sources, candidates=candidates)


class ProductionReferenceUseStore:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_visual_reference_uses (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, UNIQUE(owner, idempotency_key));
                CREATE INDEX IF NOT EXISTS production_reference_project
                    ON production_visual_reference_uses(project_id);''')

    @staticmethod
    def _public(document, *, identity=None, project_id=None):
        value = deepcopy(document)
        if identity is not None:
            value['id'] = identity
        if project_id is not None:
            value['project_id'] = project_id
        return value

    def create(self, owner, project_id, request, idem):
        checked = validate_use_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'visual_reference_idempotency_invalid')
        fingerprint = digest(dict(project_id=project_id, request=checked))
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_visual_reference_uses WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'visual_reference_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            identity = str(uuid4())
            document = dict(checked, schema=USE_SCHEMA, status='recorded',
                direct_code_use_authorized=False, direct_media_use_authorized=False)
            db.execute('INSERT INTO production_visual_reference_uses VALUES (?,?,?,?,?,?)',
                (identity, owner, project_id, idem, fingerprint,
                 json.dumps(document, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'))))
            return self._public(document, identity=identity, project_id=project_id)

    def get(self, owner, use_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document '
                'FROM production_visual_reference_uses WHERE id=? AND owner=?',
                (use_id, owner)).fetchone()
            require(row is not None, 'visual_reference_not_found', 404)
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])

    def list(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = db.execute('SELECT id, project_id, document '
                'FROM production_visual_reference_uses WHERE owner=? AND project_id=? '
                'ORDER BY rowid DESC', (owner, project_id))
            return [self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id']) for row in rows]
