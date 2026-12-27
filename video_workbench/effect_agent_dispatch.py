"""Effect-lab Agent admission. The SQLite operation ledger is the slot owner."""
from __future__ import annotations

from collections import OrderedDict
import os
import re
from threading import Lock
import time

from agent_service.contracts import ServiceError


AGENT_STAGES = frozenset({"creator", "review"})
_TERMINAL = frozenset({"completed", "failed", "cancelled", "released"})
_AGENT_FINAL = frozenset({"completed", "failed", "cancelled", "timed_out", "needs_input"})
_CODE = re.compile(r"[a-z][a-z0-9_]{0,79}")
_ACTIVE = "status NOT IN ('completed','failed','cancelled','released')"
_READY = "state IN ('queued','running') AND json_extract(document,'$.agent_wait') IS NOT NULL"
_RESERVED = "event='operation_reserved' AND json_extract(document,'$.stage') IN ('creator','review')"
INDEXES = (
    f"""CREATE INDEX IF NOT EXISTS method_active_operations_v1
        ON animation_method_commission_operations(commission_id,stage) WHERE {_ACTIVE}""",
    f"""CREATE INDEX IF NOT EXISTS method_wait_order_v1
        ON animation_method_commissions(json_extract(document,'$.agent_wait.sequence')) WHERE {_READY}""",
    f"""CREATE INDEX IF NOT EXISTS method_agent_reservations_v1
        ON animation_method_commission_events(sequence) WHERE {_RESERVED}""",
)


def configured_limit(value):
    if value is None:
        raw = os.environ.get("VIDEO_EFFECT_AGENT_LIMIT", "2")
        value = int(raw) if raw in {"0", "1", "2", "3"} else None
    if type(value) is not int or value not in range(4):
        raise ServiceError("animation_method_agent_limit_invalid", 503)
    return value


def next_turn(db, now, *, incoming=None, stage=None):
    """Choose the oldest eligible review, yielding every third turn to a waiting author.

    Call inside the reservation transaction. Count unknown submissions and pending
    cancellations until reconciliation, including operations from before rollout.
    An incoming stage joins the tail without persisting a placeholder operation.
    """
    occupied = db.execute(f"""SELECT count(*) FROM animation_method_commission_operations
        WHERE {_ACTIVE} AND stage IN ('creator','review')""").fetchone()[0]
    if incoming and occupied >= incoming["agent_limit"]:
        return None
    if occupied >= 3:
        return None
    heads = {}
    for row in db.execute(f"""SELECT id,json_extract(document,'$.agent_wait.stage') AS stage
        FROM animation_method_commissions WHERE {_READY}
        AND json_extract(document,'$.agent_limit')>?
        AND json_extract(document,'$.deadline_at')>=?
        ORDER BY json_extract(document,'$.agent_wait.sequence')""", (occupied, now + 30)):
        heads.setdefault(row["stage"], row["id"])
        if len(heads) == 2:
            break
    if incoming:
        heads.setdefault(stage, incoming["id"])
    if len(heads) < 2:
        return next(iter(heads.values()), None)
    recent = [row[0] for row in db.execute(f"""SELECT json_extract(document,'$.stage')
        FROM animation_method_commission_events WHERE {_RESERVED} ORDER BY sequence DESC LIMIT 2""")]
    return heads["creator" if recent == ["review", "review"] else "review"]


def pending(db, now, limit):
    # A full first page of blocked waiters must never hide the job holding
    # the last slot or the eligible head of the other queue.
    turn = next_turn(db, now)
    return [dict(row) for row in db.execute(f"""SELECT id,owner,state FROM animation_method_commissions c
        WHERE state IN ('queued','running','cancelling')
        ORDER BY CASE
          WHEN state='cancelling' OR EXISTS (SELECT 1 FROM animation_method_commission_operations
            WHERE {_ACTIVE} AND commission_id=c.id) THEN 0
          WHEN id=? OR json_extract(document,'$.deadline_at')<? THEN 1
          WHEN json_extract(document,'$.agent_wait') IS NULL THEN 2
          ELSE 3 END, rowid LIMIT ?""", (turn, now + 30, limit))]


def _seconds(start, end):
    if (type(start) in (int, float) and type(end) in (int, float)
            and 0 <= start <= end < 1e12):
        return round(end - start, 3)
    return None


