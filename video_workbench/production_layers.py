"""Stable layer metadata for independent layer preview and revision."""
from copy import deepcopy
import json
import math
import re
from uuid import uuid4

from agent_service.contracts import ServiceError, digest


SCHEMA = 'video.production-layer.v1'
GRAPH_SCHEMA = 'video.production-layer-graph.v1'
REVISION_SCHEMA = 'video.production-layer-revision.v1'
SPLIT_SCHEMA = 'video.production-layer-split-scope.v1'
COMPOSITION_SCHEMA = 'video.production-layer-composition.v1'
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


def _dependents(manifest, layer_id):
    dependents = set()
    changed = True
    while changed:
        changed = False
        for entry in manifest:
            if entry['layer_id'] == layer_id or entry['layer_id'] in dependents:
                continue
            if any(dependency['kind'] == 'layer'
                    and dependency['id'] in ({layer_id} | dependents)
                    for dependency in entry['dependencies']):
                dependents.add(entry['layer_id'])
                changed = True
    return sorted(dependents)


def _base_manifest(rows):
    manifest = []
    for record_id, document in sorted(rows, key=lambda row: (
            row[1]['layer']['occlusion_order'], row[1]['layer']['layer_id'])):
        layer = document['layer']
        manifest.append(dict(layer_id=layer['layer_id'], record_id=record_id,
            visible=True, source='base', occlusion_order=layer['occlusion_order'],
            frame_range=deepcopy(layer['frame_range']),
            coordinate_system=deepcopy(layer['coordinate_system']),
            anchors=deepcopy(layer['anchors']), masks=deepcopy(layer['masks']),
            dependencies=deepcopy(layer['dependencies'])))
    return manifest


def _covered_frames(manifest, affected):
    ids = set(affected)
    ranges = sorted((row['frame_range']['start_frame'], row['frame_range']['end_frame'])
                    for row in manifest if row['layer_id'] in ids)
    count = right = 0
    for start, end in ranges:
        count += max(0, end - max(right, start))
        right = max(right, end)
    return count


def _split_scope(manifest, layer_id, shot_frame_count):
    entry = next((row for row in manifest if row['layer_id'] == layer_id), None)
    require(entry is not None, 'production_layer_not_found', 404)
    dependents = _dependents(manifest, layer_id)
    affected = [layer_id, *dependents]
    affected_frames = _covered_frames(manifest, affected)
    return dict(schema=SPLIT_SCHEMA, layer_id=layer_id,
        independent=not dependents, dependent_layer_ids=dependents,
        affected_layer_ids=affected, affected_frame_count=affected_frames,
        shot_frame_count=shot_frame_count,
        requires_whole_shot_redraw=bool(dependents),
        reason='layer_has_dependents' if dependents else None)


def _revision_request(value):
    require(type(value) is dict and 'shot' in value and 'kind' in value,
        'production_layer_revision_request_invalid')
    kind = value['kind']
    require(type(kind) is str and kind in {'hide', 'replace', 'rollback'},
        'production_layer_revision_kind_invalid')
    fields = {'shot', 'kind'}
    if kind in {'hide', 'replace'}:
        fields |= {'target_layer_id'}
        layer_id = value.get('target_layer_id')
        require(type(layer_id) is str and _LAYER_ID.fullmatch(layer_id),
            'production_layer_id_invalid')
    if kind == 'replace':
        fields.add('replacement_layer_record_id')
        _text(value.get('replacement_layer_record_id'))
    if kind == 'rollback':
        fields.add('rollback_revision_id')
        revision_id = value.get('rollback_revision_id')
        require(revision_id is None or (type(revision_id) is str and revision_id),
            'production_layer_revision_id_invalid')
    require(set(value) == fields, 'production_layer_revision_request_invalid')
    return dict(shot=_shot(value['shot']), kind=kind,
        target_layer_id=value.get('target_layer_id'),
        replacement_layer_record_id=value.get('replacement_layer_record_id'),
        rollback_revision_id=value.get('rollback_revision_id'))


