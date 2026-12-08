from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
from threading import Barrier

from fastapi.testclient import TestClient
import pytest

from stock_workbench.api import create_app
from stock_workbench.settings import Settings
from stock_workbench.storage import Conflict, Store


@pytest.fixture
def service(tmp_path):
    settings=Settings(database_url="sqlite:///"+str(tmp_path/"service.db"),data_root=tmp_path/"data",
                      auth_mode="local",local_token="test-local-token-"+"a"*32,csrf_secret="c"*32,
                      allowed_origins=("http://testserver",))
    store=Store(settings.database_url,settings.data_root)
    store.migrate()
    app=create_app(settings,store,start_worker=False)
    with TestClient(app,headers={"Authorization":"Bearer "+settings.local_token}) as client:
        me=client.get("/api/v1/me").json()
        client.headers.update({"X-CSRF-Token":me["csrf_token"],"Origin":"http://testserver"})
        yield client,store,me["owner"]
    store.close()


def empty_snapshot():
    return {"schema_version":"stock-feature-snapshot.v1","snapshot_id":"empty",
            "as_of":"2026-11-11T20:30:00+08:00","trade_date":"2026-11-11",
            "industry_version":"test","price_basis":"total-return-v1","stocks":[]}


def test_empty_dashboard_is_truthful(service):
    client,_,_=service
    value=client.get("/api/v1/dashboard").json()
    assert value["latest_run"] is None
    assert value["pools"]=={"B":[],"C":[]}
    assert value["highlights"]==[]
    assert value["data_status"]["status"]=="awaiting_data"


def test_import_queue_complete_and_idempotent_reload(service):
    client,store,owner=service
    first=client.post("/api/v1/snapshots",json=empty_snapshot(),headers={"Idempotency-Key":"same"})
    assert first.status_code==202
    rid=first.json()["run_id"]
    assert client.get("/api/v1/runs/"+rid).json()["status"]=="queued"
    store.process(owner,rid)
    assert client.get("/api/v1/dashboard").json()["latest_run"]["status"]=="succeeded"
    assert client.post("/api/v1/snapshots",json=empty_snapshot(),headers={"Idempotency-Key":"same"}).json()["run_id"]==rid
    assert client.get("/api/v1/evaluations").json()["status"]=="insufficient_data"


def test_auth_origin_csrf_and_host_checks(service):
    client,_,_=service
    assert client.get("/api/v1/dashboard",headers={"Authorization":"Bearer wrong"}).status_code==401
    assert client.post("/api/v1/snapshots",json=empty_snapshot(),headers={"Origin":"https://evil.test"}).status_code==403
    assert client.post("/api/v1/snapshots",json=empty_snapshot(),headers={"X-CSRF-Token":"wrong"}).status_code==403
    assert client.get("/api/v1/me",headers={"Host":"evil.test"}).status_code==403
    assert client.get("/api/v1/runs/foreign-run").status_code==404


def test_research_note_works_without_snapshot_and_validates_updates(service):
    client, _, _ = service
    path = "/api/v1/stocks/600066.SH/research-note"
    empty = client.get(path)
    assert empty.json() == {"text": "", "updated_at": None, "version": 0}
    assert empty.headers["Cache-Control"] == "no-store"
    assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/v1/stocks/600066.SH").status_code == 404

    payload = {"text": "股息核查🚌证据\n" * 2500, "expected_version": 0}
    for headers in ({"X-CSRF-Token": "wrong"}, {"Origin": "https://elsewhere.example"}):
        assert client.post(path, json=payload, headers=headers).status_code == 403
    for invalid in (dict(payload, text=payload["text"] + "字"), dict(payload, text="\x00"),
                    dict(payload, expected_version=True), dict(payload, expected_version=-1),
                    dict(payload, expected_version="0"), {"text": "版本缺失"}):
        assert client.post(path, json=invalid).status_code == 422
    invalid_path = "/api/v1/stocks/600066/research-note"
    assert client.get(invalid_path).status_code == 422
    assert client.post(invalid_path, json=payload).status_code == 422

    saved = client.post(path, json=payload)
    assert saved.status_code == 200
    assert saved.json()["text"] == payload["text"] and saved.json()["version"] == 1
    assert saved.json()["updated_at"].endswith("+00:00")
    assert client.post(path, json=payload).status_code == 409
    assert client.get(path).json() == saved.json()
    assert client.get("/api/v1/stocks/600067.SH/research-note").json() == empty.json()
    cleared = client.post(path, json={"text": "", "expected_version": 1})
    assert cleared.json()["text"] == "" and cleared.json()["version"] == 2
    assert client.get(path).json() == cleared.json()
    assert client.get("/api/v1/runs").json() == {"items": []}


