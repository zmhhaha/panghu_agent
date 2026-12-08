from datetime import datetime, timezone
import hashlib
import json
import os
import subprocess

import pytest

from stock_workbench import cli
from stock_workbench.providers import (
    AKShareProvider, ProviderError, ProviderRateLimitError, capture_evidence, collect, replay_collection,
)


NOW = datetime(2026, 11, 26, 12, 30, tzinfo=timezone.utc)


def provider(rows, **kwargs):
    return AKShareProvider(runner=lambda function, params, timeout: json.dumps(rows, ensure_ascii=False),
                          clock=lambda: NOW, **kwargs)


def test_current_code_list_keeps_historical_qualification_unknown():
    result = provider([{"code": "600519", "name": "贵州茅台"},
                       {"code": "000001", "name": "平安银行"},
                       {"code": "920001", "name": "北交所样例"}]).fetch_universe()
    assert [row["code"] for row in result["records"]] == ["600519.SH", "000001.SZ"]
    assert result["unsupported_codes"] == ["920001"]
    assert all(row["status_known"] is False for row in result["records"])
    assert all(row["is_financial"] is None and row["listing_date"] is None for row in result["records"])
    source = result["source"]
    assert source["published_at"] is None
    assert source["fetched_at"] == NOW.isoformat()
    assert hashlib.sha256(source["raw_content"].encode()).hexdigest() == source["raw_sha256"]


def test_eastmoney_sdk_fields_and_units_are_mapped_without_claiming_total_returns():
    # Field shape and first-row values observed in the bounded public 600519 probe.
    raw = [{"日期": "2026-11-02", "开盘": 1410.00, "收盘": 1439.10,
            "最高": 1447.00, "最低": 1395.02, "成交量": 82691,
            "成交额": 11849258015.00}]
    result = provider(raw).fetch_daily("600519", "2026-11-01", "2026-11-25")
    row = result["records"][0]
    assert row["amount"] == 11849258015.00
    assert row["amount_unit"] == "CNY"
    assert row["volume_shares"] == 8_269_100
    assert row["price_basis"] == "raw-unadjusted"
    assert result["total_return_verified"] is False
    assert result["source"]["request"]["adjust"] == ""


@pytest.mark.parametrize("rows", [
    [{"日期": "2026-11-02", "成交额": 1}] * 2,
    [{"日期": "2026-10-30", "成交额": 1}],
    [{"日期": "2026-11-02", "成交量": 1}],
])
def test_daily_rejects_duplicates_outside_range_and_missing_amount_column(rows):
    with pytest.raises(ProviderError):
        provider(rows).fetch_daily("600519.SH", "2026-11-01", "2026-11-25")


@pytest.mark.parametrize("value", [True, -1, "1亿元", "NaN", "Infinity"])
def test_amounts_do_not_guess_units_or_accept_invalid_values(value):
    with pytest.raises(ValueError):
        provider([{"日期": "2026-11-02", "成交额": value}]).fetch_daily("600519", "2026-11-01", "2026-11-25")


def test_calendar_dates_are_normalized_and_sorted():
    result = provider([{"trade_date": "2026-11-03T00:00:00.000"},
                       {"trade_date": "2026-11-02"}]).fetch_calendar()
    assert result["records"] == ["2026-11-02", "2026-11-03"]


def test_retry_count_is_bounded():
    calls = []
    def fail(function, params, timeout):
        calls.append((function, timeout))
        raise ProviderError("temporary failure")
    adapter = AKShareProvider(runner=fail, timeout=2, retries=2)
    with pytest.raises(ProviderError, match="3 attempt"):
        adapter.fetch_calendar()
    assert len(calls) == 3


def test_real_runner_uses_a_subprocess_hard_timeout(monkeypatch):
    calls = []
    def timed_out(command, **kwargs):
        calls.append(kwargs)
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
    monkeypatch.setattr("stock_workbench.providers.subprocess.run", timed_out)
    with pytest.raises(ProviderError, match="hard timeout"):
        AKShareProvider(timeout=3, retries=0).fetch_calendar()
    assert calls[0]["timeout"] == 3


def test_missing_optional_sdk_is_reported_without_importing_it_at_module_load(monkeypatch):
    monkeypatch.setattr("stock_workbench.providers.subprocess.run", lambda *args, **kwargs:
                        subprocess.CompletedProcess(args, 1, "", "ModuleNotFoundError: No module named 'akshare'"))
    with pytest.raises(ProviderError, match="not installed"):
        AKShareProvider(retries=0).fetch_calendar()


