"""Immutable multi-agent task envelopes and dependency graphs."""
from copy import deepcopy
import json
import re
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from .art_library import SERIES
from .production_layers import (_LAYER_ID, _anchors, _coordinate_system, _cycle)


SCHEMA = 'video.production-task.v1'
GRAPH_SCHEMA = 'video.production-task-graph.v1'
ROLES = frozenset({'performance', 'scene_props', 'effects', 'text', 'composition'})
PROJECTIONS = frozenset({'flat', 'orthographic', 'perspective'})
_TASK_ID = re.compile(r'[A-Za-z][A-Za-z0-9_.:-]{0,127}\Z')
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_COLOR = re.compile(r'#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?\Z')


def require(value, code='production_task_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _text(value, maximum=200):
    require(type(value) is str and 0 < len(value) <= maximum)
    return value


def _checksum(value):
    require(type(value) is str and _SHA.fullmatch(value))
    return value


def _camera(value):
    require(type(value) is dict and {'mode', 'projection', 'description'} <= set(value)
        <= {'mode', 'projection', 'description', 'sha256'})
    require(value['mode'] in {'static', 'animated'}
        and value['projection'] in PROJECTIONS)
    _text(value['description'], 2000)
    checksum = value.get('sha256')
    if checksum is not None:
        _checksum(checksum)
    return dict(mode=value['mode'], projection=value['projection'],
        description=value['description'], sha256=checksum)


def _palette(value):
    require(type(value) is list and len(value) <= 64
        and all(type(row) is str and _COLOR.fullmatch(row) for row in value)
        and len(set(value)) == len(value))
    return list(value)


def _occlusion(value):
    require(type(value) is list and len(value) <= 64)
    seen, adjacency, result = set(), {}, []
    for rule in value:
        require(type(rule) is dict and set(rule) == {'front', 'behind'}
            and type(rule['front']) is str and _LAYER_ID.fullmatch(rule['front'])
            and type(rule['behind']) is str and _LAYER_ID.fullmatch(rule['behind'])
            and rule['front'] != rule['behind'])
        key = (rule['front'], rule['behind'])
        require(key not in seen, 'production_task_occlusion_duplicate')
        seen.add(key)
        adjacency.setdefault(rule['front'], set()).add(rule['behind'])
        result.append(deepcopy(rule))
    require(not _cycle(adjacency), 'production_task_occlusion_cycle')
    return result


def _writable_files(value):
    require(type(value) is list and len(value) <= 64)
    result = []
    for path in value:
        require(type(path) is str and 0 < len(path) <= 300
            and not path.startswith('/') and '\\' not in path and ':' not in path
            and '\x00' not in path
            and path == '/'.join(part for part in path.split('/')
                if part not in {'', '.', '..'}))
        result.append(path)
    require(len(set(result)) == len(result), 'production_task_writable_files_duplicate')
    return result


def _dependencies(value, task_id):
    require(type(value) is list and len(value) <= 64)
    result = []
    for dependency in value:
        require(type(dependency) is str and _TASK_ID.fullmatch(dependency))
        require(dependency != task_id, 'production_task_dependency_cycle')
        result.append(dependency)
    require(len(set(result)) == len(result), 'production_task_dependency_duplicate')
    return result


def _budget(value):
    require(type(value) is dict and set(value) == {'max_attempts', 'max_model_calls',
        'max_wall_seconds', 'max_cost_micros'})
    for key, minimum, maximum in (
            ('max_attempts', 1, 10), ('max_model_calls', 0, 10000),
            ('max_wall_seconds', 0, 86400), ('max_cost_micros', 0, 10 ** 12)):
        require(type(value[key]) is int and minimum <= value[key] <= maximum)
    require(any(value[key] > 0 for key in
        ('max_model_calls', 'max_wall_seconds', 'max_cost_micros')),
        'production_task_budget_empty')
    return deepcopy(value)


def _art_lock(value):
    if value is None:
        return None
    require(type(value) is dict and set(value) == {'series_id', 'manifest_sha256'})
    require(type(value['series_id']) is str and SERIES.fullmatch(value['series_id']))
    _checksum(value['manifest_sha256'])
    return deepcopy(value)


def validate_request(value):
    require(type(value) is dict and set(value) == {
        'task_id', 'run_id', 'scene_id', 'shot_id', 'role', 'input_sha256',
        'output_sha256', 'timeline_sha256', 'art_lock', 'coordinate_system',
        'camera', 'anchors', 'palette', 'occlusion_rules', 'writable_files',
        'dependencies', 'budget'})
    task_id = value['task_id']
    require(type(task_id) is str and _TASK_ID.fullmatch(task_id))
    _text(value['run_id'])
    _text(value['scene_id'])
    if value['shot_id'] is not None:
        _text(value['shot_id'])
    require(value['role'] in ROLES)
    _checksum(value['input_sha256'])
    if value['output_sha256'] is not None:
        _checksum(value['output_sha256'])
    _checksum(value['timeline_sha256'])
    return dict(task_id=task_id, run_id=value['run_id'], scene_id=value['scene_id'],
        shot_id=value['shot_id'], role=value['role'], input_sha256=value['input_sha256'],
        output_sha256=value['output_sha256'], timeline_sha256=value['timeline_sha256'],
        art_lock=_art_lock(value['art_lock']),
        coordinate_system=_coordinate_system(value['coordinate_system']),
        camera=_camera(value['camera']), anchors=_anchors(value['anchors']),
        palette=_palette(value['palette']), occlusion_rules=_occlusion(value['occlusion_rules']),
        writable_files=_writable_files(value['writable_files']),
        dependencies=_dependencies(value['dependencies'], task_id),
        budget=_budget(value['budget']))


def _topological(tasks):
    dependencies = {row['task_id']: set(row['dependencies']) for row in tasks}
    dependents = {node: set() for node in dependencies}
    for node, rows in dependencies.items():
        for dependency in rows:
            dependents.setdefault(dependency, set()).add(node)
    require(not _cycle(dependencies), 'production_task_dependency_cycle', 409)
    ready = sorted(node for node, rows in dependencies.items() if not rows)
    order = []
    while ready:
        node = ready.pop(0)
        order.append(node)
        for child in sorted(dependents.get(node, ())):
            dependencies[child].discard(node)
            if not dependencies[child]:
                ready.append(child)
        ready.sort()
    require(len(order) == len(dependencies), 'production_task_dependency_cycle', 409)
    return order


class ProductionTaskStore:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_tasks (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    run_id TEXT NOT NULL, task_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE(owner, project_id, run_id, task_id),
                    UNIQUE(owner, idempotency_key));
                CREATE INDEX IF NOT EXISTS production_tasks_project
                    ON production_tasks(project_id);''')

    @staticmethod
    def _public(document, *, identity=None, project_id=None):
        result = dict(document)
        if identity is not None:
            result['id'] = identity
        if project_id is not None:
            result['project_id'] = project_id
        return result

    @staticmethod
    def _rows(db, owner, project_id, run_id=None):
        query = ('SELECT id, run_id, document FROM production_tasks '
            'WHERE owner=? AND project_id=?')
        args = [owner, project_id]
        if run_id is not None:
            query += ' AND run_id=?'
            args.append(run_id)
        query += ' ORDER BY rowid'
        return [(row['id'], row['run_id'], json.loads(row['document']))
            for row in db.execute(query, args)]

    def create(self, owner, project_id, request, idem):
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_task_idempotency_invalid')
        checked = validate_request(request)
        document = dict(schema=SCHEMA, **checked)
        document['art_lock_sha256'] = (document['art_lock']['manifest_sha256']
            if document['art_lock'] is not None else None)
        document['sha256'] = digest(document)
        fingerprint = digest(dict(project_id=project_id, request=checked))
        task_id = checked['task_id']
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            previous = db.execute('SELECT id, request_sha256, document '
                'FROM production_tasks WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if previous:
                require(previous['request_sha256'] == fingerprint,
                    'production_task_idempotency_conflict', 409)
                return self._public(json.loads(previous['document']),
                    identity=previous['id'], project_id=project_id)
            existing = db.execute('SELECT id, document FROM production_tasks '
                'WHERE owner=? AND project_id=? AND run_id=? AND task_id=?',
                (owner, project_id, checked['run_id'], task_id)).fetchone()
            if existing:
                stored = json.loads(existing['document'])
                require(stored.get('sha256') == document['sha256'],
                    'production_task_changed', 409)
                return self._public(stored, identity=existing['id'], project_id=project_id)
            rows = self._rows(db, owner, project_id, checked['run_id'])
            known = {document['task_id'] for _, _, document in rows}
            for dependency in checked['dependencies']:
                require(dependency in known, 'production_task_dependency_missing', 409)
            adjacency = {row['task_id']: set(row['dependencies'])
                for _, _, row in rows}
            adjacency[task_id] = set(checked['dependencies'])
            require(not _cycle(adjacency), 'production_task_dependency_cycle', 409)
            identity = str(uuid4())
            db.execute('INSERT INTO production_tasks VALUES (?,?,?,?,?,?,?,?)',
                (identity, owner, project_id, checked['run_id'], task_id, idem,
                 fingerprint, json.dumps(document, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'))))
            return self._public(document, identity=identity, project_id=project_id)

    def get(self, owner, record_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document FROM production_tasks '
                'WHERE id=? AND owner=?', (record_id, owner)).fetchone()
            require(row is not None, 'production_task_not_found', 404)
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])

    def list(self, owner, project_id, run_id=None):
        if run_id is not None:
            _text(run_id)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            return [self._public(document, identity=identity, project_id=project_id)
                for identity, _, document in self._rows(db, owner, project_id, run_id)]

    def plan_split(self, owner, project_id, request):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
        from .production_task_split import build_split_plan
        return build_split_plan(request)

    def graph(self, owner, project_id, run_id):
        _text(run_id)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = self._rows(db, owner, project_id, run_id)
        tasks = [dict(record_id=identity, task_id=document['task_id'],
            role=document['role'], scene_id=document['scene_id'],
            shot_id=document['shot_id'], dependencies=deepcopy(document['dependencies']),
            writable_files=deepcopy(document['writable_files']),
            sha256=document['sha256']) for identity, _, document in rows]
        order = _topological([dict(task_id=row['task_id'],
            dependencies=row['dependencies']) for row in tasks])
        owners = {}
        for row in tasks:
            for path in row['writable_files']:
                owners.setdefault(path, []).append(row['task_id'])
        conflicts = [dict(path=path, task_ids=sorted(identities))
            for path, identities in sorted(owners.items()) if len(identities) > 1]
        edges = [dict(task=row['task_id'], depends_on=dependency)
            for row in tasks for dependency in row['dependencies']]
        return dict(schema=GRAPH_SCHEMA, run_id=run_id, tasks=tasks, edges=edges,
            topological_order=order, file_conflicts=conflicts)
