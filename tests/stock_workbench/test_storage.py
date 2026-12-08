from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, timedelta
import hashlib
import json

import pytest

from stock_workbench.storage import Store, Conflict, canonical, sha


def feature_snapshot(day="2026-11-11", identity="test-snapshot"):
    return {"schema_version":"stock-feature-snapshot.v1","snapshot_id":identity,
            "as_of":day+"T20:30:00+08:00","trade_date":day,
            "industry_version":"test-industry.v1","price_basis":"total-return-v1",
            "stocks":[{"code":f"{600001+i}.SH","name":f"Synthetic {i}","exchange":"SH",
                       "board":"main","industry":"test","is_financial":False,
                       "listing_date":"2020-01-01","status_known":True,"is_st":False,
                       "is_delisting":False,"is_delisted":False,"is_suspended":False,
                       "available_at":day+"T19:00:00+08:00","source_id":"synthetic-test-source",
                       "amount_60d":[50000000]*60,"close":12,"ma60":11,"ma120":10,
                       "return20":i/100,"mdd120":0.1,"ttm_net_profit":100,
                       "ttm_operating_cashflow":110,"pe_ttm":10,"debt_ratio":0.4,
                       "annual_financials":[{"year":y,"net_profit":100,"operating_cashflow":100,
                           "roe":(i+1)/100,"published_at":f"{y+1}-04-01T10:00:00+08:00"}
                           for y in [2023,2024,2025]]} for i in range(20)]}


@pytest.fixture
def store(tmp_path):
    result = Store("sqlite:///"+str(tmp_path/"state.db"),tmp_path/"data")
    result.migrate()
    yield result
    result.close()


def execute(store, payload, key="run-1", owner="owner-a"):
    run = store.enqueue(owner,payload,key)
    return store.process(owner,run["id"])


def test_repeated_submit_does_not_duplicate_run_or_events(store):
    payload = feature_snapshot()
    first = execute(store,payload)
    before = store.event_page("owner-a")
    repeated = store.enqueue("owner-a",payload,"run-1")
    assert repeated["id"] == first["id"]
    assert store.process("owner-a",first["id"])["status"] == "succeeded"
    assert store.event_page("owner-a") == before
    assert len(store.candidates("owner-a")) == 18


def test_same_id_cannot_refer_to_changed_input(store):
    payload = feature_snapshot()
    execute(store,payload)
    payload["stocks"][0]["name"] = "changed"
    with pytest.raises(Conflict):
        store.enqueue("owner-a",payload,"run-1")
    with pytest.raises(Conflict):
        store.enqueue("owner-a",payload,"different-key")


def test_same_day_correction_replays_once_and_keeps_previous_result(store):
    original = execute(store,feature_snapshot())
    corrected = feature_snapshot(identity="correction")
    corrected["stocks"][-1]["ttm_net_profit"] = -1
    replacement = execute(store,corrected,"correction")
    assert replacement["status"] == "succeeded"
    active_b = [r for r in store.candidates("owner-a","B") if r["state"] != "exited"]
    assert "600020.SH" not in {r["code"] for r in active_b}
    assert "600020.SH" in {r["code"] for r in store.run("owner-a",original["id"])["result"]["pools"]["B"]}
    assert len([e for e in store.event_page("owner-a")["items"] if e["code"]=="600020.SH" and e["pool"]=="B"]) == 0
    recorded = store.all_events("owner-a", code="600020.SH", run_id=original["id"])
    assert {item["pool"] for item in recorded} == {"B", "C"}


