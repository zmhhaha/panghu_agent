from datetime import datetime
from types import SimpleNamespace

import pytest

from stock_workbench.scheduler import run_due


class MemoryStore:
    def __init__(self):
        self.values={}
        self.runs={}
        self.requests={}
        self.observations=[]
    def schedule_state(self,owner,day):
        return self.values.get((owner,day))
    def save_schedule_state(self,owner,day,value):
        self.values[owner,day]=value
    def lookup_request(self,owner,key):
        run_id = self.requests.get((owner, key))
        return self.run(owner, run_id) if run_id else None
    def run(self,owner,run_id):
        return self.runs[owner, run_id]
    def enqueue(self,owner,snapshot,key):
        run_id = f"run-{len(self.runs)+1}"
        self.runs[owner,run_id] = {"id":run_id,"status":"queued"}
        self.requests[owner,key] = run_id
        return self.run(owner,run_id)
    def archive_source_observation(self, owner, day, report, *, now):
        self.observations.append((owner, day, report, now))
        return {"id":"saved-partial-source"}


def test_nontrading_day_and_preclose_do_not_load_sources():
    store=MemoryStore()
    def forbidden():
        raise AssertionError("No source should be loaded")
    assert run_due(store,"owner",["2026-11-26"],forbidden,now=datetime.fromisoformat("2026-11-26T20:29:59+08:00"))["status"]=="not_due"
    assert run_due(store,"owner",["2026-11-26"],forbidden,now=datetime.fromisoformat("2026-11-27T21:00:00+08:00"))["status"]=="not_due"


def test_data_failures_have_bounded_persistent_retries():
    store=MemoryStore()
    calls=[]
    def missing():
        calls.append(1)
        raise FileNotFoundError("No source file")
    for minute,attempts in [(30,1),(31,1),(50,2)]:
        value=run_due(store,"owner",["2026-11-26"],missing,now=datetime.fromisoformat(f"2026-11-26T20:{minute}:00+08:00"))
        assert value["status"]=="delayed" and value["attempts"]==attempts
    run_due(store,"owner",["2026-11-26"],missing,now=datetime.fromisoformat("2026-11-26T21:10:00+08:00"))
    run_due(store,"owner",["2026-11-26"],missing,now=datetime.fromisoformat("2026-11-26T22:10:00+08:00"))
    assert len(calls)==3


def test_complete_cutoff_is_not_fabricated_from_empty_bundle():
    store=MemoryStore()
    empty={"calendar":["2026-11-26"],"universe":[],"bars":[],"sources":[],"industry_version":"none"}
    result=run_due(store,"owner",["2026-11-26"],lambda:empty,now=datetime.fromisoformat("2026-11-26T20:30:00+08:00"))
    assert result["status"]=="delayed"
    assert result["error_code"]=="current_data_unavailable"


def test_crash_after_enqueue_recovers_existing_job_without_a_second_publish():
    store=MemoryStore()
    store.runs["owner","existing-job"]={"id":"existing-job","status":"queued"}
    store.lookup_request=lambda owner,key:store.run(owner,"existing-job")
    result=run_due(store,"owner",["2026-11-26"],lambda:{"calendar":[]},now=datetime.fromisoformat("2026-11-26T20:30:00+08:00"))
    assert result["status"]=="queued" and result["run_id"]=="existing-job"
    assert run_due(store,"owner",["2026-11-26"],lambda:None,now=datetime.fromisoformat("2026-11-26T20:40:00+08:00"))==result


def test_failed_scheduled_run_waits_then_admits_a_corrected_bundle(monkeypatch):
    from stock_workbench import features

    store = MemoryStore()
    day = "2026-11-26"
    monkeypatch.setattr(features, "build_feature_snapshot", lambda *args, **kwargs: {
        "stocks": [{"feature_status":"complete","status_known":True}],
    })

    def poll(minute, revision):
        return run_due(store, "owner", [day], lambda: {"revision":revision},
                       now=datetime.fromisoformat(f"{day}T20:{minute}:00+08:00"))

    original = poll(30, "first")
    store.run("owner", original["run_id"])["status"] = "failed"
    failed = poll(35, "corrected")
    assert failed["status"] == "failed" and failed["attempts"] == 1
    assert failed["run_id"] == original["run_id"]
    still_failed = poll(50, "first")
    assert still_failed["status"] == "failed" and still_failed["attempts"] == 2
    assert still_failed["run_id"] == original["run_id"]
    recovered = run_due(store, "owner", [day], lambda: {"revision":"corrected"},
                        now=datetime.fromisoformat(f"{day}T21:10:00+08:00"))
    assert recovered["status"] == "queued" and recovered["attempts"] == 3
    assert recovered["run_id"] != original["run_id"] and len(store.runs) == 2


def test_report_only_and_explicit_partial_source_cannot_publish(monkeypatch):
    from stock_workbench import features

    store = MemoryStore()
    day = "2026-11-26"

    def forbidden(*args, **kwargs):
        raise AssertionError("A partial report must never reach the feature builder")

    monkeypatch.setattr(features, "build_feature_snapshot", forbidden)
    for minute, flags in [(30, {"report_only":True}), (50, {"ready_for_formal_screening":False})]:
        value = run_due(store, "owner", [day], lambda: {"bundle":{"stocks":[]},**flags},
                        now=datetime.fromisoformat(f"{day}T20:{minute}:00+08:00"))
        assert value["status"] == "delayed" and value["error_code"] == "source_report_incomplete"
        assert value["source_observation_id"] == "saved-partial-source"
    assert not store.runs
    assert len(store.observations) == 2


def test_invalid_calendar_is_a_controlled_validation_error():
    for calendar in [None,123,[123],["2026-11-26","2026-11-26"]]:
        with pytest.raises(ValueError):
            run_due(MemoryStore(),"owner",calendar,lambda:None,now=datetime.fromisoformat("2026-11-26T20:40:00+08:00"))


def test_worker_loads_trusted_bundle_beyond_manual_input_limit(tmp_path, monkeypatch):
    from stock_workbench import scheduler
    from stock_workbench.api import QueueWorker
    from stock_workbench.cli import MAX_INPUT_BYTES

    calendar_path = tmp_path / "calendar.json"
    calendar_path.write_text('["2026-11-26"]', encoding="utf-8")
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_bytes(b'{"bars": []}' + (b" " * MAX_INPUT_BYTES))
    with pytest.raises(ValueError, match="16 MiB"):
        scheduler.load_json(bundle_path)

    loaded = []

    def scheduled_update(store, owner, calendar, bundle_loader):
        assert calendar == ["2026-11-26"]
        loaded.append(bundle_loader())

    monkeypatch.setattr(scheduler, "run_due", scheduled_update)
    settings = SimpleNamespace(schedule_input=bundle_path, schedule_calendar=calendar_path, schedule_owner="owner")
    worker = QueueWorker(SimpleNamespace(pending=lambda: []), settings)
    monkeypatch.setattr(worker.stop_event, "wait", lambda _seconds: worker.stop_event.set())
    worker.loop()

    assert loaded == [{"bars": []}]