class PollIntervals:
    """Measure gaps within one worker. Never count a restart as a delayed poll."""

    def __init__(self):
        self._ticks = OrderedDict()
        self._lock = Lock()

    def observe(self, operation_id, final):
        with self._lock:
            now = time.monotonic()
            before, largest = self._ticks.pop(operation_id, (None, None))
            if before is not None:
                largest = max(largest or 0, round(now - before, 3))
            if not final:
                self._ticks[operation_id] = now, largest
                if len(self._ticks) > 128:
                    self._ticks.popitem(last=False)
            return largest


def observation(previous, job, now):
    """Project a bounded timing summary. Never copy model input, output or errors."""
    state = job.get("state")
    if type(state) is not str or state not in _AGENT_FINAL | {
            "queued", "starting", "running", "cancelling", "quarantined"}:
        return previous
    cursor = job.get("event_cursor")
    if previous.get("state") in _AGENT_FINAL and previous["state"] != state:
        return previous
    current = dict(previous, state=state)
    if type(cursor) is int and 0 <= cursor < 2**31:
        if cursor < previous.get("cursor", 0):
            return previous
        current["cursor"] = cursor
    attempt = job.get("attempt")
    identifier = attempt.get("attempt_id") if type(attempt) is dict else None
    if type(identifier) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identifier):
        current["attempt_id"] = identifier
    code = job.get("error_code")
    if type(code) is str and _CODE.fullmatch(code):
        current["error_code"] = code
    evidence = job.get("usage_evidence")
    count = evidence.get("request_count") if type(evidence) is dict else None
    if type(count) is int and 0 <= count < 2**31:
        current["model_request_count"] = count
    requests = evidence.get("requests") if type(evidence) is dict else None
    if type(requests) is list and 0 < len(requests) <= 1024 and type(requests[-1]) is dict:
        latest = requests[-1]
        if latest.get("attempt_id") == current.get("attempt_id") and current.get("attempt_id"):
            status = latest.get("status")
            current["last_request_status"] = status if type(status) is int and 100 <= status <= 599 else None
            if latest.get("state") in ("admitted", "complete"):
                current["last_request_state"] = latest["state"]
    if _seconds(0, job.get("created_at")) is not None:
        current["created_at"] = job["created_at"]
    timing = job.get("effect_timing")
    if type(timing) is dict:
        for key in ("starting_at", "running_at", "first_request_at", "last_request_at",
                    "manifest_at", "terminal_at"):
            if _seconds(current.get("created_at"), timing.get(key)) is not None:
                current[key] = timing[key]
    if state in _AGENT_FINAL:
        current.setdefault("retrieved_at", now)
    return current


def _stage(op, now):
    finished = op["status"] in _TERMINAL
    end = op["updated_at"] if finished else now
    reused = "reused_from" in op
    agent = {} if reused else op.get("agent_observation", {})
    state = agent.get("state")
    terminal = agent.get("terminal_at")
    created, starting, running = (agent.get(k) for k in ("created_at", "starting_at", "running_at"))
    error = agent.get("error_code") or op.get("error")
    return dict(operation_id=op["id"], stage=op["stage"], status=op["status"],
        job_id=op.get("job_id"), agent_state=state, attempt_id=agent.get("attempt_id"),
        wait_seconds=None if reused else op.get("wait_seconds"),
        elapsed_seconds=None if reused else _seconds(op.get("created_at"), end),
        agent_elapsed_seconds=_seconds(created, terminal),
        queue_seconds=_seconds(created, starting), startup_seconds=_seconds(starting, running),
        runtime_seconds=_seconds(running, terminal),
        retrieval_seconds=_seconds(terminal, agent.get("retrieved_at")),
        max_poll_interval_seconds=agent.get("max_poll_interval_seconds"),
        render_blocked_seconds=op.get("render_blocked_seconds"),
        model_request_count=agent.get("model_request_count"),
        last_request_status=agent.get("last_request_status"),
        last_request_state=agent.get("last_request_state"),
        agent_timing={k: agent[k] for k in ("created_at", "starting_at", "running_at",
            "first_request_at", "last_request_at", "manifest_at", "terminal_at", "retrieved_at") if k in agent},
        error_code=error if type(error) is str and _CODE.fullmatch(error) else None)


def detail(run, now):
    wait = run.get("agent_wait")
    waiting = (dict(stage=wait["stage"], since=wait["since"],
                    wait_seconds=_seconds(wait["since"], now)) if wait else None)
    return dict(agent_dispatch=dict(limit=run.get("agent_limit"), waiting=waiting,
        stages=[_stage(op, now) for op in run["operations"]]))