def test_adoption_replays_contiguous_snapshots_and_freezes_queued_rules(store, tmp_path):
    from stock_workbench.rules import get_default_config

    owner = "owner-a"
    day = date(2024, 6, 3)
    payload = feature_snapshot(day.isoformat(), "held-out")
    for stock in payload["stocks"]:
        for annual in stock["annual_financials"]:
            annual["year"] -= 2
            annual["published_at"] = f'{annual["year"]+1}-04-01T10:00:00+08:00'
    held_out = execute(store, payload)
    second_payload = deepcopy(payload)
    second_payload.update(snapshot_id="held-out-next", trade_date="2024-06-04", as_of="2024-06-04T20:30:00+08:00")
    second = execute(store, second_payload, "held-out-next")
    gap_payload = deepcopy(payload)
    gap_payload.update(snapshot_id="held-out-gap", trade_date="2024-06-06", as_of="2024-06-06T20:30:00+08:00")
    after_gap = execute(store, gap_payload, "held-out-gap")
    future = feature_snapshot("2026-11-10", "queued-before-adoption")
    queued = store.enqueue(owner, future, "queued-before")
    days = [(day + timedelta(days=i)).isoformat() for i in range(360)
            if (day + timedelta(days=i)).weekday() < 5]
    store.import_market_data(owner, {"calendar":days,"bars":[
        {"code":stock["code"],"date":d,"open":10,"close":10,"volume":100,
         "price_basis":"total-return-v1","available_at":d+"T16:00:00+08:00"}
        for d in days[1:] for stock in payload["stocks"]]})
    evidence = []
    for role in ("historical-eligibility","financial-original-versions","corporate-actions-total-return"):
        path = tmp_path / f"{role}.txt"
        path.write_text(f"Synthetic test evidence for {role}", encoding="utf-8")
        evidence.append({"path":path.name,"role":role,"sha256":hashlib.sha256(path.read_bytes()).hexdigest()})
    manifest = {"schema_version":"stock-data-qualification.v1","method":"manual-source-review",
                "snapshot_sha256":sha(canonical(store.snapshot(owner, held_out["id"]))),
                "market_sha256":sha(canonical(store.evaluation_inputs(owner))),
                "dataset_start":"2024-01-01","dataset_end":days[-1],
                "checked_at":"2025-10-10T10:00:00+08:00","checked_by":"Synthetic fixture",
                "evidence":evidence}
    qualification = store.record_data_qualification(owner, held_out["id"], manifest, tmp_path)
    assert qualification == store.record_data_qualification(owner, held_out["id"], manifest, tmp_path)
    second_qualification = store.record_data_qualification(owner, second["id"], {
        **manifest, "snapshot_sha256":sha(canonical(store.snapshot(owner, second["id"])))
    }, tmp_path)
    config = get_default_config()
    config["rule_version"] = "stock-rules.new"
    config["B"]["weights"] = {"relative_return":0.6,"inverse_drawdown":0.2,"inverse_ma_bias":0.2}
    draft = store.create_rule_candidate(owner, config, expected_revision=0, idempotency_key="create")
    candidate_id = draft["candidate"]["id"]
    intervals = dict(selection_interval={"start":"2024-01-01","end":"2024-06-01"},
                     validation_interval={"start":days[0],"end":days[-1]})
    incomplete = store.validate_rule_candidate(
        owner, candidate_id, expected_revision=1, snapshot_run_id=held_out["id"],
        snapshot_run_end_id=after_gap["id"], idempotency_key="validate-gap", **intervals)["validation"]
    assert not incomplete["validationPassed"]
    assert incomplete["missing_snapshot_dates"] == ["2024-06-05"]
    assert "source_qualification_missing" in incomplete["reasons"]
    validated = store.validate_rule_candidate(
        owner, candidate_id, expected_revision=2, snapshot_run_id=held_out["id"],
        snapshot_run_end_id=second["id"], idempotency_key="validate", **intervals)
    report = validated["validation"]
    assert report["validationPassed"], report["reasons"]
    assert report["qualification_id"] == qualification["id"]
    assert report["sampled_dates"] == ["2024-06-03", "2024-06-04"]
    assert report["snapshots"][1]["qualification_id"] == second_qualification["id"]
    for group in report["summary"]["groups"]:
        assert group["all_events"]["event_count"] == len(held_out["result"]["pools"][group["pool"]])
    assert not report["performance_proven"]
    adopted = store.adopt_rule_candidate(owner, candidate_id, expected_revision=3,
                                         validation_id=report["id"], idempotency_key="adopt")
    assert adopted["current"]["rule_version"] == config["rule_version"]
    assert adopted == store.adopt_rule_candidate(owner, candidate_id, expected_revision=3,
                                                 validation_id=report["id"], idempotency_key="adopt")
    assert store.enqueue(owner, future, "queued-before")["rule_version"] == "stock-rules.v1"
    assert store.process(owner, queued["id"])["result"]["rule_version"] == "stock-rules.v1"
    after = execute(store, feature_snapshot("2026-11-12", "queued-after-adoption"), "queued-after")
    assert after["rule_version"] == after["result"]["rule_version"] == config["rule_version"]
    assert after["config_sha256"] == report["config_sha256"]
    assert store.run(owner, held_out["id"]) == held_out
    assert store.rules_view("owner-b")["versions"] == []


