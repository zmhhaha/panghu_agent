"""Deterministic, point-in-time screening of precomputed feature snapshots.

This module does not fetch data, call models, place orders or assert that a rule
is profitable. Upstream producers must establish feature-window completeness
and total-return provenance; this layer checks the supplied snapshot contract.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
import math
from statistics import fmean, median

from .rules import (DEFAULT_CONFIG, MIN_AMOUNT, MIN_PEERS, RULE_VERSION,
                    config_sha256, get_default_config, validate_rule_config)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _instant(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timezone_required")
    return parsed


def _percentiles(values):
    """Average-rank percentiles, keyed by stock code; never by row order."""
    ordered = sorted(values.items(), key=lambda item: (item[1], item[0]))
    result = {}
    n = len(ordered)
    if n < 2:
        return result
    i = 0
    while i < n:
        j = i + 1
        while j < n and ordered[j][1] == ordered[i][1]:
            j += 1
        value = ((i + j - 1) / 2) / (n - 1)
        for code, _ in ordered[i:j]:
            result[code] = value
        i = j
    return result


def _base(stock, trade_day, as_of, minimum_amount=MIN_AMOUNT):
    excluded = []
    if stock.get("exchange") not in ("SH", "SZ") or stock.get("board") != "main":
        excluded.append("outside_main_board")
    if stock.get("is_financial") is True:
        excluded.append("financial_industry_excluded")
    if excluded:
        return "excluded", excluded
    if stock.get("status_known") is not True:
        return "missing", ["qualification_unknown"]
    if stock.get("is_financial") is not False:
        return "missing", ["financial_industry_unknown"]
    if _instant(stock["available_at"]) > as_of:
        return "missing", ["not_available_as_of"]
    if not stock.get("industry"):
        return "missing", ["industry_missing"]
    listing = date.fromisoformat(stock["listing_date"])
    if listing >= trade_day:
        return "excluded", ["listing_less_than_one_year"]
    try:
        anniversary = listing.replace(year=listing.year + 1)
    except ValueError:
        anniversary = listing.replace(year=listing.year + 1, day=28)
    if anniversary > trade_day:
        excluded.append("listing_less_than_one_year")
    for field in ("is_st", "is_delisting", "is_delisted"):
        if stock.get(field) is True:
            excluded.append(field)
        elif stock.get(field) is not False:
            return "missing", [field + "_unknown"]
    if excluded:
        return "excluded", excluded
    if stock.get("is_suspended") is True:
        return "suspended", ["trading_suspended"]
    if stock.get("is_suspended") is not False:
        return "missing", ["suspension_status_unknown"]
    amounts = stock.get("amount_60d")
    if not isinstance(amounts, list) or len(amounts) != 60:
        return "missing", ["amount_window_incomplete"]
    if any(not _number(x) or x < 0 for x in amounts):
        return "missing", ["amount_window_missing_or_invalid"]
    if median(amounts) < minimum_amount:
        return "excluded", ["amount_median_below_threshold"]
    return "eligible", []


def base_eligibility(stock: dict, trade_day: date, as_of: datetime,
                     config: dict | None = None) -> tuple[str, list[str]]:
    """Apply the same base contract to a previously validated snapshot row.

    Financial qualification and pool scores do not enter the base universe.
    Freeze returned membership at signal time rather than using later rules.
    """
    if type(trade_day) is not date or not isinstance(as_of, datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("A date and timezone-aware cutoff are required")
    configured = validate_rule_config(get_default_config() if config is None else config)
    return _base(stock, trade_day, as_of, configured["base"]["minimum_amount_median"])


def _b_features(stock):
    errors = []
    for field in ("close", "ma60", "return20", "mdd120"):
        if not _number(stock.get(field)):
            errors.append(field + "_missing")
    if errors:
        return None, errors
    if stock["close"] <= 0 or stock["ma60"] <= 0:
        return None, ["price_or_ma_invalid"]
    if not 0 <= stock["mdd120"] <= 1 or stock["return20"] < -1:
        return None, ["return_or_drawdown_invalid"]
    bias = stock["close"] / stock["ma60"] - 1
    if not math.isfinite(bias):
        return None, ["ma60_bias_not_finite"]
    return {"return20": stock["return20"], "mdd120": stock["mdd120"],
            "ma60_bias": bias}, []


def _available_annuals(stock, as_of, trade_day):
    by_year = {}
    for annual in stock.get("annual_financials") or []:
        year = annual.get("year")
        if type(year) is not int or year >= trade_day.year:
            continue
        published = _instant(annual["published_at"])
        if published > as_of:
            continue
        previous = by_year.get(year)
        if previous is None or published > _instant(previous["published_at"]):
            by_year[year] = annual
    years = sorted(by_year, reverse=True)[:3]
    if len(years) != 3 or years != list(range(years[0], years[0] - 3, -1)):
        return None, ["three_consecutive_disclosed_years_required"]
    return [by_year[year] for year in years], []


def _known_financial_failures(stock, pool, as_of, trade_day, minimum_cash_conversion=0.8):
    """Known hard failures do not depend on optional comparison coverage."""
    if pool == "B":
        return [reason for field, reason in (("ttm_net_profit", "ttm_profit_not_positive"),
                 ("ttm_operating_cashflow", "ttm_cashflow_not_positive"))
                if _number(stock.get(field)) and stock[field] <= 0]
    annuals, _ = _available_annuals(stock, as_of, trade_day)
    if annuals is None:
        return []
    failures = []
    if any(_number(item.get(key)) and item[key] <= 0 for item in annuals
           for key in ("net_profit", "operating_cashflow")):
        failures.append("annual_profit_or_cashflow_not_positive")
    if all(_number(item.get(key)) for item in annuals for key in ("net_profit", "operating_cashflow")):
        profit = sum(item["net_profit"] for item in annuals)
        cashflow = sum(item["operating_cashflow"] for item in annuals)
        if (_number(profit) and profit > 0 and _number(cashflow)
                and cashflow / profit < minimum_cash_conversion):
            failures.append("cash_conversion_below_0_8")
    return failures


def _c_features(stock, as_of, trade_day):
    annuals, errors = _available_annuals(stock, as_of, trade_day)
    if annuals is None:
        return None, errors
    years = [item["year"] for item in annuals]
    for annual in annuals:
        if any(not _number(annual.get(key)) for key in
               ("net_profit", "operating_cashflow", "roe")):
            return None, ["annual_financials_incomplete"]
    profit = sum(item["net_profit"] for item in annuals)
    cashflow = sum(item["operating_cashflow"] for item in annuals)
    if not _number(profit) or profit <= 0:
        return None, ["cash_conversion_denominator_invalid"]
    if not _number(cashflow) or not _number(cashflow / profit):
        return None, ["cash_conversion_not_finite"]
    errors = [key + "_missing" for key in ("pe_ttm", "debt_ratio")
              if not _number(stock.get(key))]
    if errors:
        return None, errors
    if stock["debt_ratio"] < 0:
        return None, ["debt_ratio_invalid"]
    return {"roe_median_3y": median(item["roe"] for item in annuals),
            "cash_conversion_3y": cashflow / profit,
            "pe_ttm": stock["pe_ttm"], "debt_ratio": stock["debt_ratio"],
            "annual_years": years,
            "annual_positive": all(item["net_profit"] > 0 and item["operating_cashflow"] > 0
                                   for item in annuals)}, []


def screen_snapshot(snapshot: dict, config: dict | None = None) -> dict:
    """Return accepted pools and a diagnostic for every stock/pool pair.

    The supplied hypothesis is validated and frozen into this result. Only
    thresholds and weights vary; unavailable feature windows are never guessed.
    """
    from .contracts import validate_snapshot

    config = validate_rule_config(get_default_config() if config is None else config)
    config_hash = config_sha256(config)
    minimum_amount = config["base"]["minimum_amount_median"]
    minimum_roe = config["C"]["minimum_roe_percentile"]
    minimum_cash = config["C"]["minimum_cash_conversion"]
    weights_b, weights_c = config["B"]["weights"], config["C"]["weights"]
    snapshot = validate_snapshot(snapshot)
    as_of = _instant(snapshot["as_of"])
    trade_day = date.fromisoformat(snapshot["trade_date"])
    stocks = sorted(snapshot["stocks"], key=lambda item: item["code"])
    base, features, errors = {}, {"B": {}, "C": {}}, {"B": {}, "C": {}}
    groups = {"B": defaultdict(list), "C": defaultdict(list)}
    for stock in stocks:
        code = stock["code"]
        base[code] = _base(stock, trade_day, as_of, minimum_amount)
        if base[code][0] != "eligible":
            continue
        for pool, prepared in (("B", _b_features(stock)),
                               ("C", _c_features(stock, as_of, trade_day))):
            value, reasons = prepared
            errors[pool][code] = reasons
            if value is not None:
                features[pool][code] = value
                groups[pool][stock["industry"]].append(code)

    references = {"B": {}, "C": {}}
    for pool in ("B", "C"):
        for industry, codes in groups[pool].items():
            if len(codes) < MIN_PEERS:
                continue
            metrics = features[pool]
            if pool == "B":
                baseline = fmean(metrics[code]["return20"] for code in codes)
                references[pool][industry] = {
                    "peer_count": len(codes), "industry_return20": baseline,
                    "return_rank": _percentiles({code: metrics[code]["return20"] - baseline for code in codes}),
                    "drawdown_rank": _percentiles({code: metrics[code]["mdd120"] for code in codes}),
                    "bias_rank": _percentiles({code: metrics[code]["ma60_bias"] for code in codes})}
            else:
                positives = [metrics[code]["pe_ttm"] for code in codes if metrics[code]["pe_ttm"] > 0]
                if len(positives) < MIN_PEERS:
                    continue
                references[pool][industry] = {
                    "peer_count": len(codes), "positive_pe_peer_count": len(positives),
                    "positive_pe_median": median(positives),
                    "debt_median": median(metrics[code]["debt_ratio"] for code in codes),
                    "roe_rank": _percentiles({code: metrics[code]["roe_median_3y"] for code in codes}),
                    "cash_rank": _percentiles({code: metrics[code]["cash_conversion_3y"] for code in codes}),
                    "pe_rank": _percentiles({code: metrics[code]["pe_ttm"] for code in codes})}

    pools, diagnostics = {"B": [], "C": []}, []
    counts = {pool: {key: 0 for key in ("qualified", "excluded", "missing", "suspended")}
              for pool in pools}
    for stock in stocks:
        code = stock["code"]
        for pool in pools:
            status, base_reasons = base[code]
            reasons = list(base_reasons)
            metrics, score = {}, None
            hard = _known_financial_failures(stock, pool, as_of, trade_day, minimum_cash)
            data_reasons = []
            if hard:
                if status in ("missing", "suspended"):
                    data_reasons.extend(base_reasons)
                elif status == "eligible":
                    data_reasons.extend(errors[pool].get(code, []))
                    if stock["industry"] not in references[pool]:
                        data_reasons.append("industry_peers_below_20")
                reasons = sorted(set(hard + (base_reasons if status == "excluded" else [])))
                status = "excluded"
            elif status == "eligible":
                value = features[pool].get(code)
                reference = references[pool].get(stock["industry"])
                if value is None:
                    status, reasons = "missing", errors[pool][code]
                elif reference is None:
                    status, reasons = "missing", ["industry_peers_below_20"]
                else:
                    metrics = dict(value, peer_count=reference["peer_count"])
                    if pool == "B":
                        missing = [key + "_missing" for key in
                                   ("ma120", "ttm_net_profit", "ttm_operating_cashflow")
                                   if not _number(stock.get(key))]
                        if missing or stock["ma120"] <= 0:
                            status, reasons = "missing", missing or ["ma120_invalid"]
                        else:
                            if stock["ttm_net_profit"] <= 0:
                                reasons.append("ttm_profit_not_positive")
                            if stock["ttm_operating_cashflow"] <= 0:
                                reasons.append("ttm_cashflow_not_positive")
                            if not stock["close"] > stock["ma60"] > stock["ma120"]:
                                reasons.append("trend_condition_failed")
                            if value["return20"] <= reference["industry_return20"]:
                                reasons.append("industry_relative_return_not_positive")
                            metrics.update(industry_return20=reference["industry_return20"],
                                           relative_return20=value["return20"] - reference["industry_return20"],
                                           return_percentile=reference["return_rank"][code],
                                           drawdown_percentile=reference["drawdown_rank"][code],
                                           bias_percentile=reference["bias_rank"][code])
                            score = 100 * (weights_b["relative_return"] * reference["return_rank"][code]
                                           + weights_b["inverse_drawdown"] * (1 - reference["drawdown_rank"][code])
                                           + weights_b["inverse_ma_bias"] * (1 - reference["bias_rank"][code]))
                            status = "excluded" if reasons else "qualified"
                    else:
                        if not value["annual_positive"]:
                            reasons.append("annual_profit_or_cashflow_not_positive")
                        if reference["roe_rank"][code] < minimum_roe:
                            reasons.append("roe_percentile_below_0_60")
                        if value["cash_conversion_3y"] < minimum_cash:
                            reasons.append("cash_conversion_below_0_8")
                        if not 0 < value["pe_ttm"] <= reference["positive_pe_median"]:
                            reasons.append("pe_above_positive_industry_median_or_invalid")
                        if value["debt_ratio"] > reference["debt_median"]:
                            reasons.append("debt_above_industry_median")
                        metrics.update(roe_percentile=reference["roe_rank"][code],
                                       cash_percentile=reference["cash_rank"][code],
                                       pe_percentile=reference["pe_rank"][code],
                                       positive_pe_median=reference["positive_pe_median"],
                                       positive_pe_peer_count=reference["positive_pe_peer_count"],
                                       debt_median=reference["debt_median"])
                        score = 100 * (weights_c["roe"] * reference["roe_rank"][code]
                                       + weights_c["cash_conversion"] * reference["cash_rank"][code]
                                       + weights_c["inverse_pe"] * (1 - reference["pe_rank"][code]))
                        status = "excluded" if reasons else "qualified"
            counts[pool][status] += 1
            # Legacy reason IDs remain stable for lifecycle classification; use
            # these actual thresholds, not numbers embedded in the old IDs.
            thresholds = {"minimum_amount_median": minimum_amount}
            if pool == "C":
                thresholds.update(minimum_roe_percentile=minimum_roe, minimum_cash_conversion=minimum_cash)
            diagnostics.append({"code": code, "pool": pool, "status": status, "reasons": reasons,
                                "data_reasons": sorted(set(data_reasons)),
                                "rule_version": config["rule_version"], "config_sha256": config_hash,
                                "thresholds": dict(thresholds),
                                "comparison_peer_count": len(groups[pool].get(stock.get("industry"), []))})
            if status == "qualified":
                pools[pool].append({"code": code, "name": stock.get("name", ""),
                                    "industry": stock["industry"], "pool": pool,
                                    "score": score, "metrics": metrics, "reasons": [],
                                    "rule_version": config["rule_version"], "config_sha256": config_hash,
                                    "thresholds": dict(thresholds), "weights": dict(config[pool]["weights"]),
                                    "source_id": stock["source_id"]})
    for rows in pools.values():
        rows.sort(key=lambda row: (-row["score"], row["code"]))
        for rank, row in enumerate(rows, 1):
            row["rank"] = rank
    coverage = {"total": len(stocks),
                "base_eligible": sum(state == "eligible" for state, _ in base.values()),
                "qualification_unknown": sum("qualification_unknown" in reasons for _, reasons in base.values()),
                "pools": {pool: dict(counts[pool], indicators_complete=len(features[pool])) for pool in pools}}
    return {"schema_version": "stock-screening-result.v1", "snapshot_id": snapshot["snapshot_id"],
            "rule_version": config["rule_version"], "config_sha256": config_hash,
            "config": config, "validation_status": config["validation_status"], "as_of": snapshot["as_of"],
            "trade_date": snapshot["trade_date"], "coverage": coverage,
            "base_universe_codes": [code for code, (state, _) in base.items() if state == "eligible"],
            "pools": pools, "diagnostics": diagnostics}
