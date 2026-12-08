"""Fixed-horizon signal observations using supplied total-return prices.

No trading, portfolio or execution simulation is performed. The caller must
provide a complete exchange calendar and correctly adjusted total-return data;
this module cannot attest to upstream corporate actions or source authenticity.
Date-only as_of means that date's end in Asia/Shanghai. A timestamp must be
timezone-aware; same-day daily closes become visible at 15:00 China time.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import math
import re
from statistics import fmean, median


HORIZONS = {"B": (20, 60), "C": (120, 250)}
PRICE_BASIS = "total-return-v1"
_CHINA = timezone(timedelta(hours=8))
_CLOSE = time(15)
_STATUSES = {"evaluated", "unmatured", "not_evaluable"}
_CODE = re.compile(r"\d{6}\.(?:SH|SZ)\Z")
_QUOTE_FIELDS = ("open", "high", "low", "close", "volume", "amount")
_BAR_SOURCE_FIELDS = {"source_id", "source_url", "available_at"}
MAX_BARS = 200_000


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


def _as_of(value):
    if not isinstance(value, str):
        raise ValueError("as_of: ISO date or aware timestamp required")
    if len(value) == 10:
        return datetime.combine(_day(value, "as_of"), time.max, _CHINA)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("as_of: ISO date or aware timestamp required") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("as_of: explicit timezone required")
    return parsed.astimezone(_CHINA)


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}: non-empty string required")
    return value


def _number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _identity(signal):
    explicit = signal.get("id", signal.get("episode_id"))
    if explicit is not None:
        return _text(explicit, "signal.id")
    body = [signal["code"], signal["pool"], signal["entered_on"], signal.get("rule_version")]
    return hashlib.sha256(json.dumps(body, separators=(",", ":")).encode()).hexdigest()[:32]


def validate_market_data(payload: dict) -> tuple[list[str], list[dict]]:
    """Validate import structure, retaining missing quotes and source metadata.

    Open and close keys are required but may be null: a missing quote is an
    observation gap, never a zero price. Other OHLC fields may be omitted/null.
    The declaration of total-return adjustment is not source verification.
    """
    if not isinstance(payload, dict):
        raise ValueError("market_data: object required")
    try:
        json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("market_data: finite JSON-compatible values required") from exc
    calendar = payload.get("calendar")
    if not isinstance(calendar, list) or not calendar:
        raise ValueError("calendar: non-empty ordered list required")
    parsed = [_day(day, "calendar") for day in calendar]
    if any(left >= right for left, right in zip(parsed, parsed[1:])):
        raise ValueError("calendar: dates must be unique and strictly increasing")
    bars = payload.get("bars")
    if not isinstance(bars, list) or len(bars) > MAX_BARS:
        raise ValueError(f"bars: list of at most {MAX_BARS} observations required")
    known_dates, seen = set(calendar), set()
    for offset, bar in enumerate(bars):
        path = f"bars[{offset}]"
        if not isinstance(bar, dict):
            raise ValueError(f"{path}: object required")
        code = bar.get("code")
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            raise ValueError(f"{path}.code: normalized SH/SZ code required")
        _day(bar.get("date"), path + ".date")
        if bar["date"] not in known_dates:
            raise ValueError(f"{path}.date: absent from calendar")
        identity = (code, bar["date"])
        if identity in seen:
            raise ValueError(f"{path}: duplicate code/date")
        seen.add(identity)
        if bar.get("price_basis") != PRICE_BASIS:
            raise ValueError(f"{path}.price_basis: {PRICE_BASIS} required")
        for field in ("open", "close"):
            if field not in bar:
                raise ValueError(f"{path}.{field}: explicit quote or null required")
        for field in ("open", "high", "low", "close"):
            value = bar.get(field)
            if value is not None and (not _number(value) or value <= 0):
                raise ValueError(f"{path}.{field}: positive finite number or null required")
        prices = [bar[key] for key in ("open", "high", "low", "close") if bar.get(key) is not None]
        if bar.get("high") is not None and any(value > bar["high"] for value in prices):
            raise ValueError(f"{path}.high: must contain supplied OHLC values")
        if bar.get("low") is not None and any(value < bar["low"] for value in prices):
            raise ValueError(f"{path}.low: must contain supplied OHLC values")
        for field in ("volume", "amount"):
            value = bar.get(field)
            if value is not None and (not _number(value) or value < 0):
                raise ValueError(f"{path}.{field}: nonnegative finite number or null required")
        if "is_suspended" in bar and type(bar["is_suspended"]) is not bool:
            raise ValueError(f"{path}.is_suspended: boolean required")
        if "source_id" in bar:
            _text(bar["source_id"], path + ".source_id")
        if "available_at" in bar:
            value = bar["available_at"]
            if not isinstance(value, str) or "T" not in value:
                raise ValueError(f"{path}.available_at: aware timestamp required")
            _as_of(value)
    return list(calendar), deepcopy(bars)


def _visible_prices(prices, codes, dates, cutoff, observed_at):
    if not isinstance(prices, list):
        raise ValueError("prices: list required")
    for row in prices:
        if not isinstance(row, dict):
            raise ValueError("prices: object rows required")
        if row.get("code") not in codes:
            continue
        day = _day(row.get("date"), "prices.date")
        # In particular, never validate/use future values as if already known.
        if day > cutoff or row["date"] not in dates:
            continue
        available_at = None
        if "available_at" in row:
            available = row["available_at"]
            if not isinstance(available, str) or "T" not in available:
                raise ValueError("prices.available_at: aware timestamp required")
            available_at = _as_of(available)
            if available_at > observed_at:
                continue
        yield (row["code"], row["date"]), available_at, row


def _fills_quotes(original, completion):
    return (
        any(original.get(field) is None and completion.get(field) is not None for field in _QUOTE_FIELDS)
        and all(completion.get(field) == value for field, value in original.items()
                if field not in _BAR_SOURCE_FIELDS and value is not None)
    )


def _price_index(prices, bar_revisions, codes, dates, cutoff, observed_at):
    visible = (codes, dates, cutoff, observed_at)
    latest = {}
    for key, available_at, row in _visible_prices(prices, *visible):
        if key in latest:
            raise ValueError("prices: duplicate code/date observation")
        latest[key] = available_at, row
    if bar_revisions is not None:
        versions = {(key, available_at): row for key, (available_at, row) in latest.items()}
        for key, available_at, row in _visible_prices(bar_revisions, *visible):
            version_key = key, available_at
            prior = versions.setdefault(version_key, row)
            if prior != row:
                # Legacy imports permitted fills with the original availability instant.
                if _fills_quotes(row, prior):
                    row = prior
                elif not _fills_quotes(prior, row):
                    raise ValueError("prices: conflicting versions at the same availability time")
                versions[version_key] = row
            previous = latest.get(key)
            if previous is None or available_at == previous[0] or (
                available_at is not None and (previous[0] is None or available_at > previous[0])
            ):
                latest[key] = available_at, row
    return {key: row for key, (_, row) in latest.items()}


def _path(code, window, index):
    reasons, flags, values = [], [], []
    start = index.get((code, window[0]))
    if start is None:
        reasons.append("start_price_missing")
        opening = None
    else:
        opening = start.get("open")
        if not _number(opening) or opening <= 0:
            reasons.append("start_open_missing_or_invalid")
            opening = None
    for offset, day in enumerate(window):
        row = index.get((code, day))
        position = "end" if offset == len(window) - 1 else "intermediate"
        if row is None:
            reasons.append(position + "_price_missing")
            continue
        if row.get("price_basis") != PRICE_BASIS:
            reasons.append("total_return_basis_unavailable")
        suspended = row.get("is_suspended", False)
        if type(suspended) is not bool:
            reasons.append("suspension_state_invalid")
        elif suspended:
            reasons.append("suspended_price_observation")
        closing = row.get("close")
        if not _number(closing) or closing <= 0:
            reasons.append(position + "_close_missing_or_invalid")
        else:
            values.append(closing)
        for flag in ("is_limit_up", "is_limit_down"):
            if row.get(flag) is True:
                flags.append({"date": day, "type": flag})
    result = {"status": "not_evaluable", "reasons": sorted(set(reasons)),
              "return": None, "max_drawdown": None, "entry_open": opening,
              "end_close": None, "trading_state_flags": flags}
    if reasons:
        return result
    gain = values[-1] / opening - 1
    if not _number(gain):
        result["reasons"] = ["return_not_finite"]
        return result
    peak, drawdown = opening, 0.0
    for value in values:
        peak = max(peak, value)
        drawdown = max(drawdown, 1 - value / peak)
    result.update(status="evaluated", reasons=[], **{"return": gain},
                  max_drawdown=drawdown, end_close=values[-1])
    return result


def _benchmark(members, window, index):
    result = {"kind": "frozen-equal-weight-reference", "members": members,
              "member_count": len(members), "evaluated_member_count": 0,
              "coverage_ratio": 0.0 if members else None, "return": None,
              "observed_subset_return": None, "missing_members": [],
              "status": "unavailable" if not members else "incomplete"}
    returns = []
    for code in members:
        observed = _path(code, window, index)
        if observed["status"] == "evaluated":
            returns.append(observed["return"])
        else:
            result["missing_members"].append({"code": code, "reasons": observed["reasons"]})
    result["evaluated_member_count"] = len(returns)
    if members:
        result["coverage_ratio"] = len(returns) / len(members)
    if returns:
        # Average scaled terms avoids overflow of a large intermediate sum.
        mean = math.fsum(value / len(returns) for value in returns)
        if not _number(mean):
            result["status"] = "not_evaluable"
            return result
        result["observed_subset_return"] = mean
        if len(returns) == len(members):
            result.update(status="complete", **{"return": mean})
    return result


def evaluate_signal(signal: dict, calendar: list[str], prices: list[dict], *,
                    as_of: str, benchmark_members: list[str] | None = None,
                    bar_revisions: list[dict] | None = None) -> list[dict]:
    """Observe the original entry at two independent, pool-specific horizons.

    ``exited_on`` and later pool membership have no effect on the window.
    Missing any required close keeps the signal in the denominator with an
    explicit reason. A suspended supplied price is conservatively unavailable;
    this function does not carry forward stale prices. An incomplete future
    calendar produces an unmatured row with no invented end date.
    When immutable bar revisions are provided, use the latest version visible
    at the cutoff for each trading day, including each benchmark member.
    """
    if not isinstance(signal, dict):
        raise ValueError("signal: object required")
    code = _text(signal.get("code"), "signal.code")
    pool = signal.get("pool")
    if pool not in HORIZONS:
        raise ValueError("signal.pool: B or C required")
    entered = _day(signal.get("entered_on"), "signal.entered_on")
    observed_at = _as_of(as_of)
    if entered > observed_at.date():
        raise ValueError("signal.entered_on: future signal cannot be evaluated")
    if not isinstance(calendar, list) or not calendar:
        raise ValueError("calendar: non-empty ordered trading-date list required")
    parsed = [_day(day, "calendar") for day in calendar]
    if any(left >= right for left, right in zip(parsed, parsed[1:])):
        raise ValueError("calendar: dates must be unique and strictly increasing")
    if signal["entered_on"] not in calendar:
        raise ValueError("signal.entered_on: absent from supplied trading calendar")
    members = [] if benchmark_members is None else benchmark_members
    if not isinstance(members, list):
        raise ValueError("benchmark_members: frozen list required")
    for member in members:
        _text(member, "benchmark_members")
    if len(set(members)) != len(members):
        raise ValueError("benchmark_members: duplicate member")
    members = sorted(members)
    entry_index = calendar.index(signal["entered_on"])
    final_visible = observed_at.date()
    if observed_at.timetz().replace(tzinfo=None) < _CLOSE:
        final_visible -= timedelta(days=1)
    relevant_dates = set(calendar[entry_index + 1: entry_index + max(HORIZONS[pool]) + 1])
    index = _price_index(prices, bar_revisions, {code, *members}, relevant_dates, final_visible, observed_at)
    records = []
    for horizon in HORIZONS[pool]:
        end_index = entry_index + horizon
        start_date = calendar[entry_index + 1] if entry_index + 1 < len(calendar) else None
        end_date = calendar[end_index] if end_index < len(calendar) else None
        row = {"schema_version": "stock-signal-evaluation.v1", "signal_id": _identity(signal),
               "code": code, "pool": pool, "entered_on": signal["entered_on"],
               "rule_version": signal.get("rule_version"), "snapshot_id": signal.get("snapshot_id"),
               "horizon": horizon, "start_date": start_date, "end_date": end_date,
               "as_of": as_of, "price_basis": PRICE_BASIS, "status": "unmatured",
               "reasons": [], "return": None, "max_drawdown": None, "excess_return": None,
               "entry_open": None, "end_close": None, "trading_state_flags": [],
               "reference_prices_only": True, "trading_simulation": False,
               "benchmark": {"kind": "frozen-equal-weight-reference", "members": list(members),
                             "member_count": len(members), "evaluated_member_count": 0,
                             "coverage_ratio": None, "return": None, "observed_subset_return": None,
                             "missing_members": [], "status": "unmatured"}}
        if end_date is None:
            row["reasons"] = ["horizon_calendar_incomplete"]
        elif _day(end_date, "end_date") > final_visible:
            row["reasons"] = ["horizon_not_reached"]
        else:
            window = calendar[entry_index + 1: end_index + 1]
            row.update(_path(code, window, index))
            row["benchmark"] = _benchmark(list(members), window, index)
            if row["status"] == "evaluated" and row["benchmark"]["status"] == "complete":
                excess = row["return"] - row["benchmark"]["return"]
                if _number(excess):
                    row["excess_return"] = excess
        records.append(row)
    return records


def _summary(rows):
    statuses = Counter(row["status"] for row in rows)
    evaluated = [row for row in rows if row["status"] == "evaluated"]
    matured = statuses["evaluated"] + statuses["not_evaluable"]
    returns = [row["return"] for row in evaluated]
    excesses = [row["excess_return"] for row in evaluated if row.get("excess_return") is not None]
    drawdowns = [row["max_drawdown"] for row in evaluated]
    reasons = Counter(reason for row in rows for reason in row.get("reasons", []))
    return {"event_count": len(rows), "unique_stock_count": len({row["code"] for row in rows}),
            "matured_count": matured, "evaluated_count": statuses["evaluated"],
            "unmatured_count": statuses["unmatured"], "not_evaluable_count": statuses["not_evaluable"],
            "evaluation_coverage_ratio": len(evaluated) / matured if matured else None,
            "excess_return_count": len(excesses),
            "mean_return": fmean(returns) if returns else None,
            "median_return": median(returns) if returns else None,
            "mean_excess_return": fmean(excesses) if excesses else None,
            "mean_max_drawdown": fmean(drawdowns) if drawdowns else None,
            "worst_max_drawdown": max(drawdowns) if drawdowns else None,
            "reason_counts": dict(sorted(reasons.items()))}


def summarize_evaluations(records: list[dict]) -> dict:
    """Summarize each pool/horizon/version separately with retained denominators.

    Later as_of revisions replace earlier observations of the same signal and
    horizon. Monthly-first selection is by stock/pool/entry-month, independent
    of performance or maturity, so unavailable first entries are never replaced
    by a later favorable entry. All episodes remain counted separately.
    """
    if not isinstance(records, list):
        raise ValueError("records: list required")
    latest = {}
    for row in records:
        if not isinstance(row, dict) or row.get("schema_version") != "stock-signal-evaluation.v1":
            raise ValueError("records: stock-signal-evaluation.v1 objects required")
        for field in ("signal_id", "code"):
            _text(row.get(field), "records." + field)
        pool, horizon = row.get("pool"), row.get("horizon")
        if pool not in HORIZONS or type(horizon) is not int or horizon not in HORIZONS[pool]:
            raise ValueError("records: horizon does not belong to pool")
        _day(row.get("entered_on"), "records.entered_on")
        if row.get("status") not in _STATUSES:
            raise ValueError("records.status: unknown evaluation status")
        if row["status"] == "evaluated":
            if not _number(row.get("return")) or not _number(row.get("max_drawdown")):
                raise ValueError("records: evaluated record requires finite metrics")
            if row.get("excess_return") is not None and not _number(row["excess_return"]):
                raise ValueError("records.excess_return: finite number required")
        observed = _as_of(row.get("as_of"))
        key = (row["signal_id"], pool, horizon, row.get("rule_version"))
        prior = latest.get(key)
        if prior is not None:
            if (prior["code"], prior["entered_on"]) != (row["code"], row["entered_on"]):
                raise ValueError("records: signal identity changed")
            previous_time = _as_of(prior["as_of"])
            if previous_time == observed and prior != row:
                raise ValueError("records: conflicting observations at same as_of")
            if previous_time >= observed:
                continue
        latest[key] = row
    first_by_month = {}
    for row in latest.values():
        month_key = (row["code"], row["pool"], row["entered_on"][:7])
        candidate = (row["entered_on"], row["signal_id"])
        first_by_month[month_key] = min(first_by_month.get(month_key, candidate), candidate)
    grouped = defaultdict(list)
    for row in latest.values():
        grouped[(row["pool"], row["horizon"], row.get("rule_version"))].append(row)
    groups = []
    for (pool, horizon, version), rows in sorted(grouped.items(), key=lambda item: (
            item[0][0], item[0][1], item[0][2] or "")):
        rows.sort(key=lambda row: (row["entered_on"], row["code"], row["signal_id"]))
        selected = [row for row in rows if first_by_month[(row["code"], pool, row["entered_on"][:7])]
                    == (row["entered_on"], row["signal_id"])]
        groups.append({"pool": pool, "horizon": horizon, "rule_version": version,
                       "all_events": _summary(rows), "monthly_first_entries": _summary(selected),
                       "repeated_month_entries": len(rows) - len(selected),
                       "monthly_first_signal_ids": [row["signal_id"] for row in selected]})
    return {"schema_version": "stock-signal-summary.v1", "input_record_count": len(records),
            "evaluation_count": len(latest),
            "event_count": len({row["signal_id"] for row in latest.values()}),
            "unique_stock_count": len({row["code"] for row in latest.values()}),
            "groups": groups, "observations_independent": False,
            "reference_prices_only": True, "trading_simulation": False}