def test_research_note_conflict_is_atomic_between_stores(service):
    _, store, owner = service
    second = Store(str(store.engine.url), store.root)
    code = "600066.SH"
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            for expected_version in (0, 1):
                ready = Barrier(2)

                def save(target, content):
                    ready.wait(timeout=5)
                    try:
                        return target.save_research_note(owner, code, content, expected_version)
                    except Conflict:
                        return None

                updates = [pool.submit(save, target, content) for target, content in
                           ((store, "第一份笔记"), (second, "第二份笔记"))]
                committed = [result for attempt in updates if (result := attempt.result()) is not None]
                assert len(committed) == 1 and committed[0]["version"] == expected_version + 1
                assert store.get_research_note(owner, code) == committed[0]
    finally:
        second.close()


def test_invalid_json_and_missing_idempotency(service):
    client,_,_=service
    assert client.post("/api/v1/snapshots",content='{"stocks":NaN}').status_code==422
    assert client.post("/api/v1/snapshots",json=empty_snapshot()).status_code==422
    assert client.get("/api/v1/candidates?pool=evil").status_code==422


def test_read_api_cache_and_security_headers(service):
    client,_,_=service
    response=client.get("/api/v1/rules")
    assert response.headers["Cache-Control"]=="no-store"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert response.json()["validation_status"]=="unvalidated-hypothesis"


def test_no_recommendations_or_market_values_are_fabricated(service):
    client,_,_=service
    assert client.get("/api/v1/stocks/600001.SH").status_code==404
    assert client.get("/api/v1/candidates").json()=={"items":[]}
    assert client.get("/api/v1/status").json()["agent_status"]=="not_configured"


def test_oidc_cannot_run_on_local_database(tmp_path):
    with pytest.raises(ValueError,match="PostgreSQL"):
        Settings(database_url="sqlite:///local.db",data_root=tmp_path,auth_mode="oidc",local_token="",
                 csrf_secret="c"*32,allowed_origins=("https://stocks.example.test",),oidc_issuer="issuer",
                 oidc_audience="audience",oidc_jwks_url="https://issuer.test/jwks")


def test_missing_calendar_does_not_break_all_signal_observations(service):
    from test_storage import feature_snapshot
    client,store,owner=service
    run=store.enqueue(owner,feature_snapshot(),"nonempty")
    store.process(owner,run["id"])
    response=client.get("/api/v1/evaluations")
    assert response.status_code==200
    result=response.json()
    assert result["items"] and all(row["status"]=="not_evaluable" for row in result["items"])
    assert result["summary"]["event_count"]==18
    assert result["status"]=="insufficient_data"


def test_oidc_verifies_signature_issuer_audience_and_stable_subject(tmp_path):
    import time
    from types import SimpleNamespace
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    other=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    settings=Settings(database_url="postgresql+psycopg://unused/unused",data_root=tmp_path,auth_mode="oidc",local_token="",
                      csrf_secret="s"*32,allowed_origins=("https://testserver",),oidc_issuer="https://issuer.test",oidc_audience="stock-app",oidc_jwks_url="https://issuer.test/keys")
    store=Store("sqlite:///"+str(tmp_path/"oidc-test.db"),tmp_path/"oidc-data")
    store.migrate()
    app=create_app(settings,store,start_worker=False)
    app.state.jwks_client=SimpleNamespace(get_signing_key_from_jwt=lambda token:SimpleNamespace(key=key.public_key()))
    base={"iss":"https://issuer.test","aud":"stock-app","sub":"person-a","iat":int(time.time()),"exp":int(time.time())+120}
    with TestClient(app,base_url="https://testserver") as client:
        first_headers = {"Authorization": "Bearer " + jwt.encode(base, key, algorithm="RS256")}
        second_headers = {"Authorization": "Bearer " + jwt.encode(dict(base, sub="person-b"), key, algorithm="RS256")}
        first=client.get("/api/v1/me",headers=first_headers)
        assert first.status_code==200
        second=client.get("/api/v1/me",headers=second_headers)
        assert second.status_code==200 and first.json()["owner"]!=second.json()["owner"]
        path = "/api/v1/stocks/600066.SH/research-note"
        first_headers.update({"Origin": "https://testserver", "X-CSRF-Token": first.json()["csrf_token"]})
        second_headers.update({"Origin": "https://testserver", "X-CSRF-Token": second.json()["csrf_token"]})
        first_note = client.post(path, headers=first_headers, json={"text": "甲", "expected_version": 0})
        assert first_note.status_code == 200
        assert client.get(path, headers=second_headers).json() == {"text": "", "updated_at": None, "version": 0}
        second_note = client.post(path, headers=second_headers, json={"text": "乙", "expected_version": 0})
        assert second_note.status_code == 200
        assert client.get(path, headers=first_headers).json() == first_note.json()
        assert client.get(path, headers=second_headers).json() == second_note.json()
        for changes,signing in [({"iss":"https://wrong.test"},key),({"aud":"other"},key),({"exp":0},key),({},other),({"sub":""},key)]:
            token=jwt.encode(dict(base,**changes),signing,algorithm="RS256")
            assert client.get("/api/v1/me",headers={"Authorization":"Bearer "+token}).status_code==401
    store.close()


