"""Supported configuration boundaries and observable screening changes."""
from copy import deepcopy
from decimal import Decimal
from datetime import date, datetime
import hashlib
import json
from pathlib import Path

import pytest

from stock_workbench.episodes import transition_episode
from stock_workbench.rules import config_sha256, get_default_config, validate_rule_config
from stock_workbench.screening import base_eligibility, screen_snapshot


def hypothesis(**thresholds):
    config = get_default_config()
    config["rule_version"] = "stock-rules.test-1"
    config["C"].update(thresholds)
    return config


def snapshot(count=20):
    stocks = []
    for index in range(count):
        stocks.append(dict(code=f"{600001+index}.SH", name=f"Stock {index}", exchange="SH",
            board="main", industry="manufacturing", is_financial=False, listing_date="2020-01-01",
            status_known=True, is_st=False, is_delisting=False, is_delisted=False, is_suspended=False,
            available_at="2026-11-11T19:00:00+08:00", source_id="fixture-source",
            amount_60d=[50_000_000]*60, close=12, ma60=11, ma120=10, return20=index/100,
            mdd120=0.1, ttm_net_profit=100, ttm_operating_cashflow=110, pe_ttm=10, debt_ratio=0.4,
            annual_financials=[dict(year=year, net_profit=100, operating_cashflow=100,
                roe=(index+1)/100, published_at=f"{year+1}-04-01T10:00:00+08:00")
                for year in (2023, 2024, 2025)]))
    return dict(schema_version="stock-feature-snapshot.v1", snapshot_id="rules-fixture",
                as_of="2026-11-11T20:30:00+08:00", trade_date="2026-11-11",
                industry_version="fixture-v1", price_basis="total-return-v1", stocks=stocks)


def diagnostic(result, code, pool="C"):
    return next(row for row in result["diagnostics"] if row["code"] == code and row["pool"] == pool)


def set_path(config, path, value):
    target = config
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value


def test_default_config_retains_v1_values_and_identity():
    config = get_default_config()
    assert validate_rule_config(config) == config
    assert config["rule_version"] == "stock-rules.v1"
    assert config["base"]["minimum_amount_median"] == 50_000_000
    assert config["B"]["weights"] == {"relative_return":0.5,"inverse_drawdown":0.3,"inverse_ma_bias":0.2}
    assert config["C"]["minimum_roe_percentile"] == 0.6
    assert config["C"]["minimum_cash_conversion"] == 0.8
    result = screen_snapshot(snapshot())
    assert result == screen_snapshot(snapshot(), config)
    assert len(result["pools"]["B"]) == 10 and len(result["pools"]["C"]) == 8
    assert result["pools"]["B"][0]["score"] == 75
    assert result["pools"]["C"][0]["score"] == 70


