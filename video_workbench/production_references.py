"""Immutable cross-shot reference records and their dependency graph."""
from copy import deepcopy
import json
import re
from uuid import uuid4

from agent_service.contracts import ServiceError, digest


SCHEMA = 'video.production-reference.v1'
GRAPH_SCHEMA = 'video.production-reference-graph.v1'
IMPACT_SCHEMA = 'video.production-reference-impact.v1'
FOLLOW_UP_SCHEMA = 'video.production-reference-follow-up.v1'
CHANGE_SCHEMA = 'video.production-reference-change.v1'
MODES = frozenset({'frame_replay', 'action_replay', 'object_reentry'})
APPROVAL_STATUSES = frozenset({'approved', 'draft', 'continued', 'unselected'})
SOURCE_IDENTITY_FIELDS = ('project_id', 'run_id', 'version_id', 'segment_id', 'shot_id')
_SHA = re.compile(r'[0-9a-f]{64}')


def require(value, code='production_reference_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _text(value, maximum=200):
    require(type(value) is str and 0 < len(value) <= maximum,
        'production_reference_text_invalid')
    return value


def _sha(value):
    require(type(value) is str and _SHA.fullmatch(value),
        'production_reference_digest_invalid')
    return value


def _frame_range(value, bound):
    require(type(value) is dict and set(value) == {'start_frame', 'end_frame', 'clock'},
        'production_reference_range_invalid')
    start, end = value['start_frame'], value['end_frame']
    require(value['clock'] == 'shot' and type(start) is int and type(end) is int
        and 0 <= start < end <= bound, 'production_reference_range_invalid')
    return deepcopy(value)


def _mode_data(mode, value):
    require(type(value) is dict, 'production_reference_mode_data_invalid')
    if mode == 'frame_replay':
        require(set(value) == {'clip_sha256', 'crop'}, 'production_reference_mode_data_invalid')
        _sha(value['clip_sha256'])
        crop = value['crop']
        if crop is not None:
            require(type(crop) is dict and set(crop) == {'x', 'y', 'width', 'height'}
                and all(type(crop[key]) is int and crop[key] >= 0 for key in ('x', 'y'))
                and type(crop['width']) is int and type(crop['height']) is int
                and crop['width'] > 0 and crop['height'] > 0,
                'production_reference_crop_invalid')
    elif mode == 'action_replay':
        require(set(value) == {'parameters_sha256', 'seed', 'anchors'},
            'production_reference_mode_data_invalid')
        _sha(value['parameters_sha256'])
        seed = value['seed']
        require(type(seed) is int or (type(seed) is str and 0 < len(seed) <= 200),
            'production_reference_seed_invalid')
        anchors = value['anchors']
        require(type(anchors) is list and 1 <= len(anchors) <= 64
            and all(type(row) is str and 0 < len(row) <= 200 for row in anchors),
            'production_reference_anchors_invalid')
    elif mode == 'object_reentry':
        require(set(value) == {'object_id', 'art_pack_sha256', 'state_sha256',
            'allowed_changes'}, 'production_reference_mode_data_invalid')
        _text(value['object_id'])
        _sha(value['art_pack_sha256'])
        _sha(value['state_sha256'])
        changes = value['allowed_changes']
        require(type(changes) is list and len(changes) <= 64
            and all(type(row) is str and 0 < len(row) <= 200 for row in changes),
            'production_reference_allowed_changes_invalid')
    else:
        raise ServiceError('production_reference_mode_invalid', 422)
    return deepcopy(value)


def _approval(value):
    require(type(value) is dict and set(value) == {'status', 'ref'},
        'production_reference_approval_invalid')
    require(value['status'] in APPROVAL_STATUSES, 'production_reference_approval_invalid')
    if value['ref'] is not None:
        _text(value['ref'])
    if value['status'] == 'approved':
        require(type(value['ref']) is str and value['ref'].strip(),
            'production_reference_approval_ref_required')
    return deepcopy(value)


def _source(value, mode, bound):
    require(type(value) is dict and set(value) == {'project_id', 'run_id', 'version_id',
        'segment_id', 'shot_id', 'input_sha256', 'approval', 'source_range',
        'mode_data'}, 'production_reference_source_invalid')
    for key in ('project_id', 'run_id', 'version_id', 'segment_id', 'shot_id'):
        _text(value[key])
    _sha(value['input_sha256'])
    return dict(project_id=value['project_id'], run_id=value['run_id'],
        version_id=value['version_id'], segment_id=value['segment_id'],
        shot_id=value['shot_id'], input_sha256=value['input_sha256'],
        approval=_approval(value['approval']),
        source_range=_frame_range(value['source_range'], bound),
        mode_data=_mode_data(mode, value['mode_data']))


def _event_mapping(value, source_range, target_range):
    require(type(value) is list and 1 <= len(value) <= 64,
        'production_reference_event_mapping_invalid')
    previous_source = previous_target = -1
    for row in value:
        require(type(row) is dict and set(row) == {'source_frame', 'target_frame'},
            'production_reference_event_mapping_invalid')
        source, target = row['source_frame'], row['target_frame']
        require(type(source) is int and type(target) is int
            and source_range['start_frame'] <= source < source_range['end_frame']
            and target_range['start_frame'] <= target < target_range['end_frame']
            and source > previous_source and target > previous_target,
            'production_reference_event_mapping_invalid')
        previous_source, previous_target = source, target
    return deepcopy(value)


def _target(value, bound):
    require(type(value) is dict and set(value) == {'project_id', 'segment_id',
        'shot_id', 'target_range', 'event_mapping'}, 'production_reference_target_invalid')
    for key in ('project_id', 'segment_id', 'shot_id'):
        _text(value[key])
    target_range = _frame_range(value['target_range'], bound)
    return dict(project_id=value['project_id'], segment_id=value['segment_id'],
        shot_id=value['shot_id'], target_range=target_range,
        event_mapping=value['event_mapping'])


def _authorization(value, source, target):
    require(type(value) is dict and set(value) == {'cross_project', 'grant_id'},
        'production_reference_authorization_invalid')
    require(type(value['cross_project']) is bool, 'production_reference_authorization_invalid')
    cross = source['project_id'] != target['project_id']
    require(value['cross_project'] is cross, 'production_reference_authorization_invalid')
    if cross:
        require(type(value['grant_id']) is str and value['grant_id'].strip(),
            'production_reference_cross_project_grant_required')
    else:
        require(value['grant_id'] is None, 'production_reference_grant_unexpected')
    return deepcopy(value)


def validate_request(value):
    require(type(value) is dict and set(value) == {'mode', 'source', 'target',
        'bounds', 'authorization'}, 'production_reference_request_invalid')
    mode = value['mode']
    require(mode in MODES, 'production_reference_mode_invalid')
    bounds = value['bounds']
    require(type(bounds) is dict and set(bounds) == {'source_frame_count',
        'target_frame_count'} and all(type(bounds[key]) is int and 1 <= bounds[key] <= 24 * 600
        for key in bounds), 'production_reference_bounds_invalid')
    source = _source(value['source'], mode, bounds['source_frame_count'])
    target = _target(value['target'], bounds['target_frame_count'])
    target['event_mapping'] = _event_mapping(target['event_mapping'],
        source['source_range'], target['target_range'])
    return dict(mode=mode, source=source, target=target, bounds=deepcopy(bounds),
        authorization=_authorization(value['authorization'], source, target))


def _source_identity(value):
    require(type(value) is dict and set(value) == set(SOURCE_IDENTITY_FIELDS),
        'production_reference_source_identity_invalid')
    for key in SOURCE_IDENTITY_FIELDS:
        _text(value[key])
    return deepcopy(value)


def _changes(value):
    require(type(value) is dict and all(type(key) is str and key for key in value),
        'production_reference_change_invalid')
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
            separators=(',', ':')).encode('utf-8')
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ServiceError('production_reference_change_invalid', 422) from None
    require(len(raw) <= 4096, 'production_reference_change_invalid', 413)
    return deepcopy(value)


