"""Strict configuration for supported research hypotheses, never adoption proof.

Only thresholds and score weights vary. Feature windows and market coverage are
fixed to the fields the current producer actually calculates. Persisted adoption
owns version uniqueness and authorization; a caller-provided version is only an
identifier, and no configuration can self-declare an investment validation.
"""
from __future__ import annotations

import hashlib
import json
import math
import re


RULE_VERSION = "stock-rules.v1"
MIN_PEERS = 20
MIN_AMOUNT = 50_000_000
MAX_AMOUNT = 1_000_000_000_000
WEIGHT_TOLERANCE = 1e-9
_VERSION = re.compile(r"stock-rules\.[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")
DEFAULT_CONFIG = {
    "schema_version": "stock-rule-config.v1", "rule_version": RULE_VERSION,
    "validation_status": "unvalidated-hypothesis",
    "base": {"exchanges": ["SH", "SZ"], "board": "main", "exclude_financial": True,
             "minimum_listing_years": 1, "amount_window": 60,
             "minimum_amount_median": MIN_AMOUNT, "minimum_industry_peers": MIN_PEERS},
    "percentile_method": "ascending-average-rank", "tie_break": "code-ascending",
    "B": {"ma_windows": [60, 120], "relative_return_window": 20,
          "drawdown_window": 120, "positive_ttm_profit_and_cashflow": True,
          "weights": {"relative_return": 0.5, "inverse_drawdown": 0.3, "inverse_ma_bias": 0.2}},
    "C": {"consecutive_completed_years": 3, "each_year_positive": True,
          "minimum_roe_percentile": 0.6, "minimum_cash_conversion": 0.8,
          "positive_pe_at_most_industry_median": True, "debt_at_most_industry_median": True,
          "weights": {"roe": 0.4, "cash_conversion": 0.3, "inverse_pe": 0.3}},
}
# Immutable serialized authority; the public compatibility dict is not trusted.
_DEFAULT_JSON = json.dumps(DEFAULT_CONFIG, sort_keys=True, separators=(",", ":"), allow_nan=False)


def get_default_config() -> dict:
    """Return the original v1 hypothesis, independent of any public dict edits."""
    return json.loads(_DEFAULT_JSON)


def _object(value, fields, path):
    if type(value) is not dict or set(value) != set(fields):
        raise ValueError(f"{path}: exactly the supported configuration fields are required")
    return value


def _fixed(value, expected, path):
    if type(value) is not type(expected) or value != expected:
        raise ValueError(f"{path}: the implemented contract requires {expected!r}")
    if type(expected) is list:
        if any(type(item) is not type(required) for item, required in zip(value, expected)):
            raise ValueError(f"{path}: list items have incorrect types")
        return list(expected)
    return expected


def _number(value, maximum, path):
    if type(value) not in (int, float) or not 0 <= value <= maximum or not math.isfinite(value):
        raise ValueError(f"{path}: a finite number from 0 to {maximum} is required")
    # Equivalent integer/float spellings and negative zero have one identity.
    # All supported numbers are below 2**53, so this does not lose precision.
    return int(value) if value == int(value) else value


def _weights(value, names, path):
    _object(value, names, path)
    normalized = {name: _number(value[name], 1 + WEIGHT_TOLERANCE, f"{path}.{name}") for name in names}
    if abs(math.fsum(normalized.values()) - 1) > WEIGHT_TOLERANCE:
        raise ValueError(f"{path}: weights must sum to 1 within {WEIGHT_TOLERANCE}")
    # Do not renormalize the caller's chosen weights or silently fix mistakes.
    return normalized


def validate_rule_config(config: dict) -> dict:
    """Return a detached canonical dict; reject omissions, extras and coercion.

    Integer contract fields require actual ints, not floats or bools. Numeric
    thresholds and weights accept only finite Python int/float values. Semantic
    weight sums are checked here in addition to the distributable JSON schema.
    """
    default = get_default_config()
    _object(config, default, "config")
    version = config["rule_version"]
    if type(version) is not str or not _VERSION.fullmatch(version):
        raise ValueError("rule_version: stock-rules.<safe identifier> is required")
    result = {key: _fixed(config[key], default[key], key) for key in
              ("schema_version", "validation_status", "percentile_method", "tie_break")}
    result["rule_version"] = version
    base = _object(config["base"], default["base"], "base")
    result["base"] = {key: _fixed(base[key], expected, f"base.{key}")
                      for key, expected in default["base"].items() if key != "minimum_amount_median"}
    result["base"]["minimum_amount_median"] = _number(base["minimum_amount_median"], MAX_AMOUNT,
                                                      "base.minimum_amount_median")
    b = _object(config["B"], default["B"], "B")
    result["B"] = {key: _fixed(b[key], expected, f"B.{key}")
                   for key, expected in default["B"].items() if key != "weights"}
    result["B"]["weights"] = _weights(b["weights"], default["B"]["weights"], "B.weights")
    c = _object(config["C"], default["C"], "C")
    result["C"] = {key: _fixed(c[key], expected, f"C.{key}") for key, expected in default["C"].items()
                   if key not in {"minimum_roe_percentile", "minimum_cash_conversion", "weights"}}
    result["C"]["minimum_roe_percentile"] = _number(c["minimum_roe_percentile"], 1,
                                                  "C.minimum_roe_percentile")
    result["C"]["minimum_cash_conversion"] = _number(c["minimum_cash_conversion"], 5,
                                                   "C.minimum_cash_conversion")
    result["C"]["weights"] = _weights(c["weights"], default["C"]["weights"], "C.weights")
    # Stable nested key order as well as stable serialized identity.
    return json.loads(json.dumps(result, sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False, allow_nan=False))


def config_sha256(config: dict) -> str:
    """Hash validated, normalized content, including rule_version and status."""
    normalized = validate_rule_config(config)
    content = json.dumps(normalized, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(content).hexdigest()
