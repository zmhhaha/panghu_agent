"""Stable layer metadata for independent layer preview and revision."""
from copy import deepcopy
import json
import math
import re
from uuid import uuid4

from agent_service.contracts import ServiceError, digest


SCHEMA = 'video.production-layer.v1'
GRAPH_SCHEMA = 'video.production-layer-graph.v1'
COORDINATES = frozenset({'screen', 'world'})
SPACES = frozenset({'screen', 'world'})
DEPENDENCY_KINDS = frozenset({'layer', 'resource'})
_LAYER_ID = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,63}')


def require(value, code='production_layer_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _text(value, maximum=200):
    require(type(value) is str and 0 < len(value) <= maximum,
        'production_layer_text_invalid')
    return value


def _sha(value):
    require(type(value) is str and re.fullmatch('[0-9a-f]{64}', value),
        'production_layer_digest_invalid')
    return value


def _number(value):
    require(type(value) in (int, float) and not isinstance(value, bool)
        and math.isfinite(value), 'production_layer_number_invalid')
    return value


def _frame_range(value, bound):
    require(type(value) is dict and set(value) == {'start_frame', 'end_frame', 'clock'},
        'production_layer_frame_range_invalid')
    start, end = value['start_frame'], value['end_frame']
    require(value['clock'] == 'shot' and type(start) is int and type(end) is int
        and 0 <= start < end <= bound, 'production_layer_frame_range_invalid')
    return deepcopy(value)


def _viewport(value):
    require(type(value) is dict and set(value) == {'width', 'height'}
        and all(type(value[key]) is int and 0 < value[key] <= 16384
            for key in ('width', 'height')), 'production_layer_viewport_invalid')
    return deepcopy(value)


def _coordinate_system(value):
    require(type(value) is dict and set(value) == {'name', 'viewport'}
        and value['name'] in COORDINATES, 'production_layer_coordinate_invalid')
    _viewport(value['viewport'])
    return deepcopy(value)


def _anchors(value):
    require(type(value) is list and len(value) <= 32, 'production_layer_anchors_invalid')
    seen, result = set(), []
    for anchor in value:
        require(type(anchor) is dict and set(anchor) == {'id', 'space', 'point'}
            and type(anchor['id']) is str and _LAYER_ID.fullmatch(anchor['id'])
            and anchor['id'] not in seen and anchor['space'] in SPACES
            and type(anchor['point']) is list and len(anchor['point']) in (2, 3),
            'production_layer_anchor_invalid')
        seen.add(anchor['id'])
        for point in anchor['point']:
            _number(point)
        result.append(deepcopy(anchor))
    return result


def _masks(value):
    require(type(value) is list and len(value) <= 16
        and all(type(row) is str and 0 < len(row) <= 200 for row in value)
        and len(set(value)) == len(value), 'production_layer_masks_invalid')
    return list(value)


def _dependencies(value, layer_id):
    require(type(value) is list and len(value) <= 32,
        'production_layer_dependencies_invalid')
    seen, result = set(), []
    for dependency in value:
        require(type(dependency) is dict and set(dependency) == {'kind', 'id'}
            and dependency['kind'] in DEPENDENCY_KINDS
            and type(dependency['id']) is str and 0 < len(dependency['id']) <= 200,
            'production_layer_dependency_invalid')
        key = (dependency['kind'], dependency['id'])
        require(key not in seen, 'production_layer_dependency_duplicate')
        require(not (dependency['kind'] == 'layer' and dependency['id'] == layer_id),
            'production_layer_dependency_cycle')
        seen.add(key)
        result.append(deepcopy(dependency))
    return result


def _shot(value):
    require(type(value) is dict and set(value) == {'run_id', 'scene_id', 'shot_id',
        'version_id', 'input_sha256'}, 'production_layer_shot_invalid')
    for key in ('run_id', 'scene_id', 'shot_id', 'version_id'):
        _text(value[key])
    _sha(value['input_sha256'])
    return deepcopy(value)


def _layer(value, bound):
    require(type(value) is dict and set(value) == {'layer_id', 'frame_range',
        'coordinate_system', 'anchors', 'occlusion_order', 'masks', 'dependencies'},
        'production_layer_definition_invalid')
    layer_id = value['layer_id']
    require(type(layer_id) is str and _LAYER_ID.fullmatch(layer_id),
        'production_layer_id_invalid')
    require(type(value['occlusion_order']) is int and value['occlusion_order'] >= 0,
        'production_layer_order_invalid')
    return dict(layer_id=layer_id, frame_range=_frame_range(value['frame_range'], bound),
        coordinate_system=_coordinate_system(value['coordinate_system']),
        anchors=_anchors(value['anchors']), occlusion_order=value['occlusion_order'],
        masks=_masks(value['masks']),
        dependencies=_dependencies(value['dependencies'], layer_id))


def validate_request(value):
    require(type(value) is dict and set(value) == {'shot', 'layer', 'shot_frame_count'},
        'production_layer_request_invalid')
    count = value['shot_frame_count']
    require(type(count) is int and 1 <= count <= 24 * 600,
        'production_layer_frame_count_invalid')
    return dict(shot=_shot(value['shot']), layer=_layer(value['layer'], count),
        shot_frame_count=count)


def _scope(document):
    shot = document['shot']
    return (shot['run_id'], shot['scene_id'], shot['shot_id'], shot['version_id'])


def _cycle(adjacency):
    visiting, visited = set(), set()
    def visit(node):
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for target in adjacency.get(node, ()):
            if visit(target):
                return True
        visiting.remove(node)
        visited.add(node)
        return False
    return any(visit(node) for node in adjacency)


class ProductionLayerStore:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_layers (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, UNIQUE(owner, idempotency_key));
                CREATE INDEX IF NOT EXISTS production_layer_project
                    ON production_layers(project_id);''')

    @staticmethod
    def _public(document, *, identity=None, project_id=None):
        value = deepcopy(document)
        if identity is not None:
            value['id'] = identity
        if project_id is not None:
            value['project_id'] = project_id
        return value

    @staticmethod
    def _documents(db, owner, project_id):
        return [(row['id'], row['project_id'], json.loads(row['document']))
            for row in db.execute('SELECT id, project_id, document '
                'FROM production_layers WHERE owner=? AND project_id=? ORDER BY rowid',
                (owner, project_id))]

    def create(self, owner, project_id, request, idem):
        checked = validate_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_layer_idempotency_invalid')
        fingerprint = digest(dict(project_id=project_id, request=checked))
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_layers WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_layer_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            scope = _scope(checked)
            same = [document for _, _, document in self._documents(db, owner, project_id)
                if _scope(document) == scope]
            require(len(same) < 256, 'production_layer_scope_limit', 409)
            layer = checked['layer']
            require(all(row['layer']['layer_id'] != layer['layer_id'] for row in same),
                'production_layer_id_duplicate', 409)
            require(all(row['layer']['occlusion_order'] != layer['occlusion_order']
                for row in same), 'production_layer_order_duplicate', 409)
            adjacency = {}
            for row in same:
                layer_id = row['layer']['layer_id']
                adjacency.setdefault(layer_id, set())
                for dependency in row['layer']['dependencies']:
                    if dependency['kind'] == 'layer':
                        adjacency[layer_id].add(dependency['id'])
                        adjacency.setdefault(dependency['id'], set())
            adjacency.setdefault(layer['layer_id'], set())
            for dependency in layer['dependencies']:
                if dependency['kind'] == 'layer':
                    adjacency[layer['layer_id']].add(dependency['id'])
                    adjacency.setdefault(dependency['id'], set())
            require(not _cycle(adjacency), 'production_layer_dependency_cycle', 409)
            identity = str(uuid4())
            document = dict(checked, schema=SCHEMA, status='recorded')
            db.execute('INSERT INTO production_layers VALUES (?,?,?,?,?,?)',
                (identity, owner, project_id, idem, fingerprint,
                 json.dumps(document, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'))))
            return self._public(document, identity=identity, project_id=project_id)

    def get(self, owner, layer_record_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document '
                'FROM production_layers WHERE id=? AND owner=?',
                (layer_record_id, owner)).fetchone()
            require(row is not None, 'production_layer_not_found', 404)
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])

    def list(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            return [self._public(document, identity=identity, project_id=row_project)
                for identity, row_project, document in self._documents(db, owner, project_id)]

    def graph(self, owner, project_id, run_id, scene_id, shot_id, version_id):
        require(all(type(value) is str and value for value in
            (run_id, scene_id, shot_id, version_id)), 'production_layer_scope_invalid')
        scope = (run_id, scene_id, shot_id, version_id)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            documents = [document for _, _, document in self._documents(db, owner, project_id)
                if _scope(document) == scope]
        layers = []
        edges, resources, missing = [], [], []
        layer_ids = {document['layer']['layer_id'] for document in documents}
        for document in documents:
            layer = document['layer']
            layers.append(dict(layer_id=layer['layer_id'],
                frame_range=deepcopy(layer['frame_range']),
                coordinate_system=deepcopy(layer['coordinate_system']),
                anchors=deepcopy(layer['anchors']), occlusion_order=layer['occlusion_order'],
                masks=deepcopy(layer['masks']), dependencies=deepcopy(layer['dependencies'])))
            for dependency in layer['dependencies']:
                if dependency['kind'] == 'resource':
                    resources.append(dict(layer=layer['layer_id'], resource=dependency['id']))
                elif dependency['id'] in layer_ids:
                    edges.append(dict(layer=layer['layer_id'], dependency=dependency['id']))
                else:
                    missing.append(dict(layer=layer['layer_id'],
                        dependency=dependency['id']))
        return dict(schema=GRAPH_SCHEMA, scope=dict(run_id=run_id, scene_id=scene_id,
            shot_id=shot_id, version_id=version_id), layers=layers, layer_edges=edges,
            resource_dependencies=resources, missing_layer_dependencies=missing)
