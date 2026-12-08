from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import localcontext
import hashlib
import json

import pytest

from stock_workbench.features import build_feature_snapshot, SUSPENSION_POLICY
from stock_workbench.screening import screen_snapshot


AS_OF = "2026-11-26T20:30:00+08:00"
AVAILABLE = "2026-11-26T18:00:00+08:00"
TRADE_DATE = "2026-11-26"
CODE = "600519.SH"


def bundle():
    cursor, days = date(2026, 11, 26), []
    while len(days) < 120:
        if cursor.weekday() < 5:
            days.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    days.reverse()
    return {
        "calendar": days, "industry_version": "test-industry-v1",
        "universe": [{"code": CODE, "name": "Fixture", "exchange": "SH", "board": "main",
                      "industry": "industry-a", "listing_date": "2000-01-01", "status_known": True,
                      "is_financial": False, "is_st": False, "is_delisting": False,
                      "is_delisted": False, "is_suspended": False,
                      "available_at": AVAILABLE, "source_id": "fixture:metadata"}],
        "bars": [{"code": CODE, "date": day, "open": float(100 + index),
                  "close": float(100 + index), "amount": 60_000_000,
                  "amount_unit": "CNY", "price_basis": "total-return-v1",
                  "available_at": AVAILABLE, "source_id": "fixture:prices"}
                 for index, day in enumerate(days)],
    }


def build(data):
    return build_feature_snapshot(data, snapshot_id="fixture-snapshot", as_of=AS_OF, trade_date=TRADE_DATE)


def financial(year, metric, value, *, end=(12, 31), scope="consolidated", version_id="v1", **updates):
    result = {
        "ticker": CODE, "metric": metric, "currency": "CNY", "scope": scope,
        "period_start": f"{year}-01-01", "period_end": date(year, *end).isoformat(),
        "disclosed_at": f"{year + 1}-04-20T10:00:00+08:00" if end == (12, 31) else f"{year}-10-20T10:00:00+08:00",
        "value": value, "version_id": version_id, "unit": "base",
        "available_at": AVAILABLE, "source_id": "fixture:financials",
    }
    result.update(updates)
    return result


def with_financials():
    data = bundle()
    data["financials"] = []
    for year in (2023, 2024, 2025):
        data["financials"].extend([
            financial(year, "net_profit", 100), financial(year, "operating_cash_flow", 80),
            financial(year, "weighted_average_roe", 15, scope="attributable", unit="percent"),
        ])
    for metric in ("net_profit", "operating_cash_flow"):
        data["financials"].extend([financial(2026, metric, 70, end=(9, 30)),
                                   financial(2025, metric, 60, end=(9, 30))])
    data["financials"].extend([
        financial(2025, "net_profit", 90, scope="attributable"),
        financial(2025, "total_assets", 1000), financial(2025, "total_liabilities", 300),
    ])
    data["valuations"] = [{"code": CODE, "date": TRADE_DATE, "market_cap": 1800,
                           "available_at": AVAILABLE, "source_id": "fixture:valuation"}]
    return data


def test_complete_calendar_windows_produce_reproducible_features():
    original = bundle()
    row = build(original)["stocks"][0]
    assert row["close"] == 219
    assert row["ma60"] == pytest.approx(sum(range(160, 220)) / 60)
    assert row["ma120"] == pytest.approx(sum(range(100, 220)) / 120)
    assert row["return20"] == pytest.approx(219 / 199 - 1)
    assert row["mdd120"] == 0
    assert len(row["amount_60d"]) == 60
    assert row["feature_provenance"]["suspension_policy"] == SUSPENSION_POLICY
    assert build(original) == build(deepcopy(original))
    assert "feature_status" not in original["universe"][0]


def test_drawdown_uses_peak_before_trough():
    data = bundle()
    data["bars"][-2]["close"] = 300
    data["bars"][-1]["close"] = 150
    assert build(data)["stocks"][0]["mdd120"] == pytest.approx(0.5)


@pytest.mark.parametrize("basis", ["raw-unadjusted", "qfq", None])
def test_unverified_corporate_action_basis_does_not_generate_price_features(basis):
    data = bundle()
    data["bars"][-1]["price_basis"] = basis
    row = build(data)["stocks"][0]
    assert all(row[field] is None for field in ("close", "ma60", "ma120", "return20", "mdd120"))
    assert "total_return_price_basis_unverified" in row["feature_issues"]
    assert row["amount_60d"][-1] == 60_000_000


def test_adjusted_split_example_has_no_false_fifty_percent_drawdown():
    data = bundle()
    for bar in data["bars"]:
        bar["open"] = bar["close"] = 10
    # Raw quoted last price is 5 after a 2-for-1 split; the supplied, normalized
    # total-return series remains 10. The builder never invents this adjustment.
    data["bars"][-1]["raw_close"] = 5
    data["bars"][-1]["corporate_action_evidence"] = "fixture:two-for-one"
    row = build(data)["stocks"][0]
    assert row["return20"] == 0
    assert row["mdd120"] == 0


