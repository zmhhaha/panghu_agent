"""Compare a single-engine film with an engine combination under one budget."""
from copy import deepcopy
import json
import math
import re
from uuid import uuid4

from agent_service.contracts import ServiceError, digest


SCHEMA = 'video.production-engine-comparison.v1'
ENGINES = frozenset({'html-svg', 'canvas', 'three'})
DECISIONS = frozenset({'keep_single', 'prefer_combined'})
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_IDEM = re.compile(r'[A-Za-z0-9_.:-]{8,128}\Z')


def require(value, code='production_engine_comparison_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _checksum(value):
    require(type(value) is str and _SHA.fullmatch(value),
        'production_engine_comparison_checksum_invalid')
    return value


def _idempotency(value):
    require(type(value) is str and _IDEM.fullmatch(value),
        'production_engine_comparison_idempotency_invalid')
    return value


def _text(value, maximum=2000):
    require(type(value) is str and 0 < len(value) <= maximum,
        'production_engine_comparison_text_invalid')
    return value


def _rate(value):
    require(type(value) is dict and set(value) == {'passed', 'total'}
        and type(value['passed']) is int and type(value['total']) is int
        and 0 <= value['passed'] <= value['total'] and value['total'] > 0,
        'production_engine_comparison_rate_invalid')
    return deepcopy(value)


def _cost(value):
    require(type(value) is dict
        and set(value) == {'wall_seconds', 'cost_micros'}
        and type(value['wall_seconds']) in (int, float)
        and math.isfinite(value['wall_seconds']) and value['wall_seconds'] >= 0
        and type(value['cost_micros']) is int
        and 0 <= value['cost_micros'] <= 10 ** 15,
        'production_engine_comparison_cost_invalid')
    return dict(wall_seconds=float(value['wall_seconds']),
        cost_micros=value['cost_micros'])


def _engines(value, *, single):
    require(type(value) is list and 1 <= len(value) <= len(ENGINES)
        and all(type(engine) is str and engine in ENGINES for engine in value)
        and len(set(value)) == len(value),
        'production_engine_comparison_engines_invalid')
    require((len(value) == 1) == single,
        'production_engine_comparison_engines_invalid')
    return list(value)


def _arm(value, *, single):
    require(type(value) is dict and set(value) == {'engines', 'output_sha256',
        'comprehension', 'readability', 'cost', 'failures'})
    require(type(value['failures']) is list and len(value['failures']) <= 32
        and all(type(row) is str and 0 < len(row) <= 200
            for row in value['failures']),
        'production_engine_comparison_failures_invalid')
    return dict(engines=_engines(value['engines'], single=single),
        output_sha256=_checksum(value['output_sha256']),
        comprehension=_rate(value['comprehension']),
        readability=_rate(value['readability']),
        cost=_cost(value['cost']),
        failures=list(value['failures']))


def _greater(left, right):
    return left['passed'] * right['total'] > right['passed'] * left['total']


def validate_request(value):
    require(type(value) is dict and set(value) == {
        'content_sha256', 'audio_sha256', 'duration_seconds', 'art_sha256',
        'budget_sha256', 'single', 'combined', 'decision', 'decision_reason'})
    for key in ('content_sha256', 'audio_sha256', 'art_sha256', 'budget_sha256'):
        _checksum(value[key])
    require(type(value['duration_seconds']) in (int, float)
        and math.isfinite(value['duration_seconds'])
        and 0 < value['duration_seconds'] <= 3600,
        'production_engine_comparison_duration_invalid')
    single = _arm(value['single'], single=True)
    combined = _arm(value['combined'], single=False)
    require(value['decision'] in DECISIONS,
        'production_engine_comparison_decision_invalid')
    reason = _text(value['decision_reason'])
    axes = []
    if _greater(combined['comprehension'], single['comprehension']):
        axes.append('comprehension')
    if _greater(combined['readability'], single['readability']):
        axes.append('readability')
    failure_regression = len(combined['failures']) > len(single['failures'])
    cost_regression = (combined['cost']['wall_seconds'] > single['cost']['wall_seconds']
        or combined['cost']['cost_micros'] > single['cost']['cost_micros'])
    benefit = bool(axes) and not failure_regression
    if not benefit:
        recommendation = 'keep_single'
    elif cost_regression:
        recommendation = 'review'
    else:
        recommendation = 'prefer_combined'
    if value['decision'] == 'prefer_combined' and not benefit:
        raise ServiceError('production_engine_comparison_no_benefit', 409)
    return dict(content_sha256=value['content_sha256'],
        audio_sha256=value['audio_sha256'],
        duration_seconds=float(value['duration_seconds']),
        art_sha256=value['art_sha256'], budget_sha256=value['budget_sha256'],
        single=single, combined=combined, decision=value['decision'],
        decision_reason=reason, benefit=benefit, benefit_axes=axes,
        failure_regression=failure_regression, cost_regression=cost_regression,
        recommendation=recommendation)


class ProductionEngineComparisonStore:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS production_engine_comparisons (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    document TEXT NOT NULL, UNIQUE(owner, idempotency_key));''')

    @staticmethod
    def _public(document, *, identity=None, project_id=None):
        result = dict(document)
        if identity is not None:
            result['id'] = identity
        if project_id is not None:
            result['project_id'] = project_id
        return result

    def create(self, owner, project_id, request, idem):
        idem = _idempotency(idem)
        checked = validate_request(request)
        fingerprint = digest(dict(project_id=project_id, request=checked))
        document = dict(schema=SCHEMA, **checked)
        document['sha256'] = digest(document)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            previous = db.execute('SELECT id, request_sha256, document '
                'FROM production_engine_comparisons WHERE owner=? AND idempotency_key=?',
                (owner, idem)).fetchone()
            if previous:
                require(previous['request_sha256'] == fingerprint,
                    'production_engine_comparison_idempotency_conflict', 409)
                return self._public(json.loads(previous['document']),
                    identity=previous['id'], project_id=project_id)
            identity = str(uuid4())
            db.execute('INSERT INTO production_engine_comparisons VALUES (?,?,?,?,?,?)',
                (identity, owner, project_id, idem, fingerprint,
                 json.dumps(document, ensure_ascii=False, sort_keys=True,
                     separators=(',', ':'))))
            return self._public(document, identity=identity, project_id=project_id)

    def get(self, owner, comparison_id):
        with self.store.transaction() as db:
            row = db.execute('SELECT id, project_id, document '
                'FROM production_engine_comparisons WHERE id=? AND owner=?',
                (comparison_id, owner)).fetchone()
            require(row is not None, 'production_engine_comparison_not_found', 404)
            return self._public(json.loads(row['document']), identity=row['id'],
                project_id=row['project_id'])

    def list(self, owner, project_id):
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            return [self._public(json.loads(row['document']), identity=row['id'],
                project_id=project_id) for row in db.execute(
                    'SELECT id, document FROM production_engine_comparisons '
                    'WHERE owner=? AND project_id=? ORDER BY rowid',
                    (owner, project_id))]