def test_new_day_keeps_episode_and_missing_stock_is_not_exit(store):
    execute(store,feature_snapshot())
    second = feature_snapshot("2026-11-12","second")
    second["stocks"] = second["stocks"][:-1]
    execute(store,second,"second")
    prior = [r for r in store.candidates("owner-a") if r["code"]=="600020.SH"]
    assert len(prior)==2
    assert {r["state"] for r in prior} == {"missing"}
    assert {r["entered_on"] for r in prior} == {"2026-11-11"}


def test_owner_isolation_and_older_run_rejected(store):
    run = execute(store,feature_snapshot())
    with pytest.raises(KeyError):
        store.run("owner-b",run["id"])
    with pytest.raises(KeyError):
        store.snapshot("owner-b",run["id"])
    assert store.candidates("owner-b") == []
    with pytest.raises(Conflict):
        store.enqueue("owner-a",feature_snapshot("2026-11-10","old"),"old")


def test_corrupted_snapshot_cannot_publish_result(store):
    run = store.enqueue("owner-a",feature_snapshot(),"one")
    path = next(store.root.rglob("snapshot.json"))
    path.write_text("{}",encoding="utf-8")
    with pytest.raises(Conflict):
        store.process("owner-a",run["id"])
    assert store.run("owner-a",run["id"])["status"] == "failed"
    assert store.candidates("owner-a") == []


def test_budget_reservation_is_atomic_and_settlement_immutable(store):
    store.reserve("owner-a","paid-data",298,category="data")
    store.settle("owner-a","paid-data",298)
    with ThreadPoolExecutor(max_workers=3) as pool:
        def attempt(i):
            try:
                store.reserve("owner-a",f"concurrent-{i}",2)
                return True
            except Conflict:
                return False
        results=list(pool.map(attempt,range(3)))
    assert results.count(True)==1
    assert store.budget("owner-a")["remaining_cny"]==0
    with pytest.raises(Conflict):
        store.reserve("owner-a","over-cap",3)
    with pytest.raises(ValueError):
        store.reserve("owner-a","unknown",None)
    with pytest.raises(Conflict):
        store.settle("owner-a","paid-data",297)


def test_new_reservation_cannot_read_another_owner(store):
    store.reserve("owner-a","private-id",5)
    with pytest.raises(Conflict):
        store.reserve("owner-b","private-id",5)
    assert store.budget("owner-b")["reserved_cny"]==0


def test_parquet_feature_read_matches_canonical_snapshot(store):
    pytest.importorskip("duckdb")
    payload=feature_snapshot()
    run=execute(store,payload)
    assert store.query_features("owner-a",run["id"])==payload["stocks"]


def test_market_import_is_atomic_and_conflicting_prices_rejected(store):
    value={"calendar":["2026-11-11"],"bars":[{"code":"600001.SH","date":"2026-11-11","open":10,"close":11,"price_basis":"total-return-v1"}]}
    assert store.import_market_data("owner-a",value)["bars_inserted"]==1
    changed=deepcopy(value)
    changed["bars"][0]["close"]=12
    with pytest.raises(Conflict):
        store.import_market_data("owner-a",changed)
    assert store.market_data("owner-a")[1][0]["close"]==11
    assert store.market_data("owner-b")==([],[])


