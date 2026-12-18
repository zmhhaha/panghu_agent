"""Per-shot revision budgets and same-cause accounting for review findings."""
import re
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, digest

from .production_review_passes import CAUSE_ROUTES, ROUTE_STAGES


BUDGET_SCHEMA = 'video.production-revision-budget.v1'
ATTEMPT_SCHEMA = 'video.production-revision-attempt.v1'
PLAN_SCHEMA = 'video.production-revision-budget-plan.v1'
DECISION_SCHEMA = 'video.production-revision-budget-decision.v1'
SCORE_DIRECTION = 'lower_is_better'
_SEVERITY = {'blocker': 0, 'major': 1, 'minor': 2}
_MAX_ROUNDS = 50
_MAX_COST = 10 ** 12
_REVISION_ROUTES = {route for route in ROUTE_STAGES if route != 'needs_evidence'}


def require(condition, code='production_revision_budget_invalid', status=422):
    if not condition:
        raise ServiceError(code, status)


def _identity(value, code='production_revision_budget_shot_invalid'):
    require(type(value) is str and 0 < len(value) <= 200, code)
    return value


def _cost(value, code='production_revision_budget_cost_invalid'):
    require(type(value) is int and 0 <= value <= _MAX_COST, code)
    return value


def _score(value, code='production_revision_budget_score_invalid'):
    require(type(value) is int and 0 <= value <= 100000, code)
    return value


def _finding_cause(finding):
    require(type(finding) is dict, 'production_revision_finding_invalid')
    cause = finding.get('cause')
    require(cause in CAUSE_ROUTES, 'production_revision_finding_cause_invalid')
    objects, layers = finding.get('objects'), finding.get('layers')
    for value in (objects, layers):
        require(type(value) is list and len(value) <= 32
            and all(type(row) is str and 0 < len(row) <= 200 for row in value),
            'production_revision_finding_invalid')
    expected = finding.get('expected')
    require(type(expected) is str and 0 < len(expected.strip()) <= 4000,
        'production_revision_finding_invalid')
    cause_key = digest(dict(cause=cause, objects=sorted(set(objects)),
        layers=sorted(set(layers)), expected=expected.strip().casefold()))
    route = CAUSE_ROUTES[cause]
    require(route in _REVISION_ROUTES,
        'production_revision_budget_route_invalid')
    return cause_key, route, ROUTE_STAGES[route]


def _finding_id(finding, fallback=None):
    value = finding.get('finding_id')
    if value is None:
        return fallback
    require(type(value) is str and 0 < len(value) <= 200,
        'production_revision_finding_invalid')
    return value


def _severity(finding):
    value = finding.get('severity')
    return value if value in _SEVERITY else 'major'


def finding_cause_key(finding):
    return _finding_cause(finding)[0]


