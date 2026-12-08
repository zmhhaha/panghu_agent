from copy import deepcopy
from datetime import date, timedelta
import json

import pytest

from stock_workbench.evaluation import evaluate_signal
from stock_workbench import cli
from stock_workbench.total_return import reconstruct_total_return


CODE = "600001.SH"
BENCHMARK = "600002.SH"
CUTOFF = "2026-11-01T20:30:00+08:00"


def data(code=CODE):
    days = [(date(2026, 9, 1) + timedelta(days=n)).isoformat() for n in range(21)]
    bars = [{"code": code, "date": day, "open": 100, "close": 100, "amount": 1000,
             "price_basis": "raw-unadjusted", "is_suspended": False, "source_id": "test-exchange",
             "available_at": day + "T15:01:00+08:00"} for day in days]
    coverage = {"code": code, "start": days[0], "end": days[-1], "complete": True,
                "source_id": "test-catalog", "available_at": days[-1] + "T15:02:00+08:00"}
    return days, bars, coverage


def distribution(day, *, code=CODE, shares=2, cash=10):
    return {"code": code, "kind": "split-or-distribution", "ex_date": day,
            "share_multiplier": shares, "cash_per_old_share": cash, "source_id": "test-notice",
            "announced_at": "2026-08-30T20:30:00+08:00", "available_at": "2026-08-31T20:30:00+08:00"}


def test_split_and_reinvestment_share_one_convention_for_signal_and_frozen_benchmark():
    days, bars, coverage = data()
    _, reference, benchmark_coverage = data(BENCHMARK)
    for row in bars[2:]:
        row.update(open=45, close=45)
    bars[-1]["close"] = 49.5
    for row in reference[2:]:
        row.update(open=90, close=90)
    original = deepcopy(bars)
    adjusted = reconstruct_total_return(days, bars, [distribution(days[2])], as_of=CUTOFF, coverage=coverage)["bars"]
    benchmark = reconstruct_total_return(days, reference, [distribution(days[2], code=BENCHMARK, shares=1)],
                                         as_of=CUTOFF, coverage=benchmark_coverage)["bars"]
    assert adjusted[2]["close"] == 100
    assert adjusted[2]["input_source_ids"] == ["test-catalog", "test-exchange", "test-notice"]
    assert adjusted[1]["input_source_ids"] == ["test-catalog", "test-exchange"]
    result = evaluate_signal({"code": CODE, "pool": "B", "entered_on": days[0]}, days,
                             adjusted + benchmark, as_of=CUTOFF, benchmark_members=[BENCHMARK])[0]
    assert result["status"] == "evaluated"
    assert result["return"] == pytest.approx(0.1)
    assert result["excess_return"] == pytest.approx(0.1)
    assert result["max_drawdown"] == 0
    assert not result["trading_simulation"]
    assert bars == original


def test_entry_on_ex_date_open_does_not_receive_previous_shareholder_dividend():
    days, bars, coverage = data()
    for row in bars[1:]:
        row.update(open=45, close=50)
    converted = reconstruct_total_return(days, bars, [distribution(days[1])], as_of=CUTOFF, coverage=coverage)["bars"]
    entry = evaluate_signal({"code": CODE, "pool": "B", "entered_on": days[0]}, days,
                            converted, as_of=CUTOFF)[0]
    assert entry["return"] == pytest.approx(50 / 45 - 1)


def test_missing_action_coverage_and_later_action_disclosure_prevent_reconstruction():
    days, bars, coverage = data()
    with pytest.raises(ValueError, match="whole trading window"):
        reconstruct_total_return(days, bars, [], as_of=CUTOFF, coverage={**coverage, "end": days[-2]})
    with pytest.raises(ValueError, match="source was unavailable"):
        late_action = {**distribution(days[1]), "available_at": "2026-11-01T20:31:00+08:00"}
        reconstruct_total_return(days, bars, [late_action], as_of=CUTOFF, coverage=coverage)
    with pytest.raises(ValueError, match="close was unavailable"):
        early = days[-1] + "T14:59:00+08:00"
        bars[-1]["available_at"] = early
        reconstruct_total_return(days, bars, [], as_of=early, coverage={**coverage, "available_at": early})


def test_confirmed_suspension_is_zero_turnover_and_unknown_close_is_unreconstructable():
    days, bars, coverage = data()
    bars[2].update(open=None, amount=None, is_suspended=True)
    converted = reconstruct_total_return(days, bars, [], as_of=CUTOFF, coverage=coverage)["bars"]
    assert converted[2]["is_suspended"] is True
    assert converted[2]["amount"] == 0
    result = evaluate_signal({"code": CODE, "pool": "B", "entered_on": days[0]}, days, converted, as_of=CUTOFF)[0]
    assert result["status"] == "not_evaluable"
    assert "suspended_price_observation" in result["reasons"]
    with pytest.raises(ValueError, match="traded ex-date close"):
        reconstruct_total_return(days, bars, [distribution(days[2])], as_of=CUTOFF, coverage=coverage)
    bars[3].update(close=None)
    with pytest.raises(ValueError, match="explicit close reference"):
        reconstruct_total_return(days, bars, [], as_of=CUTOFF, coverage=coverage)


def test_company_action_requires_explicit_supported_terms_and_trading_state():
    days, bars, coverage = data()
    with pytest.raises(ValueError, match="supported split or distribution"):
        unsupported = {**distribution(days[1]), "kind": "rights-offering"}
        reconstruct_total_return(days, bars, [unsupported], as_of=CUTOFF, coverage=coverage)
    bars[2]["is_suspended"] = None
    with pytest.raises(ValueError, match="explicit trading or suspension state"):
        reconstruct_total_return(days, bars, [], as_of=CUTOFF, coverage=coverage)


def test_cli_exports_bounded_importable_market_data(tmp_path, monkeypatch):
    days, bars, coverage = data()
    input_file = tmp_path / "raw.json"
    adjusted_file = tmp_path / "adjusted.json"
    payload = {"calendar": days, "bars": bars, "coverage": coverage, "actions": []}
    input_file.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    args = ["build-total-return", str(input_file), "--as-of", CUTOFF, "--output", str(adjusted_file)]
    monkeypatch.setattr(cli, "MAX_INPUT_BYTES", input_file.stat().st_size)
    assert cli.main(args) == 2
    assert not adjusted_file.exists()
    monkeypatch.setattr(cli, "MAX_INPUT_BYTES", 16 * 1024 * 1024)
    assert cli.main(args) == 0
    converted = json.loads(adjusted_file.read_text(encoding="utf-8"))
    assert converted["calendar"] == days
    assert converted["bars"][0]["price_basis"] == "total-return-v1"
