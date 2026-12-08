"""Pure candidate lifecycle transitions; persistence owns event replacement.

``day_start`` is a non-recursive snapshot of the state before the current day.
It allows corrected inputs to replace that day's observation without counting
the day twice. Persist this field with the episode. If a correction returns
None, a provisional first entry that day has been undone; callers must replace
the prior day's transition/events atomically rather than append both versions.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date
import hashlib
import json
import re


HARD_FAILURE_REASONS = frozenset({
    "outside_main_board", "financial_industry_excluded", "listing_less_than_one_year",
    "is_st", "is_delisting", "is_delisted", "amount_median_below_threshold",
    "ttm_profit_not_positive", "ttm_cashflow_not_positive",
    "annual_profit_or_cashflow_not_positive", "roe_percentile_below_0_60",
    "cash_conversion_below_0_8",
})
SOFT_FAILURE_REASONS = frozenset({
    "trend_condition_failed", "industry_relative_return_not_positive",
    "pe_above_positive_industry_median_or_invalid", "debt_above_industry_median",
})
_STATES = {"active", "weak", "missing", "suspended", "exited"}
_STATUSES = {"qualified", "excluded", "missing", "suspended"}
_CODE = re.compile(r"\d{6}\.(?:SH|SZ)\Z")


def _day(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field}: ISO date required")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field}: ISO date required") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field}: YYYY-MM-DD required")
    return parsed


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}: non-empty string required")
    return value


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False).encode("utf-8")).hexdigest()


def _baseline(previous):
    if previous is None:
        return None
    return {key: deepcopy(value) for key, value in previous.items() if key != "day_start"}


def _validate_previous(previous, code, pool, trade_day):
    if not isinstance(previous, dict):
        raise ValueError("previous: object required")
    _text(previous.get("id"), "previous.id")
    _text(previous.get("rule_version"), "previous.rule_version")
    if previous.get("code") != code or previous.get("pool") != pool:
        raise ValueError("previous: stock or pool identity mismatch")
    if previous.get("state") not in _STATES:
        raise ValueError("previous.state: unknown state")
    entered = _day(previous.get("entered_on"), "previous.entered_on")
    last = _day(previous.get("last_trade_date"), "previous.last_trade_date")
    if entered > last or last > trade_day:
        raise ValueError("trade_date: observation dates cannot go backwards")
    count = previous.get("soft_failure_count", 0)
    if type(count) is not int or not 0 <= count <= 3:
        raise ValueError("previous.soft_failure_count: integer from zero to three required")
    exited = previous.get("exited_on")
    if previous["state"] == "exited":
        if exited is None or not entered <= _day(exited, "previous.exited_on") <= last:
            raise ValueError("previous.exited_on: valid exit date required")
    elif exited is not None:
        raise ValueError("previous.exited_on: active episode cannot have an exit date")


def transition_episode(previous: dict | None, diagnostic: dict, *, trade_date: str,
                       rule_version: str, run_id: str) -> tuple[dict | None, list[dict]]:
    """Observe one stock/pool on one trading day without mutating inputs.

    A same-day identical decision is a no-op. A changed decision needs a new
    run identity and is recalculated from ``day_start``. Missing/suspended
    observations neither increment nor reset the existing soft-failure count;
    a qualified observation resets it. The caller supplies actual trading days.
    ``rule_version`` on the episode remains its entry version; later decisions
    record their version in ``last_rule_version`` and in the event.
    """
    trade_day = _day(trade_date, "trade_date")
    _text(rule_version, "rule_version")
    _text(run_id, "run_id")
    if not isinstance(diagnostic, dict):
        raise ValueError("diagnostic: object required")
    code = diagnostic.get("code")
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        raise ValueError("diagnostic.code: normalized SH/SZ code required")
    pool, status = diagnostic.get("pool"), diagnostic.get("status")
    if pool not in ("B", "C") or status not in _STATUSES:
        raise ValueError("diagnostic: unknown pool or status")
    reasons = diagnostic.get("reasons", [])
    if not isinstance(reasons, list) or any(not isinstance(item, str) or not item for item in reasons):
        raise ValueError("diagnostic.reasons: non-empty reason strings required")
    reasons = sorted(set(reasons))
    if status == "qualified" and reasons:
        raise ValueError("diagnostic: qualified observation cannot have failure reasons")
    if status == "excluded" and (not reasons or set(reasons) - HARD_FAILURE_REASONS - SOFT_FAILURE_REASONS):
        raise ValueError("diagnostic: excluded reason has no declared lifecycle mapping")
    decision = {"code": code, "pool": pool, "status": status, "reasons": reasons}
    digest = _hash({"diagnostic": decision, "rule_version": rule_version})
    if previous is not None:
        _validate_previous(previous, code, pool, trade_day)
        if previous["last_trade_date"] == trade_date:
            if previous.get("last_observation_digest") == digest:
                return deepcopy(previous), []
            if previous.get("last_run_id") == run_id:
                raise ValueError("run_id: conflicting same-day observation")
            if "day_start" not in previous:
                raise ValueError("previous.day_start: required to correct a same-day observation")
            previous = deepcopy(previous["day_start"])
            if previous is not None:
                _validate_previous(previous, code, pool, trade_day)
                if previous["last_trade_date"] >= trade_date:
                    raise ValueError("previous.day_start: must precede corrected day")

    start = _baseline(previous)
    events = []
    if previous is None or previous["state"] == "exited":
        if status != "qualified":
            if previous is None:
                return None, []
            episode = deepcopy(previous)
        else:
            episode = {
                "schema_version": "stock-episode.v1",
                "id": _hash([run_id, code, pool, trade_date])[:32],
                "code": code, "pool": pool, "state": "active", "entered_on": trade_date,
                "exited_on": None, "soft_failure_count": 0, "rule_version": rule_version,
                "entry_run_id": run_id,
                "previous_episode_id": previous["id"] if previous is not None else None,
            }
            events.append(("entered", ["qualified"]))
    else:
        episode = deepcopy(previous)
        old_state = episode["state"]
        if status == "qualified":
            episode.update(state="active", soft_failure_count=0, exited_on=None)
            if old_state != "active":
                events.append(("restored", ["qualified"]))
        elif status in ("missing", "suspended"):
            episode["state"] = status
            if old_state != status or episode.get("last_diagnostic", {}).get("reasons") != reasons:
                events.append(("data_missing" if status == "missing" else "paused",
                               reasons or ["data_unavailable" if status == "missing" else "trading_suspended"]))
        elif set(reasons) & HARD_FAILURE_REASONS:
            episode.update(state="exited", exited_on=trade_date)
            events.extend((("hard_failure", reasons), ("exited", reasons)))
        else:
            count = episode.get("soft_failure_count", 0) + 1
            episode["soft_failure_count"] = count
            if old_state in ("missing", "suspended"):
                events.append(("restored", ["observation_available_conditions_unmet"]))
            if count >= 3:
                episode.update(state="exited", exited_on=trade_date)
                events.append(("exited", reasons))
            else:
                episode["state"] = "weak"
                if old_state != "weak" or episode.get("last_diagnostic", {}).get("reasons") != reasons:
                    events.append(("weakened", reasons))

    episode.update(last_trade_date=trade_date, last_rule_version=rule_version, last_run_id=run_id,
                   last_diagnostic=decision, last_observation_digest=digest, day_start=start)
    rendered = []
    for event_type, event_reasons in events:
        rendered.append({
            "id": _hash([episode["id"], trade_date, event_type, digest])[:32],
            "type": event_type, "episode_id": episode["id"], "code": code, "pool": pool,
            "trade_date": trade_date, "run_id": run_id, "rule_version": rule_version,
            "reason": event_reasons[0], "reasons": list(event_reasons),
            "research_state_change_only": True,
        })
    return episode, rendered
