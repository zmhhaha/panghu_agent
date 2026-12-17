"""Unified prefab identity, provenance, cache keys and placement compositions."""
from copy import deepcopy
import json
import math
import re
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from .resource_plan import (NODE_FIELDS, content_definition, identifier, labels,
    mapping, text, validate_output)


SCHEMA = 'video.production-prefab.v1'
COMPOSITION_SCHEMA = 'video.production-prefab-composition.v1'
RECORD_SCHEMA = 'video.production-prefab-record.v1'
CACHE_PLAN_SCHEMA = 'video.production-prefab-cache-plan.v1'
IDENTITY_SOURCES = frozenset({'authored', 'generated', 'imported', 'reused'})
REBUILD_CONDITIONS = frozenset({'source_changed', 'producer_changed',
    'inputs_changed', 'dependencies_changed', 'timeline_changed',
    'art_lock_changed', 'manual_request'})
QUALITY_STATES = frozenset({'pending', 'verified', 'rejected'})
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_IDEM = re.compile(r'[A-Za-z0-9_.:-]{8,128}\Z')


def require(value, code='production_prefab_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _checksum(value):
    require(type(value) is str and _SHA.fullmatch(value),
        'production_prefab_checksum_invalid')
    return value


def _idempotency(value):
    require(type(value) is str and _IDEM.fullmatch(value),
        'production_prefab_idempotency_invalid')
    return value


def _definition(value):
    require(type(value) is dict and set(value) == NODE_FIELDS,
        'production_prefab_definition_invalid')
    row = {key: deepcopy(value[key]) for key in NODE_FIELDS}
    for key in ('id', 'kind', 'producer'):
        identifier(row[key])
    text(row['objective'])
    row['dependencies'] = labels(row['dependencies'])
    require(row['id'] not in row['dependencies'],
        'production_prefab_definition_invalid')
    row['required_capabilities'] = labels(row['required_capabilities'])
    row['key_effects'] = labels(row['key_effects'])
    for key in ('inputs', 'local_timing', 'placement'):
        row[key] = mapping(row[key])
    return row


def _dependencies(value, definition):
    require(type(value) is dict
        and set(value) == set(definition['dependencies']),
        'production_prefab_dependencies_invalid')
    result = {}
    for key, checksum in value.items():
        require(type(key) is str and key in definition['dependencies'])
        result[key] = _checksum(checksum)
    return result


def _rebuild_conditions(value):
    require(type(value) is list and len(value) <= 32
        and all(type(row) is str and row in REBUILD_CONDITIONS for row in value)
        and len(set(value)) == len(value),
        'production_prefab_rebuild_conditions_invalid')
    return list(value)


def _quality(value):
    require(type(value) is dict and set(value) == {'status', 'notes'}
        and value['status'] in QUALITY_STATES
        and type(value['notes']) is str and len(value['notes']) <= 4000
        and not any(ord(char) < 32 and char not in '\r\n\t'
            or 0xD800 <= ord(char) <= 0xDFFF for char in value['notes']),
        'production_prefab_quality_invalid')
    return deepcopy(value)


def _cost(value):
    require(type(value) is dict
        and set(value) == {'wall_seconds', 'cost_micros'}
        and type(value['wall_seconds']) in (int, float)
        and math.isfinite(value['wall_seconds']) and value['wall_seconds'] >= 0
        and type(value['cost_micros']) is int
        and 0 <= value['cost_micros'] <= 10 ** 15,
        'production_prefab_cost_invalid')
    return dict(wall_seconds=float(value['wall_seconds']),
        cost_micros=value['cost_micros'])


def validate_request(value):
    require(type(value) is dict and set(value) == {
        'definition', 'output', 'dependencies', 'identity_source', 'source_sha256',
        'rebuild_conditions', 'built_at', 'composition_quality', 'cost'})
    definition = _definition(value['definition'])
    dependencies = _dependencies(value['dependencies'], definition)
    require(value['identity_source'] in IDENTITY_SOURCES,
        'production_prefab_identity_source_invalid')
    source_sha256 = value['source_sha256']
    if source_sha256 is not None:
        _checksum(source_sha256)
    require(type(value['built_at']) in (int, float)
        and math.isfinite(value['built_at']) and value['built_at'] > 0,
        'production_prefab_built_at_invalid')
    return dict(definition=definition,
        output=validate_output(value['output'], definition),
        dependencies=dependencies,
        identity_source=value['identity_source'],
        source_sha256=source_sha256,
        rebuild_conditions=_rebuild_conditions(value['rebuild_conditions']),
        built_at=float(value['built_at']),
        composition_quality=_quality(value['composition_quality']),
        cost=_cost(value['cost']))


def prefab_cache_key(definition, dependencies, identity_source, source_sha256):
    return digest(dict(definition=content_definition(definition),
        dependencies=deepcopy(dependencies), identity_source=identity_source,
        source_sha256=source_sha256))


def _compose_request(value):
    require(type(value) is dict and set(value) == {'placement'},
        'production_prefab_composition_request_invalid')
    return dict(placement=mapping(value['placement']))


class ProductionPrefabStore:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_prefabs (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    cache_key TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE(owner, project_id, cache_key),
                    UNIQUE(owner, idempotency_key));
                CREATE TABLE IF NOT EXISTS production_prefab_compositions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    prefab_id TEXT NOT NULL, placement_sha256 TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL,
                    UNIQUE(owner, project_id, prefab_id, placement_sha256),
                    UNIQUE(owner, idempotency_key));''')

    @staticmethod
    def _public(document, *, identity=None, project_id=None):
        result = dict(document)
        if identity is not None:
            result['id'] = identity
        if project_id is not None:
            result['project_id'] = project_id
        return result

    @staticmethod
    def _prefab_document(checked, cache_key):
        definition = checked['definition']
        document = dict(schema=SCHEMA, cache_key=cache_key,
            node_id=definition['id'], kind=definition['kind'],
            producer=definition['producer'],
            content_definition=content_definition(definition),
            output=deepcopy(checked['output']),
            dependencies=deepcopy(checked['dependencies']),
            identity_source=checked['identity_source'],
            source_sha256=checked['source_sha256'],
            rebuild_conditions=list(checked['rebuild_conditions']),
            built_at=checked['built_at'],
            composition_quality=deepcopy(checked['composition_quality']),
            cost=deepcopy(checked['cost']))
        document['sha256'] = digest(document)
        return document

    @staticmethod
    def _composition_document(prefab_id, cache_key, placement):
        placement_sha = digest(placement)
        document = dict(schema=COMPOSITION_SCHEMA, prefab_id=prefab_id,
            cache_key=cache_key, placement=deepcopy(placement),
            placement_sha256=placement_sha, created_at=time.time())
        document['sha256'] = digest(document)
        return document

    @staticmethod
    def _insert_composition(db, owner, project_id, prefab_id, placement_sha,
                            placement, cache_key, idempotency_key, request_sha):
        identity = str(uuid4())
        document = ProductionPrefabStore._composition_document(
            prefab_id, cache_key, placement)
        db.execute('INSERT INTO production_prefab_compositions VALUES (?,?,?,?,?,?,?,?)',
            (identity, owner, project_id, prefab_id, placement_sha, idempotency_key,
             request_sha, json.dumps(document, ensure_ascii=False, sort_keys=True,
                 separators=(',', ':'))))
        return identity, document

    def record(self, owner, project_id, request, idem):
        idem = _idempotency(idem)
        checked = validate_request(request)
        fingerprint = digest(dict(project_id=project_id, request=checked))
        cache_key = prefab_cache_key(checked['definition'], checked['dependencies'],
            checked['identity_source'], checked['source_sha256'])
        placement = deepcopy(checked['definition']['placement'])
        placement_sha = digest(placement)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_prefabs WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_prefab_idempotency_conflict', 409)
                prefab_id = existing['id']
                prefab = json.loads(existing['document'])
            else:
                existing = db.execute('SELECT id, document FROM production_prefabs '
                    'WHERE owner=? AND project_id=? AND cache_key=?',
                    (owner, project_id, cache_key)).fetchone()
                if existing:
                    prefab_id = existing['id']
                    prefab = json.loads(existing['document'])
                    candidate = self._prefab_document(checked, cache_key)
                    require(all(prefab.get(key) == candidate.get(key) for key in (
                        'content_definition', 'output', 'dependencies',
                        'identity_source', 'source_sha256', 'rebuild_conditions',
                        'built_at', 'composition_quality', 'cost')),
                        'production_prefab_changed', 409)
                else:
                    prefab_id = str(uuid4())
                    prefab = self._prefab_document(checked, cache_key)
                    db.execute('INSERT INTO production_prefabs VALUES (?,?,?,?,?,?,?)',
                        (prefab_id, owner, project_id, cache_key, idem, fingerprint,
                         json.dumps(prefab, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'))))
            composition = db.execute('SELECT id, document '
                'FROM production_prefab_compositions WHERE owner=? AND project_id=? '
                'AND prefab_id=? AND placement_sha256=?',
                (owner, project_id, prefab_id, placement_sha)).fetchone()
            if composition:
                composition_id = composition['id']
                composition_document = json.loads(composition['document'])
            else:
                composition_id, composition_document = self._insert_composition(
                    db, owner, project_id, prefab_id, placement_sha, placement,
                    cache_key, 'prefab:' + prefab_id + ':' + placement_sha,
                    digest(dict(prefab_id=prefab_id, placement=placement,
                        initial=True)))
            return dict(schema=RECORD_SCHEMA,
                prefab=self._public(prefab, identity=prefab_id, project_id=project_id),
                composition=self._public(composition_document,
                    identity=composition_id, project_id=project_id))

    def get(self, owner, prefab_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document FROM production_prefabs '
                'WHERE id=? AND owner=?', (prefab_id, owner)).fetchone()
            require(row is not None, 'production_prefab_not_found', 404)
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])

    def list(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            return [self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id']) for row in db.execute(
                    'SELECT id, project_id, document FROM production_prefabs '
                    'WHERE owner=? AND project_id=? ORDER BY rowid',
                    (owner, project_id))]

    def find(self, owner, project_id, cache_key):
        cache_key = _checksum(cache_key)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            row = db.execute('SELECT id, project_id, document FROM production_prefabs '
                'WHERE owner=? AND project_id=? AND cache_key=?',
                (owner, project_id, cache_key)).fetchone()
            if row is None:
                return None
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])

    def compose(self, owner, project_id, prefab_id, request, idem):
        idem = _idempotency(idem)
        checked = _compose_request(request)
        fingerprint = digest(dict(project_id=project_id, prefab_id=prefab_id,
            request=checked))
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_prefab_compositions WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_prefab_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            prefab = db.execute('SELECT id, project_id, document '
                'FROM production_prefabs WHERE id=? AND owner=?',
                (prefab_id, owner)).fetchone()
            require(prefab is not None and prefab['project_id'] == project_id,
                'production_prefab_not_found', 404)
            prefab_document = json.loads(prefab['document'])
            placement = checked['placement']
            placement_sha = digest(placement)
            existing = db.execute('SELECT id, document '
                'FROM production_prefab_compositions WHERE owner=? AND project_id=? '
                'AND prefab_id=? AND placement_sha256=?',
                (owner, project_id, prefab_id, placement_sha)).fetchone()
            if existing:
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            identity, document = self._insert_composition(db, owner, project_id,
                prefab_id, placement_sha, placement, prefab_document['cache_key'],
                idem, fingerprint)
            return self._public(document, identity=identity, project_id=project_id)

    def compositions(self, owner, project_id, prefab_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            row = db.execute('SELECT id FROM production_prefabs '
                'WHERE id=? AND owner=? AND project_id=?',
                (prefab_id, owner, project_id)).fetchone()
            require(row is not None, 'production_prefab_not_found', 404)
            return [self._public(json.loads(row['document']), identity=row['id'],
                project_id=project_id) for row in db.execute(
                    'SELECT id, document FROM production_prefab_compositions '
                    'WHERE owner=? AND project_id=? AND prefab_id=? ORDER BY rowid',
                    (owner, project_id, prefab_id))]
