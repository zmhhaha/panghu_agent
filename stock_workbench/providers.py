"""Bounded, report-only collection from public AKShare interfaces.

AKShare is imported inside a disposable subprocess only when a fetch is made.
The captured raw content is the SDK's dataframe JSON, not the HTTP wire body.
Public code lists and unadjusted OHLC do not establish historical eligibility or
cash-dividend-reinvested total returns. This module never publishes candidates.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
from typing import Callable, Sequence


MAX_RAW_BYTES = 16 * 1024 * 1024
MAX_COLLECTION_BYTES = 128 * 1024 * 1024
_INTERFACES = {
    "stock_info_a_code_name": ("stock_info_a_code_name",),
    "stock_zh_a_hist_em": ("stock_zh_a_hist_em", "stock_zh_a_hist"),
    "calendar_trade_date_hist_sina": ("calendar_trade_date_hist_sina", "tool_trade_date_hist_sina"),
}
_REQUESTED_INTERFACE = {actual: name for name, interfaces in _INTERFACES.items() for actual in interfaces}
_CODE = re.compile(r"(\d{6})(?:\.(SH|SZ))?\Z")
_CHILD = """
import contextlib, io, json, sys
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
request = json.loads(sys.stdin.read())
with contextlib.redirect_stdout(io.StringIO()):
    import akshare
    selected = None
    for name in request['interfaces']:
        try:
            function = getattr(akshare, name)
            selected = name
            break
        except AttributeError:
            continue
    if selected is None:
        raise AttributeError('No supported AKShare interface is available')
    frame = function(**request['kwargs'])
    result = frame.to_json(orient='records', date_format='iso', force_ascii=False)
sys.stdout.write(json.dumps({'raw_content': result, 'interface': selected,
                            'provider_version': akshare.__version__}, ensure_ascii=False))