def test_compound_sources_keep_disclosure_distinct_from_acquisition(service):
    from test_storage import feature_snapshot
    client,store,owner=service
    value=feature_snapshot()
    value["stocks"][-1]["input_source_ids"]=["prices","annual-report"]
    value["source_evidence"]=[{"source_id":"prices","fetched_at":"2026-11-11T19:00:00+08:00","published_at":None,"documentation_url":"https://example.test/docs?private=not-forwarded"},
                              {"source_id":"annual-report","published_at":"2026-04-01T10:00:00+08:00","url":"https://example.test/report.pdf"}]
    run=store.enqueue(owner,value,"compound-sources")
    store.process(owner,run["id"])
    response=client.get("/api/v1/stocks/600020.SH")
    assert response.status_code==200
    sources={s["source_id"]:s for s in response.json()["sources"]}
    assert {"prices","annual-report","synthetic-test-source"}==set(sources)
    assert sources["prices"]["published_at"] is None
    assert sources["prices"]["reference_kind"]=="documentation"
    assert sources["prices"]["url"]=="https://example.test/docs"


def test_source_download_binds_owned_run_and_checks_content_digest(service):
    from test_storage import feature_snapshot, execute

    client, store, owner = service
    payload = feature_snapshot(identity="evidence")
    code = payload["stocks"][0]["code"]
    payload["stocks"][0]["input_source_ids"] = ["reports/annual", "broken"]
    content = '{"fixture":true}'
    payload["source_evidence"] = [
        {"source_id":"reports/annual","raw_content":content,
         "raw_sha256":hashlib.sha256(content.encode()).hexdigest()},
        {"source_id":"broken","raw_content":content,"raw_sha256":"0"*64},
        {"source_id":"unreferenced","raw_content":"other stock"},
    ]
    old = execute(store, payload, "old", owner)
    execute(store, feature_snapshot("2026-11-12", "new"), "new", owner)
    route = f"/api/v1/stocks/{code}/sources/"
    assert client.get(route + "reports/annual").status_code == 404
    rsp = client.get(route + "reports/annual", params={"run_id": old["id"]})
    assert rsp.status_code == 200
    assert rsp.json()["raw_content"] == content
    assert rsp.json()["raw_source_verified"] is False
    assert rsp.headers["Content-Disposition"].startswith("attachment")
    broken = client.get(route + "broken", params={"run_id": old["id"]}).json()
    assert not broken["source"]["artifact_available"]
    assert "raw_content" not in broken
    assert client.get(route + "unreferenced", params={"run_id": old["id"]}).status_code == 404
    other = execute(store, payload, "other", "another-owner")
    assert client.get(route + "reports/annual", params={"run_id":other["id"]}).status_code == 404


def test_rule_api_stores_drafts_and_never_adopts_a_failed_validation(service):
    from stock_workbench.rules import get_default_config

    client, store, owner = service
    original = store.enqueue(owner, empty_snapshot(), "original")
    store.process(owner, original["id"])
    config = get_default_config()
    config["rule_version"] = "stock-rules.candidate"
    route = "/api/v1/rules/candidates"
    payload = {"config":config,"expected_revision":0}
    headers = {"Idempotency-Key":"candidate-create"}
    created = client.post(route, json=payload, headers=headers)
    assert created.status_code == 201
    assert client.post(route, json=payload, headers=headers).json() == created.json()
    candidate = created.json()["candidate"]
    route += "/" + candidate["id"]
    data = dict(expected_revision=1, snapshot_run_id=original["id"],
                selection_interval={"start":"2025-01-01","end":"2026-11-10"},
                validation_interval={"start":"2026-11-11","end":"2026-11-11"})
    validated = client.post(route+"/validate", json=data, headers={"Idempotency-Key":"validate"})
    assert validated.status_code == 200
    report = validated.json()["validation"]
    assert "source_qualification_missing" in report["reasons"]
    assert report["validationPassed"] is False
    assert client.post(route+"/adopt", json={"expected_revision":2,"validation_id":report["id"]},
                       headers={"Idempotency-Key":"adopt"}).status_code == 409
    assert client.get("/api/v1/rules").json()["current"]["rule_version"] == "stock-rules.v1"


