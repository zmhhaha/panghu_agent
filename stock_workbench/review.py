"""Bounded, advisory stock review boundary for the shared Agent Jobs API.

Deployment must explicitly configure a live-accepted stock profile revision,
pinned execution binding and atomic persistence.
Public job metadata cannot independently prove the service's internal input
mounts; input identity is bound through verified upload metadata, immutable
request persistence and the hash-bearing business_ref returned by that service.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from agent_service.contracts import ModelPolicy, ServiceError
from agent_service.stock_review_contract import (
    INPUT_NAME, INPUT_SCHEMA, MAX_INPUT_BYTES, MAX_MODEL_CALLS, MAX_OUTPUT_BYTES, MAX_SOURCES,
    OUTPUT_NAME, OUTPUT_SCHEMA, PROFILE, TIMEOUT_SECONDS, _CODE, _hash, _text,
    validate_review_output,
)

from .price_policy import validate_cost_quote

MAX_DAILY_STOCKS = 5
_CHANGE_PRIORITY = {"hard_failure": 0, "exited": 1, "data_missing": 2, "paused": 2,
                    "weakened": 3, "entered": 4, "restored": 5}
_FEATURES = frozenset((
    "code", "name", "exchange", "board", "industry", "is_financial", "listing_date",
    "status_known", "is_st", "is_delisting", "is_delisted", "is_suspended",
    "available_at", "source_id", "close", "ma60", "ma120", "return20", "mdd120",
    "ttm_net_profit", "ttm_operating_cashflow", "pe_ttm", "debt_ratio",
    "feature_status", "feature_issues", "actual_price_bases", "amount_60d",
))
_ANNUAL = frozenset(("year", "net_profit", "operating_cashflow", "roe", "published_at"))
_METRICS = frozenset((
    "peer_count", "return20", "mdd120", "bias", "industry_return20", "relative_return20",
    "return_percentile", "drawdown_percentile", "bias_percentile", "roe_percentile",
    "cash_percentile", "pe_percentile", "positive_pe_median", "positive_pe_peer_count",
    "debt_median", "cash_conversion_3y", "roe_median_3y", "pe_ttm", "debt_ratio",
    "ma60_bias", "annual_years", "annual_positive",
))


def canonical_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def highlight_daily_changes(events):
    """Group the important changes from a frozen run in dashboard priority order."""
    ordered = sorted((event for event in events if event["type"] in _CHANGE_PRIORITY),
                     key=lambda event: (_CHANGE_PRIORITY[event["type"]], event["code"]))
    highlights = {}
    for event in ordered:
        code = event["code"]
        if code not in highlights and len(highlights) == MAX_DAILY_STOCKS:
            continue
        item = highlights.setdefault(code, {"code": code, "pools": [], "events": []})
        if event["pool"] not in item["pools"]:
            item["pools"].append(event["pool"])
        item["events"].append(event)
    return list(highlights.values())


def daily_review_plan(run, events):
    """Select one bounded list from the exact completed run, with evidence gaps."""
    if run.get("status") != "succeeded":
        raise ValueError("A completed deterministic run is required")
    diagnostics = {}
    for item in run["result"]["diagnostics"]:
        diagnostics.setdefault(item["code"], []).append(item["pool"])
    highlights = highlight_daily_changes(event for event in events if event["run_id"] == run["id"])
    return [
        {**item, "status": "eligible" if sorted(diagnostics.get(item["code"], [])) == ["B", "C"] else "data_missing"}
        for item in highlights
    ]


def _uuid(value):
    try:
        if type(value) is not str or str(UUID(value)) != value:
            raise ValueError()
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Canonical UUID required") from None
    return value


def _timestamp(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError()
        return result
    except (ValueError, AttributeError, TypeError):
        raise ValueError("Timezone-aware source timestamp required") from None


def cost_upper(value):
    """Unknown price never means free. The caller supplies a confirmed bound."""
    if value is None or type(value) is bool:
        raise ValueError("A known CNY cost upper bound is required")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Invalid CNY cost upper bound") from None
    if not amount.is_finite() or not 0 <= amount <= Decimal("300"):
        raise ValueError("Invalid CNY cost upper bound")
    if amount != amount.quantize(Decimal("0.000001")):
        raise ValueError("CNY bound may have at most six decimal places")
    return format(amount.quantize(Decimal("0.000001")), "f")


def _project(row, keys):
    result = {}
    for key in sorted(keys):
        if key not in row:
            continue
        value = row[key]
        values = value if type(value) is list else [value]
        if len(values) > 128 or any(type(item) not in (str, int, float, bool, type(None)) for item in values):
            raise ValueError("Only bounded processed scalar features are allowed")
        if any(type(item) is str and len(item) > 1000 for item in values):
            raise ValueError("Processed feature text exceeds its bound")
        result[key] = deepcopy(value)
    return result


def build_review_input(run, snapshot, code):
    """Select one frozen stock and processed provenance; never copy raw bundles.

    A provider response may contain a whole market. Only its metadata is exposed.
    Optional processed_excerpt is admitted only when explicitly scoped to this
    exact code. The figures remain the deterministic run's figures.
    """
    from .contracts import validate_snapshot

    _text(code, "code", 9)
    if not _CODE.fullmatch(code):
        raise ValueError("Normalized SH/SZ stock code required")
    snapshot = validate_snapshot(snapshot)
    _text(snapshot["snapshot_id"], "snapshot_id", 256)
    run_id = _text(run.get("id"), "run_id", 128)
    result = run.get("result")
    if run.get("status") != "succeeded" or not isinstance(result, dict):
        raise ValueError("A completed deterministic run is required")
    for key in ("snapshot_id", "trade_date", "as_of"):
        if result.get(key) != snapshot.get(key):
            raise ValueError("Run and frozen snapshot identity disagree")
    stock = next((row for row in snapshot["stocks"] if row["code"] == code), None)
    if stock is None:
        raise ValueError("Stock is absent from this frozen snapshot")
    cutoff = _timestamp(snapshot["as_of"])
    source_ids = stock.get("input_source_ids", [stock["source_id"]])
    if (type(source_ids) is not list or not 1 <= len(source_ids) <= MAX_SOURCES
            or any(type(value) is not str for value in source_ids)
            or len(set(source_ids)) != len(source_ids)):
        raise ValueError("Invalid stock source allowlist")
    source_ids = sorted({_text(value, "source_id") for value in source_ids} | {_text(stock["source_id"], "source_id")})
    if len(source_ids) > MAX_SOURCES:
        raise ValueError("Too many review sources")
    source_index = {}
    evidence = snapshot.get("source_evidence", [])
    if type(evidence) is not list:
        raise ValueError("Invalid frozen source evidence")
    for row in evidence:
        if not isinstance(row, dict) or type(row.get("source_id")) is not str:
            raise ValueError("Invalid frozen source metadata")
        if row["source_id"] in source_index:
            raise ValueError("Duplicate frozen source identity")
        source_index[row["source_id"]] = row
    sources = []
    for source_id in source_ids:
        original = source_index.get(source_id)
        if original is None:
            # Aggregated caller snapshots have no raw-source audit trail.
            sources.append(dict(source_id=source_id, available_at=stock["available_at"],
                                evidence_scope="caller-declared-feature-provenance"))
            continue
        source = {"source_id": source_id, "evidence_scope": "processed-source-metadata"}
        times = [original[key] for key in ("available_at", "fetched_at", "published_at")
                 if original.get(key) is not None]
        if not times or any(_timestamp(value) > cutoff for value in times):
            raise ValueError("Review source was unavailable at the snapshot cutoff")
        for key in ("available_at", "fetched_at", "published_at", "provider", "interface",
                    "documentation_url", "raw_sha256"):
            if original.get(key) is not None:
                source[key] = _text(original[key], key, 2048 if key == "documentation_url" else 256)
        if "raw_sha256" in source:
            _hash(source["raw_sha256"])
        excerpt = original.get("processed_excerpt")
        if excerpt is not None and original.get("code") == code:
            source["processed_excerpt"] = _text(excerpt, "processed_excerpt", 4000)
        sources.append(source)
    features = _project(stock, _FEATURES)
    if "annual_financials" in stock:
        if len(stock["annual_financials"]) > 10:
            raise ValueError("Too many annual observations for one review")
        features["annual_financials"] = [_project(row, _ANNUAL) for row in stock["annual_financials"]]
    figures = []
    for pool in ("B", "C"):
        diagnostics = [row for row in result.get("diagnostics", [])
                       if row.get("code") == code and row.get("pool") == pool]
        if len(diagnostics) != 1:
            raise ValueError("Exactly one deterministic pool diagnostic is required")
        figure = _project(diagnostics[0], {"pool", "status", "reasons", "data_reasons", "comparison_peer_count"})
        rows = [row for row in result.get("pools", {}).get(pool, []) if row.get("code") == code]
        if len(rows) > 1:
            raise ValueError("Duplicate deterministic candidate")
        if rows:
            figure.update(_project(rows[0], {"score", "rank"}))
            figure["metrics"] = _project(rows[0].get("metrics", {}), _METRICS)
        figures.append(figure)
    value = dict(schema_version=INPUT_SCHEMA, run_id=run_id, snapshot_id=snapshot["snapshot_id"],
                 code=code, as_of=snapshot["as_of"], trade_date=snapshot["trade_date"],
                 rule_version=_text(result.get("rule_version"), "rule_version"),
                 industry_version=snapshot["industry_version"], price_basis=snapshot["price_basis"],
                 features=features, deterministic_figures=figures, sources=sources,
                 source_allowlist=source_ids, raw_source_verified=False,
                 advisory_only=True)
    if len(canonical_bytes(value)) > MAX_INPUT_BYTES:
        raise ValueError("Review input exceeds its byte limit")
    return value


def resolve_capability(capabilities, *, profile_revision, binding_revision, require_ready=True):
    """Validate the actual shared Agent registry format and content-addressed pins."""
    from agent_service.contracts import ExecutionBindingPins

    _text(profile_revision, "configured profile revision", 100)
    _text(binding_revision, "configured binding revision", 100)
    if not isinstance(capabilities, dict) or capabilities.get("api_version") != "1":
        raise ValueError("Unsupported Agent capabilities")
    rows = capabilities.get("profiles")
    if type(rows) is not list:
        raise ValueError("Invalid Agent profiles")
    matches = [row for row in rows if isinstance(row, dict) and row.get("profile") == PROFILE
               and row.get("profile_revision") == profile_revision]
    if len(matches) != 1:
        raise ValueError("Configured stock review profile is unavailable")
    profile = matches[0]
    if (profile.get("configured") is not True or profile.get("supports_inputs") is not True
            or require_ready and profile.get("ready") is not True):
        raise ValueError("Stock review profile is not ready")
    if profile.get("publication_authorized") is not False:
        raise ValueError("Stock review profile must not authorize publication")
    binding = ExecutionBindingPins.model_validate(profile.get("execution_binding"))
    if binding.binding_revision != binding_revision or not binding.matches_base(profile):
        raise ValueError("Configured execution binding does not match capabilities")
    if profile.get("task_schema") != INPUT_SCHEMA or profile.get("output_schema") != OUTPUT_SCHEMA:
        raise ValueError("Stock review contract schemas disagree")
    minimums = {"max_input_files": 1, "max_artifact_files": 1,
                "max_input_bytes": MAX_INPUT_BYTES, "max_input_total_bytes": MAX_INPUT_BYTES,
                "max_artifact_bytes": MAX_OUTPUT_BYTES, "max_artifact_file_bytes": MAX_OUTPUT_BYTES,
                "max_timeout_seconds": TIMEOUT_SECONDS}
    if any(type(profile.get(key)) is not int or profile[key] < value for key, value in minimums.items()):
        raise ValueError("Stock review profile limits are insufficient")
    return deepcopy(profile)


def build_job_request(context, upload, capability, *, business_ref):
    from agent_service.contracts import JobRequest

    content = canonical_bytes(context)
    if (not isinstance(upload, dict) or upload.get("sha256") != hashlib.sha256(content).hexdigest()
            or type(upload.get("size")) is not int or upload["size"] != len(content)
            or upload.get("name") != INPUT_NAME):
        raise ValueError("Uploaded review input identity mismatch")
    request = dict(api_version="1", profile=PROFILE, profile_revision=capability["profile_revision"],
                   business_ref=business_ref, timeout_seconds=TIMEOUT_SECONDS,
                   inputs=[dict(input_id=_uuid(upload.get("input_id")), sha256=upload["sha256"],
                                path=INPUT_NAME, role="stock-evidence")],
                   task=dict(schema_version=INPUT_SCHEMA, input_path=INPUT_NAME,
                             input_sha256=upload["sha256"], output_path=OUTPUT_NAME,
                             run_id=context["run_id"], snapshot_id=context["snapshot_id"],
                             code=context["code"]))
    return JobRequest.model_validate(request).model_dump(mode="json")


def validate_job(job, record, *, require_completed=False):
    """Check service identity, execution pins, attempt and host-stop evidence."""
    from agent_service.contracts import ExecutionBindingPins

    if not isinstance(job, dict) or job.get("api_version") != "1":
        raise ValueError("Invalid Agent job")
    if type(job.get("state")) is not str or job["state"] not in {
            "queued", "starting", "running", "cancelling", "completed", "needs_input",
            "failed", "cancelled", "timed_out", "quarantined"}:
        raise ValueError("Unknown Agent state")
    job_id = _uuid(job.get("job_id"))
    if record.get("job_id") is not None and job_id != record["job_id"]:
        raise ValueError("Agent job identity mismatch")
    if job.get("business_ref") != record["business_ref"] or job.get("publication_authorized") is not False:
        raise ValueError("Agent business identity mismatch")
    pins = job.get("pins", {})
    if type(pins) is not dict:
        raise ValueError("Invalid Agent pins")
    binding = ExecutionBindingPins.model_validate(pins.get("execution_binding"))
    if binding.model_dump(mode="json") != record["execution_binding"] or not binding.matches_base(pins):
        raise ValueError("Agent execution pins changed")
    if pins.get("task_schema") != INPUT_SCHEMA or pins.get("output_schema") != OUTPUT_SCHEMA:
        raise ValueError("Agent execution schemas changed")
    attempt = job.get("attempt")
    if attempt is not None:
        if type(attempt) is not dict or set(attempt) != {"attempt_id", "fence"}:
            raise ValueError("Invalid Agent attempt")
        _uuid(attempt["attempt_id"])
        if type(attempt["fence"]) is not int or attempt["fence"] < 1:
            raise ValueError("Invalid Agent fence")
    if record.get("attempt") is not None and attempt != record["attempt"]:
        raise ValueError("Agent execution attempt changed")
    if require_completed:
        if job.get("state") != "completed" or job.get("stop_proven") is not True or attempt is None:
            raise ValueError("A completed job with stopped writers is required")
        proof = job.get("stop_proof")
        if (type(proof) is not dict or proof.get("stop_proven") is not True
                or any(proof.get(key) != attempt[key] for key in ("attempt_id", "fence"))):
            raise ValueError("Agent stop proof does not match attempt")
        for key in ("request_sha256", "result_sha256"):
            _hash(proof.get(key))
        resources = proof.get("resource_ids")
        if type(resources) is not list or not 1 <= len(resources) <= 64:
            raise ValueError("Invalid stop proof resources")
        for resource in resources:
            _text(resource, "stop proof resource", 200)
        if len(set(resources)) != len(resources):
            raise ValueError("Duplicate stop proof resources")
        observed = proof.get("observed_at")
        if type(observed) not in (int, float) or not math.isfinite(observed) or observed <= 0:
            raise ValueError("Invalid stop proof observation")
        if record.get("stop_proof") is not None and proof != record["stop_proof"]:
            raise ValueError("Agent stop proof changed")
    return deepcopy(job)


def validate_manifest(manifest, job, record):
    validate_job(job, record, require_completed=True)
    keys = {"schema_version", "job_id", "attempt_id", "files", "total_bytes", "publication_authorized", "sha256"}
    if type(manifest) is not dict or set(manifest) != keys:
        raise ValueError("Invalid artifact manifest fields")
    if (manifest["schema_version"] != "agent-artifacts.v1" or manifest["job_id"] != job["job_id"]
            or manifest["attempt_id"] != job["attempt"]["attempt_id"]
            or manifest["publication_authorized"] is not False):
        raise ValueError("Artifact manifest identity mismatch")
    body = {key: value for key, value in manifest.items() if key != "sha256"}
    if digest(body) != _hash(manifest["sha256"]) or manifest["sha256"] != job.get("artifact_manifest_sha256"):
        raise ValueError("Artifact manifest hash mismatch")
    files = manifest["files"]
    if type(files) is not list or len(files) != 1:
        raise ValueError("Exactly one output.json artifact is required")
    item = files[0]
    if type(item) is not dict or set(item) != {"artifact_id", "name", "sha256", "size"} or item["name"] != OUTPUT_NAME:
        raise ValueError("Invalid review artifact entry")
    _uuid(item["artifact_id"])
    _hash(item["sha256"])
    if (type(item["size"]) is not int or not 1 <= item["size"] <= MAX_OUTPUT_BYTES
            or type(manifest["total_bytes"]) is not int or manifest["total_bytes"] != item["size"]):
        raise ValueError("Invalid review artifact size")
    return deepcopy(item)


def validate_artifact(content, manifest, job, record):
    item = validate_manifest(manifest, job, record)
    if type(content) is not bytes or len(content) != item["size"] or hashlib.sha256(content).hexdigest() != item["sha256"]:
        raise ValueError("Review artifact byte identity mismatch")
    if digest(record["input"]) != record["input_sha256"]:
        raise ValueError("Frozen review input changed")
    return validate_review_output(content, record["input"])


class ReviewPersistence(Protocol):
    """Required durable interface; no in-memory production quota is provided.

    admit_review must atomically reserve the budget, limit distinct codes to 5
    per owner and Shanghai calendar day, and insert the unique idempotency key.
    save_review must compare-and-swap revision; it must never silently overwrite
    a concurrent admission/submission claim. The budget remains held on unknown
    outcomes and failures until separately reconciled with authoritative usage.
    """

    def get_review(self, owner, idempotency_key): ...
    def admit_review(self, owner, record, *, upper_cny, max_distinct_codes): ...
    def save_review(self, owner, record, *, expected_revision): ...
    def run(self, owner, run_id): ...
    def snapshot(self, owner, run_id): ...
    def all_events(self, owner, *, run_id): ...


class APIReviewConnector:
    """No automatic retries, registration, charging settlement or rank updates.

    The service-side profile revision must be explicitly configured. The binding
    revision passed to submit is likewise trusted deployment configuration, not
    a model choice from browser input. Replaying an ambiguous paid submission
    only calls lookup_job. A new paid attempt needs a new idempotency key and a
    fresh atomic reservation, even if the previous attempt failed.
    """

    def __init__(self, client, store: ReviewPersistence, *, profile_revision=None, model_policy=None):
        self.client, self.store, self.profile_revision = client, store, profile_revision
        self.model_policy = ModelPolicy.model_validate(model_policy) if model_policy is not None else None

    def _quote(self, evidence, upper_cny):
        quote = validate_cost_quote(evidence, as_of=datetime.now(timezone.utc))
        policy = quote["pricing_evidence"]["policy"]
        if (self.model_policy is None or self.model_policy.provider != policy["provider"]
                or self.model_policy.model != policy["model_alias"]):
            raise ValueError("Pricing evidence must match the configured provider and model")
        if quote["pricing_evidence"]["max_requests"] < MAX_MODEL_CALLS:
            raise ValueError("Pricing evidence must cover the stock model request ceiling")
        upper = cost_upper(quote["upper_cny"])
        if upper_cny is not None and cost_upper(upper_cny) != upper:
            raise ValueError("Requested amount does not match its pricing quote")
        return quote

    @staticmethod
    def _matching(record, fingerprint):
        if record.get("request_fingerprint") != fingerprint:
            raise ValueError("Review idempotency key refers to different configuration or input")
        identity = {key: record[key] for key in ("run_id", "code", "input_sha256", "profile_revision", "binding_revision", "upper_cny")}
        if record.get("review_kind") == "daily":
            identity["review_kind"] = "daily"
        if "pricing_quote" in record:
            identity["pricing_quote_sha256"] = record["pricing_quote_sha256"]
            if digest(record["pricing_quote"]) != record["pricing_quote_sha256"]:
                raise ValueError("Stored review pricing evidence changed")
        if digest(identity) != fingerprint:
            raise ValueError("Stored review admission identity changed")
        if digest(record["input"]) != record["input_sha256"]:
            raise ValueError("Stored review input identity changed")

    def _save(self, owner, record, **changes):
        return self.store.save_review(owner, {**record, **changes}, expected_revision=record["revision"])

    @staticmethod
    def _current_admission(record):
        if record.get("review_day") != datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat():
            raise ValueError("Unsubmitted admission expired; a new paid attempt needs a new reservation")

    def submit(self, owner, run_id, code, *, binding_revision, pricing_quote=None, upper_cny=None, idempotency_key):
        quote = self._quote(pricing_quote, upper_cny)
        context = build_review_input(self.store.run(owner, run_id), self.store.snapshot(owner, run_id), code)
        return self._submit(owner, context, binding_revision=binding_revision,
                            pricing_quote=quote, idempotency_key=idempotency_key)

    def submit_daily(self, owner, run_id, *, binding_revision, pricing_quote=None, upper_cny=None, stop_requested=None):
        """Review one day's highlighted stocks using a confirmed per-job quote."""
        from .storage import Conflict, ReviewAdmissionPaused

        run = self.store.run(owner, run_id)
        plan = daily_review_plan(run, self.store.all_events(owner, run_id=run_id))
        if not any(item["status"] == "eligible" for item in plan):
            return plan
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        if run["trade_date"] != now.date().isoformat():
            raise ValueError("Automatic review requires today's frozen run")
        try:
            quote = self._quote(pricing_quote, upper_cny)
        except ValueError:
            return [{**item, "status": "cost_unverified"} if item["status"] == "eligible"
                    else item for item in plan]
        snapshot = self.store.snapshot(owner, run_id)
        for item in plan:
            if stop_requested and stop_requested():
                break
            if item["status"] != "eligible":
                continue
            key = f"daily-{run['trade_date']}-{item['code']}"
            old = self.store.get_review(owner, key)
            if old and old["run_id"] != run_id:
                item["status"] = "prior_revision"
                continue
            try:
                context = build_review_input(run, snapshot, item["code"])
            except ValueError:
                item["status"] = "data_missing"
                continue
            try:
                record = self._submit(owner, context, binding_revision=binding_revision, pricing_quote=quote,
                                      idempotency_key=key, daily=True)
            except ReviewAdmissionPaused as exc:
                item["status"] = exc.code
            except Conflict:
                item["status"] = "admission_paused"
            except (ValueError, ServiceError):
                item["status"] = "review_unavailable"
            else:
                item.update(status=record["status"], review_id=record["id"])
        return plan

    def _submit(self, owner, context, *, binding_revision, pricing_quote, idempotency_key, daily=False):
        _text(self.profile_revision, "configured profile revision", 100)
        _text(binding_revision, "configured binding revision", 100)
        _text(owner, "owner", 128)
        _text(idempotency_key, "idempotency key", 128)
        if any(not 33 <= ord(c) <= 126 for c in idempotency_key):
            raise ValueError("Printable ASCII idempotency key required")
        for method in ("admit_review", "get_review", "save_review"):
            if not callable(getattr(self.store, method, None)):
                raise ValueError("Atomic review persistence is not configured")
        input_hash = digest(context)
        upper_cny = pricing_quote["upper_cny"]
        identity = dict(run_id=context["run_id"], code=context["code"], input_sha256=input_hash,
                        profile_revision=self.profile_revision, binding_revision=binding_revision,
                        upper_cny=upper_cny, pricing_quote_sha256=digest(pricing_quote))
        if daily:
            identity["review_kind"] = "daily"
        fingerprint = digest(identity)
        record = self.store.get_review(owner, idempotency_key)
        if record is not None:
            self._matching(record, fingerprint)
            if record.get("job_id") or record["status"] not in {"admitted", "preparing"}:
                return self.refresh(owner, idempotency_key)
        capability = resolve_capability(self.client.capabilities(), profile_revision=self.profile_revision,
                                        binding_revision=binding_revision)
        if capability["execution_binding"]["model_policy_sha256"] != digest(self.model_policy.model_dump(mode="json")):
            raise ValueError("Pricing model policy does not match the Agent execution binding")
        if record is None:
            draft = dict(**identity, idempotency_key=idempotency_key, trade_date=context["trade_date"],
                         input=context, pricing_quote=pricing_quote, request_fingerprint=fingerprint,
                         business_ref="stock-review:" + digest(dict(owner=owner, **identity)),
                         agent_idempotency_key="stock-review-" + digest([owner, idempotency_key]),
                         execution_binding=capability["execution_binding"], event_cursor=0,
                         job_id=None, attempt=None, status="admitted", advisory_only=True)
            record, _ = self.store.admit_review(owner, draft, upper_cny=upper_cny,
                                               max_distinct_codes=MAX_DAILY_STOCKS)
            self._matching(record, fingerprint)
            if record.get("job_id") or record["status"] not in {"admitted", "preparing"}:
                return self.refresh(owner, idempotency_key)
        if record["execution_binding"] != capability["execution_binding"]:
            raise ValueError("Admitted execution binding changed")
        self._current_admission(record)
        # CAS before preparation; a racing preparer may upload an unused input,
        # but cannot pass the next CAS and issue a second paid POST.
        record = self._save(owner, record, status="preparing")
        upload = self.client.upload_input(INPUT_NAME, canonical_bytes(context))
        request = build_job_request(context, upload, capability, business_ref=record["business_ref"])
        self._current_admission(record)
        self._quote(record["pricing_quote"], upper_cny)
        record = self._save(owner, record, status="submitting", request=request,
                            request_sha256=digest(request), input_ref=request["inputs"][0])
        try:
            job = self.client.submit(request, idempotency_key=record["agent_idempotency_key"])
        except Exception:
            # Submission may already have been billed. Keep the full reservation
            # and durable intent. Never infer that a failed HTTP call is free.
            return self._save(owner, record, status="submission_unknown")
        checked = validate_job(job, record)
        return self._save(owner, record, job_id=checked["job_id"], attempt=checked.get("attempt"),
                          status="submitted", agent_state=checked.get("state"))

    def refresh(self, owner, idempotency_key):
        """One read-only Agent poll, with cursor and accepted result persisted.

        Terminal cost remains reserved until an authoritative external CNY
        reconciliation. Agent-reported usage is not treated as an invoice.
        """
        record = self.store.get_review(owner, idempotency_key)
        if record is None:
            raise KeyError("review")
        self._matching(record, record.get("request_fingerprint"))
        terminal_status = record["status"] if record["status"] in {"accepted", "rejected", "failed", "cancelled", "timed_out", "needs_input", "quarantined"} else None
        if terminal_status and not record.get("events_pending", False):
            return record
        if record.get("job_id"):
            job = self.client.get_job(record["job_id"])
        else:
            try:
                job = self.client.lookup_job(record["agent_idempotency_key"])
            except Exception as exc:
                # A 404 is not proof that an earlier timed-out POST cannot still
                # arrive. Preserve intent and allow a later lookup, never POST.
                if getattr(exc, "status", None) == 404:
                    return record
                raise
        checked = validate_job(job, record)
        record = self._save(owner, record, job_id=checked["job_id"], attempt=checked.get("attempt"),
                            status="submitted", agent_state=checked.get("state"))
        page = self.client.events(record["job_id"], after=record["event_cursor"], limit=100)
        cursor = self._event_cursor(page, record["event_cursor"])
        record = self._save(owner, record, event_cursor=cursor, events_pending=page["has_more"])
        if terminal_status:
            return self._save(owner, record, status=terminal_status)
        if checked.get("state") == "completed":
            try:
                validate_job(checked, record, require_completed=True)
                manifest = self.client.artifact_manifest(record["job_id"])
                item = validate_manifest(manifest, checked, record)
                content = self.client.download_artifact(item["artifact_id"])
                output = validate_artifact(content, manifest, checked, record)
            except ValueError:
                return self._save(owner, record, status="rejected", error_code="review_validation_failed")
            return self._save(owner, record, status="accepted", output=output,
                              manifest_sha256=manifest["sha256"], artifact_sha256=item["sha256"],
                              stop_proof=checked["stop_proof"])
        if checked.get("state") in {"failed", "cancelled", "timed_out", "needs_input", "quarantined"}:
            return self._save(owner, record, status=checked["state"])
        return record

    @staticmethod
    def _event_cursor(page, previous):
        if not isinstance(page, dict) or type(page.get("has_more")) is not bool:
            raise ValueError("Invalid Agent event page")
        items = page.get("items")
        if type(items) is not list or len(items) > 100:
            raise ValueError("Invalid Agent events")
        cursor = previous
        for item in items:
            if (type(item) is not dict or type(item.get("seq")) is not int
                    or not cursor < item["seq"] <= 2**63 - 1):
                raise ValueError("Agent event sequence is invalid")
            cursor = item["seq"]
        if type(page.get("next_cursor")) is not int or page["next_cursor"] != cursor:
            raise ValueError("Agent event cursor disagrees with page")
        if page["has_more"] and not items:
            raise ValueError("Empty Agent page cannot have more events")
        return cursor
