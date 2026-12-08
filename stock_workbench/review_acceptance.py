"""Read-only preflight and evidence checks for an authorized stock review."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import sys

from agent_service.client import AgentClient
from agent_service.contracts import ServiceError
from agent_service.catalog_limits import CATALOG_KEYS
from agent_service.registry import DeploymentRegistry
from agent_service.stock_review_contract import MAX_MODEL_CALLS

from .cli import MAX_INPUT_BYTES, _reject_constant, _unique_object, _write_result
from .price_policy import _timestamp, evidence_sha256, validate_cost_quote
from .review import (
    PROFILE, build_job_request, build_review_input, canonical_bytes, digest, resolve_capability,
    validate_artifact, validate_job, validate_manifest,
)

PREFLIGHT = "stock-review-preflight.v1"
EVIDENCE = "stock-review-acceptance-evidence.v1"
LIMITS = "stock-review-gateway-limits.v1"


def _load(path, *, sha256=None):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("Acceptance input exceeds 16 MiB")
    if sha256 is not None and hashlib.sha256(raw).hexdigest() != evidence_sha256(sha256):
        raise ValueError("Published catalog digest mismatch")
    result = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    if type(result) is not dict:
        raise ValueError("Acceptance inputs must be JSON objects")
    return result


def _verify_source(path, expected, label):
    if path is None:
        raise ValueError(f"{label} evidence file is required")
    with Path(path).open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"{label} evidence digest mismatch")


def _published_binding(client, catalog, revision, *, require_ready=True):
    registry = DeploymentRegistry.from_config(**{key: catalog[key] for key in CATALOG_KEYS})
    policy = registry.profiles().policy(PROFILE, revision)
    if policy is None or not policy.enabled or policy.execution_binding is None:
        raise ValueError("Published catalog has no enabled stock review profile")
    pins = policy.execution_binding
    binding = registry.binding(pins.binding_id, pins.binding_revision)
    environment = registry.environment(pins.tool_environment_name, pins.tool_environment_revision)
    if set(environment.tools) != {"read_inputs", "write"}:
        raise ValueError("Stock review tool scope must be read_inputs and write")
    capability = resolve_capability(client.capabilities(), profile_revision=revision,
                                    binding_revision=pins.binding_revision, require_ready=require_ready)
    if capability["execution_binding"] != pins.model_dump(mode="json"):
        raise ValueError("Live Agent pins differ from the published catalog")
    return pins.model_dump(mode="json"), binding.model_policy


def _quote_and_limits(quote, limits, pins, model, *, rate_source, fx_source, now):
    normalized = validate_cost_quote(quote, as_of=now)
    evidence = normalized["pricing_evidence"]
    policy = evidence["policy"]
    if (policy["provider"], policy["model_alias"]) != (model.provider, model.model):
        raise ValueError("Quote model differs from the published binding")
    _verify_source(rate_source, policy["source_sha256"], "Quote")
    if policy["currency"] == "USD":
        _verify_source(fx_source, policy["fx"]["source_sha256"], "FX")
    if (limits.get("schema_version") != LIMITS or limits.get("binding_sha256") != pins["sha256"]
            or limits.get("model_policy_sha256") != pins["model_policy_sha256"]
            or limits.get("enforced") is not True):
        raise ValueError("Gateway evidence must describe the enforced limits of this binding")
    for key in ("max_input_tokens", "max_output_tokens", "max_requests"):
        if type(limits.get(key)) is not int or not 1 <= limits[key] <= evidence[key]:
            raise ValueError("Quote does not cover the enforced gateway limits")
    if evidence["max_requests"] < MAX_MODEL_CALLS:
        raise ValueError("Quote does not cover the workbench request ceiling")
    return normalized


def _business_projection(store, owner, run_id, code):
    run = store.run(owner, run_id)
    snapshot = store.snapshot(owner, run_id)
    context = build_review_input(run, snapshot, code)
    return context, {
        "snapshot_sha256": digest(snapshot), "deterministic_result_sha256": digest(run["result"]),
        "candidate_state_sha256": digest(store.candidates(owner)),
        "event_state_sha256": digest(store.all_events(owner, run_id=run_id)),
    }


def preflight(store, client, catalog, limits, quote, *, owner, run_id, code, profile_revision,
              rate_source, fx_source=None, now=None):
    observed = now or datetime.now(timezone.utc)
    pins, model = _published_binding(client, catalog, profile_revision)
    normalized = _quote_and_limits(quote, limits, pins, model, rate_source=rate_source,
                                   fx_source=fx_source, now=observed)
    if Decimal(normalized["upper_cny"]) > Decimal(str(store.budget(owner)["remaining_cny"])):
        raise ValueError("Owner has insufficient remaining monthly budget")
    context, projection = _business_projection(store, owner, run_id, code)
    return dict(schema_version=PREFLIGHT, checked_at=observed.isoformat(), owner_sha256=digest(owner),
                run_id=run_id, code=code, snapshot_id=context["snapshot_id"],
                catalog_sha256=digest(catalog), execution_binding=pins, limits_sha256=digest(limits),
                pricing_quote_sha256=digest(normalized), upper_cny=normalized["upper_cny"],
                input_sha256=digest(context), business_projection=projection)


def verify(store, client, catalog, prior, *, owner, idempotency_key, now=None):
    observed = now or datetime.now(timezone.utc)
    if prior.get("schema_version") != PREFLIGHT or prior.get("owner_sha256") != digest(owner):
        raise ValueError("Preflight belongs to a different owner or schema")
    if digest(catalog) != prior["catalog_sha256"]:
        raise ValueError("Catalog differs from the measured preflight")
    pins, _ = _published_binding(client, catalog, prior["execution_binding"]["profile_revision"], require_ready=False)
    if pins != prior["execution_binding"]:
        raise ValueError("Deployed binding differs from the preflight")
    context, projection = _business_projection(store, owner, prior["run_id"], prior["code"])
    if projection != prior["business_projection"] or digest(context) != prior["input_sha256"]:
        raise ValueError("Deterministic workbench state or frozen input differs from the preflight")
    record = store.get_review(owner, idempotency_key)
    if (record is None or record.get("execution_binding") != pins or record.get("input") != context
            or record.get("input_sha256") != prior["input_sha256"]):
        raise ValueError("No matching durable stock review intent")
    quote = validate_cost_quote(record["pricing_quote"])
    if digest(quote) != prior["pricing_quote_sha256"] or quote["upper_cny"] != prior["upper_cny"]:
        raise ValueError("Durable quote differs from the preflight")
    journal = store.cost_ledger(owner, record["review_day"][:7])
    reservation = next((item for item in journal["items"] if item["reservation_id"] == record["reservation_id"]), None)
    if (not reservation or reservation["upper_cny"] != quote["upper_cny"]
            or not reservation["evidence"] or reservation["evidence"]["quote_sha256"] != digest(quote)
            or reservation["evidence"]["execution_binding"] != pins):
        raise ValueError("Reservation evidence disagrees with the published binding or quote")
    job = client.get_job(record["job_id"]) if record.get("job_id") else client.lookup_job(record["agent_idempotency_key"])
    job = validate_job(job, record, require_completed=True)
    created_at = job.get("created_at")
    stopped_at = job["stop_proof"]["observed_at"]
    checked_at = _timestamp(prior["checked_at"], "checked_at").timestamp()
    if (type(created_at) not in (int, float) or not math.isfinite(created_at)
            or not checked_at <= created_at <= stopped_at <= observed.timestamp()):
        raise ValueError("Review must start after preflight and show a later stopped attempt")
    validate_cost_quote(quote, as_of=datetime.fromtimestamp(created_at, timezone.utc))
    input_id = record["input_ref"]["input_id"]
    upload = client.input_metadata(input_id)
    request = build_job_request(context, upload, {"profile_revision": pins["profile_revision"]},
                                business_ref=record["business_ref"])
    if request != record["request"] or digest(request) != record["request_sha256"]:
        raise ValueError("Submitted request differs from the frozen run")
    if client.download_input(input_id) != canonical_bytes(context):
        raise ValueError("Agent input bytes differ from the frozen projection")
    manifest = client.artifact_manifest(job["job_id"])
    item = validate_manifest(manifest, job, record)
    output = validate_artifact(client.download_artifact(item["artifact_id"]), manifest, job, record)
    _, final_projection = _business_projection(store, owner, prior["run_id"], prior["code"])
    if projection != final_projection:
        raise ValueError("Deterministic workbench state changed during verification")
    return dict(schema_version=EVIDENCE, checked_at=observed.isoformat(),
                preflight_sha256=digest(prior), job_id=job["job_id"], attempt_id=job["attempt"]["attempt_id"],
                execution_binding_sha256=pins["sha256"], input_sha256=record["input_sha256"],
                reservation_id=record["reservation_id"], manifest_sha256=manifest["sha256"],
                artifact_sha256=item["sha256"], finding_count=len(output["findings"]),
                agent_usage=job.get("usage"),
                stop_proof=job["stop_proof"], business_projection=projection)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--catalog-sha256", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--output", required=True, type=Path)
    modes = parser.add_subparsers(dest="mode", required=True)
    prepare = modes.add_parser("preflight")
    prepare.add_argument("--run-id", required=True)
    prepare.add_argument("--code", required=True)
    prepare.add_argument("--profile-revision", required=True)
    prepare.add_argument("--gateway-limits", required=True, type=Path)
    prepare.add_argument("--pricing-quote", required=True, type=Path)
    prepare.add_argument("--rate-source", required=True, type=Path)
    prepare.add_argument("--fx-source", type=Path)
    finish = modes.add_parser("verify")
    finish.add_argument("--preflight", required=True, type=Path)
    finish.add_argument("--idempotency-key", required=True)
    args = parser.parse_args(argv)
    try:
        from .settings import Settings
        from .storage import Store

        catalog = _load(args.catalog, sha256=args.catalog_sha256)
        url = os.environ.get("STOCK_REVIEW_AGENT_URL", "")
        token = os.environ.get("STOCK_REVIEW_AGENT_TOKEN", "")
        settings = Settings.from_env()
        store = Store(settings.database_url, settings.data_root)
        try:
            with AgentClient(url, token) as client:
                if args.mode == "preflight":
                    report = preflight(store, client, catalog, _load(args.gateway_limits), _load(args.pricing_quote),
                                       owner=args.owner, run_id=args.run_id, code=args.code,
                                       profile_revision=args.profile_revision,
                                       rate_source=args.rate_source, fx_source=args.fx_source)
                else:
                    report = verify(store, client, catalog, _load(args.preflight), owner=args.owner,
                                    idempotency_key=args.idempotency_key)
        finally:
            store.close()
        _write_result(report, args.output)
        return 0
    except (OSError, ValueError, KeyError, TypeError, ServiceError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