def test_adjusted_bars_expose_and_validate_each_corporate_action_source():
    data = bundle()
    action_id = "fixture:distribution-notice"
    data["bars"][-1]["input_source_ids"] = ["fixture:prices", action_id]
    data["sources"] = [{"source_id": key} for key in ("fixture:metadata", "fixture:prices", action_id)]
    assert action_id in build(data)["stocks"][0]["input_source_ids"]
    data["sources"][-1]["published_at"] = "2026-11-26T18:30:00+08:00"
    with pytest.raises(ValueError, match="predates source published_at"):
        build(data)
    data["sources"].pop()
    with pytest.raises(ValueError, match="source evidence is absent for fixture:distribution-notice"):
        build(data)


def test_unknown_date_is_not_filled_and_old_data_cannot_be_relabelled_today():
    data = bundle()
    data["bars"].pop()
    row = build(data)["stocks"][0]
    assert row["close"] is None
    assert row["amount_60d"][-1] is None
    assert "price_120d_calendar_window_incomplete" in row["feature_issues"]


def test_confirmed_suspension_zero_amount_requires_explicit_price():
    data = bundle()
    data["bars"][-2].update(is_suspended=True, amount=None, close=None)
    row = build(data)["stocks"][0]
    assert row["amount_60d"][-2] == 0
    assert row["ma60"] is None
    assert "price_120d_calendar_window_incomplete" in row["feature_issues"]


def test_future_available_bar_is_filtered_instead_of_used():
    data = bundle()
    data["bars"][-1]["available_at"] = "2026-11-26T21:00:00+08:00"
    snapshot = build(data)
    assert snapshot["future_records_filtered"]["bars"] == 1
    assert snapshot["stocks"][0]["close"] is None


def test_future_universe_metadata_is_rejected():
    data = bundle()
    data["universe"][0]["available_at"] = "2026-11-26T21:00:00+08:00"
    with pytest.raises(ValueError, match="unavailable as_of"):
        build(data)


@pytest.mark.parametrize("trade_date", ["2026-01-02", "2026-11-25", "2026-11-27"])
def test_raw_features_cannot_assign_later_knowledge_to_an_earlier_signal(trade_date):
    with pytest.raises(ValueError, match="Asia/Shanghai"):
        build_feature_snapshot(with_financials(), snapshot_id="backdated", as_of=AS_OF, trade_date=trade_date)


def test_raw_features_use_the_shanghai_date_when_utc_is_the_previous_day():
    data = bundle()
    data["bars"] = []  # At 00:30 Shanghai no current-day closing price is known.
    data["universe"][0]["available_at"] = "2026-11-25T16:00:00Z"
    snapshot = build_feature_snapshot(data, snapshot_id="utc-date", as_of="2026-11-25T16:30:00Z",
                                      trade_date=TRADE_DATE)
    assert snapshot["trade_date"] == "2026-11-26"
    assert snapshot["stocks"][0]["close"] is None
    with pytest.raises(ValueError, match="Asia/Shanghai"):
        build_feature_snapshot(data, snapshot_id="wrong-date", as_of="2026-11-25T16:30:00Z",
                               trade_date="2026-11-25")


def test_duplicate_stock_day_is_rejected_even_when_values_agree():
    data = bundle()
    data["bars"].append(deepcopy(data["bars"][-1]))
    with pytest.raises(ValueError, match="duplicate visible"):
        build(data)


def test_calendar_duplicate_and_noncalendar_bar_are_rejected():
    data = bundle()
    data["calendar"].append(data["calendar"][-1])
    with pytest.raises(ValueError, match="unique"):
        build(data)
    data = bundle()
    data["bars"][0]["date"] = "2026-11-22"
    with pytest.raises(ValueError, match="absent from the trading calendar"):
        build(data)


def test_amount_unit_is_normalized_before_liquidity_calculation():
    data = bundle()
    for bar in data["bars"]:
        bar.update(amount=6000, amount_unit="CNY_10000")
    assert build(data)["stocks"][0]["amount_60d"] == [60_000_000] * 60
    data["bars"][-1]["amount_unit"] = "guessed_units"
    with pytest.raises(ValueError, match="unknown amount unit"):
        build(data)


@pytest.mark.parametrize("field,value", [("close", True), ("amount", float("nan")),
                                         ("amount", -1), ("close", float("inf"))])
def test_illegal_raw_numbers_are_rejected(field, value):
    data = bundle()
    data["bars"][-1][field] = value
    with pytest.raises(ValueError):
        build(data)