def _node(reference):
    return (reference['project_id'], reference['segment_id'], reference['shot_id'])


def _node_dict(node):
    return dict(project_id=node[0], segment_id=node[1], shot_id=node[2])


def _adjacency(documents):
    result = {}
    for document in documents:
        source = _node(document['source'])
        target = _node(document['target'])
        result.setdefault(source, set()).add(target)
        result.setdefault(target, set())
    return result


def _has_path(adjacency, start, goal):
    pending, seen = [start], set()
    while pending:
        node = pending.pop()
        if node == goal:
            return True
        if node in seen:
            continue
        seen.add(node)
        pending.extend(adjacency.get(node, ()))
    return False


class ProductionReferenceStore:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_shot_references (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, UNIQUE(owner, idempotency_key));
                CREATE INDEX IF NOT EXISTS production_shot_reference_project
                    ON production_shot_references(project_id);
                CREATE TABLE IF NOT EXISTS production_reference_follow_ups (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, UNIQUE(owner, idempotency_key));
                CREATE INDEX IF NOT EXISTS production_reference_follow_up_project
                    ON production_reference_follow_ups(owner, project_id);''')

    @staticmethod
    def _public(document, *, identity=None, project_id=None):
        value = deepcopy(document)
        if identity is not None:
            value['id'] = identity
        if project_id is not None:
            value['project_id'] = project_id
        return value

    @staticmethod
    def _documents(db, owner, project_id=None):
        if project_id is None:
            rows = db.execute('SELECT id, project_id, document '
                'FROM production_shot_references WHERE owner=? ORDER BY rowid', (owner,))
        else:
            rows = db.execute('SELECT id, project_id, document '
                'FROM production_shot_references WHERE owner=? AND project_id=? ORDER BY rowid',
                (owner, project_id))
        return [(row['id'], row['project_id'], json.loads(row['document'])) for row in rows]

    def create(self, owner, project_id, request, idem):
        checked = validate_request(request)
        require(checked['target']['project_id'] == project_id,
            'production_reference_project_mismatch', 409)
        require(checked['source']['approval']['status'] == 'approved',
            'production_reference_source_not_approved', 409)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_reference_idempotency_invalid')
        fingerprint = digest(dict(project_id=project_id, request=checked))
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            self.store._project(db, owner, checked['source']['project_id'])
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_shot_references WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if existing:
                require(existing['request_sha256'] == fingerprint,
                    'production_reference_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            documents = [document for _, _, document in self._documents(db, owner)]
            source = checked['source']
            for document in documents:
                other = document['source']
                if all(other[key] == source[key] for key in
                        ('project_id', 'run_id', 'version_id', 'segment_id', 'shot_id')):
                    require(other['input_sha256'] == source['input_sha256'],
                        'production_reference_source_changed', 409)
            source_node = _node(checked['source'])
            target = dict(checked['target'], project_id=project_id)
            target_node = _node(target)
            require(source_node != target_node, 'production_reference_cycle', 409)
            require(not _has_path(_adjacency(documents), target_node, source_node),
                'production_reference_cycle', 409)
            identity = str(uuid4())
            document = dict(checked, target=target, schema=SCHEMA, status='recorded',
                available=True)
            db.execute('INSERT INTO production_shot_references VALUES (?,?,?,?,?,?)',
                (identity, owner, project_id, idem, fingerprint,
                 json.dumps(document, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'))))
            return self._public(document, identity=identity, project_id=project_id)

    def get(self, owner, reference_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document '
                'FROM production_shot_references WHERE id=? AND owner=?',
                (reference_id, owner)).fetchone()
            require(row is not None, 'production_reference_not_found', 404)
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])

    def list(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            return [self._public(document, identity=identity, project_id=row_project)
                for identity, row_project, document in self._documents(db, owner, project_id)]

    def list_with_db(self, db, owner, project_id):
        return [self._public(document, identity=identity, project_id=row_project)
            for identity, row_project, document in self._documents(db, owner, project_id)]

    def graph(self, owner, project_id=None):
        with self.store.transaction() as db:
            documents = self._documents(db, owner, project_id)
        references = [document for _, _, document in documents]
        selected = [document for document in references
            if project_id is None or document['target']['project_id'] == project_id]
        adjacency = _adjacency(selected)
        nodes = sorted(adjacency)
        edges = [dict(source=_node_dict(_node(document['source'])),
            target=_node_dict(_node(document['target'])), reference_id=identity,
            mode=document['mode'])
            for identity, _, document in documents
            if project_id is None or document['target']['project_id'] == project_id]
        incoming = {node: 0 for node in nodes}
        for targets in adjacency.values():
            for target in targets:
                incoming[target] += 1
        pending = sorted([node for node in nodes if incoming[node] == 0])
        order = []
        while pending:
            node = pending.pop(0)
            order.append(node)
            for target in sorted(adjacency.get(node, ())):
                incoming[target] -= 1
                if incoming[target] == 0:
                    pending.append(target)
                    pending.sort()
        require(len(order) == len(nodes), 'production_reference_cycle', 409)
        return dict(schema=GRAPH_SCHEMA, nodes=[_node_dict(node) for node in nodes],
            edges=edges, order=[_node_dict(node) for node in order])

    def impact(self, owner, source):
        identity = _source_identity(source)
        with self.store.transaction() as db:
            rows = self._documents(db, owner)
        matches = [(reference_id, document) for reference_id, _, document in rows
            if all(document['source'][key] == identity[key] for key in SOURCE_IDENTITY_FIELDS)]
        if not matches:
            return dict(schema=IMPACT_SCHEMA, source=identity, input_sha256=None,
                references=[], targets=[], count=0)
        digests = {document['source']['input_sha256'] for _, document in matches}
        require(len(digests) == 1, 'production_reference_source_changed', 409)
        references, targets, seen = [], [], set()
        for reference_id, document in matches:
            references.append(dict(reference_id=reference_id, mode=document['mode'],
                source_range=deepcopy(document['source']['source_range']),
                target=deepcopy(document['target']),
                target_range=deepcopy(document['target']['target_range']),
                event_mapping=deepcopy(document['target']['event_mapping'])))
            node = _node(document['target'])
            if node not in seen:
                seen.add(node)
                targets.append(_node_dict(node))
        return dict(schema=IMPACT_SCHEMA, source=identity, input_sha256=next(iter(digests)),
            references=references, targets=targets, count=len(references))

    def upgrade_impact(self, owner, source, new_input_sha256):
        _sha(new_input_sha256)
        report = self.impact(owner, source)
        current = report.get('input_sha256')
        return dict(report, new_input_sha256=new_input_sha256,
            current_input_sha256=current,
            changed=bool(report['count'] and current != new_input_sha256))

    def follow_up(self, owner, project_id, request, idem):
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_reference_idempotency_invalid')
        require(type(request) is dict and set(request) == {
            'source', 'new_input_sha256', 'reason'},
            'production_reference_follow_up_invalid')
        source = _source_identity(request['source'])
        new_input_sha256 = _sha(request['new_input_sha256'])
        reason = _text(request['reason'], 4000)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
        report = self.upgrade_impact(owner, source, new_input_sha256)
        references = [row for row in report['references']
            if row['target']['project_id'] == project_id]
        targets = [row for row in report['targets']
            if row['project_id'] == project_id]
        require(references, 'production_reference_follow_up_nothing', 409)
        require(report['changed'], 'production_reference_follow_up_unchanged', 409)
        document = dict(schema=FOLLOW_UP_SCHEMA, project_id=project_id,
            source=source,
            current_input_sha256=report['current_input_sha256'],
            new_input_sha256=new_input_sha256, changed=True,
            reference_ids=[row['reference_id'] for row in references],
            references=deepcopy(references), targets=deepcopy(targets),
            seams=[dict(project_id=row['target']['project_id'],
                segment_id=row['target']['segment_id'],
                shot_id=row['target']['shot_id'],
                target_range=deepcopy(row['target_range']),
                event_mapping=deepcopy(row['event_mapping']))
                for row in references],
            reason=reason, status='recorded')
        fingerprint = digest(dict(project_id=project_id, request=dict(
            source=source, new_input_sha256=new_input_sha256, reason=reason)))
        with self.store.transaction() as db:
            existing = db.execute('SELECT id, request_sha256, document '
                'FROM production_reference_follow_ups '
                'WHERE owner=? AND idempotency_key=?', (owner, idem)).fetchone()
            if existing is not None:
                require(existing['request_sha256'] == fingerprint,
                    'production_reference_idempotency_conflict', 409)
                return self._public(json.loads(existing['document']),
                    identity=existing['id'], project_id=project_id)
            identity = str(uuid4())
            db.execute('INSERT INTO production_reference_follow_ups VALUES '
                '(?,?,?,?,?,?)', (identity, owner, project_id, idem,
                    fingerprint, json.dumps(document, ensure_ascii=False,
                        sort_keys=True, separators=(',', ':'))))
            return self._public(document, identity=identity,
                project_id=project_id)

    def list_follow_ups(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            rows = db.execute('SELECT id, project_id, document '
                'FROM production_reference_follow_ups '
                'WHERE owner=? AND project_id=? ORDER BY rowid',
                (owner, project_id)).fetchall()
        return [self._public(json.loads(row['document']), identity=row['id'],
            project_id=row['project_id']) for row in rows]

    def get_follow_up(self, owner, follow_up_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document '
                'FROM production_reference_follow_ups WHERE id=? AND owner=?',
                (follow_up_id, owner)).fetchone()
        require(row is not None, 'production_reference_follow_up_not_found', 404)
        return self._public(json.loads(row['document']), identity=row['id'],
            project_id=row['project_id'])

    def check_object_changes(self, owner, reference_id, changes):
        changes = _changes(changes)
        with self.store.transaction() as db:
            row = db.execute('SELECT document FROM production_shot_references '
                'WHERE id=? AND owner=?', (reference_id, owner)).fetchone()
            require(row is not None, 'production_reference_not_found', 404)
            document = json.loads(row['document'])
        require(document['mode'] == 'object_reentry',
            'production_reference_mode_invalid', 409)
        allowed = set(document['source']['mode_data']['allowed_changes'])
        rejected = sorted(set(changes) - allowed)
        require(not rejected, 'production_reference_change_not_allowed', 409)
        return dict(schema=CHANGE_SCHEMA, reference_id=reference_id,
            changes=changes, allowed_changes=sorted(allowed), accepted=True)
