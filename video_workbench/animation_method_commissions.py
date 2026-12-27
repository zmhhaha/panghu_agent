"""Finite developer experiments, independent of finished-video round quotas.

The trusted host reserves work, calls claim immediately before external I/O and
submits only when submission_claimed is true. Recovered claims must reconcile
their original operation ID. This store never calls models or executes source.
Results are trusted adapter inputs, not browser-supplied observation evidence.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from . import effect_agent_dispatch as dispatch

STAGES = frozenset({"creator", "review", "render"})
TERMINAL = frozenset({"completed", "failed", "cancelled"})
OP_TERMINAL = TERMINAL | {"released"}
RETRY_RELATION_FIELDS = (
    "base_commission_id", "base_candidate_id", "method_versions", "role",
    "baseline_demonstration_id", "structural_changes",
)
STOP_REASONS = frozenset({
    "goal_met", "budget_exhausted", "no_progress", "developer_stopped", "failed", "cancelled",
    "needs_evidence", "review_complete",
})
OUTCOMES = frozenset({"improved", "regressed", "equal", "inconclusive", "goal_met"})
MAX_RECORD_BYTES = 4 * 1024 * 1024
# The gallery needs the deletion snapshot fields, not the full model inputs
# and frame observations. Keep the expression identical in SELECT and INDEX.
GALLERY_OPERATION_FIELDS = (
    "CASE WHEN json_valid(document) THEN "
    "json_extract(document,'$.id','$.owner','$.commission_id','$.status',"
    "'$.job_id','$.input_sha256','$.result_sha256','$.stage','$.error','$.idempotency_key') END"
)
_SHA = re.compile(r"^[0-9a-f]{64}$")
_TABLES = frozenset({
    "animation_method_commissions", "animation_method_commission_requests",
    "animation_method_commission_operations", "animation_method_commission_events",
    # The shared lab resource adapter binds paid child identities here so a
    # restart cannot regenerate them after losing its separate resource DB.
    "lab_resource_bindings", "sqlite_sequence",
})


def _require(value, code="invalid_animation_method_commission", status=422):
    if not value:
        raise ServiceError(code, status)


def _text(value, maximum=200, *, empty=False):
    _require(type(value) is str and (empty or bool(value.strip())) and len(value) <= maximum
             and not any((ord(c) < 32 and c not in "\r\n\t") or ord(c) == 127
                         or 0xD800 <= ord(c) <= 0xDFFF for c in value))
    return value


def _identifier(value):
    _text(value)
    _require(not any(ord(c) < 32 for c in value))
    return value


def _json(value):
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False)
        _require(len(raw.encode("utf-8")) <= MAX_RECORD_BYTES,
                 "animation_method_commission_record_too_large", 413)
        return raw
    except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError):
        raise ServiceError("invalid_animation_method_commission_json", 422) from None


def _copy(value):
    return json.loads(_json(value))


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _budget(value, *, review_only=False):
    _require(type(value) is dict and set(value) == STAGES | {"seconds"},
             "animation_method_commission_budget_invalid")
    _require(all(type(value[k]) is int and 0 <= value[k] <= 32 for k in STAGES)
             and ((value["creator"], value["render"], value["review"]) == (0, 0, 1)
                  if review_only else value["creator"] > 0)
             and _number(value["seconds"]) and 1 <= value["seconds"] <= 86400,
             "animation_method_commission_budget_invalid")
    return _copy(value)


def _media(value):
    _require(type(value) is dict and type(value.get("sha256")) is str
             and _SHA.fullmatch(value["sha256"]) is not None
             and _number(value.get("duration_seconds")) and 0 < value["duration_seconds"] <= 3600,
             "animation_method_commission_media_invalid")
    return _copy(value)


class AnimationMethodCommissionStore:
    """Separate owner-scoped SQLite ledger; reads never drive execution."""

    def __init__(self, path, *, clock=time.time, agent_limit=None):
        self.agent_limit = dispatch.configured_limit(agent_limit)
        self._agent_polls = dispatch.PollIntervals()
        target = Path(path).absolute()
        _require(not any(p.is_symlink() for p in (target, *target.parents)),
                 "animation_method_commission_path_invalid", 409)
        self.path, self.clock = str(target), clock
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            existing = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            _require(existing <= _TABLES, "animation_method_commission_database_not_isolated", 409)
            for statement in (
                """CREATE TABLE IF NOT EXISTS animation_method_commissions(
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, state TEXT NOT NULL,
                    document TEXT NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS animation_method_commission_requests(
                    owner TEXT NOT NULL, action TEXT NOT NULL, request_id TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL, result TEXT NOT NULL,
                    PRIMARY KEY(owner,action,request_id))""",
                """CREATE TABLE IF NOT EXISTS animation_method_commission_operations(
                    id TEXT PRIMARY KEY,
                    commission_id TEXT NOT NULL REFERENCES animation_method_commissions(id),
                    owner TEXT NOT NULL, stage TEXT NOT NULL, idem TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL, status TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE(commission_id,idem))""",
                f"""CREATE INDEX IF NOT EXISTS method_gallery_operations_v2 ON
                    animation_method_commission_operations(
                        owner,commission_id,id,status,{GALLERY_OPERATION_FIELDS})""",
                """CREATE TABLE IF NOT EXISTS animation_method_commission_events(
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    commission_id TEXT NOT NULL REFERENCES animation_method_commissions(id),
                    operation_id TEXT, event TEXT NOT NULL, document TEXT NOT NULL)""",
                *dispatch.INDEXES,
            ):
                db.execute(statement)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=20, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def _transaction(self):
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _commission(db, owner, commission_id):
        row = db.execute("SELECT document FROM animation_method_commissions WHERE id=? AND owner=?",
                         (_identifier(commission_id), _identifier(owner))).fetchone()
        _require(row is not None, "animation_method_commission_not_found", 404)
        result = json.loads(row["document"])
        _require(result["frozen_sha256"] == digest(result["frozen"]),
                 "animation_method_commission_frozen_input_changed", 409)
        if 'adopted_capabilities' in result:
            _require(result.get('adopted_capabilities_sha256') == digest(result['adopted_capabilities']),
                     'animation_method_capability_decision_changed', 409)
        if 'submission_snapshot' in result:
            _require(result.get('submission_snapshot_sha256') == digest(result['submission_snapshot']),
                     'animation_prompt_inspection_submission_changed', 409)
        return result

    @staticmethod
    def _operation(db, owner, operation_id):
        row = db.execute("SELECT document FROM animation_method_commission_operations "
                         "WHERE id=? AND owner=?",
                         (_identifier(operation_id), _identifier(owner))).fetchone()
        _require(row is not None, "animation_method_operation_not_found", 404)
        operation = json.loads(row["document"])
        _require(operation["input_sha256"] == digest(operation["input"])
                 and operation["request_sha256"] == digest({
                     "stage": operation["stage"], "input": operation["input"]}),
                 "animation_method_operation_frozen_input_changed", 409)
        if operation["status"] == "completed":
            _require(operation["result_sha256"] == digest(operation["result"]),
                     "animation_method_operation_result_changed", 409)
        if 'input_resource_manifest' in operation:
            collaborative = operation['input'].get('schema') == 'video.animation-collaboration-input.v1'
            expected = [dict(path='collaboration-input.json' if collaborative else 'animation-method-input.json',
                             sha256=operation['input_sha256'])]
            expected.extend(dict(path=row['file_name'], sha256=row['sha256'])
                            for row in operation['input'].get('observation', {}).get('frames', []))
            _require(operation['input_resource_manifest'] == sorted(expected, key=lambda row: row['path'])
                     and operation.get('input_resource_manifest_sha256') == digest(operation['input_resource_manifest']),
                     'animation_method_operation_frozen_input_changed', 409)
        return operation

    def _event(self, db, commission_id, name, operation_id=None, **detail):
        document = dict(event=name, operation_id=operation_id, at=self.clock(), **detail)
        return db.execute("INSERT INTO animation_method_commission_events"
                   "(commission_id,operation_id,event,document) VALUES(?,?,?,?)",
                   (commission_id, operation_id, name, _json(document))).lastrowid

    def _save(self, db, commission):
        if commission["state"] in TERMINAL or commission["cancel_requested"]:
            commission.pop("agent_wait", None)
        commission["updated_at"] = self.clock()
        db.execute("UPDATE animation_method_commissions SET state=?,document=? WHERE id=?",
                   (commission["state"], _json(commission), commission["id"]))
        return commission

    def _save_operation(self, db, operation, event, **detail):
        operation["updated_at"] = self.clock()
        db.execute("UPDATE animation_method_commission_operations SET status=?,document=? WHERE id=?",
                   (operation["status"], _json(operation), operation["id"]))
        self._event(db, operation["commission_id"], event, operation["id"], **detail)
        return operation

    @staticmethod
    def _replay(db, owner, action, request_id, request):
        row = db.execute("SELECT request_sha256,result FROM animation_method_commission_requests "
                         "WHERE owner=? AND action=? AND request_id=?",
                         (owner, action, _identifier(request_id))).fetchone()
        if row is not None:
            _require(row["request_sha256"] == digest(request),
                     "animation_method_commission_idempotency_conflict", 409)
            return json.loads(row["result"])
        return None

    @staticmethod
    def _record_request(db, owner, action, request_id, request, result):
        db.execute("INSERT INTO animation_method_commission_requests VALUES(?,?,?,?,?)",
                   (owner, action, request_id, digest(request), _json(result)))

    @staticmethod
    def _usage(db, commission_id):
        result = dict.fromkeys(sorted(STAGES), 0)
        for row in db.execute("SELECT stage,count(*) AS n FROM animation_method_commission_operations "
                              "WHERE commission_id=? AND status!='released' "
                              "AND json_type(document,'$.reused_from') IS NULL GROUP BY stage",
                              (commission_id,)):
            result[row["stage"]] = row["n"]
        return result

    @staticmethod
    def _candidates(commission):
        result = {row["id"]: row for row in commission["candidates"]}
        baseline = commission["frozen"].get("base_candidate") or commission.get('retry_base_candidate')
        if baseline is not None:
            result.setdefault(baseline["id"], baseline)
        other = commission["frozen"].get("review_baseline")
        if other is not None:
            result.setdefault(other["id"], other)
        return result

    @staticmethod
    def _active(db, commission_id):
        return db.execute("SELECT 1 FROM animation_method_commission_operations "
                          "WHERE commission_id=? AND status NOT IN"
                          "('completed','failed','cancelled','released') LIMIT 1",
                          (commission_id,)).fetchone() is not None

    def _present(self, db, commission):
        result = _copy(commission)
        result["usage"] = self._usage(db, commission["id"])
        result["remaining"] = {k: result["budget"][k] - result["usage"][k] for k in STAGES}
        result["operations"] = [json.loads(row["document"]) for row in db.execute(
            "SELECT document FROM animation_method_commission_operations "
            "WHERE commission_id=? ORDER BY rowid", (commission["id"],))]
        return result

    def create(self, owner, body, request_id, *, submission_snapshot=None):
        _identifier(owner)
        _identifier(request_id)
        if submission_snapshot is not None:
            from .animation_prompt_inspection import validate_submission_snapshot
            submission_snapshot = validate_submission_snapshot(submission_snapshot, request_id=request_id)
        _require(type(body) is dict and {"goal", "budget"} <= set(body)
                 and set(body) <= {
                     "title", "goal", "budget", "reference", "criteria", "criteria_version",
                     "method_versions", "base_commission_id", "base_candidate_id", "feedback",
                     "duration_seconds", "constraints", "assets", "role",
                     "baseline_demonstration_id", "structural_changes",
                     "retry_of_commission_id", "review_only",
                     "protocol_schema", "knowledge_snapshot_id", "research_record_ids", "content_changes",
                      "resource_authoring", "collaboration", "capability_selection", "manim_iteration", "drawing_library",
                      "resource_planning", "creation_mode", "effect_id", "use_wikiskill",
                      "problem_summary", "library_binding", "renderer_rebind", "render_context_binding",
                      "picture_origin", "review_origin", "review_checkpoint",
                 })
        if 'picture_origin' in body:
            from .picture_animation_bridge import validate_origin
            validate_origin(body['picture_origin'])
        if 'renderer_rebind' in body or 'render_context_binding' in body:
            _require(body.get('renderer_rebind') == 'current-admitted' and body.get('retry_of_commission_id')
                and type(body.get('render_context_binding')) is dict,
                'animation_method_renderer_rebind_invalid')
        _require('resource_planning' not in body or body['resource_planning'] == 'after-plan.v1',
                 'animation_method_resource_planning_invalid')
        if 'capability_selection' in body:
            from .animation_creation_selection import normalize_selection
            _require(normalize_selection(body['capability_selection']) == body['capability_selection'],
                     'animation_creation_selection_not_normalized')
        _text(body["goal"], 16000)
        limits = _budget(body["budget"], review_only="review_origin" in body)
        if 'collaboration' in body:
            from .animation_collaboration import validate_request, required_creator_budget
            config = validate_request(body['collaboration'])
            _require(config == body['collaboration']
                     and limits['creator'] == required_creator_budget(config)
                     and limits['render'] == 1 and limits['review'] == 1
                     and not body.get('resource_authoring') and body.get('role', 'reference') == 'reference',
                     'animation_collaboration_budget_invalid')
        if "title" in body:
            _text(body["title"], 500)
        if "feedback" in body:
            _text(body["feedback"], 16000, empty=True)
        if "duration_seconds" in body:
            _require(_number(body["duration_seconds"]) and 0 < body["duration_seconds"] <= 600)
        if "resource_authoring" in body:
            from .manim_method_coordinator import authoring_request
            _require(authoring_request(body['resource_authoring'], body.get('duration_seconds', 18)) == body['resource_authoring'],
                     'animation_method_resource_authoring_not_normalized')
        if "method_versions" in body:
            _require(type(body["method_versions"]) is list and len(body["method_versions"]) <= 32)
        role = body.get("role", "reference")
        _require(type(role) is str and role in {"reference", "transfer"},
                 "animation_method_commission_role_invalid")
        if body.get("baseline_demonstration_id") is not None:
            _identifier(body["baseline_demonstration_id"])
        if role == "transfer":
            changes = body.get("structural_changes")
            _require(type(changes) is dict and bool(changes) and set(changes) <= {
                "object_count", "relations", "task", "duration", "staging", "timing",
                "data_structure", "explanation_problem",
            }, "animation_method_commission_structural_change_required")
            for value in changes.values():
                _require(type(value) is dict and set(value) == {"before", "after"}
                         and value["before"] is not None and value["after"] is not None
                         and _json(value["before"]) != _json(value["after"]),
                         "animation_method_commission_structural_change_required")
        if body.get('creation_mode') == 'fresh':
            _require(body.get('effect_id') and not any(body.get(key) for key in (
                'base_commission_id', 'base_candidate_id', 'base_candidate', 'method_versions')),
                'animation_creation_fresh_inheritance_forbidden')
        request = _copy(body)
        with self._transaction() as db:
            replay = self._replay(db, owner, "create", request_id, request)
            if replay is not None:
                return self._present(db, self._commission(db, owner, replay["id"]))
            retry_id = body.get("retry_of_commission_id")
            if retry_id is not None:
                previous = self._commission(db, owner, retry_id)
                _require((previous["state"] in {"failed", "cancelled"} or
                          body.get('review_only') is True and previous['state'] == 'completed')
                         and not self._active(db, retry_id),
                         "animation_method_retry_not_available", 409)
                _require(all(body.get(key) == previous["frozen"].get(key)
                             for key in RETRY_RELATION_FIELDS),
                         "animation_method_retry_relationship_invalid", 409)
            base_id = body.get("base_commission_id")
            base_candidate = body.get("base_candidate_id")
            _require(base_candidate is None or base_id is not None,
                     "animation_method_commission_baseline_invalid")
            frozen = _copy(body)
            if base_id is not None:
                base = self._commission(db, owner, base_id)
                selected = base_candidate or base["best_candidate_id"]
                _require(selected is not None, "animation_method_commission_baseline_required", 409)
                candidate = self._candidates(base).get(selected)
                _require(candidate is not None, "animation_method_candidate_not_found", 404)
                frozen["base_candidate_id"] = selected
                frozen["base_candidate"] = _copy(candidate)
            if "review_origin" in frozen:
                origin = frozen["review_origin"]
                _require(base_id and not retry_id and base["state"] in TERMINAL
                         and base["reviews"] and base["reviews"][-1]["operation_id"] == origin["id"]
                         and base["reviews"][-1]["candidate_id"] == selected,
                         "effect_review_parent_changed", 409)
                prior_id = base["reviews"][-1].get("compared_candidate_id")
                if prior_id:
                    prior = self._candidates(base).get(prior_id)
                    _require(prior is not None, "effect_review_parent_changed", 409)
                    frozen["review_baseline"] = _copy(prior)
                # Only identical HTTP replays return the existing receipt.
                existing = db.execute("SELECT id FROM animation_method_commissions WHERE owner=? "
                    "AND json_extract(document,'$.frozen.review_origin.id')=?", (owner, origin["id"])).fetchall()
                if existing:
                    from .effect_review_recovery import interrupted_delivery
                    # One explicit replacement for a pre-image engine failure only.
                    _require(len(existing) == 1 and interrupted_delivery(
                        self._present(db, self._commission(db, owner, existing[0]['id']))),
                        'effect_review_recheck_unavailable', 409)
            now = self.clock()
            from . import effect_review_recovery as recovery
            if "review_checkpoint" in frozen:
                root_id = frozen["review_checkpoint"]["root_id"]
                rows = db.execute("SELECT state FROM animation_method_commissions WHERE owner=? "
                    "AND json_extract(document,'$.frozen.review_checkpoint.root_id')=?", (owner, root_id)).fetchall()
                _require(retry_id and len(rows) < recovery.MAX_REVIEW_RECOVERIES
                         and all(r["state"] in TERMINAL for r in rows), "effect_review_retry_blocked", 409)
            commission = dict(schema="video.animation-method-commission.v1", id=str(uuid4()),
                evidence_recheck=bool(frozen.get('review_origin') or
                    (recovery.enabled() and recovery.in_scope(frozen))),
                owner=owner, request_id=request_id, title=body.get("title", body["goal"][:120]),
                frozen=frozen, frozen_sha256=digest(frozen), budget=limits, agent_limit=self.agent_limit,
                state="queued", cancel_requested=False, deadline_at=now + limits["seconds"],
                created_at=now, updated_at=now, candidates=[], reviews=[],
                best_candidate_id=frozen.get("base_candidate_id"), stop_reason=None, summary=None)
            if retry_id is not None and not body.get('review_only') and previous.get('best_candidate_id') and previous.get('reviews'):
                retained = self._candidates(previous).get(previous['best_candidate_id'])
                if retained is not None:
                    commission['retry_base_candidate'] = _copy(retained)
                    commission['best_candidate_id'] = retained['id']
            if submission_snapshot is not None:
                commission['submission_snapshot'] = _copy(submission_snapshot)
                commission['submission_snapshot_sha256'] = digest(submission_snapshot)
            db.execute("INSERT INTO animation_method_commissions VALUES(?,?,?,?)",
                       (commission["id"], owner, commission["state"], _json(commission)))
            self._record_request(db, owner, "create", request_id, request, {"id": commission["id"]})
            self._event(db, commission["id"], "commission_created", frozen_sha256=commission["frozen_sha256"])
            return self._present(db, commission)

    def get(self, owner, commission_id):
        with self._transaction() as db:
            return self._present(db, self._commission(db, owner, commission_id))

    def restore_completed_creators(self, owner, new_commission_id, previous_commission_id):
        """Carry stopped retry checkpoints forward without submitting new work.

        Only completed creator operations are copied. Original inputs, results,
        upload manifests and real job identities stay unchanged; the new ledger
        rows explicitly identify their source and do not spend this retry's
        operation budget. Render and review outcomes are not copied here.
        """
        with self._transaction() as db:
            previous = self._commission(db, owner, previous_commission_id)
            commission = self._commission(db, owner, new_commission_id)
            _require(new_commission_id != previous_commission_id
                and commission['frozen'].get('retry_of_commission_id') == previous_commission_id,
                'animation_method_retry_checkpoint_relationship_invalid', 409)
            _require((previous['state'] in {'failed', 'cancelled'} or
                      commission['frozen'].get('review_only') is True and previous['state'] == 'completed')
                and not self._active(db, previous_commission_id),
                'animation_method_retry_not_available', 409)
            source_rows = list(db.execute('SELECT id FROM animation_method_commission_operations '
                'WHERE commission_id=? AND stage=? AND status=? ORDER BY rowid',
                (previous_commission_id, 'creator', 'completed')))
            sources = [self._operation(db, owner, row['id']) for row in source_rows]
            _require(all(op['commission_id'] == previous_commission_id
                and op['owner'] == owner and op['stage'] == 'creator'
                and op['status'] == 'completed' for op in sources),
                'animation_method_retry_checkpoint_changed', 409)
            checkpoint = commission.get('retry_creator_checkpoint')
            if checkpoint is not None:
                _require(type(checkpoint) is dict
                    and checkpoint.get('source_commission_id') == previous_commission_id
                    and checkpoint.get('source_frozen_sha256') == previous['frozen_sha256']
                    and type(checkpoint.get('operations')) is list
                    and all(type(row) is dict and set(row) == {'source_operation_id', 'operation_id'}
                        and type(row['source_operation_id']) is str and type(row['operation_id']) is str
                        for row in checkpoint['operations'])
                    and [row.get('source_operation_id') for row in checkpoint['operations']]
                        == [op['id'] for op in sources],
                    'animation_method_retry_checkpoint_changed', 409)
                for source, identity in zip(sources, checkpoint['operations']):
                    restored = self._operation(db, owner, identity['operation_id'])
                    _require(restored['commission_id'] == new_commission_id
                        and restored.get('reused_from') == dict(
                            commission_id=previous_commission_id, operation_id=source['id'])
                        and restored['stage'] == 'creator' and restored['status'] == 'completed'
                        and restored['idempotency_key'] == source['idempotency_key']
                        and restored['input_sha256'] == source['input_sha256']
                        and restored['result_sha256'] == source['result_sha256']
                        and restored['input'] == source['input'] and restored['result'] == source['result']
                        and restored['job_id'] == source['job_id'],
                        'animation_method_retry_checkpoint_changed', 409)
                return self._present(db, commission)
            _require(commission['state'] not in TERMINAL and not commission['cancel_requested']
                and not db.execute('SELECT 1 FROM animation_method_commission_operations '
                    'WHERE commission_id=? LIMIT 1', (new_commission_id,)).fetchone(),
                'animation_method_retry_checkpoint_not_pristine', 409)
            mappings = []
            now = self.clock()
            for source in sources:
                operation = _copy(source)
                operation.update(id=str(uuid4()), commission_id=new_commission_id,
                    reused_from=dict(commission_id=previous_commission_id, operation_id=source['id']),
                    created_at=now, updated_at=now)
                db.execute('INSERT INTO animation_method_commission_operations VALUES(?,?,?,?,?,?,?,?)',
                    (operation['id'], new_commission_id, owner, 'creator', operation['idempotency_key'],
                        operation['request_sha256'], 'completed', _json(operation)))
                self._event(db, new_commission_id, 'operation_reused', operation['id'],
                    source_commission_id=previous_commission_id, source_operation_id=source['id'],
                    input_sha256=source['input_sha256'], result_sha256=source['result_sha256'])
                mappings.append(dict(source_operation_id=source['id'], operation_id=operation['id']))
            commission['retry_creator_checkpoint'] = dict(source_commission_id=previous_commission_id,
                source_frozen_sha256=previous['frozen_sha256'], operations=mappings)
            self._save(db, commission)
            self._event(db, new_commission_id, 'creator_checkpoints_restored',
                source_commission_id=previous_commission_id, count=len(mappings))
            return self._present(db, commission)

    def reuse_render(self, owner, new_operation_id, previous_render_id):
        """Complete a reserved retry render from identical, verified old work.

        The service additionally verifies that the original immutable media is
        still readable with its recorded digest before calling this adapter.
        New review work observes this exact media; old artistic judgments are
        never copied. The artifact identity stays that of the original render.
        """
        with self._transaction() as db:
            operation = self._operation(db, owner, new_operation_id)
            previous = self._operation(db, owner, previous_render_id)
            commission = self._commission(db, owner, operation['commission_id'])
            source_commission = self._commission(db, owner, previous['commission_id'])
            provenance = dict(commission_id=previous['commission_id'], operation_id=previous_render_id)
            _require(operation['id'] != previous_render_id and operation['stage'] == 'render'
                and commission['frozen'].get('render_context_binding') is None
                and previous['stage'] == 'render' and previous['status'] == 'completed'
                and (source_commission['state'] in {'failed', 'cancelled'} or
                     commission['frozen'].get('review_only') is True and source_commission['state'] == 'completed')
                and not self._active(db, source_commission['id'])
                and commission['frozen'].get('retry_of_commission_id') == source_commission['id'],
                'animation_method_retry_render_relationship_invalid', 409)
            _require(type(previous.get('result')) is dict
                and previous['result'].get('technical', {}).get('status') == 'passed',
                'animation_method_retry_render_not_usable', 409)
            _media(previous['result'].get('media'))
            new_input, old_input = operation['input'], previous['input']
            _require(type(new_input) is dict and type(old_input) is dict
                and type(new_input.get('author_operation_id')) is str
                and type(old_input.get('author_operation_id')) is str
                and {key: value for key, value in new_input.items() if key != 'author_operation_id'}
                    == {key: value for key, value in old_input.items() if key != 'author_operation_id'},
                'animation_method_retry_render_input_changed', 409)
            author = self._operation(db, owner, new_input['author_operation_id'])
            old_author = self._operation(db, owner, old_input['author_operation_id'])
            _require(author['commission_id'] == commission['id']
                and old_author['commission_id'] == source_commission['id']
                and author['stage'] == old_author['stage'] == 'creator'
                and author['status'] == old_author['status'] == 'completed'
                and author.get('reused_from') == dict(
                    commission_id=source_commission['id'], operation_id=old_author['id'])
                and author['input_sha256'] == old_author['input_sha256']
                and author['result_sha256'] == old_author['result_sha256']
                and new_input.get('document') == author['input']
                and type(author.get('result')) is dict
                and new_input.get('source') == author['result'].get('source')
                and new_input.get('sound_events') == author['result'].get('sound_events'),
                'animation_method_retry_render_author_changed', 409)
            artifact_id = previous.get('artifact_operation_id', previous_render_id)
            artifact = self._operation(db, owner, artifact_id)
            artifact_commission = self._commission(db, owner, artifact['commission_id'])
            _require(artifact['stage'] == 'render' and artifact['status'] == 'completed'
                and artifact['result_sha256'] == previous['result_sha256']
                and artifact['result'] == previous['result']
                and artifact_commission['state'] in TERMINAL
                and not self._active(db, artifact_commission['id']),
                'animation_method_retry_render_artifact_changed', 409)
            if 'reused_from' in operation:
                _require(operation['reused_from'] == provenance
                    and operation['status'] == 'completed'
                    and operation['result_sha256'] == previous['result_sha256']
                    and operation.get('artifact_operation_id') == artifact_id,
                    'animation_method_retry_render_conflict', 409)
                return operation
            _require(operation['status'] == 'reserved' and operation['job_id'] is None
                and commission['state'] not in TERMINAL and not commission['cancel_requested'],
                'animation_method_retry_render_not_reserved', 409)
            operation.update(status='completed', result=_copy(previous['result']),
                result_sha256=previous['result_sha256'], error=None,
                job_id=previous['job_id'], reused_from=provenance, artifact_operation_id=artifact_id)
            return self._save_operation(db, operation, 'operation_reused',
                source_commission_id=source_commission['id'], source_operation_id=previous_render_id,
                artifact_operation_id=artifact_id, result_sha256=previous['result_sha256'])

    def freeze_capability_decision(self, owner, commission_id, decision):
        """Host-only immutable adoption, bound to the completed original plan."""
        with self._transaction() as db:
            commission = self._commission(db, owner, commission_id)
            _require(commission['frozen'].get('resource_planning') == 'after-plan.v1',
                     'animation_method_resource_planning_invalid', 409)
            plan = self._operation(db, owner, decision['plan_operation_id'])
            _require(plan['commission_id'] == commission_id and plan['status'] == 'completed'
                     and plan['input'].get('mode') == 'plan'
                     and plan['result_sha256'] == decision['plan_result_sha256'],
                     'animation_method_capability_plan_mismatch', 409)
            previous = commission.get('adopted_capabilities')
            _require(previous is None or previous == decision,
                     'animation_method_capability_decision_changed', 409)
            if previous is None:
                commission['adopted_capabilities'] = _copy(decision)
                commission['adopted_capabilities_sha256'] = digest(decision)
                self._save(db, commission)
                self._event(db, commission_id, 'capabilities_adopted',
                    plan_operation_id=plan['id'], decision_sha256=digest(decision))
            return self._present(db, commission)

    def list(self, owner, limit=100):
        _identifier(owner)
        _require(type(limit) is int and 1 <= limit <= 1000)
        with self._transaction() as db:
            return [self._present(db, json.loads(row["document"])) for row in db.execute(
                "SELECT document FROM animation_method_commissions WHERE owner=? ORDER BY rowid DESC LIMIT ?",
                (owner, limit))]

    def list_all(self, owner):
        """Read the complete owner history for explicit relationship resolution.

        The bounded public listing is still available for execution callers.
        Grouping must not lose an ancestor outside its most recent window;
        it needs frozen records, not every operation and budget calculation.
        """
        _identifier(owner)
        with self._transaction() as db:
            result = []
            for row in db.execute('SELECT document FROM animation_method_commissions '
                                  'WHERE owner=? ORDER BY rowid DESC', (owner,)):
                commission = json.loads(row['document'])
                _require(commission['frozen_sha256'] == digest(commission['frozen']),
                         'animation_method_commission_frozen_input_changed', 409)
                result.append(commission)
            return result

    def pending(self, limit=100):
        _require(type(limit) is int and 1 <= limit <= 1000)
        with self._transaction() as db:
            return dispatch.pending(db, self.clock(), limit)

    def agent_turn(self, owner, commission_id):
        """Advisory only. Always recheck under the reservation write lock."""
        with self._transaction() as db:
            run = self._commission(db, owner, commission_id)
            if not run.get("agent_wait"):
                return True
            return dispatch.next_turn(db, self.clock()) == commission_id

    def dispatch_detail(self, run):
        return dispatch.detail(run, self.clock())

    def observe_agent(self, owner, operation_id, job):
        if type(job) is not dict:
            return
        with self._transaction() as db:
            op = self._operation(db, owner, operation_id)
            if (op["stage"] not in dispatch.AGENT_STAGES or op["status"] != "submitted"
                    or not op["job_id"] or job.get("job_id") != op["job_id"]):
                return
            previous = op.get("agent_observation", {})
            observed = dispatch.observation(previous, job, self.clock())
            if observed != previous:
                gap = self._agent_polls.observe(operation_id, "retrieved_at" in observed)
                if gap is not None:
                    observed["max_poll_interval_seconds"] = max(previous.get("max_poll_interval_seconds", 0), gap)
                op["agent_observation"] = observed
                self._save_operation(db, op, "agent_observed", state=observed["state"])
            elif previous and "retrieved_at" not in previous:
                self._agent_polls.observe(operation_id, False)

    def observe_render(self, owner, operation_id, seconds):
        if not _number(seconds) or seconds < 0:
            return
        with self._transaction() as db:
            op = self._operation(db, owner, operation_id)
            if op["stage"] == "render" and op["status"] not in OP_TERMINAL:
                op["render_blocked_seconds"] = round(op.get("render_blocked_seconds", 0) + seconds, 3)
                self._save_operation(db, op, "render_returned", seconds=round(seconds, 3))

    def operations(self, owner, commission_id):
        return self.get(owner, commission_id)["operations"]

    def events(self, owner, commission_id):
        with self._transaction() as db:
            self._commission(db, owner, commission_id)
            return [dict(sequence=row["sequence"], **json.loads(row["document"])) for row in db.execute(
                "SELECT sequence,document FROM animation_method_commission_events "
                "WHERE commission_id=? ORDER BY sequence", (commission_id,))]

    def operation(self, owner, operation_id):
        with self._transaction() as db:
            return self._operation(db, owner, operation_id)

    def reserve(self, owner, commission_id, stage, input_document, idempotency_key, *,
                evaluation_skill_binding=None,evaluation_skill_policy_receipt=None):
        _require(type(stage) is str and stage in STAGES,
                 "animation_method_commission_stage_invalid")
        _identifier(idempotency_key)
        _require(type(input_document) is dict)
        if evaluation_skill_binding is not None:
            from agent_service.evaluation_skills import validate_binding
            _require(stage=='review','evaluation_skill_stage_mismatch',409)
            evaluation_skill_binding=validate_binding(evaluation_skill_binding,expected_skill_id='effect-review')
        if evaluation_skill_policy_receipt is not None:
            receipt=evaluation_skill_policy_receipt
            instruction=input_document.get('constraints',{}).get('quality_review_policy',{}).get('instruction')
            _require(evaluation_skill_binding is not None and type(receipt) is dict
                and receipt.get('sha256')==evaluation_skill_binding['sha256']
                and receipt.get('surface')=='effect-input-quality-policy'
                and receipt.get('prompt_delivery_verified') is True and type(instruction) is str
                and receipt.get('rendered_text_sha256')==hashlib.sha256(instruction.encode('utf-8')).hexdigest(),
                'evaluation_skill_policy_receipt_changed',409)
        if input_document.get('schema') == 'video.animation-method-input.v2':
            from agent_service.profiles.video_animation_skill_method import OUTPUT_MAX_BYTES
            _require(len(_json(input_document).encode('utf-8')) + OUTPUT_MAX_BYTES + 65536 <= MAX_RECORD_BYTES,
                     'animation_method_operation_budget_exceeded', 413)
        request = dict(stage=stage, input=_copy(input_document))
        request_sha256 = digest(request)
        with self._transaction() as db:
            commission = self._commission(db, owner, commission_id)
            row = db.execute("SELECT request_sha256,document FROM animation_method_commission_operations "
                             "WHERE commission_id=? AND idem=?", (commission_id, idempotency_key)).fetchone()
            if row is not None:
                _require(row["request_sha256"] == request_sha256,
                         "animation_method_commission_idempotency_conflict", 409)
                saved=json.loads(row["document"])
                _require(evaluation_skill_binding is None or saved.get('evaluation_skill_binding')==evaluation_skill_binding,
                    'evaluation_skill_operation_binding_changed',409)
                _require(evaluation_skill_policy_receipt is None or
                    saved.get('evaluation_skill_policy_receipt')==evaluation_skill_policy_receipt,
                    'evaluation_skill_policy_receipt_changed',409)
                return saved
            _require(commission["state"] not in TERMINAL and not commission["cancel_requested"],
                     "animation_method_commission_stopped", 409)
            _require(self.clock() < commission["deadline_at"],
                     "animation_method_commission_deadline_exceeded", 409)
            active = [json.loads(row['document']) for row in db.execute(
                "SELECT document FROM animation_method_commission_operations WHERE commission_id=? "
                "AND status NOT IN('completed','failed','cancelled','released')", (commission_id,))]
            if active:
                # Only independent component authors may overlap. The same
                # transaction enforces the two-slot limit and frozen plan.
                from agent_service.profiles.video_animation_collaboration_contract import (
                    INPUT_SCHEMA as collaboration_schema, validate_input as validate_collaboration)
                _require(commission['frozen'].get('collaboration') is not None
                         and stage == 'creator' and input_document.get('schema') == collaboration_schema
                         and input_document.get('phase') == 'component' and len(active) < 2
                         and all(op['stage'] == 'creator'
                             and op['input'].get('schema') == collaboration_schema
                             and op['input'].get('phase') == 'component'
                             and op['input'].get('brief') == input_document.get('brief')
                             and op['input'].get('component_id') != input_document.get('component_id')
                             for op in active), 'animation_method_operation_in_progress', 409)
                validate_collaboration(input_document)
            usage = self._usage(db, commission_id)
            _require(usage[stage] < commission["budget"][stage],
                     "animation_method_commission_budget_exhausted", 409)
            now = self.clock()
            wait = commission.get("agent_wait")
            if stage in dispatch.AGENT_STAGES and commission.get("agent_limit"):
                # A run waits for a stage, not a specific input. Collaboration
                # dependencies can change the next ready component while waiting.
                if dispatch.next_turn(db, now, incoming=commission, stage=stage) != commission_id:
                    if not wait:
                        sequence = self._event(db, commission_id, "agent_waiting", stage=stage)
                        commission["agent_wait"] = dict(stage=stage, since=now, sequence=sequence)
                        if stage == "review":
                            commission["agent_wait"]["idempotency_key"] = idempotency_key
                        self._save(db, commission)
                    return None
            operation = dict(schema="video.animation-method-operation.v1", id=str(uuid4()),
                owner=owner, commission_id=commission_id, stage=stage,
                idempotency_key=idempotency_key, request_sha256=request_sha256,
                input_sha256=digest(request["input"]), input=request["input"],
                status="reserved", job_id=None, result=None, error=None,
                created_at=now, updated_at=now)
            if stage in dispatch.AGENT_STAGES:
                commission.pop("agent_wait", None)
                operation["wait_seconds"] = max(0, now - wait["since"]) if wait else 0
            if evaluation_skill_binding is not None:
                operation['evaluation_skill_binding']=_copy(evaluation_skill_binding)
            if evaluation_skill_policy_receipt is not None:
                operation['evaluation_skill_policy_receipt']=_copy(evaluation_skill_policy_receipt)
            db.execute("INSERT INTO animation_method_commission_operations VALUES(?,?,?,?,?,?,?,?)",
                       (operation["id"], commission_id, owner, stage, idempotency_key,
                        request_sha256, operation["status"], _json(operation)))
            commission["state"] = "running"
            self._save(db, commission)
            self._event(db, commission_id, "operation_reserved", operation["id"], stage=stage,
                        request_sha256=request_sha256)
            return operation

    def claim(self, owner, operation_id):
        with self._transaction() as db:
            operation = self._operation(db, owner, operation_id)
            if operation["status"] != "reserved":
                return dict(operation, submission_claimed=False)
            commission = self._commission(db, owner, operation["commission_id"])
            _require(commission["state"] not in TERMINAL and not commission["cancel_requested"],
                     "animation_method_commission_stopped", 409)
            _require(self.clock() < commission["deadline_at"],
                     "animation_method_commission_deadline_exceeded", 409)
            operation.update(status="submitting", claimed_at=self.clock())
            self._save_operation(db, operation, "operation_claimed")
            return dict(operation, submission_claimed=True)

    def record_input_manifest(self, owner, operation_id, manifest):
        """Freeze the actual validated upload inventory before paid admission."""
        _require(type(manifest) is list and 1 <= len(manifest) <= 25,
                 'animation_method_input_manifest_invalid')
        manifest = _copy(manifest)
        with self._transaction() as db:
            operation = self._operation(db, owner, operation_id)
            document = operation['input']
            collaborative = document.get('schema') == 'video.animation-collaboration-input.v1'
            _require(collaborative or document.get('schema') == 'video.animation-method-input.v2',
                     'animation_method_input_manifest_invalid')
            expected = [{'path': 'collaboration-input.json' if collaborative else 'animation-method-input.json',
                         'sha256': operation['input_sha256']}]
            expected.extend(dict(path=row['file_name'], sha256=row['sha256'])
                            for row in document.get('observation', {}).get('frames', []))
            _require(manifest == sorted(expected, key=lambda row: row['path']),
                     'animation_method_input_manifest_invalid')
            if 'input_resource_manifest' in operation:
                _require(operation['input_resource_manifest'] == manifest,
                         'animation_method_operation_frozen_input_changed', 409)
                return operation
            _require(operation['status'] == 'reserved', 'animation_method_operation_not_reserved', 409)
            operation.update(input_resource_manifest=manifest, input_resource_manifest_sha256=digest(manifest))
            return self._save_operation(db, operation, 'input_manifest_frozen', manifest_sha256=digest(manifest))

    def record_sampling(self, owner, operation_id, reference, *, delivery=None):
        """Freeze framework evidence separately from the unchanged model input."""
        _require(type(reference) is dict and set(reference)=={'operation_id','manifest_sha256'}
            and type(reference['manifest_sha256']) is str and _SHA.fullmatch(reference['manifest_sha256']),
            'animation_method_sampling_invalid')
        _identifier(reference['operation_id'])
        with self._transaction() as db:
            operation=self._operation(db,owner,operation_id)
            if operation.get('sampling_ref') is not None:
                _require(operation['sampling_ref']==reference,'animation_method_sampling_changed',409)
            else:
                _require(operation['status']=='reserved','animation_method_operation_not_reserved',409)
                operation['sampling_ref']=_copy(reference)
            if delivery is not None:
                if operation.get('sampling_delivery') is not None:
                    _require(operation['sampling_delivery']==delivery,'animation_method_sampling_changed',409)
                operation['sampling_delivery']=_copy(delivery)
            return self._save_operation(db,operation,'sampling_evidence_frozen',
                manifest_sha256=reference['manifest_sha256'])

    def mark_submitted(self, owner, operation_id, job_id):
        _identifier(job_id)
        with self._transaction() as db:
            operation = self._operation(db, owner, operation_id)
            if operation["job_id"] is not None:
                _require(operation["job_id"] == job_id,
                         "animation_method_operation_submission_conflict", 409)
                return operation
            _require(operation["status"] in {"submitting", "submission_unknown"},
                     "animation_method_operation_not_claimed", 409)
            operation.update(status="submitted", job_id=job_id, submitted_at=self.clock())
            return self._save_operation(db, operation, "operation_submitted", job_id=job_id)

    def mark_unknown(self, owner, operation_id, reason="submission_acknowledgement_unknown"):
        _text(reason, 1000)
        with self._transaction() as db:
            operation = self._operation(db, owner, operation_id)
            if operation["status"] in OP_TERMINAL or operation["job_id"] is not None:
                return operation
            _require(operation["status"] in {"submitting", "submission_unknown"},
                     "animation_method_operation_not_claimed", 409)
            if operation["status"] == "submission_unknown":
                return operation
            operation.update(status="submission_unknown", error=reason)
            return self._save_operation(db, operation, "operation_submission_unknown")

    def complete(self, owner, operation_id, result):
        result = _copy(result)
        with self._transaction() as db:
            operation = self._operation(db, owner, operation_id)
            if operation["status"] == "completed":
                _require(operation["result"] == result,
                         "animation_method_operation_result_conflict", 409)
                return operation
            _require(operation["status"] in {"submitting", "submission_unknown", "submitted", "running"},
                     "animation_method_operation_not_active", 409)
            operation.update(status="completed", result=result, result_sha256=digest(result), error=None)
            return self._save_operation(db, operation, "operation_completed",
                                        result_sha256=operation["result_sha256"])

    def fail(self, owner, operation_id, code, *, cancelled=False):
        _identifier(code)
        with self._transaction() as db:
            operation = self._operation(db, owner, operation_id)
            status = "cancelled" if cancelled else "failed"
            if operation["status"] in OP_TERMINAL:
                _require(operation["status"] == status and operation["error"] == code,
                         "animation_method_operation_result_conflict", 409)
                return operation
            operation.update(status=status, error=code)
            return self._save_operation(db, operation, "operation_" + status, code=code)

    def release_unsubmitted(self, owner, operation_id, proof):
        _require(type(proof) is dict and bool(proof) and type(proof.get("reason")) is str,
                 "animation_method_unsubmitted_proof_required")
        proof = _copy(proof)
        with self._transaction() as db:
            operation = self._operation(db, owner, operation_id)
            if operation["status"] == "released":
                _require(operation.get("release_proof") == proof,
                         "animation_method_operation_result_conflict", 409)
                return operation
            _require(operation["status"] == "reserved" and operation["job_id"] is None,
                     "animation_method_operation_may_have_submitted", 409)
            operation.update(status="released", release_proof=proof)
            return self._save_operation(db, operation, "operation_released")

    def add_candidate(self, owner, commission_id, body, request_id):
        _require(type(body) is dict and {"operation_id", "media", "source", "strategy"} <= set(body)
                 and set(body) <= {"operation_id", "media", "source", "strategy", "method_versions",
                                   "criteria_version", "technical", "provenance", "title"})
        request = _copy(body)
        media = _media(body["media"])
        _require(type(body["source"]) is dict and bool(body["source"]),
                 "animation_method_candidate_source_required")
        _require(type(body["strategy"]) in (str, dict) and bool(body["strategy"]),
                 "animation_method_candidate_strategy_required")
        with self._transaction() as db:
            commission = self._commission(db, owner, commission_id)
            action = "candidate:" + commission_id
            replay = self._replay(db, owner, action, request_id, request)
            if replay is not None:
                return replay
            _require(commission["state"] not in TERMINAL,
                     "animation_method_commission_stopped", 409)
            operation = self._operation(db, owner, body["operation_id"])
            _require(operation["commission_id"] == commission_id and operation["stage"] == "render"
                     and operation["status"] == "completed", "animation_method_candidate_render_required", 409)
            if type(operation["result"]) is dict and "media" in operation["result"]:
                _require(operation["result"]["media"] == media,
                         "animation_method_candidate_media_mismatch", 409)
            _require(not any(row["operation_id"] == operation["id"] for row in commission["candidates"]),
                     "animation_method_candidate_render_already_imported", 409)
            candidate = dict(schema="video.animation-method-candidate.v1", id=str(uuid4()),
                commission_id=commission_id, **request, created_at=self.clock())
            candidate["media"] = media
            commission["candidates"].append(candidate)
            if commission["best_candidate_id"] is None:
                commission["best_candidate_id"] = candidate["id"]
            self._save(db, commission)
            self._record_request(db, owner, action, request_id, request, candidate)
            self._event(db, commission_id, "candidate_added", operation["id"], candidate_id=candidate["id"])
            return candidate

    def freeze_gap(self, owner, operation_id, reason):
        """Keep the same decision across the validation/commission commit boundary."""
        with self._transaction() as db:
            op = self._operation(db, owner, operation_id)
            _require(op["stage"] == "review" and op["status"] == "completed",
                     "animation_method_candidate_review_required", 409)
            if "gap_reason" not in op:
                op["gap_reason"] = reason
                self._save_operation(db, op, "evidence_gap_frozen", reason=reason)
            return op["gap_reason"]

    def record_review(self, owner, commission_id, body, request_id):
        _require(type(body) is dict
                 and {"operation_id", "candidate_id", "outcome", "best_candidate_id", "remaining_issues"} <= set(body)
                 and set(body) <= {"operation_id", "candidate_id", "outcome", "best_candidate_id",
                    "remaining_issues", "compared_candidate_id", "criteria_version", "evidence",
                    "limitations", "criteria_results", "summary"})
        _require(type(body["outcome"]) is str and body["outcome"] in OUTCOMES
                 and type(body["remaining_issues"]) is list)
        _identifier(body["candidate_id"])
        _identifier(body["best_candidate_id"])
        if body.get("compared_candidate_id") is not None:
            _identifier(body["compared_candidate_id"])
        request = _copy(body)
        with self._transaction() as db:
            commission = self._commission(db, owner, commission_id)
            action = "review:" + commission_id
            replay = self._replay(db, owner, action, request_id, request)
            if replay is not None:
                return replay
            _require(commission["state"] not in TERMINAL,
                     "animation_method_commission_stopped", 409)
            operation = self._operation(db, owner, body["operation_id"])
            _require(operation["commission_id"] == commission_id and operation["stage"] == "review"
                     and operation["status"] == "completed", "animation_method_candidate_review_required", 409)
            candidate_ids = set(self._candidates(commission))
            _require(body["candidate_id"] in candidate_ids and body["best_candidate_id"] in candidate_ids
                     and (body.get("compared_candidate_id") is None
                          or body["compared_candidate_id"] in candidate_ids),
                     "animation_method_candidate_not_found", 404)
            _require(not any(row["operation_id"] == operation["id"] for row in commission["reviews"]),
                     "animation_method_review_already_imported", 409)
            review = dict(schema="video.animation-method-comparison.v1", id=str(uuid4()),
                          commission_id=commission_id, **request, created_at=self.clock())
            commission["reviews"].append(review)
            commission["best_candidate_id"] = body["best_candidate_id"]
            self._save(db, commission)
            self._record_request(db, owner, action, request_id, request, review)
            self._event(db, commission_id, "review_recorded", operation["id"], review_id=review["id"])
            return review

    def stop(self, owner, commission_id, reason, summary):
        _require(type(reason) is str and reason in STOP_REASONS,
                 "animation_method_commission_stop_reason_invalid")
        _require(type(summary) in (dict, str) and bool(summary),
                 "animation_method_commission_stop_summary_required")
        summary = _copy(summary)
        with self._transaction() as db:
            commission = self._commission(db, owner, commission_id)
            if commission["state"] in TERMINAL:
                _require(commission["stop_reason"] == reason and commission["summary"] == summary,
                         "animation_method_commission_stop_conflict", 409)
                return self._present(db, commission)
            _require(not self._active(db, commission_id),
                     "animation_method_operation_in_progress", 409)
            if reason == "goal_met":
                _require(any(row["outcome"] == "goal_met"
                             and row["best_candidate_id"] == commission["best_candidate_id"]
                             for row in commission["reviews"]),
                         "animation_method_commission_goal_evidence_required", 409)
            elif reason == "needs_evidence":
                _require((commission["reviews"] and commission["reviews"][-1].get(
                    "evidence", {}).get("gap_reason")) or commission["frozen"].get("review_origin"),
                    "effect_review_gap_required", 409)
            elif reason == "review_complete":
                _require(commission["reviews"] and (commission["frozen"].get("review_origin")
                    or commission["frozen"].get("review_checkpoint")), "effect_review_parent_required", 409)
            elif reason == "no_progress":
                candidates = {row["id"]: row for row in commission["candidates"]}
                strategies = set()
                for row in reversed(commission["reviews"]):
                    if row["outcome"] in {"improved", "goal_met"}:
                        break
                    if row["candidate_id"] in candidates:
                        strategies.add(digest(candidates[row["candidate_id"]]["strategy"]))
                _require(len(strategies) >= 2,
                         "animation_method_commission_stagnation_evidence_required", 409)
            elif reason == "budget_exhausted":
                usage = self._usage(db, commission_id)
                _require(self.clock() >= commission["deadline_at"]
                         or any(commission["budget"][k] > 0 and usage[k] >= commission["budget"][k]
                                for k in STAGES),
                         "animation_method_commission_budget_not_exhausted", 409)
            commission.update(state="failed" if reason == "failed" else
                              "cancelled" if reason == "cancelled" else "completed",
                              stop_reason=reason, summary=summary)
            self._save(db, commission)
            self._event(db, commission_id, "commission_stopped", reason=reason)
            return self._present(db, commission)

    def cancel(self, owner, commission_id):
        with self._transaction() as db:
            commission = self._commission(db, owner, commission_id)
            if commission["state"] in TERMINAL or commission["cancel_requested"]:
                return self._present(db, commission)
            commission["cancel_requested"] = True
            # Manim is a durable paid child in the resource ledger, not one of
            # the three outer operation stages. Let the service prove that
            # child stopped before marking this commission terminal.
            if self._active(db, commission_id) or commission['frozen'].get('resource_authoring'):
                commission["state"] = "cancelling"
            else:
                commission.update(state="cancelled", stop_reason="cancelled",
                                  summary={"reason": "developer_cancelled"})
            self._save(db, commission)
            self._event(db, commission_id, "commission_cancel_requested")
            return self._present(db, commission)
