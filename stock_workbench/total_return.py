"""Reconstruct research prices from dated raw bars and known corporate actions."""
from datetime import datetime, time
from decimal import Context, Decimal, localcontext
import json
from zoneinfo import ZoneInfo

from .contracts import _date, _text, _timestamp
from .evaluation import PRICE_BASIS, validate_market_data


RAW_PRICE_BASIS = "raw-unadjusted"
POLICY_VERSION = "ex-date-close-gross-reinvestment.v1"
_CHINA = ZoneInfo("Asia/Shanghai")
_OHLC = ("open", "high", "low", "close")


def _decimal(value, field, *, minimum):
    if type(value) not in (int, float, Decimal):
        raise ValueError(f"{field}: number required")
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0 or (minimum == "positive" and amount == 0):
        raise ValueError(f"{field}: finite {minimum} value required")
    return amount


def _source_at(document, field, cutoff):
    source_id = _text(document.get("source_id"), f"{field}.source_id")
    available = _timestamp(document.get("available_at"), f"{field}.available_at")
    if available > cutoff:
        raise ValueError(f"{field}: source was unavailable at as_of")
    return source_id, available


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _actions_by_date(actions, days, code, cutoff):
    if not isinstance(actions, list):
        raise ValueError("actions: list required")
    result = {}
    for action in actions:
        if (not isinstance(action, dict) or action.get("kind") != "split-or-distribution"
                or action.get("code") != code):
            raise ValueError("actions: supported split or distribution for the requested code required")
        day = _date(action.get("ex_date"), "actions.ex_date")
        if day not in days or day in result:
            raise ValueError("actions: unique effective dates within the trading calendar required")
        source_id, available = _source_at(action, "actions", cutoff)
        announced = _timestamp(action.get("announced_at"), "actions.announced_at")
        if announced > available:
            raise ValueError("actions: availability predates announcement")
        result[day] = (
            _decimal(action.get("share_multiplier"), "actions.share_multiplier", minimum="positive"),
            _decimal(action.get("cash_per_old_share"), "actions.cash_per_old_share", minimum="nonnegative"),
            source_id,
            available,
        )
    return result


def reconstruct_total_return(calendar, bars, actions, *, as_of, coverage, max_output_bytes=None):
    """Return workbench market data for one security on contiguous trading days.

    The coverage declaration attests to a complete list of effective actions
    for this window, including a window with zero actions. All inputs carry
    acquisition times, and the caller establishes the sources' authenticity.
    """
    cutoff = _timestamp(as_of, "as_of")
    if not isinstance(calendar, list) or not calendar:
        raise ValueError("calendar: non-empty list required")
    days = [_date(day, "calendar") for day in calendar]
    if days != sorted(set(days)):
        raise ValueError("calendar: unique ascending trading days required")
    if not isinstance(bars, list) or len(bars) != len(days) or any(not isinstance(bar, dict) for bar in bars):
        raise ValueError("bars: one explicit observation per trading day required")
    code = _text(bars[0].get("code"), "bars.code")
    if not isinstance(coverage, dict) or coverage.get("complete") is not True or coverage.get("code") != code:
        raise ValueError("coverage: complete corporate-action evidence for the requested code required")
    start = _date(coverage.get("start"), "coverage.start")
    end = _date(coverage.get("end"), "coverage.end")
    if start > days[0] or end < days[-1]:
        raise ValueError("coverage: action evidence must cover the whole trading window")
    coverage_id, coverage_at = _source_at(coverage, "coverage", cutoff)
    actions_by_date = _actions_by_date(actions, set(days), code, cutoff)
    sources = {coverage_id}
    factor_at, factor = coverage_at, Decimal(1)
    result = []
    output_size = _json_size({"calendar": calendar, "bars": []}) if max_output_bytes is not None else 0
    with localcontext(Context(prec=38)):
        for day, date_text, bar in zip(days, calendar, bars):
            if bar.get("code") != code or bar.get("date") != date_text or bar.get("price_basis") != RAW_PRICE_BASIS:
                raise ValueError("bars: one code and ordered raw-unadjusted prices on the supplied calendar required")
            if bar.get("price_currency", "CNY") != "CNY":
                raise ValueError("bars: CNY prices required")
            suspended = bar.get("is_suspended")
            if type(suspended) is not bool:
                raise ValueError("bars: explicit trading or suspension state required")
            if suspended and any(bar.get(key) not in (0, None) for key in ("amount", "volume", "volume_shares")):
                raise ValueError("bars: a suspended day cannot have turnover")
            source_id, available = _source_at(bar, "bars", cutoff)
            close_time = datetime.combine(day, time(15), _CHINA)
            observed_at = max(available, close_time)
            if observed_at > cutoff:
                raise ValueError("bars: close was unavailable at as_of")
            prices = {key: _decimal(bar[key], f"bars.{key}", minimum="positive") if bar.get(key) is not None else None
                      for key in _OHLC}
            if prices["close"] is None:
                raise ValueError("bars: a positive explicit close reference is required")
            action = actions_by_date.get(day)
            if action is not None:
                share_multiplier, cash, action_id, action_at = action
                if suspended and cash > 0:
                    raise ValueError("actions: cash reinvestment requires a traded ex-date close")
                factor *= share_multiplier + cash / prices["close"]
                factor_at = max(factor_at, observed_at, action_at)
                sources.update((action_id, source_id))
            adjusted = {key: float(value * factor) if value is not None else None for key, value in prices.items()}
            amount = {"amount": 0} if suspended else {}
            output_bar = {**bar, **adjusted, **amount, "price_basis": PRICE_BASIS,
                          "available_at": max(observed_at, factor_at).isoformat(),
                          "input_source_ids": sorted(sources | {source_id}),
                          "total_return_anchor": calendar[0],
                          "total_return_policy": POLICY_VERSION}
            if max_output_bytes is not None:
                output_size += _json_size(output_bar) + bool(result)
                if output_size >= max_output_bytes:
                    raise ValueError("Total-return result exceeds the configured market-data byte limit")
            result.append(output_bar)
    output = {"calendar": list(calendar), "bars": result}
    validate_market_data(output)
    return output
