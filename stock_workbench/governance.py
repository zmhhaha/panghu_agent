"""Owner-scoped immutable rule versions, validation evidence and explicit adoption.

Data qualifications are operator records, not proof that a human performed a
review. Only the CLI can record them; a browser cannot self-assert verified data.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, UniqueConstraint, and_, select, update

META = MetaData()
heads = Table("stock_rule_heads", META, Column("owner", String(128), primary_key=True),
              Column("revision", Integer, nullable=False), Column("active_config", JSON),
              Column("adopted_at", String(40)), Column("active_candidate_id", String(64)))
candidates = Table("stock_rule_candidates", META, Column("id", String(64), primary_key=True),
                   Column("owner", String(128)), Column("rule_version", String(100)),
                   Column("config", JSON), Column("config_sha256", String(64)),
                   Column("status", String(20)), Column("created_at", String(40)),
                   Column("adopted_at", String(40)), Column("validation", JSON),
                   UniqueConstraint("owner", "rule_version"))
operations = Table("stock_rule_operations", META, Column("owner", String(128), primary_key=True),
                   Column("key", String(128), primary_key=True), Column("request_sha256", String(64)),
                   Column("response", JSON))
run_rules = Table("stock_run_rules", META, Column("run_id", String(64), primary_key=True),
                  Column("owner", String(128)), Column("config", JSON), Column("config_sha256", String(64)),
                  Column("adoption_revision", Integer))
qualifications = Table("stock_data_qualifications", META, Column("id", String(64), primary_key=True),
                       Column("owner", String(128)), Column("run_id", String(64)),
                       Column("market_sha256", String(64)), Column("document", JSON))


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat()


def _day(value):
    if not isinstance(value, str) or len(value) != 10 or date.fromisoformat(value).isoformat() != value:
        raise ValueError("Expected an ISO date")
    return date.fromisoformat(value)


def _interval(value):
    if not isinstance(value, dict) or set(value) != {"start", "end"}:
        raise ValueError("An interval requires start and end")
    if _day(value["start"]) > _day(value["end"]):
        raise ValueError("Interval start exceeds end")
    return dict(value)


def _revision(value):
    if type(value) is not int or value < 0:
        raise ValueError("A non-negative expected_revision is required")


def _validation_observations(cohorts, config, market, observation_end):
    from .episodes import transition_episode
    from .evaluation import evaluate_signal
    from .screening import screen_snapshot

    episodes, observations = {}, []
    for run, snapshot in cohorts:
        screened = screen_snapshot(snapshot, config)
        for diagnostic in screened["diagnostics"]:
            key = diagnostic["code"], diagnostic["pool"]
            previous = episodes.get(key)
            if previous is None and diagnostic["status"] != "qualified":
                continue
            episode, changes = transition_episode(previous, diagnostic, trade_date=run["trade_date"],
                                                  rule_version=config["rule_version"], run_id=run["id"])
            episodes[key] = episode
            if any(change["type"] == "entered" for change in changes):
                signal = dict(episode, snapshot_id=snapshot["snapshot_id"])
                observations.extend(evaluate_signal(
                    signal, market["calendar"], market["bars"], as_of=observation_end,
                    benchmark_members=screened["base_universe_codes"], bar_revisions=market["bar_revisions"],
                ))
    return observations


class RuleGovernance:
    def _rule_head(self, conn, owner, *, create=False):
        from .screening import get_default_config
        row = conn.execute(select(heads).where(heads.c.owner == owner)).mappings().first()
        if row:
            return dict(row)
        result = dict(owner=owner, revision=0, active_config=get_default_config(), adopted_at=None, active_candidate_id=None)
        if create:
            conn.execute(heads.insert().values(**result))
        return result

    def current_rules(self, owner, conn=None):
        if conn is not None:
            return self._rule_head(conn, owner)
        with self.engine.connect() as connection:
            return self._rule_head(connection, owner)

    def rules_view(self, owner, conn=None):
        from .rules import config_sha256
        if conn is None:
            with self.transaction(owner) as connection:
                return self.rules_view(owner, connection)
        head = self._rule_head(conn, owner)
        versions = [dict(row) for row in conn.execute(select(candidates).where(
            candidates.c.owner == owner).order_by(candidates.c.created_at.desc())).mappings()]
        for row in versions:
            row.pop("owner", None)
        return {"current":head["active_config"], "config_sha256":config_sha256(head["active_config"]),
                "revision":head["revision"], "active_candidate_id":head["active_candidate_id"],
                "adopted_at":head["adopted_at"], "versions":versions,
                "validation_status":"unvalidated-hypothesis", "adoption_available":True}

    @staticmethod
    def _op(conn, owner, key, request):
        from .storage import Conflict
        if not isinstance(key, str) or not 1 <= len(key) <= 128 or any(not 33 <= ord(c) <= 126 for c in key):
            raise ValueError("A printable Idempotency-Key is required")
        old = conn.execute(select(operations).where(and_(operations.c.owner == owner, operations.c.key == key))).mappings().first()
        if old and old["request_sha256"] != _hash(request):
            raise Conflict("Idempotency key refers to a different rule operation")
        return old["response"] if old else None

    @staticmethod
    def _save_op(conn, owner, key, request, response):
        conn.execute(operations.insert().values(owner=owner,key=key,request_sha256=_hash(request),response=response))

    @staticmethod
    def _check_revision(head, expected):
        from .storage import Conflict
        _revision(expected)
        if head["revision"] != expected:
            raise Conflict("Rule workspace changed; refresh before continuing")

    @staticmethod
    def _candidate(conn, owner, candidate_id):
        row = conn.execute(select(candidates).where(and_(candidates.c.id == candidate_id,candidates.c.owner == owner))).mappings().first()
        if not row:
            raise KeyError("candidate")
        return dict(row)

    def create_rule_candidate(self, owner, config, *, expected_revision, idempotency_key):
        from .rules import validate_rule_config, config_sha256
        from .screening import RULE_VERSION
        from .storage import Conflict
        config = validate_rule_config(config)
        request = dict(operation="create-rule",config=config,expected_revision=expected_revision)
        with self.transaction(owner) as conn:
            replay = self._op(conn,owner,idempotency_key,request)
            if replay:
                return replay
            head = self._rule_head(conn,owner,create=True)
            self._check_revision(head,expected_revision)
            if config["rule_version"] == RULE_VERSION or conn.execute(select(candidates.c.id).where(and_(candidates.c.owner==owner,candidates.c.rule_version==config["rule_version"]))).scalar():
                raise Conflict("Rule version already exists and is immutable")
            candidate = dict(id=uuid4().hex,owner=owner,rule_version=config["rule_version"],config=config,
                             config_sha256=config_sha256(config),status="draft",created_at=_now(),adopted_at=None,validation=None)
            conn.execute(candidates.insert().values(**candidate))
            revision = head["revision"]+1
            conn.execute(update(heads).where(heads.c.owner==owner).values(revision=revision))
            candidate.pop("owner")
            response = dict(candidate=candidate,revision=revision)
            self._save_op(conn,owner,idempotency_key,request,response)
            return response

    def record_data_qualification(self, owner, run_id, manifest, evidence_root):
        """CLI/operator-only integrity check and recorded manual-source observation."""
        required = {"schema_version","snapshot_sha256","market_sha256","dataset_start","dataset_end","checked_at","checked_by","method","evidence"}
        if not isinstance(manifest,dict) or set(manifest)!=required or manifest["schema_version"]!="stock-data-qualification.v1" or manifest["method"]!="manual-source-review":
            raise ValueError("Invalid operator qualification manifest")
        if not isinstance(manifest["checked_by"],str) or not 1<=len(manifest["checked_by"])<=200:
            raise ValueError("Qualification requires a named operator")
        if not isinstance(manifest["checked_at"], str):
            raise ValueError("Qualification time must be an ISO timestamp")
        checked = datetime.fromisoformat(manifest["checked_at"].replace("Z","+00:00"))
        if checked.tzinfo is None or checked>datetime.now(timezone.utc):
            raise ValueError("Qualification time must be aware and not in the future")
        if _day(manifest["dataset_start"])>_day(manifest["dataset_end"]):
            raise ValueError("Invalid qualification coverage")
        if self.run(owner, run_id)["status"] != "succeeded":
            raise ValueError("Qualification requires a completed owned snapshot run")
        snapshot = self.snapshot(owner,run_id)
        if not manifest["dataset_start"] <= snapshot["trade_date"] <= manifest["dataset_end"]:
            raise ValueError("Qualification coverage does not include the snapshot")
        if manifest["snapshot_sha256"] != _hash(snapshot):
            raise ValueError("Qualification does not bind the current immutable inputs")
        root = Path(evidence_root).resolve()
        evidence = manifest["evidence"]
        if not isinstance(evidence,list) or not 3<=len(evidence)<=128:
            raise ValueError("Qualification requires bounded original-source evidence")
        roles, seen = set(), set()
        total = 0
        required_roles = {"historical-eligibility", "financial-original-versions", "corporate-actions-total-return"}
        for entry in evidence:
            if not isinstance(entry,dict) or set(entry)!={"path","sha256","role"}:
                raise ValueError("Invalid qualification evidence entry")
            relative=entry["path"]
            if not isinstance(entry["role"], str) or entry["role"] not in required_roles:
                raise ValueError("Unknown qualification evidence role")
            if not isinstance(relative,str) or not relative or "\\" in relative or Path(relative).is_absolute() or ".." in Path(relative).parts or relative in seen:
                raise ValueError("Invalid or duplicate evidence path")
            path=(root/relative).resolve()
            if path in seen or not path.is_relative_to(root) or not path.is_file():
                raise ValueError("Evidence must be a distinct file inside the evidence root")
            seen.add(path)
            if not 0 < path.stat().st_size <= 20*1024*1024:
                raise ValueError("Evidence must be a bounded file inside the evidence root")
            total+=path.stat().st_size
            if total>100*1024*1024:
                raise ValueError("Qualification evidence exceeds 100 MiB")
            if hashlib.sha256(path.read_bytes()).hexdigest()!=entry["sha256"]:
                raise ValueError("Qualification evidence digest mismatch")
            roles.add(entry["role"])
        if roles != required_roles:
            raise ValueError("All three source-qualification roles are required")
        document=dict(manifest,kind="operator-attestation",source_authenticity_proven=False,recorded_at=_now())
        identity=_hash(dict(owner=owner,run_id=run_id,manifest=manifest))
        with self.transaction(owner) as conn:
            if manifest["market_sha256"] != self._market_digest(conn, owner):
                raise ValueError("Qualification does not bind the current immutable inputs")
            existing = conn.execute(select(qualifications.c.document).where(
                qualifications.c.id == identity, qualifications.c.owner == owner)).scalar()
            if existing:
                return dict(id=identity, **existing)
            conn.execute(qualifications.insert().values(id=identity, owner=owner, run_id=run_id,
                         market_sha256=manifest["market_sha256"], document=document))
        return dict(id=identity,**document)

    def _validation_runs(self, owner, first_id, last_id):
        from .storage import runs

        first = self.run(owner, first_id)
        last = self.run(owner, last_id) if last_id else None
        if first["status"] != "succeeded" or (last and last["status"] != "succeeded"):
            raise ValueError("Validation requires completed owned snapshot runs")
        if last is None:
            return [first]
        if last["trade_date"] <= first["trade_date"]:
            raise ValueError("The final snapshot must follow the first snapshot")
        # Endpoints are selected explicitly. Use the last published run on
        # every intervening date and record its identity in the report.
        query = select(runs.c.id, runs.c.trade_date).where(
            runs.c.owner == owner, runs.c.status == "succeeded",
            runs.c.trade_date > first["trade_date"], runs.c.trade_date < last["trade_date"],
        ).order_by(runs.c.trade_date, runs.c.finished_at.desc(), runs.c.id.desc())
        by_day = {}
        with self.engine.connect() as conn:
            for row in conn.execute(query).mappings():
                by_day.setdefault(row["trade_date"], dict(row))
        return [first, *by_day.values(), last]

    def validate_rule_candidate(self, owner, candidate_id, *, expected_revision, snapshot_run_id,
                                selection_interval, validation_interval, idempotency_key,
                                snapshot_run_end_id=None):
        selection_interval,validation_interval=_interval(selection_interval),_interval(validation_interval)
        if not isinstance(snapshot_run_id, str) or not 1 <= len(snapshot_run_id) <= 64:
            raise ValueError("A snapshot run ID is required")
        if snapshot_run_end_id is not None and (
                not isinstance(snapshot_run_end_id, str) or not 1 <= len(snapshot_run_end_id) <= 64):
            raise ValueError("Invalid final snapshot run ID")
        if selection_interval["end"]>=validation_interval["start"]:
            raise ValueError("Selection and independent validation intervals must not overlap")
        if _day(validation_interval["end"])>datetime.now(ZoneInfo("Asia/Shanghai")).date():
            raise ValueError("Validation interval cannot end in the future")
        request=dict(operation="validate-rule",candidate_id=candidate_id,expected_revision=expected_revision,
                     snapshot_run_id=snapshot_run_id,selection_interval=selection_interval,validation_interval=validation_interval)
        if snapshot_run_end_id is not None:
            request["snapshot_run_end_id"] = snapshot_run_end_id
        with self.transaction(owner) as conn:
            replay=self._op(conn,owner,idempotency_key,request)
            if replay:
                return replay
            head=self._rule_head(conn,owner,create=True)
            self._check_revision(head,expected_revision)
            candidate=self._candidate(conn,owner,candidate_id)
            if candidate["status"]=="adopted":
                from .storage import Conflict
                raise Conflict("An adopted version is immutable")
        selected_runs = self._validation_runs(owner, snapshot_run_id, snapshot_run_end_id)
        first_date, last_date = selected_runs[0]["trade_date"], selected_runs[-1]["trade_date"]
        if not validation_interval["start"] <= first_date <= last_date <= validation_interval["end"]:
            raise ValueError("Validation snapshots must be inside the held-out interval")
        market = self.evaluation_inputs(owner)
        market_digest = _hash(market)
        calendar_dates = [day for day in market["calendar"] if first_date <= day <= last_date]
        run_dates = [run["trade_date"] for run in selected_runs]
        missing_dates = sorted(set(calendar_dates) - set(run_dates))
        reasons = []
        if not calendar_dates or set(run_dates) - set(calendar_dates):
            reasons.append("validation_calendar_incomplete")
        if missing_dates:
            reasons.append("validation_snapshots_missing")
        run_ids = [run["id"] for run in selected_runs]
        if len(run_ids) > 200:
            raise ValueError("Select at most 200 trading-date snapshots for one validation")
        cohorts = [(run, self.snapshot(owner, run["id"])) for run in selected_runs]
        snapshot_digests = {run["id"]: _hash(snapshot) for run, snapshot in cohorts}
        with self.engine.connect() as conn:
            qualified = conn.execute(select(qualifications).where(
                qualifications.c.owner == owner, qualifications.c.run_id.in_(run_ids),
                qualifications.c.market_sha256 == market_digest,
            ).order_by(qualifications.c.id)).mappings()
            qualification_ids = {q["run_id"]: q["id"] for q in qualified
                                 if q["document"]["dataset_start"] <= selection_interval["start"]
                                 and q["document"]["dataset_end"] >= validation_interval["end"]
                                 and q["document"]["snapshot_sha256"] == snapshot_digests[q["run_id"]]}
        if len(qualification_ids) != len(run_ids):
            reasons.append("source_qualification_missing")
        from .evaluation import summarize_evaluations, HORIZONS

        observations = [] if calendar_dates != run_dates else _validation_observations(
            cohorts, candidate["config"], market, validation_interval["end"] + "T23:59:59+08:00")
        for pool,horizons in HORIZONS.items():
            for horizon in horizons:
                rows=[r for r in observations if r["pool"]==pool and r["horizon"]==horizon]
                # Later cohorts can still be maturing. A known future maturity
                # date differs from an unknown calendar or a failed observation.
                ready = [r for r in rows if not (snapshot_run_end_id and r["status"] == "unmatured"
                                                and r["end_date"] is not None)]
                if not ready or not all(r["status"]=="evaluated" and r["benchmark"]["status"]=="complete" for r in ready):
                    reasons.append(f"{pool}_{horizon}_complete_observations_missing")
        report=dict(schema_version="stock-rule-validation.v2", id=uuid4().hex,
                    validationPassed=not reasons,expected_revision=expected_revision+1,
                    candidate_id=candidate_id,config_sha256=candidate["config_sha256"],snapshot_run_id=snapshot_run_id,
                    snapshot_sha256=snapshot_digests[snapshot_run_id],market_sha256=market_digest,selection_interval=selection_interval,
                    validation_interval=validation_interval,qualification_id=qualification_ids.get(snapshot_run_id),
                    source_verification_kind="operator-attestation" if len(qualification_ids)==len(run_ids) else "unqualified",
                    source_authenticity_proven=False,performance_proven=False,created_at=_now(),
                    reasons=sorted(set(reasons)),summary=summarize_evaluations(observations),
                    cohort_trade_date=first_date,
                    validation_scope="episode-replay-with-fixed-horizons" if snapshot_run_end_id
                    else "one-cohort-declared-split-and-fixed-horizon-consistency",
                    note="区间互斥和统计完整性检查不证明盈利，也不能证明外部调参从未看过验证区间。")
        if snapshot_run_end_id:
            report.update(snapshot_run_end_id=snapshot_run_end_id, missing_snapshot_dates=missing_dates,
                          sampled_dates=run_dates, snapshots=[
                              {"run_id": run["id"], "trade_date": run["trade_date"],
                               "snapshot_sha256": snapshot_digests[run["id"]],
                               "qualification_id": qualification_ids.get(run["id"])}
                              for run in selected_runs])
        with self.transaction(owner) as conn:
            replay = self._op(conn, owner, idempotency_key, request)
            if replay:
                return replay
            self._check_revision(self._rule_head(conn,owner),expected_revision)
            if self._market_digest(conn,owner)!=market_digest:
                from .storage import Conflict
                raise Conflict("Market evidence changed during validation")
            conn.execute(update(candidates).where(and_(candidates.c.id==candidate_id,candidates.c.owner==owner)).values(validation=report,status="validated" if report["validationPassed"] else "draft"))
            conn.execute(update(heads).where(heads.c.owner==owner).values(revision=expected_revision+1))
            saved=self._candidate(conn,owner,candidate_id);saved.pop("owner")
            response=dict(candidate=saved,validation=report,revision=expected_revision+1)
            self._save_op(conn,owner,idempotency_key,request,response)
            return response

    def _market_digest(self, conn, owner):
        return _hash(self.evaluation_inputs(owner, conn))

    def adopt_rule_candidate(self, owner, candidate_id, *, expected_revision, validation_id, idempotency_key):
        from .storage import Conflict
        request=dict(operation="adopt-rule",candidate_id=candidate_id,expected_revision=expected_revision,validation_id=validation_id)
        with self.transaction(owner) as conn:
            replay=self._op(conn,owner,idempotency_key,request)
            if replay:
                return replay
            head=self._rule_head(conn,owner,create=True);self._check_revision(head,expected_revision)
            candidate=self._candidate(conn,owner,candidate_id);report=candidate["validation"]
            if candidate["status"]!="validated" or not report or report["id"]!=validation_id or report["validationPassed"] is not True or report["expected_revision"]!=expected_revision:
                raise Conflict("A current successful independent validation is required")
            if report["market_sha256"]!=self._market_digest(conn,owner):
                raise Conflict("Validation inputs changed; validate the candidate again")
            when=_now()
            conn.execute(update(heads).where(heads.c.owner==owner).values(revision=expected_revision+1,active_config=candidate["config"],adopted_at=when,active_candidate_id=candidate_id))
            conn.execute(update(candidates).where(and_(candidates.c.id==candidate_id,candidates.c.owner==owner)).values(status="adopted",adopted_at=when))
            result = self.rules_view(owner, conn)
            self._save_op(conn, owner, idempotency_key, request, result)
            return result
