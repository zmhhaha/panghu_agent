"""Effect-only admission, observability and recovery without external I/O."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import ServiceError
from video_workbench.animation_method_commissions import AnimationMethodCommissionStore as Store
from video_workbench.animation_method_gateway import AnimationSkillMethodReviewGateway
from test_animation_method_service import finish, start, work


def create(store, key, owner="lab", seconds=300):
    return store.create(owner, dict(goal="experiment", budget=dict(
        creator=4, review=4, render=4, seconds=seconds)), key)["id"]


def reserve(store, run, stage="creator", owner="lab"):
    return store.reserve(owner, run, stage, {"fixture": stage}, "prepare-" + stage)


@pytest.fixture
def ledger(tmp_path):
    now = [1000.]
    return Store(tmp_path / "effect.db", clock=lambda: now[0], agent_limit=1), now


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_atomic_admission_across_connections_and_owners(tmp_path, limit):
    store = Store(tmp_path / "lab.db", agent_limit=limit)
    runs = [(create(store, "start", str(i)), str(i)) for i in range(8)]
    barrier = threading.Barrier(len(runs))

    def competing(item):
        reopened = Store(store.path, agent_limit=0)
        barrier.wait(timeout=15)
        return reserve(reopened, item[0], owner=item[1])

    with ThreadPoolExecutor(max_workers=len(runs)) as pool:
        operations = list(pool.map(competing, runs))
    assert sum(bool(op) for op in operations) == limit
    for (run, owner), op in zip(runs, operations):
        result = store.get(owner, run)
        assert result["usage"]["creator"] == int(bool(op))
        assert result["agent_limit"] == limit
        assert ("agent_wait" in result) is (op is None)
        assert result["operations"] == ([op] if op else [])
        assert reserve(store, run, owner=owner) == op
        with pytest.raises(ServiceError, match="not_found"):
            store.agent_turn("not-its-owner", run)


def test_slot_retained_until_stop_proven_with_recovery(ledger):
    store, now = ledger
    first, second = create(store, "a"), create(store, "b")
    op = reserve(store, first)
    assert reserve(store, second, "review") is None
    assert store.claim("lab", op["id"])["submission_claimed"]
    assert not store.agent_turn("lab", second)
    store.mark_unknown("lab", op["id"])
    store = Store(store.path, clock=store.clock, agent_limit=0)
    assert not store.claim("lab", op["id"])["submission_claimed"]
    store.cancel("lab", first)
    assert reserve(store, second, "review") is None
    store.mark_submitted("lab", op["id"], "job")
    assert reserve(store, second, "review") is None
    assert reserve(store, first)["id"] == op["id"]
    now[0] += 31
    run = store.get("lab", second)
    assert run["deadline_at"] == 1300
    assert store.dispatch_detail(run)["agent_dispatch"]["waiting"] == {
        "stage": "review", "since": 1000, "wait_seconds": 31}
    assert [e["event"] for e in store.events("lab", second)].count("agent_waiting") == 1
    store.fail("lab", op["id"], "stopped", cancelled=True)
    assert store.agent_turn("lab", second)
    assert reserve(store, second, "review")["wait_seconds"] == 31
    assert "agent_wait" not in store.get("lab", second)


def test_fifo_and_review_priority_yield_after_two_even_across_restart(ledger):
    store, now = ledger
    blocker = reserve(store, create(store, "block"))
    jobs = [(create(store, str(i)), stage) for i, stage in enumerate(
        ("creator", "review", "review", "review", "creator"))]
    for run, stage in jobs:
        assert reserve(store, run, stage) is None
    store.fail("lab", blocker["id"], "fixture")
    pending = set(range(len(jobs)))
    for expected in (1, 2, 0, 3, 4):
        store = Store(store.path, clock=store.clock)
        assert [i for i in pending if store.agent_turn("lab", jobs[i][0])] == [expected]
        assert store.pending(limit=1)[0]["id"] == jobs[expected][0]
        for i in pending - {expected}:
            assert reserve(store, *jobs[i]) is None
        op = reserve(store, *jobs[expected])
        pending.remove(expected)
        assert store.pending(limit=1)[0]["id"] == op["commission_id"]
        store.fail("lab", op["id"], "fixture")
        store.stop("lab", op["commission_id"], "failed", "fixture")
        now[0] += 3


def test_expired_and_cancelled_waiters_do_not_block_or_spend_quota(ledger):
    store, now = ledger
    blocker = reserve(store, create(store, "block"))
    expired, late, cancelled, ready = (create(store, key, seconds=secs)
        for key, secs in [("a", 50), ("b", 60), ("c", 200), ("d", 200)])
    for run in (expired, late, cancelled, ready):
        assert reserve(store, run) is None
    now[0] += 51
    assert "agent_wait" not in store.cancel("lab", cancelled)
    store.fail("lab", blocker["id"], "fixture")
    with pytest.raises(ServiceError, match="deadline_exceeded"):
        reserve(store, expired)
    assert store.agent_turn("lab", ready)
    assert reserve(store, ready)["wait_seconds"] == 51
    stopped = store.stop("lab", expired, "budget_exhausted", "deadline")
    assert "agent_wait" not in stopped and stopped["usage"]["creator"] == 0


def test_rollout_applies_at_creation_render_independent_and_timed(ledger, monkeypatch):
    store, now = ledger
    assert reserve(store, create(store, "block"))
    older = create(store, "before")
    monkeypatch.setenv("VIDEO_EFFECT_AGENT_LIMIT", "0")
    reopened = Store(store.path, clock=store.clock)
    assert reserve(reopened, older) is None
    assert reserve(reopened, create(reopened, "after"))
    run = create(store, "render")
    op = reserve(store, run, "render")
    store.claim("lab", op["id"])
    now[0] += 10
    store.observe_render("lab", op["id"], 9.2)
    store.complete("lab", op["id"], {})
    stage = store.dispatch_detail(store.get("lab", run))["agent_dispatch"]["stages"][0]
    assert stage["render_blocked_seconds"] == 9.2 and stage["elapsed_seconds"] == 10
    assert stage["agent_elapsed_seconds"] is None
    monkeypatch.setenv("VIDEO_EFFECT_AGENT_LIMIT", "10")
    with pytest.raises(ServiceError, match="limit_invalid"):
        Store(store.path)


def test_gateway_retains_timing_and_ledger_whitelists_only_facts(ledger):
    store, now = ledger
    run = create(store, "observe")
    op = reserve(store, run, "review")
    job_id = str(uuid4())
    store.claim("lab", op["id"])
    store.mark_submitted("lab", op["id"], job_id)
    job = dict(job_id=job_id, business_ref=AnimationSkillMethodReviewGateway.business_prefix + op["id"],
        publication_authorized=False, created_at=1002, state="running", attempt={"attempt_id": "a1"},
        event_cursor=3, usage_evidence={"request_count": 2, "secret": "private"},
        secret="private", effect_timing=dict(starting_at=1015, running_at=1019, secret="private"))
    gateway = AnimationSkillMethodReviewGateway(SimpleNamespace(
        lookup_job=lambda _: deepcopy(job), get_job=lambda _: deepcopy(job)))
    now[0] = 1020
    store.observe_agent("lab", op["id"], gateway.lookup(op["id"]))
    store.observe_agent("lab", op["id"], dict(job, state="queued", event_cursor=1))
    store.observe_agent("lab", op["id"], dict(job, job_id="foreign", state="failed"))
    row = store.dispatch_detail(store.get("lab", run))["agent_dispatch"]["stages"][0]
    assert (row["queue_seconds"], row["startup_seconds"], row["runtime_seconds"]) == (13, 4, None)
    assert row["agent_state"] == "running"
    job.update(state="timed_out", event_cursor=4, error_code="deadline_exceeded")
    job["effect_timing"].update(terminal_at=1100, first_request_at=1021, last_request_at=1090)
    job["usage_evidence"]["requests"] = [
        dict(attempt_id="a1", state="admitted", status=502, response="private")]
    now[0] = 1103
    store.observe_agent("lab", op["id"], gateway.poll(job_id))
    store.fail("lab", op["id"], "review_failed")
    store.observe_agent("lab", op["id"], dict(job, state="completed", event_cursor=5))
    result = store.get("lab", run)
    row = store.dispatch_detail(result)["agent_dispatch"]["stages"][0]
    assert row["attempt_id"] == "a1" and row["agent_state"] == "timed_out"
    assert row["error_code"] == "deadline_exceeded" and row["model_request_count"] == 2
    assert row["last_request_status"] == 502 and row["last_request_state"] == "admitted"
    assert row["agent_elapsed_seconds"] == 98 and row["runtime_seconds"] == 81
    assert row["retrieval_seconds"] == 3 and row["max_poll_interval_seconds"] is not None
    assert "private" not in json.dumps([result, store.events("lab", run)])


def test_old_agent_reports_only_known_times(ledger):
    store, now = ledger
    run = create(store, "observe")
    op = reserve(store, run)
    store.claim("lab", op["id"])
    store.mark_submitted("lab", op["id"], "job")
    store.observe_agent("lab", op["id"], dict(job_id="job", state="completed"))
    store.complete("lab", op["id"], {})
    row = store.dispatch_detail(store.get("lab", run))["agent_dispatch"]["stages"][0]
    assert all(row[k] is None for k in ("agent_elapsed_seconds", "queue_seconds",
        "startup_seconds", "runtime_seconds", "model_request_count", "retrieval_seconds"))


def test_service_wait_resume_and_rollback_do_not_duplicate_a_lost_ack(work):
    service, creator, reviewer, renderer = work
    service.commissions.agent_limit = 1
    first = start(service)["id"]
    second = start(service)["id"]
    creator.lose_response = True
    creator.active = True
    service.advance("developer", first)
    service.advance("developer", first)
    assert len(creator.submissions) == 1
    service.advance("developer", second)
    detail = service.get("developer", second)
    assert detail["agent_dispatch"]["waiting"]["stage"] == "creator"
    assert detail["agent_dispatch"]["stages"] == []
    service.commissions.agent_limit = 0
    creator.lose_response = False
    creator.active = False
    service.advance("developer", first)
    service.advance("developer", second)
    assert len(creator.submissions) == 1
    assert service.get("developer", first)["agent_dispatch"]["stages"][0]["agent_state"] == "running"
    creator.jobs[creator.submissions[0]].update(state="completed", stop_proven=True)
    service.advance("developer", first)
    for _ in range(60):
        for row in service.pending():
            service.advance(row["owner"], row["id"])
        if not service.pending():
            break
    assert service.pending() == []
    for run in (first, second):
        result = finish(service, run)
        assert result["state"] == "completed"
        dispatch = result["agent_dispatch"]
        assert dispatch["waiting"] is None and dispatch["limit"] == 1
        assert [row["stage"] for row in dispatch["stages"]] == ["creator", "creator", "render", "review"]
        assert dispatch["stages"][2]["render_blocked_seconds"] is not None
    assert len(set(creator.submissions)) == len(creator.submissions) == 4
    assert len(reviewer.submissions) == len(renderer.calls) == 2