def test_windows_child_uses_utf8_and_binary_capture(monkeypatch):
    calls = []
    def completed(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, '[{"code":"600519","name":"贵州茅台"}]'.encode("utf-8"), b"")
    monkeypatch.setattr("stock_workbench.providers.subprocess.run", completed)
    result = AKShareProvider(retries=0).fetch_universe()
    assert result["records"][0]["name"] == "贵州茅台"
    assert calls[0][0][1:3] == ["-X", "utf8"]
    assert isinstance(calls[0][1]["input"], bytes)


def test_invalid_child_encoding_is_a_provider_failure(monkeypatch):
    monkeypatch.setattr("stock_workbench.providers.subprocess.run", lambda *args, **kwargs:
                        subprocess.CompletedProcess(args, 0, b"\xff", None))
    with pytest.raises(ProviderError, match="not UTF-8"):
        AKShareProvider(retries=0).fetch_calendar()


def test_collection_and_evidence_keep_partial_failures_honest(tmp_path):
    def runner(function, params, timeout):
        if function == "stock_info_a_code_name":
            return json.dumps([{"code": "600519", "name": "贵州茅台"}])
        if function == "calendar_trade_date_hist_sina":
            return json.dumps([{"trade_date": "2026-11-02"}])
        raise ProviderError("daily endpoint unavailable")
    adapter = AKShareProvider(runner=runner, retries=0, clock=lambda: NOW)
    result = collect(codes=["600519"], start="2026-11-01", end="2026-11-25",
                     provider=adapter, evidence_dir=tmp_path)
    assert result["report_only"] is True
    assert result["availability"]["all_requested_calls_succeeded"] is False
    assert result["availability"]["ready_for_formal_screening"] is False
    assert result["errors"][0]["interface"] == "daily:600519.SH"
    assert len(list((tmp_path / "sources").glob("*.json"))) == 2
    saved = json.loads(next(tmp_path.glob("collection-*.json")).read_text(encoding="utf-8"))
    assert saved["bundle"]["sources"][0]["raw_content"]
    # Re-capturing unchanged evidence is idempotent and does not overwrite bytes.
    assert capture_evidence(saved, tmp_path)["sha256"] == result["evidence"]["sha256"]


def test_capture_refuses_a_mismatched_raw_digest(tmp_path):
    result = {"bundle": {"sources": [{"raw_content": "[]", "raw_sha256": "wrong"}]}}
    with pytest.raises(ValueError, match="digest"):
        capture_evidence(result, tmp_path)


@pytest.mark.parametrize("kwargs", [{"timeout": 0}, {"timeout": 61}, {"retries": 3}, {"retries": True}])
def test_invalid_network_bounds_are_rejected(kwargs):
    with pytest.raises(ValueError):
        AKShareProvider(**kwargs)


def test_collect_refuses_formal_publish_mode():
    with pytest.raises(ValueError, match="report_only"):
        collect(codes=["600519"], start="2026-11-01", end="2026-11-25", report_only=False)


def test_actual_sdk_interface_and_version_are_preserved_for_legacy_aliases():
    adapter = AKShareProvider(runner=lambda function, params, timeout: {
        "raw_content": '[{"trade_date":"2026-11-02"}]',
        "interface": "tool_trade_date_hist_sina", "provider_version": "1.17.0",
    }, clock=lambda: NOW)
    source = adapter.fetch_calendar()["source"]
    assert source["requested_interface"] == "calendar_trade_date_hist_sina"
    assert source["interface"] == "tool_trade_date_hist_sina"
    assert source["provider_version"] == "1.17.0"


def test_upstream_rate_limit_is_explicit_and_is_not_retried(monkeypatch):
    calls = []
    def limited(*args, **kwargs):
        calls.append(1)
        return subprocess.CompletedProcess(args, 1, b"", b"akshare.utils.http.Push2RateLimitError: stop")
    monkeypatch.setattr("stock_workbench.providers.subprocess.run", limited)
    with pytest.raises(ProviderRateLimitError, match="no automatic retry"):
        AKShareProvider(retries=2).fetch_daily("600519", "2026-11-01", "2026-11-25")
    assert len(calls) == 1


