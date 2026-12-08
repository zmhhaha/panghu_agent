"""Build the v1 feature contract from dated, source-labelled observations.

This boundary verifies structure, availability, periods and arithmetic. It does
not certify a provider's claim that a series includes every corporate action.
Raw and qfq prices are intentionally not promoted to total-return-v1.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import date, datetime
from decimal import Context, Decimal, localcontext
import hashlib
import math
from statistics import fmean
from zoneinfo import ZoneInfo

from .contracts import SCHEMA_VERSION, validate_snapshot
from .financials import (
    ATTRIBUTABLE, CONSOLIDATED, NET_PROFIT, OPERATING_CASH_FLOW,
    WEIGHTED_AVERAGE_ROE, FinancialDataError, FinancialPeriod,
    calculate_ttm, select_as_of_versions,
)
from .providers import normalize_code


FEATURE_BUILDER_VERSION = "stock-raw-features.v1"
PRICE_BASIS = "total-return-v1"
SUSPENSION_POLICY = "explicit-calendar-row-and-total-return-close-required.v1"
_CHINA = ZoneInfo("Asia/Shanghai")
_AMOUNT_UNITS = {"CNY": 1, "yuan": 1, "base": 1, "CNY_10000": 10_000,
                 "ten_thousand": 10_000, "万元": 10_000, "亿元": 100_000_000}
_META = ("code", "name", "exchange", "board", "industry", "listing_date", "status_known",
         "is_financial", "is_st", "is_delisting", "is_delisted", "is_suspended",
         "available_at", "source_id", "qualification_reason", "qualification_date")


def _day(value) -> date:
    if isinstance(value, datetime):
        raise ValueError("calendar dates must not be datetimes")
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("expected YYYY-MM-DD date")
    return date.fromisoformat(value)


def _instant(value) -> datetime:
    if isinstance(value, str):
        if "T" not in value:
            raise ValueError("timestamp must use ISO format with T and timezone")
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must include an explicit timezone")
    return value


def _number(value, *, nonnegative=False, positive=False):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("raw numeric values must be finite numbers, not bool or text")
    result = float(value)
    if not math.isfinite(result) or (nonnegative and result < 0) or (positive and result <= 0):
        raise ValueError("raw numeric value is outside its finite domain")
    return result


def _amount(value, unit):
    if unit not in _AMOUNT_UNITS:
        raise ValueError(f"unknown amount unit: {unit!r}")
    result = _number(value, nonnegative=True)
    return None if result is None else _number(result * _AMOUNT_UNITS[unit], nonnegative=True)


def _jsonable(value):
    if isinstance(value, FinancialPeriod):
        value = asdict(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    return deepcopy(value)


def _source_index(bundle):
    sources = bundle.get("sources", [])
    if not isinstance(sources, list):
        raise ValueError("sources must be a list")
    result = {}
    for source in sources:
        if not isinstance(source, dict) or not isinstance(source.get("source_id"), str) or not source["source_id"]:
            raise ValueError("source evidence requires source_id")
        if source["source_id"] in result:
            raise ValueError("duplicate source evidence identity")
        if "raw_content" in source or "raw_sha256" in source:
            raw = source.get("raw_content")
            if not isinstance(raw, str) or hashlib.sha256(raw.encode("utf-8")).hexdigest() != source.get("raw_sha256"):
                raise ValueError("raw source digest mismatch")
        for field in ("fetched_at", "published_at"):
            if source.get(field) is not None:
                _instant(source[field])
        result[source["source_id"]] = source
    return result


def _record_sources(record):
    source_id = record.get("source_id")
    if not isinstance(source_id, str) or not source_id:
        raise ValueError("raw record requires source_id")
    dependencies = record.get("input_source_ids", [])
    if not isinstance(dependencies, list) or any(not isinstance(item, str) or not item for item in dependencies):
        raise ValueError("input_source_ids must be a list of non-empty strings")
    return {source_id, *dependencies}


def _availability(record, sources):
    available = _instant(record.get("available_at"))
    for source_id in _record_sources(record):
        if sources and source_id not in sources:
            raise ValueError(f"source evidence is absent for {source_id}")
        source = sources.get(source_id, {})
        for field in ("fetched_at", "published_at"):
            if source.get(field) is not None and _instant(source[field]) > available:
                raise ValueError(f"record availability predates source {field}")
    return available


def _parse_financial(raw, sources):
    if not isinstance(raw, dict):
        raise ValueError("financial records require an object with period/source_id/available_at")
    available = _availability(raw, sources)
    supplied = raw.get("period", raw)
    if isinstance(supplied, FinancialPeriod):
        period = supplied
    elif isinstance(supplied, dict):
        fields = {key: supplied[key] for key in (
            "ticker", "metric", "currency", "scope", "period_start", "period_end",
            "disclosed_at", "value", "version_id", "unit", "acquired_at"
        ) if key in supplied}
        for key in ("period_start", "period_end"):
            if key in fields:
                fields[key] = _day(fields[key])
        for key in ("disclosed_at", "acquired_at"):
            if fields.get(key) is not None:
                fields[key] = _instant(fields[key])
        period = FinancialPeriod(**fields)
    else:
        raise ValueError("period must be FinancialPeriod or a serialized financial object")
    if available < period.disclosed_at:
        raise ValueError("financial availability predates its disclosure")
    acquired = max(available, period.acquired_at) if period.acquired_at is not None else available
    if period.currency != "CNY":
        raise ValueError("financial currency must be CNY; FX conversion is not inferred")
    if period.metric == WEIGHTED_AVERAGE_ROE:
        if period.unit not in ("ratio", "percent"):
            raise ValueError("ROE unit must explicitly be ratio or percent")
        multiplier, unit = Decimal("0.01") if period.unit == "percent" else Decimal(1), "ratio"
    else:
        if period.unit not in _AMOUNT_UNITS:
            raise ValueError("financial amount unit is unknown")
        multiplier, unit = Decimal(_AMOUNT_UNITS[period.unit]), "base"
    with localcontext(Context(prec=38)):
        period = replace(period, ticker=normalize_code(period.ticker), acquired_at=acquired,
                         value=period.value * multiplier, unit=unit)
    return period, raw["source_id"]


def _latest_ttm(periods, metric, scope, as_of):
    eligible = [p for p in periods if p.metric == metric and p.scope == scope]
    if not eligible:
        return None, None
    latest = max(eligible, key=lambda p: (p.period_end, p.disclosed_at))
    end = latest.period_end
    if latest.period_start != date(end.year, 1, 1):
        return None, None
    if (end.month, end.day) == (12, 31):
        return _number(latest.value), end
    annual = next((p for p in eligible if p.period_start == date(end.year - 1, 1, 1)
                   and p.period_end == date(end.year - 1, 12, 31)), None)
    prior = next((p for p in eligible if p.period_start == date(end.year - 1, 1, 1)
                  and p.period_end == date(end.year - 1, end.month, end.day)), None)
    try:
        return _number(calculate_ttm(annual, latest, prior, as_of=as_of)), end
    except FinancialDataError:
        return None, None


def _financial_features(periods, valuation, as_of, trade_day):
    result = {"ttm_net_profit": None, "ttm_operating_cashflow": None,
              "annual_financials": [], "pe_ttm": None, "debt_ratio": None}
    issues = []
    if not periods:
        return result, ["financial_periods_missing"]
    profit, profit_end = _latest_ttm(periods, NET_PROFIT, CONSOLIDATED, as_of)
    cash, cash_end = _latest_ttm(periods, OPERATING_CASH_FLOW, CONSOLIDATED, as_of)
    if profit_end is not None and cash_end is not None and profit_end != cash_end:
        issues.append("ttm_profit_cashflow_period_mismatch")
    else:
        result.update(ttm_net_profit=profit, ttm_operating_cashflow=cash)
    annual = defaultdict(dict)
    mapping = {(NET_PROFIT, CONSOLIDATED): "net_profit",
               (OPERATING_CASH_FLOW, CONSOLIDATED): "operating_cashflow",
               (WEIGHTED_AVERAGE_ROE, ATTRIBUTABLE): "roe"}
    for period in periods:
        year = period.period_end.year
        field = mapping.get((period.metric, period.scope))
        if field and year < trade_day.year and period.period_start == date(year, 1, 1) and period.period_end == date(year, 12, 31):
            annual[year][field] = period
    for year in sorted(annual, reverse=True)[:3]:
        fields = annual[year]
        result["annual_financials"].append({
            "year": year, "published_at": max(p.disclosed_at for p in fields.values()).isoformat(),
            **{field: _number(fields[field].value) if field in fields else None for field in mapping.values()},
            "period_versions": {field: period.version_id for field, period in fields.items()},
            "accounting_scope": "consolidated-profit-and-cashflow;attributable-disclosed-weighted-roe",
        })
    assets = [p for p in periods if p.metric == "total_assets" and p.scope == CONSOLIDATED]
    liabilities = [p for p in periods if p.metric == "total_liabilities" and p.scope == CONSOLIDATED]
    if assets and liabilities:
        asset, liability = max(assets, key=lambda p: p.period_end), max(liabilities, key=lambda p: p.period_end)
        if (asset.period_start, asset.period_end) == (liability.period_start, liability.period_end) and asset.value > 0 and liability.value >= 0:
            with localcontext(Context(prec=38)):
                result["debt_ratio"] = _number(liability.value / asset.value, nonnegative=True)
        else:
            issues.append("balance_sheet_period_or_denominator_invalid")
    attributable, _ = _latest_ttm(periods, NET_PROFIT, ATTRIBUTABLE, as_of)
    if valuation is not None and attributable is not None and attributable != 0:
        result["pe_ttm"] = _number(valuation["market_cap"] / attributable)
    for field in ("ttm_net_profit", "ttm_operating_cashflow", "pe_ttm", "debt_ratio"):
        if result[field] is None:
            issues.append(field + "_missing")
    years = [row["year"] for row in result["annual_financials"]]
    if len(years) != 3 or years != list(range(years[0], years[0] - 3, -1)) or any(
        any(row[field] is None for field in mapping.values()) for row in result["annual_financials"]
    ):
        issues.append("three_complete_consecutive_financial_years_missing")
    return result, issues


def build_feature_snapshot(bundle: dict, *, snapshot_id: str, as_of: str, trade_date: str) -> dict:
    """Produce a validated legacy feature snapshot and explicit missing reasons.

    All 120 price observations must occur on the last 120 calendar trading days,
    end on trade_date and declare total-return-v1. Suspended days need explicit
    rows and explicit total-return closes: no implicit carry, insertion or fill.
    Sixty amount observations are independent of the price basis and use CNY.
    The signal trade_date must equal the Asia/Shanghai date of as_of; a later
    observation cannot be labelled as an earlier historical signal.
    """
    if not isinstance(bundle, dict):
        raise ValueError("bundle must be an object")
    instant, day = _instant(as_of), _day(trade_date)
    if day != instant.astimezone(_CHINA).date():
        raise ValueError("trade_date must equal the Asia/Shanghai date of as_of")
    calendar = [_day(value) for value in bundle.get("calendar", [])]
    calendar_days = set(calendar)
    if not calendar or calendar != sorted(calendar_days):
        raise ValueError("calendar must contain unique, increasing trading dates")
    if day not in calendar:
        raise ValueError("trade_date is absent from the supplied trading calendar")
    sources = _source_index(bundle)
    historical_days = [value for value in calendar if value <= day]
    last120, last60 = historical_days[-120:], historical_days[-60:]
    by_code, future = defaultdict(dict), {"bars": 0, "financials": 0, "valuations": 0}
    for raw in bundle.get("bars", []):
        if not isinstance(raw, dict):
            raise ValueError("bars must contain objects")
        code, bar_day = normalize_code(raw.get("code")), _day(raw.get("date"))
        available = _availability(raw, sources)
        if available > instant or bar_day > day:
            future["bars"] += 1
            continue
        if bar_day not in calendar_days:
            raise ValueError("bar date is absent from the trading calendar")
        if bar_day in by_code[code]:
            raise ValueError("duplicate visible stock/date bar")
        suspended = raw.get("is_suspended")
        if suspended is not None and type(suspended) is not bool:
            raise ValueError("is_suspended must be boolean or null")
        amount = _amount(raw.get("amount"), raw.get("amount_unit", "CNY"))
        if suspended is True:
            if amount is not None and amount != 0:
                raise ValueError("confirmed suspended day cannot have nonzero turnover")
            amount = 0.0
        bar = {**deepcopy(raw), "date": bar_day, "amount": amount, "amount_unit": "CNY",
               "close": _number(raw.get("close"), positive=True), "open": _number(raw.get("open"), positive=True),
               "available_at": available}
        for field in ("high", "low"):
            bar[field] = _number(raw.get(field), positive=True)
        if raw.get("price_currency", "CNY") != "CNY":
            raise ValueError("price currency must be CNY")
        if bar["high"] is not None and bar["low"] is not None and bar["high"] < bar["low"]:
            raise ValueError("bar high must not be lower than low")
        for field in ("open", "close"):
            if bar[field] is not None and (
                (bar["high"] is not None and bar[field] > bar["high"])
                or (bar["low"] is not None and bar[field] < bar["low"])
            ):
                raise ValueError("bar open/close is outside its low/high range")
        by_code[code][bar_day] = bar
    financial_by_code, financial_sources = defaultdict(list), defaultdict(set)
    for raw in bundle.get("financials", []):
        period, _ = _parse_financial(raw, sources)
        if period.disclosed_at > instant or period.acquired_at > instant:
            future["financials"] += 1
            continue
        financial_by_code[period.ticker].append(period)
        financial_sources[period.ticker].update(_record_sources(raw))
    valuations = {}
    for raw in bundle.get("valuations", []):
        code, observed = normalize_code(raw.get("code")), _day(raw.get("date"))
        available = _availability(raw, sources)
        if available > instant or observed > day:
            future["valuations"] += 1
            continue
        if observed != day:
            continue
        if code in valuations:
            raise ValueError("duplicate visible stock/date valuation")
        market_cap = _amount(raw.get("market_cap"), raw.get("amount_unit", "CNY"))
        if market_cap is None or market_cap <= 0:
            raise ValueError("market_cap must be a positive known CNY amount")
        valuations[code] = {**raw, "market_cap": market_cap, "available_at": available}
    stocks, seen = [], set()
    for metadata in bundle.get("universe", []):
        if not isinstance(metadata, dict):
            raise ValueError("universe must contain metadata objects")
        code = normalize_code(metadata.get("code"))
        if code in seen:
            raise ValueError("duplicate universe stock code")
        seen.add(code)
        available = _availability(metadata, sources)
        if available > instant:
            raise ValueError("universe metadata is unavailable as_of")
        row = {key: deepcopy(metadata[key]) for key in _META if key in metadata}
        row.update(code=code, exchange=code[-2:], available_at=available.isoformat())
        row.setdefault("board", "unknown")
        row.setdefault("status_known", False)
        issues = []
        if metadata.get("qualification_date") is not None and _day(metadata["qualification_date"]) != day:
            row["status_known"] = False
            issues.append("qualification_date_does_not_match_trade_date")
        if row["status_known"] is not True:
            issues.append("qualification_unknown")
        bars = by_code.get(code, {})
        current_bar = bars.get(day)
        if current_bar is not None and type(current_bar.get("is_suspended")) is bool and type(row.get("is_suspended")) is bool:
            if current_bar["is_suspended"] != row["is_suspended"]:
                raise ValueError("current bar and qualification suspension status conflict")
        amount_rows = [bars.get(value) for value in last60]
        if len(last60) == 60:
            row["amount_60d"] = [bar["amount"] if bar is not None else None for bar in amount_rows]
        if len(last60) != 60 or any(bar is None or bar["amount"] is None for bar in amount_rows):
            issues.append("amount_60d_window_incomplete")
        price_rows = [bars.get(value) for value in last120]
        actual_bases = sorted({str(bar.get("price_basis", "unknown")) for bar in price_rows if bar is not None})
        row.update({field: None for field in ("close", "ma60", "ma120", "return20", "mdd120")})
        complete = len(last120) == 120 and all(bar is not None and bar["close"] is not None for bar in price_rows)
        correct_basis = complete and all(bar.get("price_basis") == PRICE_BASIS for bar in price_rows)
        if not complete:
            issues.append("price_120d_calendar_window_incomplete")
        if actual_bases != [PRICE_BASIS]:
            issues.append("total_return_price_basis_unverified")
        if correct_basis:
            closes = [bar["close"] for bar in price_rows]
            peak, drawdown = closes[0], 0.0
            for value in closes:
                peak = max(peak, value)
                drawdown = max(drawdown, 1 - value / peak)
            row.update(close=closes[-1], ma60=fmean(closes[-60:]), ma120=fmean(closes),
                       return20=closes[-1] / closes[-21] - 1, mdd120=drawdown)
        periods = select_as_of_versions(financial_by_code.get(code, []), as_of=instant)
        financial, financial_issues = _financial_features(periods, valuations.get(code), instant, day)
        row.update(financial)
        issues.extend(financial_issues)
        used_bars = [bar for bar in price_rows if bar is not None]
        input_times = [available, *(bar["available_at"] for bar in used_bars),
                       *(period.acquired_at for period in periods)]
        source_ids = _record_sources(metadata) | financial_sources[code]
        for bar in used_bars:
            source_ids.update(_record_sources(bar))
        if code in valuations:
            input_times.append(valuations[code]["available_at"])
            source_ids.update(_record_sources(valuations[code]))
        row["available_at"] = max(input_times).isoformat()
        row.update(feature_status="complete" if not issues else "missing", feature_issues=sorted(set(issues)),
                   actual_price_bases=actual_bases, input_source_ids=sorted(source_ids),
                   feature_provenance={"builder_version": FEATURE_BUILDER_VERSION,
                                       "price_window_dates": [value.isoformat() for value in last120],
                                       "amount_window_dates": [value.isoformat() for value in last60],
                                       "suspension_policy": SUSPENSION_POLICY,
                                       "financial_versions": [_jsonable(period) for period in periods]})
        stocks.append(row)
    snapshot = {
        "schema_version": SCHEMA_VERSION, "snapshot_id": snapshot_id, "as_of": as_of,
        "trade_date": trade_date, "industry_version": bundle.get("industry_version", "unverified"),
        "price_basis": PRICE_BASIS, "expected_price_basis": PRICE_BASIS,
        "stocks": sorted(stocks, key=lambda row: row["code"]),
        "builder_version": FEATURE_BUILDER_VERSION, "raw_source_verified": False,
        "validation_scope": "declared-raw-records-periods-availability-and-arithmetic",
        "source_evidence": _jsonable(bundle.get("sources", [])), "future_records_filtered": future,
        "raw_input_evidence": _jsonable({key: bundle.get(key, []) for key in ("calendar", "universe", "bars", "financials", "valuations")}),
        "feature_summary": {"stock_count": len(stocks),
                            "complete_count": sum(row["feature_status"] == "complete" for row in stocks),
                            "qualification_unknown_count": sum(row["status_known"] is not True for row in stocks)},
    }
    return validate_snapshot(snapshot)