def test_normalization_and_hash_ignore_key_order_and_equivalent_number_spelling():
    config = get_default_config()
    reordered = dict(reversed(list(config.items())))
    reordered = deepcopy(reordered)
    reordered["base"]["minimum_amount_median"] = 50_000_000.0
    assert config_sha256(config) == config_sha256(reordered)
    config["base"]["minimum_amount_median"] = -0.0
    normalized = validate_rule_config(config)
    assert type(normalized["base"]["minimum_amount_median"]) is int
    assert normalized["base"]["minimum_amount_median"] == 0
    expected = hashlib.sha256(json.dumps(normalized, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    assert config_sha256(config) == expected


def test_canonical_config_is_detached_and_never_mutates_the_caller():
    config = hypothesis()
    before = deepcopy(config)
    normalized = validate_rule_config(config)
    normalized["base"]["exchanges"].append("BJ")
    normalized["B"]["weights"]["relative_return"] = 1
    assert config == before
    validate_rule_config(before)


@pytest.mark.parametrize("path", [(), ("base",), ("B",), ("C",), ("B","weights"), ("C","weights")])
def test_unknown_fields_rejected_at_every_object_level(path):
    config = hypothesis()
    target = config
    for key in path:
        target = target[key]
    target["unimplemented"] = True
    with pytest.raises(ValueError):
        validate_rule_config(config)


@pytest.mark.parametrize("path", [("validation_status",),("base","amount_window"),
    ("B","ma_windows"),("C","each_year_positive"),("B","weights","relative_return")])
def test_missing_fields_are_not_filled_with_defaults(path):
    config = hypothesis()
    target = config
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    with pytest.raises(ValueError):
        validate_rule_config(config)


@pytest.mark.parametrize("path,value", [
    (("base","minimum_amount_median"), True), (("base","minimum_amount_median"), "50000000"),
    (("base","minimum_amount_median"), -1), (("base","minimum_amount_median"), 1_000_000_000_001),
    (("base","minimum_amount_median"), 10**400), (("base","minimum_amount_median"), Decimal("1")),
    (("base","minimum_amount_median"), float("nan")), (("base","minimum_amount_median"), float("inf")),
    (("C","minimum_roe_percentile"), -0.01), (("C","minimum_roe_percentile"), 1.01),
    (("C","minimum_roe_percentile"), True), (("C","minimum_cash_conversion"), 5.01),
    (("C","minimum_cash_conversion"), None), (("C","minimum_cash_conversion"), float("-inf")),
    (("B","weights","relative_return"), True), (("B","weights","relative_return"), float("nan")),
    (("C","weights","roe"), -0.1), (("C","weights","roe"), "0.4"),
])
def test_invalid_numeric_values_are_rejected_without_coercion(path, value):
    config = hypothesis()
    set_path(config, path, value)
    with pytest.raises(ValueError):
        validate_rule_config(config)


@pytest.mark.parametrize("path,value", [
    (("base","exchanges"), ["SZ","SH"]), (("base","exchanges"), ["SH","SZ","BJ"]),
    (("base","board"), "growth"), (("base","exclude_financial"), False),
    (("base","minimum_listing_years"), 2), (("base","minimum_listing_years"), True),
    (("base","minimum_listing_years"), 1.0), (("base","amount_window"), 30),
    (("base","minimum_industry_peers"), 19), (("base","minimum_industry_peers"), 20.0),
    (("B","ma_windows"), [20,60]), (("B","ma_windows"), [60.0,120.0]),
    (("B","ma_windows"), [60,120,250]), (("B","ma_windows"), (60,120)),
    (("B","relative_return_window"), 60), (("B","drawdown_window"), 250),
    (("B","positive_ttm_profit_and_cashflow"), False), (("B","positive_ttm_profit_and_cashflow"), 1),
    (("C","consecutive_completed_years"), 2), (("C","each_year_positive"), False),
    (("C","positive_pe_at_most_industry_median"), False), (("C","debt_at_most_industry_median"), False),
    (("percentile_method",), "dense-rank"), (("tie_break",), "random"),
    (("validation_status",), "validated"), (("schema_version",), "stock-rule-config.v2"),
])
def test_unimplemented_contract_variants_are_rejected(path, value):
    config = hypothesis()
    set_path(config, path, value)
    with pytest.raises(ValueError):
        validate_rule_config(config)


@pytest.mark.parametrize("version", ["v2", "stock-rules.", "stock-rules../private", "stock-rules.with space",
    "stock-rules.v2\n", "stock-rules."+"a"*81, 2, True])
def test_rule_version_requires_a_bounded_safe_identifier(version):
    config = hypothesis()
    config["rule_version"] = version
    with pytest.raises(ValueError):
        validate_rule_config(config)


def test_weights_must_sum_to_one_and_are_not_silently_renormalized():
    config = hypothesis()
    config["B"]["weights"] = dict(relative_return=0.3, inverse_drawdown=0.3, inverse_ma_bias=0.3)
    with pytest.raises(ValueError, match="sum to 1"):
        validate_rule_config(config)
    config["B"]["weights"] = dict(relative_return=1+5e-10, inverse_drawdown=0, inverse_ma_bias=0)
    assert validate_rule_config(config)["B"]["weights"]["relative_return"] == 1+5e-10
    config["B"]["weights"]["relative_return"] = 1+2e-9
    with pytest.raises(ValueError):
        validate_rule_config(config)


def test_changed_amount_threshold_is_used_and_missing_liquidity_stays_missing():
    config = hypothesis()
    data = snapshot(21)
    config["base"]["minimum_amount_median"] = 50_000_001
    result = screen_snapshot(data, config)
    assert result["coverage"]["base_eligible"] == 0
    assert "amount_median_below_threshold" in diagnostic(result, "600020.SH", "B")["reasons"]
    config["base"]["minimum_amount_median"] = 0
    data["stocks"][0]["amount_60d"] = [0]*60
    data["stocks"][1]["amount_60d"][0] = None
    result = screen_snapshot(data, config)
    assert result["coverage"]["base_eligible"] == 20
    assert diagnostic(result, "600002.SH", "B")["status"] == "missing"


def test_configured_roe_threshold_changes_qualification_at_the_exact_boundary():
    config = hypothesis(minimum_roe_percentile=1)
    result = screen_snapshot(snapshot(), config)
    assert [row["code"] for row in result["pools"]["C"]] == ["600020.SH"]
    row = diagnostic(result, "600019.SH")
    assert row["reasons"] == ["roe_percentile_below_0_60"]
    assert row["thresholds"]["minimum_roe_percentile"] == 1
    config["C"]["minimum_roe_percentile"] = 0
    assert len(screen_snapshot(snapshot(), config)["pools"]["C"]) == 20


def test_configured_cash_threshold_applies_before_missing_peers_and_keeps_legacy_lifecycle():
    config = hypothesis(minimum_cash_conversion=1.1)
    data = snapshot(19)
    data["stocks"][0]["annual_financials"][0]["roe"] = None
    result = screen_snapshot(data, config)
    row = diagnostic(result, "600001.SH")
    assert row["status"] == "excluded" and row["reasons"] == ["cash_conversion_below_0_8"]
    assert row["thresholds"]["minimum_cash_conversion"] == 1.1
    assert "annual_financials_incomplete" in row["data_reasons"]
    episode, _ = transition_episode(None, {"code":"600001.SH","pool":"C","status":"qualified","reasons":[]},
        trade_date="2026-11-10", rule_version="stock-rules.v1", run_id="old-run")
    exited, _ = transition_episode(episode, row, trade_date="2026-11-11",
        rule_version=result["rule_version"], run_id="new-run")
    assert exited["state"] == "exited"
    assert exited["last_rule_version"] == config["rule_version"]
    config["C"]["minimum_cash_conversion"] = 1
    assert len(screen_snapshot(snapshot(), config)["pools"]["C"]) == 8


def test_configured_weights_change_scores_and_rank_without_changing_qualification():
    data = snapshot()
    base = screen_snapshot(data)
    config = hypothesis()
    config["B"]["weights"] = dict(relative_return=0, inverse_drawdown=1, inverse_ma_bias=0)
    config["C"]["weights"] = dict(roe=0, cash_conversion=0, inverse_pe=1)
    result = screen_snapshot(data, config)
    for pool in ("B", "C"):
        assert {row["code"] for row in result["pools"][pool]} == {row["code"] for row in base["pools"][pool]}
        assert all(row["score"] == 50 for row in result["pools"][pool])
        assert [row["code"] for row in result["pools"][pool]] == sorted(row["code"] for row in result["pools"][pool])


def test_output_freezes_configuration_identity_and_actual_row_parameters():
    config = hypothesis(minimum_roe_percentile=0.7, minimum_cash_conversion=0.9)
    before = deepcopy(config)
    data = snapshot()
    source_before = deepcopy(data)
    result = screen_snapshot(data, config)
    assert config == before and data == source_before
    assert result["config"] == before and result["config_sha256"] == config_sha256(before)
    assert result["rule_version"] == "stock-rules.test-1"
    assert result["validation_status"] == "unvalidated-hypothesis"
    for row in result["diagnostics"] + result["pools"]["B"] + result["pools"]["C"]:
        assert row["config_sha256"] == result["config_sha256"]
        assert row["rule_version"] == result["rule_version"]
        if row["pool"] == "C":
            assert row["thresholds"]["minimum_roe_percentile"] == 0.7
            assert row["thresholds"]["minimum_cash_conversion"] == 0.9
    config["C"]["weights"]["roe"] = 0
    assert result["config"] == before
    result["pools"]["C"][0]["weights"]["roe"] = 0
    assert result["config"] == before


def test_changed_content_or_version_changes_configuration_digest():
    original = hypothesis()
    changed = deepcopy(original)
    changed["base"]["minimum_amount_median"] += 1
    assert config_sha256(changed) != config_sha256(original)
    changed = deepcopy(original)
    changed["rule_version"] = "stock-rules.test-2"
    assert config_sha256(changed) != config_sha256(original)


def test_schema_documents_fixed_windows_and_disallows_unknown_properties():
    path = Path(__file__).resolve().parents[2]/"stock_workbench/schemas/rule-config.schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert schema["properties"]["B"]["properties"]["ma_windows"]["const"] == [60,120]
    assert schema["properties"]["C"]["properties"]["consecutive_completed_years"]["const"] == 3


def test_public_base_helper_and_frozen_membership_share_configured_threshold():
    data = snapshot(21)
    data["stocks"][0]["ttm_net_profit"] = -1
    data["stocks"][1]["amount_60d"] = [40_000_000]*60
    config = hypothesis()
    config["base"]["minimum_amount_median"] = 40_000_000
    result = screen_snapshot(data, config)
    expected = [stock["code"] for stock in data["stocks"] if base_eligibility(stock,
        date.fromisoformat(data["trade_date"]), datetime.fromisoformat(data["as_of"]), config)[0] == "eligible"]
    assert result["base_universe_codes"] == expected
    assert len(expected) == 21 and "600001.SH" in expected
    assert base_eligibility(data["stocks"][1], date(2026,11,11),
        datetime.fromisoformat(data["as_of"]))[0] == "excluded"
    config["base"]["minimum_amount_median"] = 50_000_001
    assert screen_snapshot(data, config)["base_universe_codes"] == []
    assert result["base_universe_codes"] == expected