def test_bad_scheduler_input_cannot_prevent_manual_queue(tmp_path,monkeypatch):
    from stock_workbench.api import QueueWorker
    from types import SimpleNamespace
    from stock_workbench import scheduler
    monkeypatch.setattr(scheduler,"load_json",lambda path:None)
    class StopAfterCycle:
        done=False
        def is_set(self): return self.done
        def wait(self,seconds): self.done=True
    seen=[]
    fake=SimpleNamespace(pending=lambda:seen.append("polled") or [])
    worker=QueueWorker(fake,SimpleNamespace(schedule_input=tmp_path/"input",schedule_calendar=tmp_path/"calendar",schedule_owner="a"*64))
    worker.stop_event=StopAfterCycle()
    worker.loop()
    assert seen==["polled"]


def test_delayed_schedule_is_visible_without_hiding_previous_research(service,tmp_path):
    from dataclasses import replace
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from sqlalchemy import update
    from stock_workbench.storage import runs
    client,store,owner=service
    setting=replace(client.app.state.settings,schedule_input=tmp_path/"input.json",schedule_calendar=tmp_path/"calendar.json",schedule_owner=owner)
    today=datetime.now(ZoneInfo("Asia/Shanghai")).date()
    day=today.isoformat()
    previous_date=(today-timedelta(days=1)).isoformat()
    previous_payload = {**empty_snapshot(),"trade_date":previous_date,"as_of":previous_date+"T00:00:00+08:00"}
    previous = store.enqueue(owner, previous_payload, "previous")
    store.process(owner, previous["id"])
    store.save_schedule_state(owner,day,{"status":"delayed","trade_date":day,"error_code":"current_data_unavailable"})
    app=create_app(setting,store,start_worker=False)
    with TestClient(app,headers=dict(client.headers)) as other:
        for path in ("/api/v1/status","/api/v1/dashboard"):
            data = other.get(path).json()["data_status"]
            assert data["status"] == "delayed"
            assert data["trade_date"] == previous_date
            assert data["expected_trade_date"] == day
            assert data["last_successful_run_id"] == previous["id"]
        current_payload = {**empty_snapshot(),"snapshot_id":"today","trade_date":day,"as_of":day+"T00:00:00+08:00"}
        current = store.enqueue(owner,current_payload,"current")
        store.save_schedule_state(owner, day, {"status":"queued","trade_date":day,"run_id":current["id"]})
        with store.transaction(owner) as conn:
            conn.execute(update(runs).where(runs.c.id == current["id"]).values(status="failed"))
        for path in ("/api/v1/status","/api/v1/dashboard"):
            data = other.get(path).json()["data_status"]
            assert data["status"] == "failed"
            assert data["trade_date"] == previous_date


def test_incomplete_source_archive_preserves_identity_and_owner_scope(service):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from stock_workbench.storage import canonical

    client, store, owner = service
    observed = datetime(2026, 11, 26, 20, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    day = observed.date().isoformat()
    report = {"schema_version":"stock-source-collection.v1","report_only":True,
              "bundle":{"calendar":[day],"bars":[{"date":day},{"date":"2026-11-25"}],
                        "sources":[{"source_id":"sse","fetched_at":(observed-timedelta(hours=4)).isoformat()}]}}
    receipt = store.archive_source_observation(owner, day, report, now=observed)
    assert store.archive_source_observation(owner, day, report, now=observed+timedelta(minutes=20)) == receipt
    assert receipt["same_day_bar_count"] == 1
    assert client.get("/api/v1/status").json()["source_observations"] == [receipt]
    assert not store.list_runs(owner) and not store.candidates(owner)
    response = client.get(f"/api/v1/source-observations/{receipt['id']}")
    assert response.status_code == 200
    assert response.content == canonical(report).encode()
    assert hashlib.sha256(response.content).hexdigest() == receipt["report_sha256"]
    assert "attachment" in response.headers["content-disposition"]
    private = store.archive_source_observation("another-owner", day, {**report,"extra":"private"}, now=observed)
    assert client.get(f"/api/v1/source-observations/{private['id']}").status_code == 404
    assert client.get("/api/v1/status").json()["source_observations"] == [receipt]
    with pytest.raises(ValueError, match="predate"):
        store.archive_source_observation(owner, day, report, now=observed-timedelta(hours=5))
