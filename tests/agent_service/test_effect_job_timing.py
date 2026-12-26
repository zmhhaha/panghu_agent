"""Timing is an opt-in projection of existing effect-job facts, never a new clock."""
import pytest
from sqlalchemy import insert

from agent_service.api import public_job
from agent_service.contracts import ServiceError
from agent_service.model_proxy import requests
from agent_service.store import EFFECT_JOB_PROFILES, Store


@pytest.fixture
def service(tmp_path):
    now = [1000.0]
    store = Store("sqlite:///" + str(tmp_path / "service.db"), allow_sqlite=True, clock=lambda: now[0])
    store.initialize()
    yield store, now
    store.close()


def submit(store, profile):
    request = dict(profile=profile, profile_revision="r1", task={}, inputs=[],
                   business_ref="effect-test", timeout_seconds=120)
    pins = dict(profile=profile, profile_revision="r1", engine="pi", runtime_revision="r1",
                image_digest="sha256:" + "a" * 64)
    return store.submit("tenant", "caller", "test", request, pins)[0]["id"]


@pytest.mark.parametrize("profile", sorted(EFFECT_JOB_PROFILES))
def test_existing_events_manifest_and_current_attempt_only(service, profile):
    store, now = service
    job_id = submit(store, profile)
    read = lambda: store.get_job("tenant", "caller", job_id)
    assert "effect_timing" not in public_job(read())
    now[0] += 2
    claim = store.claim()
    assert public_job(read())["effect_timing"] == {"starting_at": 1002}
    now[0] += 3
    assert store.mark_running(job_id, claim["attempt_id"], claim["fence"])
    with store.engine.begin() as conn:
        for idx in range(2):
            conn.execute(insert(requests).values(attempt_id=claim["attempt_id"],
                body_sha256=str(idx) * 64, state="complete", created_at=1006 + idx,
                status=200, response=b"should never appear"))
    now[0] += 10
    store.finish(job_id, claim["attempt_id"], claim["fence"],
                 {"state": "completed", "stop_receipt": {"authenticated": "fixture"}}, [], stopped=True)
    expected = dict(starting_at=1002, running_at=1005, first_request_at=1006,
                    last_request_at=1007, terminal_at=1015, manifest_at=1015)
    for job in (read(), store.lookup_job("tenant", "caller", "test")):
        job["effect_timing"].update(untrusted="secret", arbitrary=10)
        assert public_job(job)["effect_timing"] == expected
    with pytest.raises(ServiceError):
        store.get_job("tenant", "other", job_id)


def test_formal_jobs_do_not_expose_effect_timing(service):
    store, now = service
    job_id = submit(store, "video.animation-production.v3")
    store.claim()
    job = store.get_job("tenant", "caller", job_id)
    assert "effect_timing" not in job
    job["effect_timing"] = {"starting_at": 1000}
    assert "effect_timing" not in public_job(job)
