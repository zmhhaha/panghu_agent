"""Verified receipts, calendar boundaries and durable budget integration."""
import hashlib
import json

import pytest

from stock_workbench.cli import main
from stock_workbench.storage import Conflict, Store


def receipt_document(tmp_path, *, amount="298.00", occurred_at="2020-12-31T16:00:00Z"):
    receipt = tmp_path / "receipt.txt"
    raw = b"synthetic private sealed cash receipt"
    receipt.write_bytes(raw)
    payload = dict(schema_version="stock-data-expense.v1", vendor="fixture-data-source",
                   expense_ref="local-proof-1", occurred_at=occurred_at, currency="CNY",
                   amount=amount, actual_cny=amount, receipt_sha256=hashlib.sha256(raw).hexdigest())
    return payload, receipt


def test_expense_occurrence_at_shanghai_midnight_uses_real_month_and_budget(tmp_path):
    store = Store("sqlite:///" + str(tmp_path / "ledger.db"), tmp_path / "data")
    store.migrate()
    store.reserve("owner", "legacy", "2", month="2021-01")
    payload, receipt = receipt_document(tmp_path)
    result = store.record_data_expense("owner", payload, receipt)
    assert result["month"] == "2021-01"
    assert store.record_data_expense("owner", payload, receipt) == result
    assert set(row["reservation_id"] for row in store.cost_ledger("owner", "2021-01")["items"]) == {
        "legacy", result["reservation_id"],
    }
    report = store.cost_ledger("owner", "2021-01")
    assert report["budget"]["used_cny"] == 298 and report["budget"]["remaining_cny"] == 0
    entries = {row["reservation_id"]: row for row in report["items"]}
    assert entries["legacy"]["evidence"] is None
    recorded = entries[result["reservation_id"]]
    assert recorded["actual_cny"] == "298.000000" and recorded["evidence"]["receipt_sha256"] == payload["receipt_sha256"]
    assert store.cost_ledger("owner", "2020-12")["items"] == []
    assert store.cost_ledger("other", "2021-01")["items"] == []
    assert "synthetic private sealed" not in json.dumps(report)
    assert str(receipt) not in json.dumps(report)
    with pytest.raises(Conflict, match="Monthly budget"):
        store.reserve("owner", "extra", "0.000001", month="2021-01")
    with pytest.raises(Conflict, match="different evidence"):
        store.record_data_expense("owner", dict(payload, occurred_at="2020-12-31T15:59:59Z"), receipt)
    store.close()


def test_historical_actual_over_budget_is_recorded_without_new_admission(tmp_path):
    store = Store("sqlite:///" + str(tmp_path / "ledger.db"), tmp_path / "data")
    store.migrate()
    payload, receipt = receipt_document(tmp_path, amount="301")
    store.record_data_expense("owner", payload, receipt)
    assert store.budget("owner", "2021-01")["remaining_cny"] == -1
    with pytest.raises(Conflict, match="Monthly budget"):
        store.reserve("owner", "extra", "1", month="2021-01")
    store.close()


def test_cli_records_actual_foreign_currency_debit_and_measured_fx(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STOCK_DATA_ROOT", str(tmp_path / "data"))
    db_path = tmp_path / "ledger.db"
    monkeypatch.setenv("STOCK_DATABASE_URL", "sqlite:///" + str(db_path))
    monkeypatch.setenv("STOCK_AUTH_MODE", "local")
    monkeypatch.setenv("STOCK_ALLOWED_ORIGINS", "http://127.0.0.1:8788")
    monkeypatch.setenv("STOCK_LOCAL_TOKEN", "a" * 32)
    monkeypatch.setenv("STOCK_CSRF_SECRET", "b" * 32)
    assert main(["init-db"]) == 0
    capsys.readouterr()
    payload, receipt = receipt_document(tmp_path)
    fx_receipt = tmp_path / "fx.txt"
    fx_receipt.write_bytes(b"synthetic settlement authority")
    payload.update(currency="USD", amount="10", actual_cny="72.35",
                   fx={"rate_to_cny": "7.2", "settlement_fee_cny": "0.35", "cny_decimal_places": 2,
                       "source_sha256": hashlib.sha256(fx_receipt.read_bytes()).hexdigest()})
    manifest = tmp_path / "expense.json"
    manifest.write_text(json.dumps(payload))
    args = ["record-data-expense", "owner", str(manifest), str(receipt)]
    assert main(args) == 2
    assert "corresponding source file required" in capsys.readouterr().err
    assert main([*args, "--fx-receipt", str(receipt)]) == 2
    assert "digest mismatch" in capsys.readouterr().err
    manifest.write_text(json.dumps({**payload, "actual_cny": "72.34"}))
    assert main([*args, "--fx-receipt", str(fx_receipt)]) == 2
    assert "source rate and settlement fee" in capsys.readouterr().err
    manifest.write_text(json.dumps(payload))
    assert main([*args, "--fx-receipt", str(fx_receipt)]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert main(["cost-ledger", "owner", "--month", "2021-01"]) == 0
    journal = json.loads(capsys.readouterr().out)
    assert journal["items"][0]["reservation_id"] == saved["reservation_id"]
    assert journal["items"][0]["evidence"]["fx"] == payload["fx"]
    assert journal["budget"]["used_cny"] == 72.35