class ProductionRevisionBudgetStore:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS production_revision_budgets (
                owner TEXT NOT NULL, project_id TEXT NOT NULL, shot_id TEXT NOT NULL,
                max_rounds INTEGER NOT NULL, max_cost_micros INTEGER NOT NULL,
                rounds_used INTEGER NOT NULL DEFAULT 0,
                cost_micros INTEGER NOT NULL DEFAULT 0,
                best_version_id TEXT, best_score INTEGER,
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                PRIMARY KEY (owner, project_id, shot_id));
                CREATE TABLE IF NOT EXISTS production_revision_reservations (
                    owner TEXT, project_id TEXT, shot_id TEXT, reservation INTEGER NOT NULL,
                    PRIMARY KEY(owner, project_id, shot_id));
                CREATE TABLE IF NOT EXISTS production_revision_attempts (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, project_id TEXT NOT NULL,
                    shot_id TEXT NOT NULL, idem TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    route TEXT NOT NULL, cause_key TEXT NOT NULL, finding_id TEXT,
                    cost_micros INTEGER NOT NULL, status TEXT NOT NULL,
                    version_id TEXT, score INTEGER,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE (owner, idem));
                CREATE INDEX IF NOT EXISTS production_revision_attempts_shot
                    ON production_revision_attempts (
                        owner, project_id, shot_id, created_at);''')

    def _budget_row(self, db, owner, project_id, shot_id):
        return db.execute('SELECT * FROM production_revision_budgets '
            'WHERE owner=? AND project_id=? AND shot_id=?',
            (owner, project_id, shot_id)).fetchone()

    @staticmethod
    def _attempt(row):
        return dict(schema=ATTEMPT_SCHEMA, id=row['id'],
            project_id=row['project_id'], shot_id=row['shot_id'],
            route=row['route'], cause_key=row['cause_key'],
            finding_id=row['finding_id'], cost_micros=row['cost_micros'],
            status=row['status'], version_id=row['version_id'],
            score=row['score'], created_at=row['created_at'],
            updated_at=row['updated_at'])

    def _attempts(self, db, owner, project_id, shot_id):
        rows = db.execute('SELECT * FROM production_revision_attempts '
            'WHERE owner=? AND project_id=? AND shot_id=? ORDER BY created_at, id',
            (owner, project_id, shot_id)).fetchall()
        return [self._attempt(row) for row in rows]

    def _budget(self, db, row):
        attempts = self._attempts(db, row['owner'], row['project_id'], row['shot_id'])
        remaining_rounds = row['max_rounds'] - row['rounds_used']
        remaining_cost = row['max_cost_micros'] - row['cost_micros']
        causes = {}
        for attempt in attempts:
            group = causes.setdefault(attempt['cause_key'], dict(
                cause_key=attempt['cause_key'], route=attempt['route'],
                attempts=0, cost_micros=0, finding_ids=[]))
            group['attempts'] += 1
            group['cost_micros'] += attempt['cost_micros']
            if attempt['finding_id'] and attempt['finding_id'] not in group['finding_ids']:
                group['finding_ids'].append(attempt['finding_id'])
        limits = dict(max_rounds=row['max_rounds'], max_cost_micros=row['max_cost_micros'])
        quote = db.execute('SELECT reservation FROM production_revision_reservations '
            'WHERE owner=? AND project_id=? AND shot_id=?',
            (row['owner'], row['project_id'], row['shot_id'])).fetchone()
        if quote:
            limits['reservation_micros'] = quote[0]
        return dict(schema=BUDGET_SCHEMA, shot_id=row['shot_id'],
            limits=limits,
            used=dict(rounds=row['rounds_used'], cost_micros=row['cost_micros']),
            remaining=dict(rounds=remaining_rounds,
                cost_micros=remaining_cost),
            status='exhausted' if (remaining_rounds <= 0 or remaining_cost <= 0)
                else 'active',
            best_version_id=row['best_version_id'], best_score=row['best_score'],
            score_direction=SCORE_DIRECTION,
            attempts=attempts,
            causes=[dict(group, finding_ids=sorted(group['finding_ids']))
                for group in causes.values()])

    def configure(self, owner, project_id, shot_id, request):
        _identity(shot_id)
        require(type(request) is dict and set(request) - {'reservation_micros'} == {
            'max_rounds', 'max_cost_micros'},
            'production_revision_budget_limits_invalid')
        max_rounds, max_cost = request['max_rounds'], request['max_cost_micros']
        require(type(max_rounds) is int and 1 <= max_rounds <= _MAX_ROUNDS
            and type(max_cost) is int and 0 <= max_cost <= _MAX_COST,
            'production_revision_budget_limits_invalid')
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            row = self._budget_row(db, owner, project_id, shot_id)
            now = time.time()
            if row is None:
                db.execute('INSERT INTO production_revision_budgets VALUES '
                    '(?,?,?,?,?,?,?,?,?,?,?)',
                    (owner, project_id, shot_id, max_rounds, max_cost, 0, 0,
                     None, None, now, now))
            else:
                require(max_rounds >= row['rounds_used']
                    and max_cost >= row['cost_micros'],
                    'production_revision_budget_below_usage', 409)
                db.execute('UPDATE production_revision_budgets SET '
                    'max_rounds=?, max_cost_micros=?, updated_at=? '
                    'WHERE owner=? AND project_id=? AND shot_id=?',
                    (max_rounds, max_cost, now, owner, project_id, shot_id))
            if 'reservation_micros' in request:
                quote = request['reservation_micros']
                require(type(quote) is int and 0 < quote <= _MAX_COST,
                        'production_revision_budget_limits_invalid')
                db.execute('INSERT OR REPLACE INTO production_revision_reservations VALUES (?,?,?,?)',
                           (owner, project_id, shot_id, quote))
            return self._budget(db, self._budget_row(db, owner, project_id, shot_id))

    def get(self, owner, project_id, shot_id):
        _identity(shot_id)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            row = self._budget_row(db, owner, project_id, shot_id)
            require(row is not None, 'production_revision_budget_not_found', 404)
            return self._budget(db, row)

    def plan(self, owner, project_id, shot_id, findings, *, cost_micros):
        _identity(shot_id)
        require(type(findings) is list and len(findings) <= 64,
            'production_revision_budget_findings_invalid')
        _cost(cost_micros)
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            row = self._budget_row(db, owner, project_id, shot_id)
            require(row is not None, 'production_revision_budget_not_found', 404)
            attempts = db.execute('SELECT cause_key, COUNT(*) AS count '
                'FROM production_revision_attempts '
                'WHERE owner=? AND project_id=? AND shot_id=? GROUP BY cause_key',
                (owner, project_id, shot_id)).fetchall()
        attempt_counts = {attempt['cause_key']: attempt['count'] for attempt in attempts}
        groups = {}
        pending_evidence = []
        for index, finding in enumerate(findings):
            if type(finding) is dict and finding.get('cause') == 'evidence':
                pending_evidence.append(_finding_id(finding, f'finding-{index}'))
                continue
            cause_key, route, stage = _finding_cause(finding)
            group = groups.setdefault(cause_key, dict(cause_key=cause_key,
                cause=finding['cause'], route=route, stage=stage,
                finding_ids=[], severities=set(), first=index))
            group['finding_ids'].append(_finding_id(finding, f'finding-{index}'))
            group['severities'].add(_severity(finding))
        remaining_rounds = row['max_rounds'] - row['rounds_used']
        remaining_cost = row['max_cost_micros'] - row['cost_micros']
        available_rounds, available_cost = remaining_rounds, remaining_cost
        rows = []
        ordered = sorted(groups.values(), key=lambda group: (
            min(_SEVERITY[severity] for severity in group['severities']),
            group['first']))
        for group in ordered:
            allowed = remaining_rounds > 0 and remaining_cost > 0 and remaining_cost >= cost_micros
            reason = None if allowed else ('rounds_exhausted'
                if remaining_rounds <= 0 else 'cost_exhausted')
            if allowed:
                remaining_rounds -= 1
                remaining_cost -= cost_micros
            severity = min(group['severities'], key=lambda value: _SEVERITY[value])
            rows.append(dict(cause_key=group['cause_key'], cause=group['cause'],
                route=group['route'], stage=group['stage'],
                finding_ids=sorted(group['finding_ids']), severity=severity,
                repeated=attempt_counts.get(group['cause_key'], 0) > 0,
                cause_attempts=attempt_counts.get(group['cause_key'], 0),
                allowed=allowed, reason=reason, cost_micros=cost_micros))
        if not rows:
            status = 'empty'
        elif all(row['allowed'] for row in rows):
            status = 'available'
        elif any(row['allowed'] for row in rows):
            status = 'partial'
        else:
            status = 'blocked'
        return dict(schema=PLAN_SCHEMA, shot_id=shot_id,
            limits=dict(max_rounds=row['max_rounds'],
                max_cost_micros=row['max_cost_micros']),
            available=dict(rounds=available_rounds,
                cost_micros=available_cost),
            remaining=dict(rounds=remaining_rounds,
                cost_micros=remaining_cost),
            best_version_id=row['best_version_id'], best_score=row['best_score'],
            score_direction=SCORE_DIRECTION,
            causes=rows, pending_evidence=pending_evidence, status=status,
            exhausted=any(not row['allowed'] for row in rows))

    def begin(self, owner, project_id, shot_id, request, idem):
        _identity(shot_id)
        require(type(idem) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', idem),
            'production_revision_budget_idempotency_invalid')
        require(type(request) is dict and set(request) == {'finding',
            'cost_micros'}, 'production_revision_budget_attempt_invalid')
        cause_key, route, _ = _finding_cause(request['finding'])
        cost = _cost(request['cost_micros'])
        finding_id = _finding_id(request['finding'])
        fingerprint = digest(dict(project_id=project_id, shot_id=shot_id,
            cause_key=cause_key, route=route, cost_micros=cost,
            finding_id=finding_id))
        with self.store.transaction() as db:
            self.store._project(db, owner, project_id)
            existing = db.execute('SELECT * FROM production_revision_attempts '
                'WHERE owner=? AND idem=?', (owner, idem)).fetchone()
            if existing is not None:
                require(existing['request_sha256'] == fingerprint,
                    'production_revision_budget_idempotency_conflict', 409)
                budget = self._budget(db, self._budget_row(db, owner,
                    existing['project_id'], existing['shot_id']))
                return dict(schema=DECISION_SCHEMA, status='existing',
                    attempt=self._attempt(existing), budget=budget)
            row = self._budget_row(db, owner, project_id, shot_id)
            require(row is not None, 'production_revision_budget_not_found', 404)
            remaining_rounds = row['max_rounds'] - row['rounds_used']
            remaining_cost = row['max_cost_micros'] - row['cost_micros']
            if remaining_rounds <= 0 or remaining_cost <= 0 or remaining_cost < cost:
                reason = ('rounds_exhausted' if remaining_rounds <= 0
                    else 'cost_exhausted')
                return dict(schema=DECISION_SCHEMA, status='blocked',
                    reason=reason, best_version_id=row['best_version_id'],
                    best_score=row['best_score'],
                    score_direction=SCORE_DIRECTION,
                    remaining_rounds=remaining_rounds,
                    remaining_cost_micros=remaining_cost,
                    budget=self._budget(db, row))
            now = time.time()
            attempt_id = str(uuid4())
            db.execute('INSERT INTO production_revision_attempts VALUES '
                '(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (attempt_id, owner, project_id, shot_id, idem, fingerprint,
                 route, cause_key, finding_id, cost, 'running', None, None,
                 now, now))
            db.execute('UPDATE production_revision_budgets SET '
                'rounds_used=rounds_used+1, cost_micros=cost_micros+?, updated_at=? '
                'WHERE owner=? AND project_id=? AND shot_id=?',
                (cost, now, owner, project_id, shot_id))
            attempt = self._attempt(db.execute('SELECT * FROM '
                'production_revision_attempts WHERE id=?', (attempt_id,)).fetchone())
            budget = self._budget(db, self._budget_row(db, owner, project_id, shot_id))
            return dict(schema=DECISION_SCHEMA, status='started',
                attempt=attempt, budget=budget)

    def finish(self, owner, attempt_id, request):
        require(type(attempt_id) is str and 0 < len(attempt_id) <= 200,
            'production_revision_budget_attempt_invalid')
        require(type(request) is dict and set(request) == {
            'outcome', 'version_id', 'score'},
            'production_revision_budget_finish_invalid')
        outcome = request['outcome']
        require(outcome in {'completed', 'failed'},
            'production_revision_budget_finish_invalid')
        version_id, score = request['version_id'], request['score']
        if outcome == 'completed':
            require(type(version_id) is str and 0 < len(version_id) <= 200,
                'production_revision_budget_finish_invalid')
            _score(score)
        else:
            require(version_id is None and score is None,
                'production_revision_budget_finish_invalid')
        with self.store.transaction() as db:
            row = db.execute('SELECT * FROM production_revision_attempts '
                'WHERE id=? AND owner=?', (attempt_id, owner)).fetchone()
            require(row is not None, 'production_revision_budget_attempt_not_found', 404)
            budget = self._budget(db, self._budget_row(db, owner,
                row['project_id'], row['shot_id']))
            if row['status'] != 'running':
                require(row['status'] == outcome
                    and row['version_id'] == version_id
                    and row['score'] == score,
                    'production_revision_budget_attempt_closed', 409)
                return dict(schema=DECISION_SCHEMA, status='existing',
                    attempt=self._attempt(row), budget=budget)
            now = time.time()
            db.execute('UPDATE production_revision_attempts SET status=?, '
                'version_id=?, score=?, updated_at=? WHERE id=?',
                (outcome, version_id, score, now, attempt_id))
            if outcome == 'completed':
                budget_row = self._budget_row(db, owner, row['project_id'],
                    row['shot_id'])
                if budget_row['best_score'] is None or score < budget_row['best_score']:
                    db.execute('UPDATE production_revision_budgets SET '
                        'best_version_id=?, best_score=?, updated_at=? '
                        'WHERE owner=? AND project_id=? AND shot_id=?',
                        (version_id, score, now, owner, row['project_id'],
                         row['shot_id']))
            attempt = self._attempt(db.execute('SELECT * FROM '
                'production_revision_attempts WHERE id=?', (attempt_id,)).fetchone())
            budget = self._budget(db, self._budget_row(db, owner,
                row['project_id'], row['shot_id']))
            return dict(schema=DECISION_SCHEMA, status='recorded',
                attempt=attempt, budget=budget)
