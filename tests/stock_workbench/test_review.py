"""No network/model calls: real durable store and shared Agent wire contracts."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Event
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from agent_service.artifacts import frozen_manifest
from agent_service.contracts import ExecutionBindingPins, JobRequest, ModelPolicy, ServiceError
from stock_workbench.api import create_app
from stock_workbench.price_policy import quote_cost_upper
from stock_workbench.review import (
    APIReviewConnector, INPUT_SCHEMA, MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, OUTPUT_SCHEMA,
    PROFILE, build_job_request, build_review_input, canonical_bytes, cost_upper, daily_review_plan, digest,
    highlight_daily_changes, resolve_capability,
    validate_artifact, validate_job, validate_manifest, validate_review_output,
)
from stock_workbench.screening import screen_snapshot
from stock_workbench.settings import Settings
from stock_workbench.storage import Conflict, Store


MODEL_POLICY = dict(revision="policy-1", api_mode="openai-responses", provider="fixture", model="text-model",
                    capabilities=["text", "tool_calls"])
QUOTE_START = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def pricing_quote(upper):
    if upper is None:
        return None
    amount = Decimal(cost_upper(upper))
    policy = dict(schema_version="stock-price-policy.v1", policy_id="test-pricing",
                  provider=MODEL_POLICY["provider"], model_alias=MODEL_POLICY["model"], currency="CNY",
                  source_url="https://fixture.example/pricing", source_sha256="a" * 64, quoted_unit="1m",
                  captured_at=QUOTE_START.isoformat(), valid_from=QUOTE_START.isoformat(),
                  valid_until=(QUOTE_START + timedelta(days=2)).isoformat(), input_per_million="0",
                  output_per_million=format(amount / 4, "f"), zero_rate_reason="Synthetic quote fixture")
    return quote_cost_upper(policy, max_input_tokens=128_000, max_output_tokens=1_000_000,
                            max_requests=4, as_of=QUOTE_START)


def feature_snapshot():
    stock = dict(code="600001.SH", name="Synthetic", exchange="SH", board="main", industry="test",
                 is_financial=False, listing_date="2020-01-01", status_known=True, is_st=False,
                 is_delisting=False, is_delisted=False, is_suspended=False,
                 available_at="2026-11-11T19:00:00+08:00", source_id="fixture-source",
                 amount_60d=[50000000] * 60, close=12, ma60=11, ma120=10, return20=0.2,
                 mdd120=0.1, ttm_net_profit=100, ttm_operating_cashflow=110,
                 pe_ttm=10, debt_ratio=0.4, annual_financials=[dict(year=year,
                     net_profit=100, operating_cashflow=100, roe=0.2,
                     published_at=f"{year+1}-04-01T10:00:00+08:00") for year in (2023, 2024, 2025)])
    return dict(schema_version="stock-feature-snapshot.v1", snapshot_id="snapshot-one",
                as_of="2026-11-11T20:30:00+08:00", trade_date="2026-11-11",
                industry_version="test-v1", price_basis="total-return-v1",
                stocks=[dict(deepcopy(stock), code=f"{600001+i}.SH", return20=i/100,
                             annual_financials=[dict(a, roe=(i+1)/100) for a in stock["annual_financials"]])
                        for i in range(20)])


def snapshot_at(at, name):
    value = feature_snapshot()
    value.update(as_of=at.isoformat(), snapshot_id=name, trade_date=at.date().isoformat())
    for row in value["stocks"]:
        row["available_at"] = at.isoformat()
    return value


def capabilities():
    binding = ExecutionBindingPins.create(
        binding_id="stock-review", binding_revision="binding-1", profile=PROFILE,
        profile_revision="review-1", contract_sha256="a"*64, bundle_name="stock-review",
        bundle_revision="bundle-1", bundle_sha256="b"*64, tool_environment_name="read-write",
        tool_environment_revision="tools-1", tool_environment_sha256="c"*64,
        engine="pi", runtime_revision="runtime-1", image_digest="sha256:"+"d"*64,
        adapter_revision="adapter-1", model_policy_revision="policy-1",
        model_policy_sha256=digest(ModelPolicy.model_validate(MODEL_POLICY).model_dump(mode="json")),
        acceptance_sha256="f"*64).model_dump(mode="json")
    profile = {key: binding[key] for key in ("profile", "profile_revision", "engine", "runtime_revision", "image_digest")}
    profile.update(execution_binding=binding, ready=True, configured=True, supports_inputs=True,
                   publication_authorized=False, task_schema=INPUT_SCHEMA, output_schema=OUTPUT_SCHEMA,
                   max_input_bytes=MAX_INPUT_BYTES, max_input_total_bytes=MAX_INPUT_BYTES,
                   max_input_files=1, max_artifact_bytes=MAX_OUTPUT_BYTES,
                   max_artifact_file_bytes=MAX_OUTPUT_BYTES, max_artifact_files=1,
                   max_timeout_seconds=300)
    return dict(api_version="1", profiles=[profile])


def output(context):
    return dict(schema_version=OUTPUT_SCHEMA, run_id=context["run_id"], snapshot_id=context["snapshot_id"],
                code=context["code"], findings=[dict(kind="evidence", summary="The frozen figures are supplied.",
                     source_ids=["fixture-source"])], conclusion="Verify the original source before reliance.")


class FakeAgent:
    def __init__(self, store=None):
        self.store = store
        self.caps = capabilities()
        self.submissions, self.lookups, self.uploads, self.event_afters = [], [], [], []
        self.jobs, self.manifests, self.contents = {}, {}, {}
        self.lose_response = False
        self.hide_lookup = False
        self.event_page = dict(items=[], next_cursor=0, has_more=False)

    def capabilities(self):
        return deepcopy(self.caps)

    def upload_input(self, name, content):
        self.uploads.append(content)
        return dict(input_id=str(uuid4()), name=name, sha256=hashlib.sha256(content).hexdigest(), size=len(content))

    def submit(self, request, *, idempotency_key):
        JobRequest.model_validate(request)
        self.submissions.append(deepcopy(request))
        job = dict(api_version="1", job_id=str(uuid4()), state="queued", pins=self.caps["profiles"][0],
                   business_ref=request["business_ref"], attempt=None, publication_authorized=False,
                   stop_proven=False, stop_proof={"stop_proven":False}, artifact_manifest_sha256=None)
        self.jobs[idempotency_key] = job
        if self.lose_response:
            raise ServiceError("service_unavailable", 503)
        return deepcopy(job)

    def lookup_job(self, key):
        self.lookups.append(key)
        if self.hide_lookup or key not in self.jobs:
            raise ServiceError("not_found", 404)
        return deepcopy(self.jobs[key])

    def get_job(self, job_id):
        return deepcopy(next(job for job in self.jobs.values() if job["job_id"] == job_id))

    def events(self, job_id, *, after, limit):
        self.event_afters.append(after)
        if not self.event_page["items"]:
            return dict(items=[], next_cursor=after, has_more=False)
        return deepcopy(self.event_page)

    def artifact_manifest(self, job_id):
        return deepcopy(self.manifests[job_id])

    def download_artifact(self, artifact_id):
        return self.contents[artifact_id]

    def complete(self, record):
        job = self.jobs[record["agent_idempotency_key"]]
        attempt_id, artifact_id = str(uuid4()), str(uuid4())
        job.update(state="completed", attempt=dict(attempt_id=attempt_id, fence=1), stop_proven=True,
                   stop_proof=dict(stop_proven=True, attempt_id=attempt_id, fence=1,
                                   request_sha256="1"*64, result_sha256="2"*64,
                                   resource_ids=["local-process-1"], observed_at=1794396600.0))
        content = canonical_bytes(output(record["input"]))
        manifest = frozen_manifest(job["job_id"], attempt_id, [dict(artifact_id=artifact_id,
            name="output.json", sha256=hashlib.sha256(content).hexdigest(), size=len(content))])
        job["artifact_manifest_sha256"] = manifest["sha256"]
        self.manifests[job["job_id"]], self.contents[artifact_id] = manifest, content
        return deepcopy(job), deepcopy(manifest), content


@pytest.fixture
def service(tmp_path):
    store = Store("sqlite:///" + str(tmp_path/"reviews.db"), tmp_path/"data")
    store.migrate()
    run = store.enqueue("owner", feature_snapshot(), "screening-run")
    run = store.process("owner", run["id"])
    client = FakeAgent(store)
    connector = APIReviewConnector(client, store, profile_revision="review-1", model_policy=MODEL_POLICY)
    yield store, run, client, connector
    store.close()


def submit(service, *, key="review-1", code="600020.SH", upper=2):
    store, run, client, connector = service
    return connector.submit("owner", run["id"], code, binding_revision="binding-1",
                            pricing_quote=pricing_quote(upper), upper_cny=upper, idempotency_key=key)


def test_highlights_cover_at_most_five_and_merge_both_pools():
    events = [dict(type="entered", code=f"{600001 + i}.SH", pool="B", run_id="run")
              for i in range(10)]
    events.extend([dict(type="hard_failure", code="600010.SH", pool="C", run_id="run"),
                   dict(type="restored", code="600010.SH", pool="B", run_id="run"),
                   dict(type="rank_changed", code="600000.SH", pool="C", run_id="run")])
    highlights = highlight_daily_changes(events)
    assert [item["code"] for item in highlights] == ["600010.SH", "600001.SH", "600002.SH", "600003.SH", "600004.SH"]
    assert highlights[0]["pools"] == ["C", "B"]
    assert len(highlights[0]["events"]) == 3
    assert len(events) == 13
    run = {"id": "run", "status": "succeeded", "result": {"diagnostics": [
        dict(code="600010.SH", pool=pool) for pool in ("B", "C")
    ]}}
    other = dict(type="hard_failure", code="600000.SH", pool="B", run_id="other")
    assert [item["status"] for item in daily_review_plan(run, events + [other])] == [
        "eligible", "data_missing", "data_missing", "data_missing", "data_missing",
    ]
    assert daily_review_plan(run, []) == []


def test_daily_review_uses_current_events_and_durable_single_stock_admissions(tmp_path):
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    store = Store("sqlite:///" + str(tmp_path / "daily-reviews.db"), tmp_path / "data")
    store.migrate()
    client = FakeAgent(store)
    connector = APIReviewConnector(client, store, profile_revision="review-1", model_policy=MODEL_POLICY)
    prior = store.enqueue("owner", snapshot_at(now - timedelta(days=1), "prior"), "prior")
    prior = store.process("owner", prior["id"])
    common = set(row["code"] for row in prior["result"]["pools"]["B"]) & set(
        row["code"] for row in prior["result"]["pools"]["C"])
    code = max(common)
    omitted = min(common)
    current = snapshot_at(now, "today")
    current["stocks"] = [row for row in current["stocks"] if row["code"] != omitted]
    next(row for row in current["stocks"] if row["code"] == code)["is_st"] = True
    run = store.enqueue("owner", current, "today")
    run = store.process("owner", run["id"])
    events = store.all_events("owner", run_id=run["id"])
    assert code not in {row["code"] for rows in run["result"]["pools"].values() for row in rows}
    with pytest.raises(ValueError, match="not a qualified candidate"):
        connector.submit("owner", run["id"], code, binding_revision="binding-1",
                         pricing_quote=pricing_quote("1"), idempotency_key="manual-exit")
    unverified = connector.submit_daily("owner", run["id"], binding_revision="binding-1", upper_cny=None)
    assert {row["code"]: row["status"] for row in unverified}[code] == "cost_unverified"
    assert {row["code"]: row["status"] for row in unverified}[omitted] == "data_missing"
    assert not client.uploads
    store.reserve("owner", "existing", 298)
    paused = connector.submit_daily("owner", run["id"], binding_revision="binding-1", pricing_quote=pricing_quote("3"))
    assert {row["code"]: row["status"] for row in paused}[code] == "budget_paused"
    assert not client.uploads
    status = connector.submit_daily("owner", run["id"], binding_revision="binding-1", pricing_quote=pricing_quote("1"))
    entry = next(item for item in status if item["code"] == code)
    assert entry["status"] == "submitted" and set(entry["pools"]) == {"B", "C"}
    assert len(client.submissions) <= 5
    evidence = next(json.loads(raw) for raw in client.uploads if json.loads(raw)["code"] == code)
    assert {item["pool"] for item in evidence["deterministic_figures"]} == {"B", "C"}
    posted = len(client.submissions)
    connector.submit_daily("owner", run["id"], binding_revision="binding-1", pricing_quote=pricing_quote("1"))
    assert len(client.submissions) == posted
    assert store.all_events("owner", run_id=run["id"]) == events

    current["snapshot_id"] = "corrected"
    revised = store.enqueue("owner", current, "corrected")
    revised = store.process("owner", revised["id"])
    corrected = connector.submit_daily("owner", revised["id"], binding_revision="binding-1",
                                       pricing_quote=pricing_quote("1"))
    assert {row["code"]: row["status"] for row in corrected}[code] == "prior_revision"
    assert [job["task"]["snapshot_id"] for job in client.submissions if job["task"]["code"] == code] == ["today"]
    store.close()


def test_scheduled_review_worker_does_not_block_screening(tmp_path):
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    day = now.date().isoformat()
    owner = "d" * 64
    schedule_input = tmp_path / "bundle.json"
    schedule_calendar = tmp_path / "calendar.json"
    schedule_calendar.write_text(json.dumps([day]))
    settings = Settings(database_url="sqlite:///" + str(tmp_path / "scheduled-review.db"),
                        data_root=tmp_path / "data", auth_mode="local", local_token="t" * 32,
                        csrf_secret="c" * 32, allowed_origins=("http://testserver",),
                        schedule_input=schedule_input, schedule_calendar=schedule_calendar, schedule_owner=owner)
    store = Store(settings.database_url, settings.data_root)
    store.migrate()
    scheduled = store.enqueue(owner, snapshot_at(now, "scheduled"), "scheduled")
    store.save_schedule_state(owner, day, {"status": "queued", "run_id": scheduled["id"]})
    agent = FakeAgent(store)
    connector = APIReviewConnector(agent, store, profile_revision="review-1", model_policy=MODEL_POLICY)
    entered, release, finished = Event(), Event(), Event()
    statuses = []

    def unavailable():
        entered.set()
        assert release.wait(20)
        raise ServiceError("service_unavailable", 503)

    def review(review_owner, run_id, stop_requested):
        try:
            statuses.extend(connector.submit_daily(review_owner, run_id, pricing_quote=pricing_quote("1"),
                                                  binding_revision="binding-1", stop_requested=stop_requested))
        finally:
            finished.set()
        return statuses

    agent.capabilities = unavailable
    with TestClient(create_app(settings, store, scheduled_review=review)):
        try:
            assert entered.wait(30)
            assert store.run(owner, scheduled["id"])["status"] == "succeeded"
            manual = store.enqueue(owner, snapshot_at(now, "manual"), "manual")
            deadline = monotonic() + 15
            while store.run(owner, manual["id"])["status"] != "succeeded" and monotonic() < deadline:
                finished.wait(0.1)
            assert store.run(owner, manual["id"])["status"] == "succeeded"
            assert not finished.is_set()
        finally:
            release.set()
        assert finished.wait(15)
        assert statuses and {row["status"] for row in statuses} == {"review_unavailable"}
        assert not agent.uploads and not agent.submissions
    store.close()


def test_input_is_selected_stock_projection_and_ignores_raw_audit_bundle():
    snapshot = feature_snapshot()
    snapshot["raw_input_evidence"] = {"secret": "AUDIT_SECRET"}
    snapshot["source_evidence"] = [dict(source_id="fixture-source", fetched_at=snapshot["as_of"],
        raw_content="WHOLE_MARKET_SECRET", raw_sha256="a"*64, request={"credential":"NO"},
        code="600001.SH", processed_excerpt="OTHER_STOCK_SECRET")]
    snapshot["stocks"][-1]["annual_financials"][0]["raw_content"] = "ANNUAL_SECRET"
    run = dict(id="run", status="succeeded", result=screen_snapshot(snapshot))
    context = build_review_input(run, snapshot, "600020.SH")
    content = canonical_bytes(context).decode()
    assert "600001.SH" not in content
    assert "SECRET" not in content and "credential" not in content
    assert context["features"]["code"] == "600020.SH"
    assert context["deterministic_figures"][0]["score"] == run["result"]["pools"]["B"][0]["score"]
    assert context["source_allowlist"] == ["fixture-source"]


def test_future_source_refused_even_when_stock_timestamp_is_old():
    snapshot = feature_snapshot()
    snapshot["source_evidence"] = [dict(source_id="fixture-source", fetched_at="2026-11-12T10:00:00+08:00")]
    run = dict(id="run", status="succeeded", result=screen_snapshot(snapshot))
    with pytest.raises(ValueError, match="unavailable"):
        build_review_input(run, snapshot, "600020.SH")


def test_nested_unknown_feature_cannot_smuggle_raw_bundle():
    snapshot = feature_snapshot()
    snapshot["stocks"][-1]["feature_issues"] = [{"raw_input_evidence": "secret"}]
    run = dict(id="run", status="succeeded", result=screen_snapshot(snapshot))
    with pytest.raises(ValueError, match="scalar"):
        build_review_input(run, snapshot, "600020.SH")


@pytest.mark.parametrize("field,value", [("ready",False),("configured",False),
    ("supports_inputs",False),("publication_authorized",True),("output_schema","anything"),
    ("execution_binding",{}),("max_artifact_file_bytes",1)])
def test_unready_or_wrong_real_capability_rejected(field, value):
    caps = capabilities()
    caps["profiles"][0][field] = value
    with pytest.raises(ValueError):
        resolve_capability(caps, profile_revision="review-1", binding_revision="binding-1")


@pytest.mark.parametrize("upper", [None, True, -1, float("nan"), float("inf"), "unknown"])
def test_unknown_invalid_cost_prevents_all_submission(service, upper):
    with pytest.raises(ValueError):
        submit(service, upper=upper)
    assert not service[2].submissions and not service[2].uploads
    assert service[0].budget("owner")["reserved_cny"] == 0


def test_explicit_revision_required(service):
    store, run, client, _ = service
    with pytest.raises(ValueError, match="configured profile"):
        APIReviewConnector(client, store, model_policy=MODEL_POLICY).submit("owner", run["id"], "600020.SH",
            binding_revision="binding-1", pricing_quote=pricing_quote(2), idempotency_key="key")
    assert not client.submissions


def test_price_must_bind_model_before_upload_or_reservation(service):
    store, run, client, connector = service
    with pytest.raises(ValueError, match="complete pricing quote"):
        connector.submit("owner", run["id"], "600020.SH", binding_revision="binding-1",
                         upper_cny=2, idempotency_key="price-required")
    mismatched = APIReviewConnector(client, store, profile_revision="review-1",
                                    model_policy={**MODEL_POLICY, "revision": "another-policy"})
    with pytest.raises(ValueError, match="does not match the Agent"):
        mismatched.submit("owner", run["id"], "600020.SH", binding_revision="binding-1",
                          pricing_quote=pricing_quote(2), idempotency_key="wrong-model")
    assert not client.uploads and not client.submissions
    assert store.cost_ledger("owner")["items"] == []


def test_paid_post_has_durable_admission_request_and_reservation(service):
    store, run, client, connector = service
    original = client.submit
    def checked(request, *, idempotency_key):
        saved = store.get_review("owner", "review-1")
        assert saved["status"] == "submitting"
        assert saved["request"] == request
        assert saved["request_sha256"] == digest(request)
        assert store.budget("owner")["reserved_cny"] == 2
        item, = store.cost_ledger("owner")["items"]
        assert item["reservation_id"] == saved["reservation_id"]
        assert item["evidence"]["quote_sha256"] == saved["pricing_quote_sha256"]
        assert item["evidence"]["pricing_quote"] == pricing_quote(2)
        return original(request, idempotency_key=idempotency_key)
    client.submit = checked
    record = submit(service)
    assert record["status"] == "submitted"
    assert record["job_id"] and JobRequest.model_validate(client.submissions[0])
    with pytest.raises(Conflict, match="immutable"):
        store.save_review("owner", {**record, "pricing_quote": pricing_quote(3)},
                          expected_revision=record["revision"])


def test_lost_response_uses_lookup_without_second_paid_post(service):
    store, run, client, connector = service
    client.lose_response = True
    unknown = submit(service)
    assert unknown["status"] == "submission_unknown"
    assert store.budget("owner")["reserved_cny"] == 2
    recovered = submit(service)
    assert recovered["job_id"] and len(client.submissions) == 1
    assert client.lookups == [unknown["agent_idempotency_key"]]


def test_not_found_does_not_prove_ambiguous_post_is_safe_to_repeat(service):
    _, _, client, _ = service
    client.lose_response, client.hide_lookup = True, True
    submit(service)
    assert submit(service)["status"] == "submission_unknown"
    assert submit(service)["status"] == "submission_unknown"
    assert len(client.submissions) == 1


def test_different_configuration_cannot_reuse_review_key(service):
    submit(service)
    with pytest.raises(ValueError, match="different configuration"):
        submit(service, upper=3)
    assert len(service[2].submissions) == 1


def test_daily_quota_counts_distinct_stocks_and_two_pools_share_evidence(service):
    for i in range(5):
        submit(service, key=f"review-{i}", code=f"{600016+i}.SH")
    submit(service, key="same-stock-another-attempt", code="600020.SH")
    with pytest.raises(Conflict, match="Daily"):
        submit(service, key="sixth-stock", code="600015.SH")
    assert len(service[2].submissions) == 6
    assert service[0].budget("owner")["reserved_cny"] == 12


def test_existing_298_plus_upper_3_is_rejected_before_paid_post(service):
    service[0].reserve("owner", "existing", 298)
    with pytest.raises(Conflict, match="budget"):
        submit(service, upper=3)
    assert not service[2].uploads and not service[2].submissions


def test_result_persisted_independently_from_screening_and_budget_still_held(service):
    store, run, client, connector = service
    before = deepcopy(store.run("owner", run["id"])["result"])
    record = submit(service)
    client.complete(record)
    accepted = connector.refresh("owner", "review-1")
    assert accepted["status"] == "accepted" and accepted["output"] == output(record["input"])
    assert store.run("owner", run["id"])["result"] == before
    assert store.budget("owner")["reserved_cny"] == 2
    assert submit(service)["status"] == "accepted" and len(client.submissions) == 1


def test_event_cursor_persisted_across_connector_restart(service):
    store, _, client, connector = service
    submit(service)
    client.event_page = dict(items=[dict(seq=1), dict(seq=2)], next_cursor=2, has_more=False)
    assert connector.refresh("owner", "review-1")["event_cursor"] == 2
    client.event_page = dict(items=[], next_cursor=2, has_more=False)
    APIReviewConnector(client, store, profile_revision="review-1").refresh("owner", "review-1")
    assert client.event_afters == [0, 2]


@pytest.mark.parametrize("field,value", [("run_id","another-run"),("snapshot_id","another-snapshot"),
    ("code","600001.SH"),("score",99),("adopted_edits",[]),("ranking",1)])
def test_extra_fields_and_forged_input_identity_rejected(service, field, value):
    record = submit(service)
    result = output(record["input"])
    result[field] = value
    with pytest.raises(ValueError):
        validate_review_output(canonical_bytes(result), record["input"])


def test_unknown_source_and_duplicate_json_keys_rejected(service):
    context = submit(service)["input"]
    result = output(context)
    result["findings"][0]["source_ids"] = ["unknown-source"]
    with pytest.raises(ValueError, match="outside"):
        validate_review_output(canonical_bytes(result), context)
    raw = canonical_bytes(output(context))
    with pytest.raises(ValueError, match="Duplicate"):
        validate_review_output(b'{"code":"600020.SH",' + raw[1:], context)


@pytest.mark.parametrize("failure", ["job", "attempt", "fence", "binding", "stop", "manifest_job",
    "manifest_attempt", "manifest_hash", "manifest_size", "file_hash", "file_size", "input_hash"])
def test_independent_job_attempt_stop_manifest_file_input_checks(service, failure):
    record = submit(service)
    job, manifest, content = service[2].complete(record)
    if failure == "job": job["job_id"] = str(uuid4())
    if failure == "attempt": job["attempt"]["attempt_id"] = str(uuid4())
    if failure == "fence": job["stop_proof"]["fence"] = 2
    if failure == "binding": job["pins"]["execution_binding"]["binding_revision"] = "unaccepted"
    if failure == "stop": job["stop_proven"] = False
    if failure == "manifest_job": manifest["job_id"] = str(uuid4())
    if failure == "manifest_attempt": manifest["attempt_id"] = str(uuid4())
    if failure == "manifest_hash": manifest["sha256"] = "0"*64
    if failure == "manifest_size": manifest["total_bytes"] += 1
    if failure == "file_hash": content = content.replace(b"Verify", b"verify")
    if failure == "file_size": content += b" "
    if failure == "input_hash": record["input"]["code"] = "600001.SH"
    if failure in {"manifest_job", "manifest_attempt", "manifest_size"}:
        manifest["sha256"] = digest({k:v for k,v in manifest.items() if k != "sha256"})
        job["artifact_manifest_sha256"] = manifest["sha256"]
    with pytest.raises(ValueError):
        validate_artifact(content, manifest, job, record)


def test_missing_stop_does_not_download_or_accept_artifact(service):
    record = submit(service)
    client, connector = service[2:]
    client.complete(record)
    client.jobs[record["agent_idempotency_key"]]["stop_proven"] = False
    client.download_artifact = lambda _: pytest.fail("must not download without stopped proof")
    assert connector.refresh("owner", "review-1")["status"] == "rejected"


def test_owned_review_lookup_does_not_expose_another_owners_record(service):
    submit(service)
    with pytest.raises(KeyError):
        service[3].refresh("other-owner", "review-1")
    assert not service[2].lookups


def test_output_schema_and_capability_reference_the_disabled_candidate():
    root = Path(__file__).resolve().parents[2]/"stock_workbench"
    schema = json.loads((root/"schemas/research-review.schema.json").read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    skill = (root/"capabilities/stock-research-review/SKILL.md").read_text(encoding="utf-8")
    assert "candidate catalog is disabled" in skill
    assert "agent_service/resources/stock-research-review-v1/stock-research-review/SKILL.md" in skill


def test_concurrent_requests_cannot_share_the_last_budget_reservation(service):
    service[0].reserve("owner", "existing", 298)
    def attempt(key):
        try:
            return submit(service, key=key, upper=2)["status"]
        except Conflict:
            return "refused"
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(attempt, ["parallel-one", "parallel-two"]))
    assert sorted(results) == ["refused", "submitted"]
    assert len(service[2].submissions) == 1
    assert service[0].budget("owner")["reserved_cny"] == 300


def test_terminal_result_still_drains_remaining_event_pages(service):
    record = submit(service)
    client, connector = service[2:]
    client.complete(record)
    client.event_page = dict(items=[dict(seq=1)], next_cursor=1, has_more=True)
    accepted = connector.refresh("owner", "review-1")
    assert accepted["status"] == "accepted" and accepted["events_pending"] is True
    client.event_page = dict(items=[dict(seq=2)], next_cursor=2, has_more=False)
    accepted = connector.refresh("owner", "review-1")
    assert accepted["status"] == "accepted" and accepted["event_cursor"] == 2
    assert accepted["events_pending"] is False and client.event_afters == [0, 1]


def test_oversized_artifact_and_invalid_kind_are_rejected_without_coercion(service):
    record = submit(service)
    with pytest.raises(ValueError, match="byte bounds"):
        validate_review_output(b" " * (MAX_OUTPUT_BYTES + 1), record["input"])
    result = output(record["input"])
    result["findings"][0]["kind"] = ["evidence"]
    with pytest.raises(ValueError, match="kind"):
        validate_review_output(canonical_bytes(result), record["input"])


def test_event_cursor_cannot_regress_or_claim_unseen_events():
    for page in (dict(items=[dict(seq=1)], next_cursor=1, has_more=False),
                 dict(items=[], next_cursor=3, has_more=False),
                 dict(items=[], next_cursor=2, has_more=True)):
        with pytest.raises(ValueError):
            APIReviewConnector._event_cursor(page, 2)


def test_unsubmitted_previous_day_admission_cannot_spend_an_old_months_reservation():
    with pytest.raises(ValueError, match="new reservation"):
        APIReviewConnector._current_admission({"review_day": "2020-01-31"})