def test_collection_stops_remaining_network_requests_after_rate_limit(tmp_path, monkeypatch):
    calls = []

    def runner(function, params, timeout):
        calls.append((function, params.get("symbol")))
        if function == "stock_info_a_code_name":
            return '[{"code":"600519","name":"贵州茅台"}]'
        if function == "calendar_trade_date_hist_sina":
            return '[{"trade_date":"2026-11-02"}]'
        raise ProviderRateLimitError("upstream rate limit")

    adapter = AKShareProvider(runner=runner, retries=2, clock=lambda: NOW)
    original = collect(codes=["600519", "000001"], start="2026-11-01", end="2026-11-25",
                       provider=adapter, evidence_dir=tmp_path)
    assert len(calls) == 3
    assert calls[-1][1] == "600519"
    assert [x["interface"] for x in original["errors"]] == ["daily:600519.SH", "daily:000001.SZ"]
    assert "skipped" in original["errors"][1]["message"]

    def no_network(*args, **kwargs):
        pytest.fail("replay tried to use the network")

    monkeypatch.setattr("stock_workbench.providers._sdk_subprocess", no_network)
    rebuilt = replay_collection(original["evidence"]["path"])
    assert rebuilt["bundle"] == original["bundle"]
    assert rebuilt["errors"] == original["errors"]
    assert rebuilt["availability"] == original["availability"]
    assert rebuilt["replay"]["network_requests"] == 0


def test_replay_rebuilds_from_archived_rows_and_preserves_source_scope(tmp_path, capsys):
    def runner(function, params, timeout):
        if function == "stock_info_a_code_name":
            return '[{"code":"600519","name":"贵州茅台"}]'
        if function == "calendar_trade_date_hist_sina":
            return '[{"trade_date":"2026-11-02"}]'
        return '{"never": "valid rows"}' if params["symbol"] != "600519" else '[{"日期":"2026-11-02","成交额":1}]'

    adapter = AKShareProvider(runner=runner, clock=lambda: NOW)
    result = collect(start="2026-11-01", end="2026-11-25", provider=adapter)
    assert result["availability"]["all_requested_calls_succeeded"] is True
    result["bundle"]["universe"][0]["name"] = "old derived text"
    path = capture_evidence(result, tmp_path)["path"]
    assert cli.main(["collect", "--replay-evidence", path, "--codes", "600519", "--end", "2026-11-25"]) == 0
    rebuilt = json.loads(capsys.readouterr().out)
    assert rebuilt["bundle"]["universe"][0]["name"] == "贵州茅台"
    assert rebuilt["bundle"]["bars"][0]["available_at"] == NOW.isoformat()
    assert rebuilt["bundle"]["sources"][2]["request"]["start_date"] == "20261101"
    assert rebuilt["availability"]["ready_for_formal_screening"] is False
    with pytest.raises(ValueError, match="codes do not match"):
        replay_collection(path, codes=["000001"])
    with pytest.raises(ValueError, match="date range does not match"):
        replay_collection(path, start="2026-11-02")


def test_replay_rejects_tampered_collection_and_raw_source_even_if_collection_is_rehashed(tmp_path):
    result = collect(start="2026-11-01", end="2026-11-25", provider=provider([]))
    path = tmp_path / "collection-bad-digest.json"
    path.write_text(json.dumps(result), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        replay_collection(path)
    result["bundle"]["sources"][0]["raw_content"] = '[{"code":"600519","name":"modified"}]'
    raw = json.dumps(result).encode("utf-8")
    path = tmp_path / f"collection-{hashlib.sha256(raw).hexdigest()}.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="source digest"):
        replay_collection(path)


def test_capture_interruption_cannot_publish_partial_collection(tmp_path, monkeypatch):
    real_link = os.link

    def fail_manifest_only(source, target):
        if target.name.startswith("collection-"):
            raise OSError("manifest interrupted before publication")
        real_link(source, target)

    with monkeypatch.context() as context:
        context.setattr("stock_workbench.providers.os.link", fail_manifest_only)
        with pytest.raises(OSError, match="manifest interrupted"):
            collect(start="2026-11-01", end="2026-11-25", provider=provider([]), evidence_dir=tmp_path)
    assert not list(tmp_path.glob("collection-*.json"))
    assert not list(tmp_path.glob(".capture-*"))
    original = collect(start="2026-11-01", end="2026-11-25", provider=provider([]), evidence_dir=tmp_path)
    assert replay_collection(original["evidence"]["path"])["replay"]["network_requests"] == 0
