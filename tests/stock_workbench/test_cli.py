import json

from stock_workbench.cli import main


def empty_snapshot():
    return {
        "schema_version": "stock-feature-snapshot.v1",
        "snapshot_id": "empty-test-snapshot", "as_of": "2026-11-11T20:30:00+08:00",
        "trade_date": "2026-11-11", "industry_version": "test-only.v1",
        "price_basis": "total-return-v1", "stocks": [],
    }


def test_validation_does_not_claim_source_provenance(tmp_path, capsys):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(empty_snapshot()), encoding="utf-8")
    assert main(["validate-snapshot", str(source)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["valid"] is True
    assert result["raw_source_verified"] is False
    assert len(result["input_sha256"]) == 64


def test_duplicate_fields_are_rejected(tmp_path, capsys):
    source = tmp_path / "duplicate.json"
    source.write_text('{"stocks":[],"stocks":[]}', encoding="utf-8")
    assert main(["validate-snapshot", str(source)]) == 2
    assert "Duplicate JSON field" in capsys.readouterr().err


def test_non_finite_input_is_rejected(tmp_path, capsys):
    source = tmp_path / "nan.json"
    source.write_text('{"stocks": [], "extra": NaN}', encoding="utf-8")
    assert main(["validate-snapshot", str(source)]) == 2
    assert "Non-finite" in capsys.readouterr().err


def test_existing_result_is_not_overwritten(tmp_path, capsys):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(empty_snapshot()), encoding="utf-8")
    output = tmp_path / "result.json"
    output.write_text("preserve-this", encoding="utf-8")
    assert main(["validate-snapshot", str(source), "--output", str(output)]) == 2
    assert output.read_text(encoding="utf-8") == "preserve-this"


def test_empty_input_is_not_fabricated_into_recommendations(tmp_path, capsys):
    source = tmp_path / "empty.json"
    source.write_text(json.dumps(empty_snapshot()), encoding="utf-8")
    assert main(["screen", str(source)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["pools"] == {"B": [], "C": []}
    assert result["raw_source_verified"] is False
    assert result["agent_review_performed"] is False
    assert result["rule_status"] == "unvalidated-research-hypothesis"