def test_unknown_qualification_is_retained_as_missing_by_screening():
    data = bundle()
    data["universe"][0]["status_known"] = False
    result = screen_snapshot(build(data))
    assert all(row["status"] == "missing" for row in result["diagnostics"])
    assert all("qualification_unknown" in row["reasons"] for row in result["diagnostics"])


def test_original_financial_periods_feed_ttm_annuals_valuation_and_leverage():
    row = build(with_financials())["stocks"][0]
    assert row["ttm_net_profit"] == 110
    assert row["ttm_operating_cashflow"] == 90
    assert row["annual_financials"][0]["roe"] == pytest.approx(0.15)
    assert row["pe_ttm"] == 20
    assert row["debt_ratio"] == 0.3
    assert row["feature_status"] == "complete"


def test_liabilities_above_assets_are_preserved_as_complete_financial_data():
    data = with_financials()
    for statement in data["financials"]:
        if statement["metric"] == "total_liabilities":
            statement["value"] = 1200
    row = build(data)["stocks"][0]
    assert row["debt_ratio"] == pytest.approx(1.2)
    assert row["feature_status"] == "complete"
    assert not any("debt_ratio" in issue for issue in row["feature_issues"])


def test_raw_annual_report_cannot_be_disclosed_before_its_year_has_ended():
    data = with_financials()
    data["financials"][0]["disclosed_at"] = "2023-12-31T23:59:59+08:00"
    with pytest.raises(ValueError, match="period end"):
        build(data)


def test_missing_ttm_component_cannot_fall_back_to_stale_annual():
    data = with_financials()
    data["financials"] = [row for row in data["financials"] if not (
        row["metric"] == "net_profit" and row["scope"] == "consolidated" and row["period_end"] == "2025-09-30")]
    assert build(data)["stocks"][0]["ttm_net_profit"] is None


def test_future_revision_does_not_replace_original_financials():
    data = with_financials()
    data["financials"].append(financial(2025, "net_profit", 999,
                                        version_id="v2", disclosed_at="2026-11-27T10:00:00+08:00",
                                        available_at="2026-11-27T10:01:00+08:00"))
    result = build(data)
    assert result["future_records_filtered"]["financials"] == 1
    assert result["stocks"][0]["ttm_net_profit"] == 110
    assert result["stocks"][0]["annual_financials"][0]["net_profit"] == 100


def test_annual_profit_and_cashflow_scopes_are_not_mixed():
    data = with_financials()
    for row in data["financials"]:
        if row["metric"] == "operating_cash_flow":
            row["scope"] = "attributable"
    result = build(data)["stocks"][0]
    assert result["ttm_operating_cashflow"] is None
    assert all(row["operating_cashflow"] is None for row in result["annual_financials"])


def test_source_raw_digest_and_time_are_checked_and_retained():
    data = bundle()
    raw = json.dumps({"fixture": "original evidence"})
    data["sources"] = [{"source_id": source_id, "raw_content": raw,
                        "raw_sha256": hashlib.sha256(raw.encode()).hexdigest(), "fetched_at": AVAILABLE}
                       for source_id in ("fixture:metadata", "fixture:prices")]
    result = build(data)
    assert result["source_evidence"] == data["sources"]
    assert result["raw_input_evidence"]["bars"][-1]["source_id"] == "fixture:prices"
    assert result["raw_source_verified"] is False
    data["sources"][0]["raw_content"] = "tampered"
    with pytest.raises(ValueError, match="digest mismatch"):
        build(data)


def test_record_cannot_claim_availability_before_source_capture():
    data = bundle()
    data["sources"] = [{"source_id": "fixture:metadata", "fetched_at": "2026-11-26T19:00:00+08:00"},
                       {"source_id": "fixture:prices", "fetched_at": AVAILABLE}]
    with pytest.raises(ValueError, match="predates source"):
        build(data)


def test_metadata_cannot_smuggle_precomputed_financial_features():
    data = bundle()
    data["universe"][0].update(ttm_net_profit=9999, pe_ttm=1, annual_financials=[{"year": 2025}])
    row = build(data)["stocks"][0]
    assert row["ttm_net_profit"] is None
    assert row["pe_ttm"] is None
    assert row["annual_financials"] == []


def test_suspension_and_ohlc_contradictions_are_rejected():
    data = bundle()
    data["bars"][-1].update(is_suspended=True, amount=0)
    with pytest.raises(ValueError, match="suspension status conflict"):
        build(data)
    data = bundle()
    data["bars"][-1].update(high=100, low=90)
    with pytest.raises(ValueError, match="outside its low/high"):
        build(data)


def test_financial_normalization_is_independent_of_global_decimal_precision():
    data = with_financials()
    with localcontext() as context:
        context.prec = 1
        row = build(data)["stocks"][0]
    assert row["annual_financials"][0]["roe"] == 0.15
    assert row["ttm_net_profit"] == 110
    assert row["debt_ratio"] == 0.3
