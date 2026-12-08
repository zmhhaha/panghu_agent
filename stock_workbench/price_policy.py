"""Pure pricing evidence and conservative CNY reservation calculations.

Policies come from trusted deployment configuration for an explicitly bound
provider/model. Validation checks the evidence contract, not the authenticity of
an external quote. No network calls, purchases or usage-based settlements occur.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Context, Decimal, ROUND_CEILING, localcontext
import hashlib
import json
import re
from urllib.parse import parse_qsl, unquote, urlsplit


SCHEMA_VERSION = "stock-price-policy.v1"
QUOTE_VERSION = "stock-cost-upper.v1"
MAX_TOKENS_PER_REQUEST = 1_000_000
MAX_REQUESTS = 16
_RATE = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,12})?\Z")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})\Z"
)
_SECRET_KEY = re.compile(r"token|secret|password|passwd|auth|signature|credential|session|apikey|accesskey|^(?:key|sig|jwt)$")
_UNKNOWN = {"unknown", "unconfigured", "unspecified", "none", "null", "n/a", "tbd"}
_POLICY_FIELDS = frozenset((
    "schema_version", "policy_id", "provider", "model_alias", "source_url", "captured_at",
    "valid_from", "valid_until", "currency", "input_per_million", "output_per_million",
    "quoted_unit", "fx", "zero_rate_reason", "source_sha256",
))
_FX_FIELDS = frozenset(("rate_to_cny", "source_url", "captured_at", "valid_from", "valid_until", "source_sha256"))


def evidence_sha256(value, field="source_sha256"):
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError(f"{field}: a lowercase SHA-256 digest is required")
    return value


def _text(value, field, maximum=256):
    if (type(value) is not str or not value or value != value.strip() or len(value) > maximum
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f"{field}: a bounded, nonempty, trimmed string is required")
    return value


def _object(value, allowed, required, field):
    if type(value) is not dict:
        raise ValueError(f"{field}: an object is required")
    if set(value) - allowed or required - set(value):
        raise ValueError(f"{field}: missing required or unsupported fields")


def _source_url(value, field):
    value = _text(value, field, maximum=2048)
    try:
        parsed = urlsplit(value)
        if (not value.startswith("https://") or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or "#" in value or "\\" in value
                or any(char.isspace() for char in value)):
            raise ValueError()
        parsed.port  # Reject malformed ports without making a network request.
        for key, item in parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=32):
            normalized = re.sub(r"[^a-z0-9]", "", unquote(key).lower())
            if (_SECRET_KEY.search(normalized) or item.lower().startswith("bearer ")
                    or re.fullmatch(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", item)):
                raise ValueError()
    except (TypeError, ValueError):
        # Never echo a potentially credential-bearing URL in an error or log.
        raise ValueError(f"{field}: HTTPS source URL without credentials, secrets or fragments required") from None
    return value


def _as_of(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("as_of: timezone-aware datetime required")
    return value.astimezone(timezone.utc)


def _timestamp(value, field):
    if type(value) is not str or not _TIMESTAMP.fullmatch(value):
        raise ValueError(f"{field}: timezone-aware ISO timestamp required")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError(f"{field}: valid timezone-aware ISO timestamp required") from None


def _utc(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _window(payload, as_of, field):
    times = {name: _timestamp(payload.get(name), f"{field}.{name}")
             for name in ("captured_at", "valid_from", "valid_until")}
    if times["valid_from"] >= times["valid_until"]:
        raise ValueError(f"{field}: valid_until must strictly follow valid_from")
    if times["captured_at"] > as_of:
        raise ValueError(f"{field}: evidence was captured after as_of")
    if not times["valid_from"] <= as_of < times["valid_until"]:
        raise ValueError(f"{field}: quote is not valid at as_of")
    return {name: _utc(value) for name, value in times.items()}


def _rate(value, field, *, positive=False):
    if type(value) is not str or not _RATE.fullmatch(value):
        raise ValueError(f"{field}: unsigned decimal string with at most 12 integer and 12 fractional digits required")
    amount = Decimal(value)
    if positive and amount <= 0:
        raise ValueError(f"{field}: rate must be positive")
    return value.rstrip("0").rstrip(".") if "." in value else value


def validate_price_policy(payload: dict, *, as_of: datetime) -> dict:
    """Return a detached, canonical, currently valid deployment price policy.

    Rate strings have at most twelve fractional digits. Source quotation and FX
    validity are independent half-open intervals [valid_from, valid_until).
    Zero rates require an explicit explanation tied to the quoted source.
    """
    observed = _as_of(as_of)
    _object(payload, _POLICY_FIELDS, _POLICY_FIELDS - {"fx", "zero_rate_reason", "source_sha256"}, "policy")
    if payload["schema_version"] != SCHEMA_VERSION:
        raise ValueError("schema_version: unsupported pricing policy")
    result = {"schema_version": SCHEMA_VERSION}
    for field in ("policy_id", "provider", "model_alias"):
        result[field] = _text(payload[field], field, maximum=128)
        if result[field].lower() in _UNKNOWN:
            raise ValueError(f"{field}: an explicitly configured identity is required")
    result["source_url"] = _source_url(payload["source_url"], "source_url")
    if "source_sha256" in payload:
        result["source_sha256"] = evidence_sha256(payload["source_sha256"])
    result.update(_window(payload, observed, "policy"))
    if payload["currency"] not in ("CNY", "USD"):
        raise ValueError("currency: an explicit CNY or USD quote is required")
    if payload["quoted_unit"] != "1m":
        raise ValueError("quoted_unit: prices must be per one million tokens (1m)")
    result.update(currency=payload["currency"], quoted_unit="1m")
    for field in ("input_per_million", "output_per_million"):
        result[field] = _rate(payload[field], field)
    if "zero_rate_reason" in payload:
        result["zero_rate_reason"] = _text(payload["zero_rate_reason"], "zero_rate_reason", maximum=1000)
    if any(Decimal(result[field]) == 0 for field in ("input_per_million", "output_per_million")):
        if "zero_rate_reason" not in result:
            raise ValueError("zero_rate_reason: a zero quote must be explicitly documented at the source")
    if result["currency"] == "USD":
        fx = payload.get("fx")
        _object(fx, _FX_FIELDS, _FX_FIELDS - {"source_sha256"}, "fx")
        result["fx"] = {
            "rate_to_cny": _rate(fx["rate_to_cny"], "fx.rate_to_cny", positive=True),
            "source_url": _source_url(fx["source_url"], "fx.source_url"),
            **_window(fx, observed, "fx"),
        }
        if "source_sha256" in fx:
            result["fx"]["source_sha256"] = evidence_sha256(fx["source_sha256"], "fx.source_sha256")
    elif "fx" in payload:
        raise ValueError("fx: CNY quotes use the identity conversion 1 and must not include an FX quote")
    return result


def _bounded_integer(value, field, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{field}: integer from 1 through {maximum} required")
    return value


def quote_cost_upper(policy: dict, *, max_input_tokens: int, max_output_tokens: int,
                     max_requests: int = 1, as_of: datetime) -> dict:
    """Reserve the full per-request token bounds for every permitted request.

    CNY upper bounds are rounded upward once, at six decimal places. Token
    limits are per request, including any repeated input on retries/agent turns.
    The caller must enforce these bounds and match this configured model at the
    gateway; a quote alone does not impose an execution limit.
    """
    observed = _as_of(as_of)
    canonical = validate_price_policy(policy, as_of=observed)
    bounds = {
        "max_input_tokens": _bounded_integer(max_input_tokens, "max_input_tokens", MAX_TOKENS_PER_REQUEST),
        "max_output_tokens": _bounded_integer(max_output_tokens, "max_output_tokens", MAX_TOKENS_PER_REQUEST),
        "max_requests": _bounded_integer(max_requests, "max_requests", MAX_REQUESTS),
    }
    policy_bytes = json.dumps(canonical, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":"), allow_nan=False).encode("utf-8")
    policy_sha256 = hashlib.sha256(policy_bytes).hexdigest()
    fx = canonical["fx"]["rate_to_cny"] if canonical["currency"] == "USD" else "1"
    with localcontext(Context(prec=80)):
        fee = ((Decimal(canonical["input_per_million"]) * max_input_tokens
                + Decimal(canonical["output_per_million"]) * max_output_tokens)
               * max_requests / Decimal(1_000_000))
        raw_cny = fee * Decimal(fx)
        upper = raw_cny.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
    evidence = {
        "schema_version": QUOTE_VERSION, "policy": canonical, "quoted_at": _utc(observed),
        **bounds, "token_bounds_scope": "per-request", "fx_rate_to_cny": fx,
        "upper_quote_currency_unrounded": format(fee, "f"),
        "upper_cny_unrounded": format(raw_cny, "f"),
        "rounding": "ROUND_CEILING", "cny_decimal_places": 6,
        "policy_sha256": policy_sha256,
    }
    return {"upper_cny": format(upper, ".6f"), "pricing_evidence": evidence, "policy_sha256": policy_sha256}


def validate_cost_quote(quote, *, as_of=None):
    """Recompute a persisted quote and optionally check its validity at admission time."""
    try:
        evidence = quote["pricing_evidence"]
        quoted_at = _timestamp(evidence["quoted_at"], "quoted_at")
        expected = quote_cost_upper(evidence["policy"], max_input_tokens=evidence["max_input_tokens"],
                                    max_output_tokens=evidence["max_output_tokens"],
                                    max_requests=evidence["max_requests"], as_of=quoted_at)
        if type(quote) is not dict or quote != expected:
            raise ValueError("Pricing quote does not match its calculation")
        if as_of is not None:
            observed = _as_of(as_of)
            if quoted_at > observed:
                raise ValueError("Pricing quote was calculated after admission")
            validate_price_policy(evidence["policy"], as_of=observed)
        policy = expected["pricing_evidence"]["policy"]
        evidence_sha256(policy.get("source_sha256"))
        if policy["currency"] == "USD":
            evidence_sha256(policy["fx"].get("source_sha256"), "fx.source_sha256")
    except (KeyError, TypeError):
        raise ValueError("A complete pricing quote is required") from None
    return expected