"""


class ProviderError(RuntimeError):
    """An optional provider could not produce a verified structural response."""


class ProviderRateLimitError(ProviderError):
    """The upstream asked the caller to stop; never auto-retry this response."""


def _date(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("date must use YYYY-MM-DD")
    return date.fromisoformat(value).isoformat()


def normalize_code(value: str) -> str:
    if not isinstance(value, str) or not (match := _CODE.fullmatch(value)):
        raise ValueError("stock code must be a six-digit string with optional .SH/.SZ")
    digits, suffix = match.groups()
    exchange = "SH" if digits.startswith("6") else "SZ" if digits.startswith(("0", "3")) else None
    if exchange is None or (suffix is not None and suffix != exchange):
        raise ValueError("unsupported or inconsistent SH/SZ stock code")
    return f"{digits}.{exchange}"


def _number(value, *, nonnegative=False, positive=False):
    if value is None or value in ("", "-", "--"):
        return None
    if isinstance(value, bool):
        raise ValueError("booleans are not numeric provider values")
    try:
        converted = Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError):
        raise ValueError(f"unsupported numeric provider value: {value!r}") from None
    if not converted.is_finite() or (positive and converted <= 0) or (nonnegative and converted < 0):
        raise ValueError("invalid numeric provider value")
    result = float(converted)
    if result in (float("inf"), float("-inf")):
        raise ValueError("numeric provider value exceeds finite range")
    return result


def _sdk_subprocess(function: str, kwargs: dict, timeout: float) -> str | dict:
    try:
        completed = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", _CHILD],
            input=json.dumps({"interfaces": _INTERFACES[function], "kwargs": kwargs}).encode("utf-8"),
            capture_output=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(f"{function}: hard timeout after {timeout:g}s") from exc
    if completed.returncode:
        # Do not surface arbitrary third-party logs or environment details.
        stderr = completed.stderr or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        if "Push2RateLimitError" in stderr:
            raise ProviderRateLimitError(f"{function}: upstream rate limit; no automatic retry")
        reason = "optional akshare dependency is not installed" if "No module named 'akshare'" in stderr else "SDK call failed"
        raise ProviderError(f"{function}: {reason}")
    try:
        output = completed.stdout.decode("utf-8") if isinstance(completed.stdout, bytes) else completed.stdout
    except UnicodeDecodeError as exc:
        raise ProviderError(f"{function}: SDK output was not UTF-8") from exc
    try:
        decoded = json.loads(output)
    except (ValueError, TypeError) as exc:
        raise ProviderError(f"{function}: SDK output was not JSON") from exc
    # Injected runners and older captured fixtures may supply the raw row JSON.
    return decoded if isinstance(decoded, dict) else output


def _decode_records(raw):
    from .cli import _reject_constant, _unique_object

    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_RAW_BYTES:
        raise ProviderError("provider raw response must be text within 16 MiB")
    try:
        records = json.loads(raw, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    except (ValueError, TypeError) as exc:
        raise ProviderError("provider returned invalid or non-finite JSON") from exc
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        raise ProviderError("provider response must be a list of row objects")
    return records


class AKShareProvider:
    def __init__(self, *, timeout: float = 15, retries: int = 1,
                 runner: Callable[[str, dict, float], str | dict] | None = None,
                 clock: Callable[[], datetime] | None = None):
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 60:
            raise ValueError("timeout must be in (0, 60] seconds")
        if type(retries) is not int or not 0 <= retries <= 2:
            raise ValueError("retries must be 0, 1, or 2")
        self.timeout, self.retries = float(timeout), retries
        self._runner = runner or _sdk_subprocess
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _fetch(self, function: str, kwargs: dict) -> tuple[list[dict], dict]:
        raw = None
        for attempt in range(self.retries + 1):
            try:
                raw = self._runner(function, kwargs, self.timeout)
                break
            except ProviderRateLimitError:
                raise
            except (ProviderError, TimeoutError, OSError) as exc:
                if attempt == self.retries:
                    raise ProviderError(f"{function}: failed after {attempt + 1} attempt(s): {exc}") from exc
        actual_interface, provider_version = function, None
        if isinstance(raw, dict):
            actual_interface, provider_version = raw.get("interface"), raw.get("provider_version")
            if actual_interface not in _INTERFACES[function]:
                raise ProviderError("SDK envelope has an unexpected actual interface")
            raw = raw.get("raw_content")
        records = _decode_records(raw)
        fetched = self._clock()
        if not isinstance(fetched, datetime) or fetched.tzinfo is None or fetched.utcoffset() is None:
            raise ProviderError("provider clock must return a timezone-aware datetime")
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        source = {
            "source_id": f"akshare:{actual_interface}:{digest[:20]}", "provider": "akshare",
            "interface": actual_interface, "requested_interface": function,
            "provider_version": provider_version, "request": kwargs, "fetched_at": fetched.isoformat(),
            "published_at": None, "publication_time_known": False,
            "raw_sha256": digest, "raw_content": raw,
            "raw_format": "akshare-dataframe-records-json.v1", "attempts": attempt + 1,
            "documentation_url": "https://akshare.akfamily.xyz/",
        }
        return records, source

    def fetch_universe(self) -> dict:
        records, source = self._fetch("stock_info_a_code_name", {})
        normalized, unsupported, seen = [], [], set()
        for raw in records:
            raw_code = raw.get("code")
            try:
                code = normalize_code(raw_code)
            except ValueError:
                unsupported.append(str(raw_code))
                continue
            if code in seen:
                raise ProviderError("universe contains duplicate SH/SZ codes")
            seen.add(code)
            if not isinstance(raw.get("name"), str):
                raise ProviderError("universe row is missing its name")
            digits = code[:6]
            board = "main" if digits.startswith(("600", "601", "603", "605", "000", "001", "002", "003")) else "star" if digits.startswith("688") else "chinext" if digits.startswith("3") else "unknown"
            normalized.append({
                "code": code, "exchange": code[-2:], "name": raw["name"], "board": board,
                "board_mapping_basis": "code-prefix-routing-not-historical-qualification",
                "industry": None, "listing_date": None, "status_known": False,
                "is_financial": None, "is_st": None, "is_delisting": None,
                "is_delisted": None, "is_suspended": None,
                "available_at": source["fetched_at"], "source_id": source["source_id"],
                "qualification_reason": "current-list-does-not-prove-historical-status",
            })
        return {"records": normalized, "source": source, "unsupported_codes": unsupported,
                "historical_qualification_verified": False}

    def fetch_daily(self, code: str, start: str, end: str) -> dict:
        code, start, end = normalize_code(code), _date(start), _date(end)
        if start > end:
            raise ValueError("start must not follow end")
        records, source = self._fetch("stock_zh_a_hist_em", {
            "symbol": code[:6], "period": "daily", "start_date": start.replace("-", ""),
            "end_date": end.replace("-", ""), "adjust": "",
        })
        normalized, seen = [], set()
        for raw in records:
            raw_day = raw.get("日期")
            if not isinstance(raw_day, str):
                raise ProviderError("daily record is missing an ISO date")
            day = _date(raw_day.split("T", 1)[0])
            if day in seen or not start <= day <= end:
                raise ProviderError("daily record has duplicate or out-of-request date")
            seen.add(day)
            if "成交额" not in raw:
                raise ProviderError("daily response lacks its documented CNY amount column")
            volume_lots = _number(raw.get("成交量"), nonnegative=True)
            normalized.append({
                "code": code, "date": day,
                "open": _number(raw.get("开盘"), positive=True),
                "close": _number(raw.get("收盘"), positive=True),
                "high": _number(raw.get("最高"), positive=True),
                "low": _number(raw.get("最低"), positive=True),
                "amount": _number(raw["成交额"], nonnegative=True), "amount_unit": "CNY",
                "volume_shares": None if volume_lots is None else volume_lots * 100,
                "source_volume_unit": "lot-of-100-shares", "price_currency": "CNY",
                "price_basis": "raw-unadjusted", "is_suspended": None,
                "available_at": source["fetched_at"], "source_id": source["source_id"],
            })
        return {"records": sorted(normalized, key=lambda row: row["date"]), "source": source,
                "total_return_verified": False}

    def fetch_calendar(self) -> dict:
        records, source = self._fetch("calendar_trade_date_hist_sina", {})
        dates, seen = [], set()
        for raw in records:
            value = raw.get("trade_date")
            if not isinstance(value, str):
                raise ProviderError("calendar record lacks trade_date")
            day = _date(value.split("T", 1)[0])
            if day in seen:
                raise ProviderError("calendar contains duplicate trading dates")
            seen.add(day)
            dates.append(day)
        if not dates:
            raise ProviderError("calendar is empty")
        return {"records": sorted(dates), "source": source}


def _publish_immutable(target, content):
    if target.exists():
        with target.open("rb") as stream:
            if stream.read(len(content) + 1) != content:
                raise ValueError("existing evidence differs")
        return
    temporary = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=".capture-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            with target.open("rb") as stream:
                if stream.read(len(content) + 1) != content:
                    raise ValueError("existing evidence differs") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def capture_evidence(result: dict, directory: str | Path) -> dict:
    """Save a complete collection plus exact SDK JSON; never overwrite evidence."""
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    raw_dir = root / "sources"
    raw_dir.mkdir(exist_ok=True)
    sources = result.get("bundle", {}).get("sources", [])
    for source in sources:
        raw = source["raw_content"].encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        if digest != source["raw_sha256"]:
            raise ValueError("source digest does not match raw content")
        _publish_immutable(raw_dir / f"{digest}.json", raw)
    encoded = (json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    target = root / f"collection-{digest}.json"
    _publish_immutable(target, encoded)
    return {"path": str(target.resolve()), "sha256": digest, "source_count": len(sources)}


def collect(*, codes: Sequence[str] = ("600519.SH",), start: str, end: str,
            provider: AKShareProvider | None = None, evidence_dir: str | Path | None = None,
            report_only: bool = True) -> dict:
    """Collect a bounded free-source probe bundle; no screening or publication.

    At most five requested securities are sampled. Individual endpoint failures
    remain visible and do not turn an incomplete collection into a success claim.
    """
    if report_only is not True:
        raise ValueError("collection supports report_only=True only")
    if isinstance(codes, str) or not 1 <= len(codes) <= 5:
        raise ValueError("collect requires between one and five stock codes")
    normalized_codes = [normalize_code(code) for code in codes]
    if len(set(normalized_codes)) != len(normalized_codes):
        raise ValueError("duplicate requested stock code")
    start, end = _date(start), _date(end)
    if start > end:
        raise ValueError("start must not follow end")
    provider = provider or AKShareProvider()
    bundle = {"calendar": [], "universe": [], "bars": [], "financials": [],
              "industry_version": "unverified-current-list", "sources": []}
    errors, counts = [], {}
    calls = [("universe", provider.fetch_universe, ()), ("calendar", provider.fetch_calendar, ())]
    calls.extend((f"daily:{code}", provider.fetch_daily, (code, start, end)) for code in normalized_codes)
    rate_limited = False
    for name, method, arguments in calls:
        try:
            if rate_limited:
                raise ProviderRateLimitError("collection skipped this request after an upstream rate limit")
            envelope = method(*arguments)
            key = "bars" if name.startswith("daily:") else name
            bundle[key].extend(envelope["records"])
            bundle["sources"].append(envelope["source"])
            counts[name] = len(envelope["records"])
        except (ProviderError, ValueError, OSError) as exc:
            rate_limited = isinstance(exc, ProviderRateLimitError)
            errors.append({"interface": name, "error": type(exc).__name__, "message": str(exc)})
            counts[name] = 0
    result = {
        "schema_version": "stock-source-collection.v1", "report_only": True,
        "requested_codes": normalized_codes, "start": start, "end": end, "bundle": bundle,
        "availability": {"record_counts": counts, "all_requested_calls_succeeded": not errors,
                         "historical_qualification_verified": False, "financial_pit_verified": False,
                         "total_return_verified": False, "ready_for_formal_screening": False},
        "errors": errors,
        "limitations": ["Current code list does not include a proven historical eligible universe.",
                        "Unadjusted or forward-adjusted OHLC is not total-return-v1.",
                        "Financial original versions, disclosure history and industry history are not collected."],
    }
    if evidence_dir is not None:
        result["evidence"] = capture_evidence(result, evidence_dir)
    return result


def _request_key(function, params):
    return function, json.dumps(params, sort_keys=True, separators=(",", ":"), allow_nan=False)


class _CapturedProvider(AKShareProvider):
    def __init__(self, sources):
        self.sources = {}
        for source in sources:
            if not isinstance(source, dict) or source.get("provider") != "akshare":
                raise ValueError("capture source must belong to AKShare")
            actual = source.get("interface")
            requested = _REQUESTED_INTERFACE.get(actual) if isinstance(actual, str) else None
            if requested is None or source.get("requested_interface", requested) != requested:
                raise ValueError("capture source has inconsistent interface names")
            params = source.get("request")
            if not isinstance(params, dict):
                raise ValueError("capture source requires recorded request parameters")
            timestamp = source.get("fetched_at")
            fetched = datetime.fromisoformat(timestamp) if isinstance(timestamp, str) else None
            if fetched is None or fetched.tzinfo is None or fetched.utcoffset() is None:
                raise ValueError("capture source requires a timezone-aware fetch time")
            if source.get("raw_format") != "akshare-dataframe-records-json.v1" or source.get("published_at") is not None:
                raise ValueError("capture source has an unsupported raw format or publication claim")
            raw = source.get("raw_content")
            if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_RAW_BYTES:
                raise ValueError("capture source exceeds the raw SDK response limit")
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            if source.get("raw_sha256") != digest or source.get("source_id") != f"akshare:{actual}:{digest[:20]}":
                raise ValueError("capture source digest or identity does not match raw content")
            key = _request_key(requested, params)
            if key in self.sources:
                raise ValueError("capture contains a duplicate source request")
            self.sources[key] = source

    def _fetch(self, function, kwargs):
        source = self.sources.pop(_request_key(function, kwargs), None)
        if source is None:
            raise ProviderError("request has no captured raw response")
        return _decode_records(source["raw_content"]), source


def replay_collection(path: str | Path, *, codes=None, start=None, end=None, evidence_dir=None) -> dict:
    """Rebuild a scoped collection from its content-addressed archive, offline."""
    from .cli import _reject_constant, _unique_object

    path = Path(path)
    with path.open("rb") as stream:
        raw = stream.read(MAX_COLLECTION_BYTES + 1)
    if len(raw) > MAX_COLLECTION_BYTES:
        raise ValueError("collection capture exceeds the 128 MiB replay limit")
    digest = hashlib.sha256(raw).hexdigest()
    if path.name != f"collection-{digest}.json":
        raise ValueError("capture SHA-256 does not match the collection filename")
    document = json.loads(raw, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    if (not isinstance(document, dict) or document.get("schema_version") != "stock-source-collection.v1"
            or document.get("report_only") is not True):
        raise ValueError("capture must be an archived stock-source-collection.v1 probe")
    archive_codes, archive_start, archive_end = document["requested_codes"], document["start"], document["end"]
    if codes is not None:
        if isinstance(codes, str) or set(normalize_code(code) for code in codes) != set(archive_codes):
            raise ValueError("requested codes do not match the capture")
        if len(codes) != len(archive_codes):
            raise ValueError("requested codes include a duplicate")
    if (start is not None and _date(start) != archive_start) or (end is not None and _date(end) != archive_end):
        raise ValueError("requested date range does not match the capture")
    bundle, errors = document.get("bundle"), document.get("errors")
    if not isinstance(bundle, dict) or not isinstance(bundle.get("sources"), list) or len(bundle["sources"]) > 7:
        raise ValueError("capture requires its bounded list of raw sources")
    if not isinstance(errors, list) or any(not isinstance(item, dict) or not all(
        isinstance(item.get(field), str) for field in ("interface", "error", "message")
    ) for item in errors):
        raise ValueError("capture requires its recorded collection errors")

    provider = _CapturedProvider(bundle["sources"])
    result = collect(codes=archive_codes, start=archive_start, end=archive_end, provider=provider)
    if provider.sources or [item["interface"] for item in result["errors"]] != [item["interface"] for item in errors]:
        raise ValueError("capture sources and failures do not match the recorded request")
    result["errors"] = errors
    if evidence_dir is not None:
        result["evidence"] = capture_evidence(result, evidence_dir)
    result["replay"] = {"collection_sha256": digest, "network_requests": 0}
    return result