def test_alternate_idempotency_key_is_also_permanently_bound(store):
    first=execute(store,feature_snapshot())
    assert store.enqueue("owner-a",feature_snapshot(),"alias")["id"]==first["id"]
    changed=feature_snapshot(identity="new-content")
    with pytest.raises(Conflict):
        store.enqueue("owner-a",changed,"alias")


def test_earlier_same_day_cutoff_cannot_replace_current_evidence(store):
    execute(store,feature_snapshot())
    older=feature_snapshot(identity="earlier-cutoff")
    older["as_of"]="2026-11-11T20:00:00+08:00"
    with pytest.raises(Conflict):
        store.enqueue("owner-a",older,"earlier")


def test_full_events_are_filtered_in_database_and_paginated(store):
    from stock_workbench.storage import events
    with store.transaction("owner-a") as conn:
        conn.execute(events.insert(),[{"owner":"owner-a","run_id":"old","document":{"code":"600001.SH","pool":"B","trade_date":"2026-11-10","type":"entered"}} for _ in range(1001)])
        conn.execute(events.insert().values(owner="owner-a",run_id="new",document={"code":"600020.SH","pool":"B","trade_date":"2026-11-11","type":"exited"}))
    assert len(store.all_events("owner-a"))==1002
    assert len(store.all_events("owner-a",trade_date="2026-11-11"))==1
    assert store.all_events("owner-a",code="600020.SH")[0]["type"]=="exited"


def test_review_admission_has_one_budget_and_five_stock_limit(store):
    run=execute(store,feature_snapshot())
    for i in range(5):
        record={"idempotency_key":f"review-{i}","run_id":run["id"],"code":f"{600011+i}.SH", "trade_date":"2026-11-11","input_sha256":f"{i:064x}"}
        saved,created=store.admit_review("owner-a",record,upper_cny=2)
        assert created
        assert store.admit_review("owner-a",record,upper_cny=2)[1] is False
        assert store.get_review("owner-a",f"review-{i}")["id"]==saved["id"]
    assert store.budget("owner-a")["reserved_cny"]==10
    with pytest.raises(Conflict):
        store.admit_review("owner-a",dict(record,idempotency_key="sixth",code="600020.SH"),upper_cny=2)
    modified=dict(saved,input_sha256="f"*64)
    with pytest.raises(Conflict):
        store.save_review("owner-a",modified,expected_revision=saved["revision"])


def test_missing_quotes_can_be_completed_without_rewriting_known_prices(store):
    from stock_workbench.storage import bar_versions
    from sqlalchemy import select
    initial={"calendar":["2026-11-11"],"bars":[{"code":"600001.SH","date":"2026-11-11","open":10,"close":None,"price_basis":"total-return-v1","source_id":"initial","available_at":"2026-11-11T15:00:00+08:00"}]}
    store.import_market_data("owner-a",initial)
    completed=deepcopy(initial)
    completed["bars"][0].update(close=11,source_id="completion",available_at="2026-11-12T10:00:00+08:00")
    assert store.import_market_data("owner-a",completed)["bars_completed"]==1
    assert store.market_data("owner-a")[1][0]["close"]==11
    with store.engine.connect() as conn:
        versions=list(conn.execute(select(bar_versions.c.document)).scalars())
    assert len(versions)==2 and any(v["close"] is None for v in versions)
    changed=deepcopy(completed)
    changed["bars"][0]["close"]=12
    with pytest.raises(Conflict):
        store.import_market_data("owner-a",changed)


def test_interrupted_queue_recovers_without_duplicating_events(store):
    from stock_workbench.storage import runs
    from sqlalchemy import update
    run=store.enqueue("owner-a",feature_snapshot(),"interrupted")
    with store.transaction("owner-a") as conn:
        conn.execute(update(runs).where(runs.c.id==run["id"]).values(status="running"))
    store.recover_interrupted()
    assert store.pending()==[{"id":run["id"],"owner":"owner-a"}]
    store.process("owner-a",run["id"])
    before=store.all_events("owner-a")
    store.recover_interrupted()
    assert store.pending()==[] and store.all_events("owner-a")==before
