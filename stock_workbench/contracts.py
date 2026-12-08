"""Validate caller-provided, aggregated research feature snapshots.

This checks structure, numeric domains and declared availability timestamps. It
does not establish source authenticity, original-statement history, financial
period arithmetic, corporate-action correctness or historical PIT completeness.
"""

from copy import deepcopy
from datetime import date, datetime
import math
import re
from zoneinfo import ZoneInfo


SCHEMA_VERSION = "stock-feature-snapshot.v1"
VALIDATION_SCOPE = "caller-provided-aggregated-features"
MAX_STOCKS = 10_000
_CHINA = ZoneInfo("Asia/Shanghai")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})\Z"
)
_CODE = re.compile(r"\d{6}\.(SH|SZ)\Z")
_FLAGS = ("is_financial", "is_st", "is_delisting", "is_delisted", "is_suspended")
_NUMBERS = (
    "close", "ma60", "ma120", "return20", "mdd120", "ttm_net_profit",
    "ttm_operating_cashflow", "pe_ttm", "debt_ratio",
)


def _fail(path, message):
    raise ValueError(f"{path}: {message}")


def _text(value, path):
    if not isinstance(value, str) or not value.strip():
        _fail(path, "must be a non-empty string")
    return value


def _date(value, path):
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        _fail(path, "must be an ISO date (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value)
    except ValueError:
        _fail(path, "must be a valid ISO date")


def _timestamp(value, path):
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        _fail(path, "must be an ISO timestamp with an explicit timezone")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            _fail(path, "must include a timezone")
        return result
    except ValueError:
        _fail(path, "must be a valid ISO timestamp with an explicit timezone")


def _number(value, path, *, minimum=None, maximum=None, positive=False):
    if value is None:
        return
    if type(value) not in (int, float):
        _fail(path, "must be a finite number or null; booleans are not numbers")
    try:
        finite = math.isfinite(value)
    except (OverflowError, ValueError):
        finite = False
    if not finite:
        _fail(path, "must be finite")
    if positive and value <= 0:
        _fail(path, "must be greater than zero")
    if minimum is not None and value < minimum:
        _fail(path, f"must be at least {minimum}")
    if maximum is not None and value > maximum:
        _fail(path, f"must be at most {maximum}")


def validate_snapshot(payload: dict) -> dict:
    """Return an independent validated copy; never fill missing financial facts.

    Missing ``status_known`` defaults to false. Extra source metadata is retained.
    Validation failures raise ValueError with a field path.
    """
    if not isinstance(payload, dict):
        _fail("snapshot", "must be an object")
    if payload.get("schema_version") != SCHEMA_VERSION:
        _fail("schema_version", f"must equal {SCHEMA_VERSION!r}")
    for field in ("snapshot_id", "industry_version"):
        _text(payload.get(field), field)
    as_of = _timestamp(payload.get("as_of"), "as_of")
    trade_date = _date(payload.get("trade_date"), "trade_date")
    if trade_date != as_of.astimezone(_CHINA).date():
        _fail("trade_date", "must equal the Asia/Shanghai date of as_of")
    if payload.get("price_basis") != "total-return-v1":
        _fail("price_basis", "must equal 'total-return-v1'")
    stocks = payload.get("stocks")
    if not isinstance(stocks, list) or len(stocks) > MAX_STOCKS:
        _fail("stocks", f"must be a list of at most {MAX_STOCKS} stocks")
    seen = set()
    for index, row in enumerate(stocks):
        path = f"stocks[{index}]"
        if not isinstance(row, dict):
            _fail(path, "must be an object")
        code = row.get("code")
        if not isinstance(code, str) or not _CODE.fullmatch(code):
            _fail(f"{path}.code", "must be six digits followed by .SH or .SZ")
        if code in seen:
            _fail(f"{path}.code", "duplicate stock code")
        seen.add(code)
        if row.get("exchange") not in ("SH", "SZ") or code[-2:] != row["exchange"]:
            _fail(f"{path}.exchange", "must be SH or SZ and match the code suffix")
        _text(row.get("board"), f"{path}.board")
        if "name" in row and not isinstance(row["name"], str):
            _fail(f"{path}.name", "must be a string")
        if row.get("industry") is not None:
            _text(row["industry"], f"{path}.industry")
        for flag in _FLAGS:
            if row.get(flag) is not None and type(row[flag]) is not bool:
                _fail(f"{path}.{flag}", "must be boolean or null")
        if type(row.get("status_known", False)) is not bool:
            _fail(f"{path}.status_known", "must be boolean")
        if row.get("listing_date") is not None:
            _date(row["listing_date"], f"{path}.listing_date")
        if row.get("status_known", False):
            for flag in _FLAGS:
                if type(row.get(flag)) is not bool:
                    _fail(f"{path}.{flag}", "must be explicit boolean when status_known is true")
            if row.get("listing_date") is None:
                _fail(f"{path}.listing_date", "is required when status_known is true")
            _text(row.get("industry"), f"{path}.industry")
        available = _timestamp(row.get("available_at"), f"{path}.available_at")
        if available > as_of:
            _fail(f"{path}.available_at", "must not be after as_of")
        _text(row.get("source_id"), f"{path}.source_id")
        if "amount_60d" in row:
            amounts = row["amount_60d"]
            if not isinstance(amounts, list) or len(amounts) != 60:
                _fail(f"{path}.amount_60d", "must contain exactly 60 observations")
            for offset, amount in enumerate(amounts):
                _number(amount, f"{path}.amount_60d[{offset}]", minimum=0)
        for field in _NUMBERS:
            bounds = {"positive": True} if field in ("close", "ma60", "ma120") else {}
            if field == "mdd120":
                bounds = {"minimum": 0, "maximum": 1}
            elif field == "debt_ratio":
                bounds = {"minimum": 0}
            _number(row.get(field), f"{path}.{field}", **bounds)
        if "annual_financials" in row:
            annuals = row["annual_financials"]
            if not isinstance(annuals, list):
                _fail(f"{path}.annual_financials", "must be a list")
            years = set()
            for offset, annual in enumerate(annuals):
                apath = f"{path}.annual_financials[{offset}]"
                if not isinstance(annual, dict):
                    _fail(apath, "must be an object")
                year = annual.get("year")
                if type(year) is not int or not 1 <= year <= 9999:
                    _fail(f"{apath}.year", "must be an integer from 1 to 9999")
                if year in years:
                    _fail(f"{apath}.year", "duplicate annual financial year")
                years.add(year)
                published = _timestamp(annual.get("published_at"), f"{apath}.published_at")
                if published.astimezone(_CHINA).date() <= date(year, 12, 31):
                    _fail(f"{apath}.published_at", "Asia/Shanghai date must be after the annual period end")
                if published > as_of:
                    _fail(f"{apath}.published_at", "must not be after as_of")
                for field in ("net_profit", "operating_cashflow", "roe"):
                    _number(annual.get(field), f"{apath}.{field}")
    result = deepcopy(payload)
    for row in result["stocks"]:
        row.setdefault("status_known", False)
    return result