def _manifest_diff(current, target):
    current_map = {row['layer_id']: row for row in current}
    target_map = {row['layer_id']: row for row in target}
    return sorted(layer_id for layer_id in set(current_map) | set(target_map)
        if current_map.get(layer_id) != target_map.get(layer_id))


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
                    ON production_layers(project_id);
                CREATE TABLE IF NOT EXISTS production_layer_revisions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, UNIQUE(owner, idempotency_key));''')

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
            require(not any(_scope(record) == scope for _, _, record in
                self._revision_rows(db, owner, project_id)), 'production_layer_base_locked', 409)
            same = [document for _, _, document in self._documents(db, owner, project_id)
                if _scope(document) == scope]
            require(len(same) < 256, 'production_layer_scope_limit', 409)
            require(all(row['shot']['input_sha256'] == checked['shot']['input_sha256']
                for row in same), 'production_layer_input_changed', 409)
            require(all(row['shot_frame_count'] == checked['shot_frame_count']
                for row in same), 'production_layer_frame_count_changed', 409)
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

    @staticmethod
    def _graph_documents(documents, scope):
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
        return dict(schema=GRAPH_SCHEMA, scope=scope, layers=layers,
            layer_edges=edges, resource_dependencies=resources,
            missing_layer_dependencies=missing)

    def graph(self, owner, project_id, run_id, scene_id, shot_id, version_id):
        require(all(type(value) is str and value for value in
            (run_id, scene_id, shot_id, version_id)), 'production_layer_scope_invalid')
        scope = (run_id, scene_id, shot_id, version_id)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = self._scope_rows(db, owner, project_id, scope)
            revisions = self._revision_rows(db, owner, project_id)
            current = next(((identity, doc) for identity, _, doc in reversed(revisions)
                if _scope(doc) == scope), None)
            manifest = current[1]['manifest'] if current else _base_manifest(rows)
            graph = self._graph_documents([dict(layer=row) for row in manifest if row['visible']],
                dict(run_id=run_id, scene_id=scene_id, shot_id=shot_id, version_id=version_id))
            if current:
                graph.update(revision_id=current[0], hidden_layer_ids=[row['layer_id']
                    for row in manifest if not row['visible']], requires_recheck=True)
                for layer, row in zip(graph['layers'], (row for row in manifest if row['visible'])):
                    layer['record_id'] = row['record_id']
            return graph

    def scene_graphs(self, owner, project_id, run_id, scene_id, version_id):
        require(all(type(value) is str and value for value in
            (run_id, scene_id, version_id)), 'production_layer_scope_invalid')
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            ids = {doc['shot']['shot_id'] for _, _, doc in self._documents(db, owner, project_id)
                if doc['shot']['run_id'] == run_id and doc['shot']['scene_id'] == scene_id
                and doc['shot']['version_id'] == version_id}
        return [self.graph(owner, project_id, run_id, scene_id, key, version_id)
                for key in sorted(ids)]

    def _scope_rows(self, db, owner, project_id, scope):
        return [(identity, document) for identity, _, document in
            self._documents(db, owner, project_id) if _scope(document) == scope]

    @staticmethod
    def _revision_rows(db, owner, project_id):
        return [(row['id'], row['project_id'], json.loads(row['document']))
            for row in db.execute('SELECT id, project_id, document '
                'FROM production_layer_revisions WHERE owner=? AND project_id=? ORDER BY rowid',
                (owner, project_id))]

    def revisions(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            return [self._public(document, identity=identity, project_id=row_project)
                for identity, row_project, document in
                self._revision_rows(db, owner, project_id)]

    def revision(self, owner, revision_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document '
                'FROM production_layer_revisions WHERE id=? AND owner=?',
                (revision_id, owner)).fetchone()
            require(row is not None, 'production_layer_revision_not_found', 404)
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])

    def split_scope(self, owner, project_id, shot, layer_id):
        shot = _shot(shot)
        require(type(layer_id) is str and _LAYER_ID.fullmatch(layer_id),
            'production_layer_id_invalid')
        scope = (shot['run_id'], shot['scene_id'], shot['shot_id'], shot['version_id'])
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = self._scope_rows(db, owner, project_id, scope)
            require(rows, 'production_layer_scope_missing', 404)
            require(all(document['shot']['input_sha256'] == shot['input_sha256']
                for _, document in rows), 'production_layer_input_changed', 409)
            revisions = self._revision_rows(db, owner, project_id)
            current = next(((identity, document) for identity, _, document in reversed(revisions)
                if _scope(document) == scope), None)
            manifest = (deepcopy(current[1]['manifest']) if current is not None
                else _base_manifest(rows))
            frame_count = rows[0][1]['shot_frame_count']
        return _split_scope(manifest, layer_id, frame_count)

    def apply(self, owner, project_id, request, idem):
        checked = _revision_request(request)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_layer_idempotency_invalid')
        fingerprint = digest(dict(project_id=project_id, request=checked))
        shot = checked['shot']
        scope = (shot['run_id'], shot['scene_id'], shot['shot_id'], shot['version_id'])
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_layer_revisions WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_layer_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            rows = self._scope_rows(db, owner, project_id, scope)
            require(rows, 'production_layer_scope_missing', 404)
            require(all(document['shot']['input_sha256'] == shot['input_sha256']
                for _, document in rows), 'production_layer_input_changed', 409)
            frame_count = rows[0][1]['shot_frame_count']
            revisions = self._revision_rows(db, owner, project_id)
            current = next(((identity, document) for identity, _, document in reversed(revisions)
                if _scope(document) == scope), None)
            current_manifest = (deepcopy(current[1]['manifest']) if current is not None
                else _base_manifest(rows))
            document = dict(schema=REVISION_SCHEMA, shot=shot, kind=checked['kind'],
                parent_revision_id=current[0] if current is not None else None,
                shot_frame_count=frame_count)
            kind = checked['kind']
            if kind == 'hide':
                target = checked['target_layer_id']
                require(any(row['layer_id'] == target for row in current_manifest),
                    'production_layer_not_found', 404)
                dependents = _dependents(current_manifest, target)
                affected = [target, *dependents]
                manifest = deepcopy(current_manifest)
                for entry in manifest:
                    if entry['layer_id'] in set(affected):
                        entry['visible'] = False
                document.update(target_layer_id=target, manifest=manifest,
                    affected_layer_ids=affected, requires_recheck=bool(dependents),
                    split_scope=_split_scope(manifest, target, frame_count))
            elif kind == 'replace':
                target = checked['target_layer_id']
                require(any(row['layer_id'] == target for row in current_manifest),
                    'production_layer_not_found', 404)
                replacement_id = checked['replacement_layer_record_id']
                replacement_row = db.execute('SELECT id, project_id, document '
                    'FROM production_layers WHERE id=? AND owner=?',
                    (replacement_id, owner)).fetchone()
                require(replacement_row is not None and replacement_row['project_id'] == project_id,
                    'production_layer_not_found', 404)
                replacement = json.loads(replacement_row['document'])
                require(replacement['layer']['layer_id'] == target,
                    'production_layer_replacement_id_mismatch', 409)
                require(replacement['layer']['frame_range']['end_frame'] <= frame_count,
                    'production_layer_replacement_range_invalid', 409)
                dependents = _dependents(current_manifest, target)
                affected = [target, *dependents]
                manifest = deepcopy(current_manifest)
                entry = next(row for row in manifest if row['layer_id'] == target)
                entry.update(record_id=replacement_row['id'], source='replacement',
                    frame_range=deepcopy(replacement['layer']['frame_range']),
                    coordinate_system=deepcopy(replacement['layer']['coordinate_system']),
                    anchors=deepcopy(replacement['layer']['anchors']),
                    masks=deepcopy(replacement['layer']['masks']),
                    dependencies=deepcopy(replacement['layer']['dependencies']))
                adjacency = {item['layer_id']: {dep['id'] for dep in item['dependencies']
                    if dep['kind'] == 'layer'} for item in manifest}
                require(not _cycle(adjacency), 'production_layer_dependency_cycle', 409)
                document.update(target_layer_id=target,
                    replacement_layer_record_id=replacement_id, manifest=manifest,
                    affected_layer_ids=affected, requires_recheck=bool(dependents),
                    split_scope=_split_scope(manifest, target, frame_count))
            else:
                rollback_id = checked['rollback_revision_id']
                if rollback_id is None:
                    manifest = _base_manifest(rows)
                else:
                    previous = next((document for identity, _, document in revisions
                        if identity == rollback_id and _scope(document) == scope), None)
                    require(previous is not None, 'production_layer_revision_not_found', 404)
                    manifest = deepcopy(previous['manifest'])
                affected = set(_manifest_diff(current_manifest, manifest))
                for key in list(affected):
                    affected.update(_dependents(current_manifest, key))
                    affected.update(_dependents(manifest, key))
                affected = sorted(affected)
                document.update(rollback_revision_id=rollback_id, manifest=manifest,
                    affected_layer_ids=affected, requires_recheck=bool(affected))
            document['sha256'] = digest(document)
            identity = str(uuid4())
            db.execute('INSERT INTO production_layer_revisions VALUES (?,?,?,?,?,?)',
                (identity, owner, project_id, idem, fingerprint,
                 json.dumps(document, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'))))
            return self._public(document, identity=identity, project_id=project_id)

    def composition(self, owner, project_id, shot):
        shot = _shot(shot)
        scope = (shot['run_id'], shot['scene_id'], shot['shot_id'], shot['version_id'])
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = self._scope_rows(db, owner, project_id, scope)
            require(rows, 'production_layer_scope_missing', 404)
            require(all(document['shot']['input_sha256'] == shot['input_sha256']
                for _, document in rows), 'production_layer_input_changed', 409)
            revisions = self._revision_rows(db, owner, project_id)
            current = next(((identity, document) for identity, _, document in reversed(revisions)
                if _scope(document) == scope), None)
            manifest = (deepcopy(current[1]['manifest']) if current is not None
                else _base_manifest(rows))
            frame_count = rows[0][1]['shot_frame_count']
        latest = current[1] if current is not None else None
        redraw = None
        if latest is not None:
            affected_ids = list(latest.get('affected_layer_ids') or ())
            split = latest.get('split_scope') or {}
            visible = {row['layer_id']: row for row in manifest if row['visible']}
            affected_visible = [visible[layer_id] for layer_id in affected_ids
                if layer_id in visible]
            affected_frames = sum(row['frame_range']['end_frame']
                - row['frame_range']['start_frame'] for row in affected_visible)
            independent = split.get('independent', len(affected_ids) <= 1)
            redraw = dict(affected_layer_ids=affected_ids,
                affected_frame_count=_covered_frames(manifest, affected_ids),
                shot_frame_count=frame_count, independent=independent,
                estimated_layer_frame_renders=affected_frames,
                full_shot_redraw=not independent)
        return dict(schema=COMPOSITION_SCHEMA, shot=shot,
            revision_id=current[0] if current is not None else None,
            revision_kind=latest.get('kind') if latest is not None else None,
            requires_recheck=bool(latest.get('requires_recheck'))
                if latest is not None else False,
            shot_frame_count=frame_count, layers=manifest, redraw=redraw)


    def preview_frame(self, owner, project_id, request):
        # Render only digest-bound project PNGs. No arbitrary paths or URLs.
        import hashlib
        import subprocess
        import tempfile
        from pathlib import Path

        require(type(request) is dict and {'shot', 'frame', 'revision_id'} <= set(request)
                <= {'shot', 'frame', 'revision_id', 'layer_id'}, 'production_layer_preview_invalid')
        current = self.composition(owner, project_id, request['shot'])
        require(current['revision_id'] == request['revision_id'], 'production_layer_revision_changed', 409)
        frame = request['frame']
        require(type(frame) is int and 0 <= frame < current['shot_frame_count'],
                'production_layer_frame_invalid')
        solo = request.get('layer_id')
        rows = [r for r in current['layers'] if r['visible'] and
                (solo is None or r['layer_id'] == solo) and
                r['frame_range']['start_frame'] <= frame < r['frame_range']['end_frame']]
        require(rows and len(rows) <= 16, 'production_layer_frame_unavailable', 409)
        rows.sort(key=lambda r: r['occlusion_order'])
        canvas = rows[0]['coordinate_system']
        width, height = (canvas['viewport'][k] for k in ('width', 'height'))
        require(canvas['name'] == 'screen' and width * height <= 4096 * 2160,
                'production_layer_preview_viewport_invalid')
        images = []
        with self.store.transaction() as db:
            for row in rows:
                assets = [d['id'] for d in row['dependencies'] if d['kind'] == 'resource']
                require(len(assets) == 1 and row['coordinate_system'] == canvas and not row['masks'],
                        'production_layer_preview_adapter_required', 409)
                key = assets[0]
                saved = db.execute('SELECT data FROM production_animatic_assets WHERE owner=? '
                    'AND project_id=? AND sha256=? AND mime_type=?',
                    (owner, project_id, key, 'image/png')).fetchone()
                require(saved and hashlib.sha256(saved[0]).hexdigest() == key,
                        'production_layer_asset_unavailable', 409)
                raw = bytes(saved[0])
                require(int.from_bytes(raw[16:20], 'big') == width and
                        int.from_bytes(raw[20:24], 'big') == height,
                        'production_layer_preview_size_invalid')
                images.append(raw)
        with tempfile.TemporaryDirectory() as folder:
            cmd = ['ffmpeg', '-nostdin', '-v', 'error', '-filter_complex_threads', '1']
            filters = []
            previous = '[0:v]'
            for index, raw in enumerate(images):
                path = Path(folder) / f'{index}.png'
                path.write_bytes(raw)
                cmd.extend(['-threads', '1', '-f', 'image2pipe', '-c:v', 'png', '-i', str(path)])
                if index:
                    filters.append(f'{previous}[{index}:v]overlay=format=rgb[v{index}]')
                    previous = f'[v{index}]'
            if filters:
                cmd.extend(['-filter_complex', ';'.join(filters), '-map', previous])
            cmd.extend(['-frames:v', '1', '-pix_fmt', 'rgba', '-f', 'image2pipe', '-c:v', 'png', '-'])
            try:
                result = subprocess.run(cmd, timeout=15, capture_output=True)
            except (OSError, subprocess.TimeoutExpired):
                raise ServiceError('production_layer_renderer_unavailable', 503) from None
            require(not result.returncode and result.stdout.startswith(b'\x89PNG'),
                    'production_layer_preview_failed', 409)
            return result.stdout
