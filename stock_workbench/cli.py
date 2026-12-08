"""Commands for data evidence, deterministic screening and the web service."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

MAX_INPUT_BYTES = 16 * 1024 * 1024


def _reject_constant(value: str):
    raise ValueError(f"Non-finite JSON number is forbidden: {value}")


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON field: {key}")
        obj[key] = value
    return obj


def load_snapshot(path: Path) -> tuple[dict, str]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("Snapshot exceeds 16 MiB input limit")
    payload = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant,
                         object_pairs_hook=_unique_object)
    from .contracts import validate_snapshot
    return validate_snapshot(payload), hashlib.sha256(raw).hexdigest()


def _write_result(result: dict, output: Path | None, *, compact: bool = False) -> None:
    text = json.dumps(result, ensure_ascii=False, indent=None if compact else 2,
                      separators=(",", ":") if compact else None, allow_nan=False) + "\n"
    if output is None:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        sys.stdout.write(text)
        return
    # Refuse destructive overwrite of source data or an earlier result.
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A-share research workbench")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("validate-snapshot", "screen"):
        child = sub.add_parser(command)
        child.add_argument("snapshot", type=Path)
        child.add_argument("--output", type=Path)
    build = sub.add_parser("build-features", help="Build features from dated raw observations")
    build.add_argument("bundle", type=Path)
    build.add_argument("--snapshot-id", required=True)
    build.add_argument("--as-of", required=True)
    build.add_argument("--trade-date", required=True)
    build.add_argument("--output", type=Path)
    total_return = sub.add_parser("build-total-return", help="Reconstruct prices from raw bars and corporate actions")
    total_return.add_argument("bundle", type=Path)
    total_return.add_argument("--as-of", required=True)
    total_return.add_argument("--output", type=Path)
    collect = sub.add_parser("collect", help="Bounded free-source availability probe; never publishes candidates")
    collect.add_argument("--codes", nargs="+")
    collect.add_argument("--start")
    collect.add_argument("--end")
    collect.add_argument("--replay-evidence", type=Path, help="Replay a saved collection offline")
    collect.add_argument("--evidence-dir", type=Path)
    collect.add_argument("--output", type=Path)
    observe = sub.add_parser("observe-source", help="Archive the current trading day's incomplete source report")
    observe.add_argument("owner")
    observe.add_argument("report", type=Path)
    observe.add_argument("--trade-date", required=True)
    sub.add_parser("init-db", help="Explicitly create the business schema")
    evidence = sub.add_parser("qualification-inputs", help="Print immutable evidence digests for an owned run")
    evidence.add_argument("owner")
    evidence.add_argument("run_id")
    qualify = sub.add_parser("qualify-data", help="Record a local operator's manual source review")
    qualify.add_argument("owner")
    qualify.add_argument("run_id")
    qualify.add_argument("manifest", type=Path)
    qualify.add_argument("evidence_root", type=Path)
    expense = sub.add_parser("record-data-expense", help="Record an actual data charge from local receipts")
    expense.add_argument("owner")
    expense.add_argument("manifest", type=Path)
    expense.add_argument("receipt", type=Path)
    expense.add_argument("--fx-receipt", type=Path)
    ledger = sub.add_parser("cost-ledger", help="Print an owner's monthly cost evidence")
    ledger.add_argument("owner")
    ledger.add_argument("--month", help="Shanghai calendar month in YYYY-MM")
    serve = sub.add_parser("serve", help="Serve the persistent workbench")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8788)
    serve.add_argument("--init", action="store_true")
    sub.add_parser("rules", help="Print the fixed, unvalidated v1 configuration")
    args = parser.parse_args(argv)
    try:
        if args.command == "rules":
            from .screening import get_default_config
            _write_result(get_default_config(), None)
            return 0
        if args.command in {"build-features", "build-total-return"}:
            with args.bundle.open("rb") as stream:
                raw = stream.read(MAX_INPUT_BYTES + 1)
            if len(raw) > MAX_INPUT_BYTES:
                raise ValueError("Raw bundle exceeds 16 MiB")
            bundle = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant, object_pairs_hook=_unique_object)
            if "bundle" in bundle:
                bundle = bundle["bundle"]
            if args.command == "build-total-return":
                from .total_return import reconstruct_total_return
                result = reconstruct_total_return(bundle["calendar"], bundle["bars"], bundle["actions"],
                                                  as_of=args.as_of, coverage=bundle["coverage"],
                                                  max_output_bytes=MAX_INPUT_BYTES)
                _write_result(result, args.output, compact=True)
                return 0
            from .features import build_feature_snapshot
            result=build_feature_snapshot(bundle,snapshot_id=args.snapshot_id,as_of=args.as_of,trade_date=args.trade_date)
            _write_result(result,args.output)
            return 0
        if args.command == "collect":
            from .providers import collect as collect_sources, replay_collection
            if args.replay_evidence is not None:
                result = replay_collection(args.replay_evidence, codes=args.codes, start=args.start, end=args.end,
                                           evidence_dir=args.evidence_dir)
            else:
                if args.start is None or args.end is None:
                    raise ValueError("live collection requires --start and --end")
                result = collect_sources(codes=args.codes or ["600519.SH"], start=args.start, end=args.end,
                                         evidence_dir=args.evidence_dir)
            _write_result(result, args.output)
            return 0
        if args.command in {"qualification-inputs", "qualify-data"}:
            from .scheduler import load_json
            from .settings import Settings
            from .storage import Store, canonical, sha
            settings = Settings.from_env()
            store = Store(settings.database_url, settings.data_root)
            try:
                if args.command == "qualification-inputs":
                    run = store.run(args.owner, args.run_id)
                    if run["status"] != "succeeded":
                        raise ValueError("Qualification requires a completed owned snapshot run")
                    result = {"snapshot_sha256": sha(canonical(store.snapshot(args.owner, args.run_id))),
                              "market_sha256": sha(canonical(store.evaluation_inputs(args.owner)))}
                else:
                    result = store.record_data_qualification(
                        args.owner, args.run_id, load_json(args.manifest), args.evidence_root)
            finally:
                store.close()
            _write_result(result, None)
            return 0
        if args.command in {"record-data-expense", "cost-ledger", "observe-source"}:
            from .scheduler import load_json
            from .settings import Settings
            from .storage import Store

            settings = Settings.from_env()
            store = Store(settings.database_url, settings.data_root)
            try:
                if args.command == "cost-ledger":
                    result = store.cost_ledger(args.owner, args.month)
                elif args.command == "observe-source":
                    result = store.archive_source_observation(args.owner, args.trade_date, load_json(args.report))
                else:
                    result = store.record_data_expense(args.owner, load_json(args.manifest),
                                                       args.receipt, fx_receipt=args.fx_receipt)
            finally:
                store.close()
            _write_result(result, None)
            return 0
        if args.command in {"serve","init-db"}:
            from .settings import Settings
            from .storage import Store
            settings=Settings.from_env()
            if args.command=="serve" and settings.auth_mode=="local" and args.host not in {"127.0.0.1","localhost","::1"}:
                raise ValueError("Local mode must bind to loopback")
            store=Store(settings.database_url,settings.data_root)
            if args.command=="init-db" or args.init:
                store.migrate()
            if args.command=="init-db":
                store.close()
                _write_result({"schema_initialized":True},None)
                return 0
            from .api import create_app
            import uvicorn
            uvicorn.run(create_app(settings,store),host=args.host,port=args.port,proxy_headers=False,workers=1)
            return 0
        snapshot, digest = load_snapshot(args.snapshot)
        if args.command == "validate-snapshot":
            result = {
                "valid": True, "snapshot_id": snapshot["snapshot_id"],
                "stock_count": len(snapshot["stocks"]), "input_sha256": digest,
                "validation_scope": "structure-and-declared-timestamps-only",
                "raw_source_verified": False,
            }
        else:
            from .screening import screen_snapshot
            result = screen_snapshot(snapshot)
            result.update({
                "input_sha256": digest, "rule_status": "unvalidated-research-hypothesis",
                "input_kind": "caller-supplied-aggregated-features",
                "raw_source_verified": False, "agent_review_performed": False,
            })
        _write_result(result, args.output)
        return 0
    except (OSError, ValueError, TypeError, OverflowError, KeyError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)},
                         ensure_ascii=True), file=sys.stderr)
        return 2
