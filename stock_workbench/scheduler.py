"""A bounded local scheduler using an explicitly supplied exchange calendar.

No weekday guessing, data purchases or implicit model calls. A trusted operator
provides a dated raw bundle; absent evidence leaves the run delayed.
"""
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

CHINA=ZoneInfo("Asia/Shanghai")
MAX_SCHEDULE_INPUT_BYTES = 256 * 1024 * 1024


def is_incomplete_source_report(bundle):
    availability = bundle.get("availability")
    return (bundle.get("report_only") is True or bundle.get("ready_for_formal_screening") is False
            or isinstance(availability, dict) and availability.get("ready_for_formal_screening") is False)


def _linked_run(store, owner, state):
    """Resolve the recorded run within the scheduled owner's workspace."""
    if not state or not state.get("run_id"):
        return None
    try:
        return store.run(owner, state["run_id"])
    except KeyError:
        return None


def scheduled_data_status(store, owner, state, latest, completed):
    """Project schedule progress without changing the published data date."""
    status = latest["status"] if latest else "awaiting_data"
    if state:
        linked = _linked_run(store, owner, state)
        status = state["status"]
        if status == "queued" and linked:
            status = linked["status"]
    return {
        "status": status, "raw_source_verified": False,
        "trade_date": completed["trade_date"] if completed else None,
        "last_successful_run_id": completed["id"] if completed else None,
        "expected_trade_date": state.get("trade_date") if state else None,
    }


def run_due(store, owner, calendar, bundle_loader, *, now=None):
    now=now or datetime.now(CHINA)
    if now.tzinfo is None:
        raise ValueError("An aware scheduling time is required")
    now=now.astimezone(CHINA)
    day=now.date().isoformat()
    if not isinstance(calendar,list) or any(not isinstance(d,str) for d in calendar):
        raise ValueError("Exchange calendar must be a list of ISO dates")
    parsed=[datetime.strptime(d,"%Y-%m-%d").date().isoformat() for d in calendar]
    if parsed!=sorted(set(parsed)):
        raise ValueError("Exchange calendar must be ordered and unique")
    if day not in parsed or (now.hour,now.minute)<(20,30):
        return {"status":"not_due","trade_date":day}
    previous=store.schedule_state(owner,day)
    if previous and previous["status"]=="queued":
        linked = _linked_run(store, owner, previous)
        if linked and linked["status"] != "failed":
            return previous
        failure = "scheduled_screening_failed" if linked else "scheduled_run_missing"
        previous = dict(previous, status="failed", error_code=failure)
        store.save_schedule_state(owner, day, previous)
    if previous and (previous.get("attempts",0)>=3 or
                     (previous.get("retry_after") and now<datetime.fromisoformat(previous["retry_after"]))):
        return previous
    if now.hour>=23:
        return previous or {"status":"deadline_passed","trade_date":day}
    state={"trade_date":day,"attempts":(previous or {}).get("attempts",0)+1,
           "attempted_at":now.isoformat(),"retry_after":(now+timedelta(minutes=20)).isoformat()}
    try:
        from .features import build_feature_snapshot
        bundle=bundle_loader()
        if not isinstance(bundle,dict):
            raise ValueError("Dated raw bundle required")
        if is_incomplete_source_report(bundle):
            state.update(status="delayed", error_code="source_report_incomplete")
            try:
                receipt = store.archive_source_observation(owner, day, bundle, now=now)
                state["source_observation_id"] = receipt["id"]
            except (ValueError, OSError):
                state["source_archive_error"] = "source_observation_unavailable"
        else:
            payload = bundle.get("bundle", bundle)
            digest = hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()
            ).hexdigest()
            key = f"scheduled-{day}-{digest}"
            run = store.lookup_request(owner, key)
            if run is None:
                snapshot = build_feature_snapshot(
                    payload, snapshot_id=f"scheduled-{day}-{digest[:20]}",
                    as_of=now.isoformat(), trade_date=day,
                )
                if not any(row.get("feature_status") == "complete" and row.get("status_known") is True
                           for row in snapshot["stocks"]):
                    raise ValueError("No complete dated evidence is available")
                run = store.enqueue(owner, snapshot, key)
            state.update(status="queued", run_id=run["id"], source_digest=digest)
            if run.get("status") == "failed":
                state.update(status="failed", error_code="scheduled_screening_failed")
    except (ValueError,OSError,KeyError,TypeError):
        state.update(status="delayed",error_code="current_data_unavailable")
    store.save_schedule_state(owner,day,state)
    return state


def load_json(path, *, max_bytes=None):
    from .cli import MAX_INPUT_BYTES, _unique_object, _reject_constant

    limit = MAX_INPUT_BYTES if max_bytes is None else max_bytes
    with Path(path).open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > limit:
            raise ValueError(f"JSON input exceeds {limit // (1024 * 1024)} MiB")
        raw = stream.read(size + 1)
    if len(raw) != size:
        raise ValueError("JSON input size changed during reading")
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
