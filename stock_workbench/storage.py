"""Durable business state and immutable analytical snapshots.

PostgreSQL is the deployment backend. SQLite is supported for an explicit
single-process local workspace and tests; it is not a concurrency substitute.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
from uuid import uuid4

from sqlalchemy import (JSON, Column, Integer, MetaData, Numeric, String, Table,
                        Text, UniqueConstraint, and_, create_engine, func, select, update)

from .contracts import _CODE
from .governance import META as RULE_META, RuleGovernance, run_rules
from .rules import RULE_VERSION, config_sha256, get_default_config

META = MetaData()
accounts = Table("stock_accounts", META, Column("owner", String(128), primary_key=True))
snapshots = Table("stock_snapshots", META, Column("id", String(64), primary_key=True),
                  Column("owner", String(128), nullable=False), Column("external_id", String(256)),
                  Column("digest", String(64), nullable=False), Column("created_at", String(40)),
                  UniqueConstraint("owner", "external_id"))
runs = Table("stock_runs", META, Column("id", String(64), primary_key=True),
             Column("owner", String(128), nullable=False), Column("snapshot_id", String(64)),
             Column("idempotency_key", String(128)), Column("request_hash", String(64)),
             Column("trade_date", String(10)), Column("as_of", String(40)),
             Column("status", String(32)), Column("created_at", String(40)),
             Column("finished_at", String(40)), Column("error_code", String(80)),
             Column("result", JSON), UniqueConstraint("owner", "idempotency_key"),
             UniqueConstraint("owner", "snapshot_id"))
requests = Table("stock_requests", META, Column("owner", String(128), primary_key=True),
                 Column("key", String(128), primary_key=True), Column("request_hash", String(64)),
                 Column("run_id", String(64)))
episodes = Table("stock_episodes", META, Column("id", String(64), primary_key=True),
                 Column("owner", String(128), nullable=False), Column("code", String(12)),
                 Column("pool", String(1)), Column("document", JSON))
day_baselines = Table("stock_day_baselines", META,
                      Column("owner", String(128), primary_key=True),
                      Column("trade_date", String(10), primary_key=True), Column("documents", JSON))
events = Table("stock_events", META, Column("seq", Integer, primary_key=True, autoincrement=True),
               Column("owner", String(128), nullable=False), Column("run_id", String(64)),
               Column("document", JSON))
calendars = Table("stock_calendars", META, Column("owner", String(128), primary_key=True),
                  Column("dates", JSON))
bars = Table("stock_bars", META, Column("owner", String(128), primary_key=True),
             Column("code", String(12), primary_key=True), Column("date", String(10), primary_key=True),
             Column("document", JSON))
bar_versions = Table("stock_bar_versions",META,Column("owner",String(128),primary_key=True),
                     Column("digest",String(64),primary_key=True),Column("code",String(12)),
                     Column("date",String(10)),Column("created_at",String(40)),Column("document",JSON))
reservations = Table("stock_reservations", META, Column("id", String(128), primary_key=True),
                     Column("owner", String(128)), Column("month", String(7)),
                     Column("upper_cny", Numeric(18, 6)), Column("actual_cny", Numeric(18, 6)),
                     Column("status", String(32)), Column("category", String(24)))
cost_evidence = Table("stock_cost_evidence", META, Column("reservation_id", String(128), primary_key=True),
                      Column("document", JSON, nullable=False))
reviews = Table("stock_reviews", META, Column("id", String(64), primary_key=True),
                Column("owner", String(128)), Column("run_id", String(64)),
                Column("code", String(12)), Column("document", JSON))
research_notes = Table(
    "stock_research_notes", META,
    Column("owner", String(128), primary_key=True),
    Column("code", String(12), primary_key=True),
    Column("text", Text, nullable=False),
    Column("updated_at", String(40), nullable=False),
    Column("version", Integer, nullable=False),
)
schedules = Table("stock_scheduled_runs",META,Column("owner",String(128),primary_key=True),
                  Column("trade_date",String(10),primary_key=True),Column("document",JSON))
source_observations = Table("stock_source_observations", META,
                            Column("owner", String(128), primary_key=True),
                            Column("id", String(64), primary_key=True),
                            Column("observed_at", String(40), nullable=False),
                            Column("document", JSON, nullable=False))
evaluation_batches = Table("stock_evaluation_batches",META,Column("id",String(64),primary_key=True),
                           Column("owner",String(128)),Column("created_at",String(40)),Column("document",JSON))


class Conflict(ValueError):
    pass


class ReviewAdmissionPaused(Conflict):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha(value: str):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def money(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("A known non-negative CNY amount is required")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Invalid CNY amount") from None
    if not result.is_finite() or result < 0 or result > Decimal("1000000"):
        raise ValueError("Invalid CNY amount")
    quantized=result.quantize(Decimal("0.000001"))
    if quantized!=result:
        raise ValueError("CNY amounts support at most six decimal places")
    return quantized


class Store(RuleGovernance):
    def __init__(self, database_url: str, data_root: str | Path):
        self.root = Path(data_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        kw = {"connect_args": {"check_same_thread": False, "timeout": 30}} if database_url.startswith("sqlite") else {}
        self.engine = create_engine(database_url, **kw)

    def migrate(self):
        META.create_all(self.engine)
        RULE_META.create_all(self.engine)

    @contextmanager
    def transaction(self, owner):
        with self._lock, self.engine.connect() as conn:
            try:
                if self.engine.dialect.name == "sqlite":
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                else:
                    conn.begin()
                    lock_id = int(sha(owner)[:15], 16)
                    conn.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (lock_id,))
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def close(self):
        self.engine.dispose()

    def _snapshot_dir(self, owner, digest):
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("Invalid snapshot digest")
        # Bind owner+content into one digest to stay within Windows path limits.
        # Existing development snapshots keep their earlier nested layout.
        legacy=self.root / "snapshots" / sha(owner) / digest
        if legacy.exists():
            return legacy
        return self.root / "snapshots" / sha(owner+"\0"+digest)

    def _publish_files(self, owner, payload, digest):
        import pyarrow as pa
        import pyarrow.parquet as pq

        destination = self._snapshot_dir(owner, digest)
        if destination.exists():
            stored = (destination / "snapshot.json").read_text(encoding="utf-8")
            if sha(stored) != digest:
                raise Conflict("Snapshot integrity check failed")
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging = destination.parent / (".staging-" + uuid4().hex)
        staging.mkdir()
        try:
            raw = canonical(payload)
            with (staging / "snapshot.json").open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            table = pa.table({"code": pa.array([r["code"] for r in payload["stocks"]], type=pa.string()),
                              "payload": pa.array([canonical(r) for r in payload["stocks"]], type=pa.string())})
            pq.write_table(table, staging / "features.parquet", compression="zstd")
            if pq.read_metadata(staging / "features.parquet").num_rows != len(payload["stocks"]):
                raise ValueError("Parquet row count mismatch")
            staging.rename(destination)
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def enqueue(self, owner, payload, idempotency_key):
        from .contracts import validate_snapshot
        payload = validate_snapshot(payload)
        if datetime.fromisoformat(payload["as_of"].replace("Z","+00:00"))>datetime.now(timezone.utc):
            raise ValueError("A future cutoff cannot be published as observed data")
        raw = canonical(payload)
        digest = sha(raw)
        # The request identifies the submitted snapshot. Replaying it after
        # adoption still returns the original run and its frozen rule.
        request_hash = sha(raw + RULE_VERSION)
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128:
            raise ValueError("Idempotency-Key is required (1-128 characters)")
        if len(payload["snapshot_id"]) > 256:
            raise ValueError("snapshot_id exceeds 256 characters")
        with self.transaction(owner) as conn:
            known = conn.execute(select(requests).where(and_(requests.c.owner == owner,requests.c.key == idempotency_key))).mappings().first()
            if known:
                if known["request_hash"] != request_hash:
                    raise Conflict("Idempotency key was already used with different input")
                saved = conn.execute(select(runs).where(and_(runs.c.owner==owner,runs.c.id==known["run_id"]))).mappings().one()
                return self._run_public(saved, self._run_binding(conn, owner, saved["id"]))
            previous = conn.execute(select(runs).where(and_(runs.c.owner == owner, runs.c.idempotency_key == idempotency_key))).mappings().first()
            if previous:
                if previous["request_hash"] != request_hash:
                    raise Conflict("Idempotency key was already used with different input")
                return self._run_public(previous, self._run_binding(conn, owner, previous["id"]))
            existing = conn.execute(select(snapshots).where(and_(snapshots.c.owner == owner, snapshots.c.external_id == payload["snapshot_id"]))).mappings().first()
            if existing and existing["digest"] != digest:
                raise Conflict("snapshot_id already refers to different immutable content")
            latest = conn.execute(select(runs.c.trade_date,runs.c.as_of).where(and_(runs.c.owner == owner, runs.c.status == "succeeded")).order_by(runs.c.trade_date.desc(),runs.c.as_of.desc())).mappings().first()
            if latest and payload["trade_date"] < latest["trade_date"]:
                raise Conflict("Older snapshots cannot advance the current candidate pool")
            if latest and payload["trade_date"] == latest["trade_date"] and datetime.fromisoformat(payload["as_of"].replace("Z","+00:00")) < datetime.fromisoformat(latest["as_of"].replace("Z","+00:00")):
                raise Conflict("Older cutoff cannot replace a newer same-day observation")
            if existing:
                old = conn.execute(select(runs).where(and_(runs.c.owner == owner, runs.c.snapshot_id == existing["id"]))).mappings().first()
                if old:
                    conn.execute(requests.insert().values(owner=owner,key=idempotency_key,request_hash=request_hash,run_id=old["id"]))
                    return self._run_public(old, self._run_binding(conn, owner, old["id"]))
            head = self.current_rules(owner, conn)
            binding = dict(config=head["active_config"], config_sha256=config_sha256(head["active_config"]),
                           adoption_revision=head["revision"])
            self._publish_files(owner, payload, digest)
            sid, rid = uuid4().hex, uuid4().hex
            conn.execute(snapshots.insert().values(id=sid, owner=owner, external_id=payload["snapshot_id"], digest=digest, created_at=utcnow()))
            record = dict(id=rid, owner=owner, snapshot_id=sid, idempotency_key=idempotency_key,
                          request_hash=request_hash, trade_date=payload["trade_date"], as_of=payload["as_of"],
                          status="queued", created_at=utcnow(), result=None)
            conn.execute(runs.insert().values(**record))
            conn.execute(run_rules.insert().values(run_id=rid, owner=owner, **binding))
            conn.execute(requests.insert().values(owner=owner,key=idempotency_key,request_hash=request_hash,run_id=rid))
            return self._run_public(dict(record, external_id=payload["snapshot_id"]), binding)

    @staticmethod
    def _run_binding(conn, owner, run_id):
        binding = conn.execute(select(run_rules).where(
            run_rules.c.run_id == run_id, run_rules.c.owner == owner)).mappings().first()
        if binding is not None:
            return binding
        # Runs predating rule management always used the built-in v1 config.
        config = get_default_config()
        return dict(config=config, config_sha256=config_sha256(config), adoption_revision=0)

    @staticmethod
    def _run_public(row, binding=None):
        value={k: row.get(k) for k in ("id", "status", "trade_date", "as_of", "created_at", "finished_at", "error_code", "result")}
        result=row.get("result") or {}
        config = (binding or {}).get("config") or row.get("frozen_config") or get_default_config()
        value.update(snapshot_id=row.get("external_id") or result.get("snapshot_id"),
                     rule_version=config["rule_version"],
                     config_sha256=(binding or {}).get("config_sha256") or row.get("frozen_config_sha256") or config_sha256(config),
                     source_ids=result.get("source_ids",[]))
        return value

    def run(self, owner, run_id):
        with self.engine.connect() as conn:
            row = conn.execute(select(runs).where(and_(runs.c.id == run_id, runs.c.owner == owner))).mappings().first()
            if not row:
                raise KeyError("run")
            return self._run_public(row, self._run_binding(conn, owner, run_id))

    def lookup_request(self,owner,key):
        with self.engine.connect() as conn:
            row=conn.execute(select(runs).join(requests,requests.c.run_id==runs.c.id).where(and_(runs.c.owner==owner,requests.c.owner==owner,requests.c.key==key))).mappings().first()
            return self._run_public(row, self._run_binding(conn, owner, row["id"])) if row else None

    def list_runs(self, owner):
        with self.engine.connect() as conn:
            columns=[c for c in runs.c if c.name!="result"]
            rows = conn.execute(select(*columns, snapshots.c.external_id,
                run_rules.c.config.label("frozen_config"),
                run_rules.c.config_sha256.label("frozen_config_sha256"))
                .join(snapshots, snapshots.c.id == runs.c.snapshot_id)
                .outerjoin(run_rules, (run_rules.c.run_id == runs.c.id) & (run_rules.c.owner == runs.c.owner))
                .where(runs.c.owner == owner).order_by(runs.c.created_at.desc()).limit(200)).mappings()
            return [self._run_public(r) for r in rows]

    def latest_successful(self, owner):
        with self.engine.connect() as conn:
            row=conn.execute(select(runs).where(and_(runs.c.owner==owner,runs.c.status=="succeeded")).order_by(runs.c.trade_date.desc(),runs.c.created_at.desc()).limit(1)).mappings().first()
            return self._run_public(row, self._run_binding(conn, owner, row["id"])) if row else None

    def snapshot(self, owner, run_id):
        with self.engine.connect() as conn:
            digest = conn.execute(select(snapshots.c.digest).join(runs, runs.c.snapshot_id == snapshots.c.id).where(and_(runs.c.owner == owner, runs.c.id == run_id, snapshots.c.owner == owner))).scalar()
        if not digest:
            raise KeyError("snapshot")
        raw = (self._snapshot_dir(owner, digest) / "snapshot.json").read_text(encoding="utf-8")
        if sha(raw) != digest:
            raise Conflict("Snapshot integrity check failed")
        return json.loads(raw)

    def query_features(self, owner, run_id):
        import duckdb
        payload = self.snapshot(owner, run_id)
        path = self._snapshot_dir(owner, sha(canonical(payload))) / "features.parquet"
        with duckdb.connect(":memory:") as db:
            result=[json.loads(row[0]) for row in db.execute("SELECT payload FROM read_parquet(?) ORDER BY code", [str(path)]).fetchall()]
        if canonical(result)!=canonical(sorted(payload["stocks"],key=lambda r:r["code"])):
            raise Conflict("Analytical snapshot content differs from its immutable source")
        return result

    def process(self, owner, run_id):
        from .screening import screen_snapshot
        from .episodes import transition_episode
        with self.transaction(owner) as conn:
            current = conn.execute(select(runs).where(and_(runs.c.owner == owner, runs.c.id == run_id))).mappings().first()
            if not current:
                raise KeyError("run")
            binding = self._run_binding(conn, owner, run_id)
            if current["status"] != "queued":
                return self._run_public(current, binding)
            conn.execute(update(runs).where(runs.c.id == run_id).values(status="running"))
        try:
            payload = self.snapshot(owner, run_id)
            payload["stocks"]=self.query_features(owner,run_id)
            result = screen_snapshot(payload, binding["config"])
            result.update(raw_source_verified=False, agent_review_performed=False,
                          rule_status="unvalidated-research-hypothesis")
            from collections import Counter
            result["source_ids"]=sorted({s for r in payload["stocks"] for s in [r["source_id"],*(r.get("input_source_ids",[]) if isinstance(r.get("input_source_ids"),list) else [])] if isinstance(s,str)})
            result["coverage"]["reason_counts"]={pool:dict(Counter(reason for d in result["diagnostics"] if d["pool"]==pool for reason in [*d["reasons"],*d.get("data_reasons",[])])) for pool in ("B","C")}
            with self.transaction(owner) as conn:
                latest = conn.execute(select(runs.c.trade_date,runs.c.as_of).where(and_(runs.c.owner == owner, runs.c.status == "succeeded")).order_by(runs.c.trade_date.desc(),runs.c.created_at.desc())).mappings().first()
                if latest and result["trade_date"] < latest["trade_date"]:
                    raise Conflict("Out-of-order run cannot update candidate state")
                if latest and result["trade_date"]==latest["trade_date"] and datetime.fromisoformat(result["as_of"].replace("Z","+00:00"))<datetime.fromisoformat(latest["as_of"].replace("Z","+00:00")):
                    raise Conflict("Older cutoff cannot replace newer published evidence")
                # Replay same-day corrections from a frozen start-of-day baseline.
                # This also removes provisional entries undone by a correction.
                baseline_where = and_(day_baselines.c.owner == owner, day_baselines.c.trade_date == result["trade_date"])
                baseline = conn.execute(select(day_baselines.c.documents).where(baseline_where)).scalar()
                if baseline is None:
                    baseline = list(conn.execute(select(episodes.c.document).where(episodes.c.owner == owner)).scalars())
                    conn.execute(day_baselines.insert().values(owner=owner, trade_date=result["trade_date"], documents=baseline))
                else:
                    conn.execute(episodes.delete().where(episodes.c.owner == owner))
                    for doc in baseline:
                        conn.execute(episodes.insert().values(id=doc["id"],owner=owner,code=doc["code"],pool=doc["pool"],document=doc))
                previous_rows = conn.execute(select(episodes).where(episodes.c.owner == owner)).mappings().all()
                previous = {}
                for row in previous_rows:
                    key = (row["code"], row["pool"])
                    doc = row["document"]
                    if key not in previous or (doc.get("last_trade_date", ""),doc.get("entered_on","")) > (previous[key].get("last_trade_date", ""),previous[key].get("entered_on","")):
                        previous[key] = doc
                seen = set()
                for diagnostic in result["diagnostics"]:
                    key = (diagnostic["code"], diagnostic["pool"])
                    seen.add(key)
                    doc, changes = transition_episode(previous.get(key), diagnostic,
                        trade_date=result["trade_date"], rule_version=result["rule_version"], run_id=run_id)
                    if doc is not None:
                        eid = doc["id"]
                        found = conn.execute(select(episodes.c.id).where(and_(episodes.c.id == eid, episodes.c.owner == owner))).scalar()
                        value = dict(id=eid, owner=owner, code=key[0], pool=key[1], document=doc)
                        conn.execute(update(episodes).where(episodes.c.id == eid).values(document=doc) if found else episodes.insert().values(**value))
                    for change in changes:
                        conn.execute(events.insert().values(owner=owner, run_id=run_id, document=change))
                # An omitted stock is an observation gap, never an implicit exit.
                for key, old in previous.items():
                    if key in seen or old.get("state") == "exited":
                        continue
                    doc, changes = transition_episode(old, {"code":key[0],"pool":key[1],"status":"missing","reasons":["stock_not_in_snapshot"]},trade_date=result["trade_date"],rule_version=result["rule_version"],run_id=run_id)
                    if doc:
                        conn.execute(update(episodes).where(and_(episodes.c.id == doc["id"], episodes.c.owner == owner)).values(document=doc))
                    for change in changes:
                        conn.execute(events.insert().values(owner=owner, run_id=run_id, document=change))
                conn.execute(update(runs).where(runs.c.id == run_id).values(status="succeeded", result=result, finished_at=utcnow(), error_code=None))
        except Exception:
            with self.transaction(owner) as conn:
                conn.execute(update(runs).where(and_(runs.c.id == run_id, runs.c.owner == owner)).values(status="failed", error_code="screening_failed", finished_at=utcnow()))
            raise
        return self.run(owner, run_id)

    def pending(self):
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(select(runs.c.id, runs.c.owner).where(runs.c.status == "queued").order_by(runs.c.created_at)).mappings()]

    def recover_interrupted(self):
        # Called once by the explicitly single-worker application on startup.
        with self.transaction("system") as conn:
            conn.execute(update(runs).where(runs.c.status == "running").values(status="queued", error_code="process_restarted"))

    def candidates(self, owner, pool=None, include_history=True):
        with self.engine.connect() as conn:
            query = select(episodes.c.document).where(episodes.c.owner == owner)
            if pool:
                query = query.where(episodes.c.pool == pool)
            rows = list(conn.execute(query).scalars())
        if not include_history:
            rows = [r for r in rows if r["state"] != "exited"]
        return sorted(rows, key=lambda r: (r.get("entered_on", ""), r["code"], r["pool"]), reverse=True)

    def event_page(self, owner, after=0, limit=500, *, trade_date=None, code=None, run_id=None):
        with self.engine.connect() as conn:
            query = select(events).where(and_(events.c.owner == owner, events.c.seq > after))
            if run_id:
                query = query.where(events.c.run_id == run_id)
            else:
                # Keep superseded events available by run while the live views
                # follow the same daily replay as the current episode state.
                current_runs = select(runs.c.id, runs.c.trade_date).where(
                    runs.c.owner == owner, runs.c.status == "succeeded").add_columns(
                    func.row_number().over(
                        partition_by=runs.c.trade_date,
                        order_by=(runs.c.finished_at.desc(), runs.c.id.desc())).label("daily_rank")).subquery()
                query = query.where(events.c.run_id.not_in(
                    select(current_runs.c.id).where(current_runs.c.daily_rank > 1)))
            if trade_date:
                query=query.where(events.c.document["trade_date"].as_string()==trade_date)
            if code:
                query=query.where(events.c.document["code"].as_string()==code)
            rows = conn.execute(query.order_by(events.c.seq).limit(limit)).mappings()
            items = [dict(r["document"], seq=r["seq"], run_id=r["run_id"]) for r in rows]
        return {"items": items, "cursor": items[-1]["seq"] if items else after}

    def all_events(self, owner, *, trade_date=None, code=None, run_id=None):
        items, cursor = [], 0
        while True:
            page=self.event_page(owner,cursor,500,trade_date=trade_date,code=code,run_id=run_id)
            items.extend(page["items"])
            if len(page["items"])<500:
                return items
            cursor=page["cursor"]

    def import_market_data(self, owner, payload):
        from .evaluation import validate_market_data
        calendar, records = validate_market_data(payload)
        with self.transaction(owner) as conn:
            known_dates = conn.execute(select(calendars.c.dates).where(calendars.c.owner == owner)).scalar()
            merged = sorted(set(known_dates or []) | set(calendar))
            if known_dates is None:
                conn.execute(calendars.insert().values(owner=owner, dates=merged))
            else:
                conn.execute(update(calendars).where(calendars.c.owner == owner).values(dates=merged))
            inserted,completed = 0,0
            for bar in records:
                where = and_(bars.c.owner == owner, bars.c.code == bar["code"], bars.c.date == bar["date"])
                old = conn.execute(select(bars.c.document).where(where)).scalar()
                if old is not None and canonical(old) != canonical(bar):
                    price_fields={"open","high","low","close","volume","amount"}
                    filled=[k for k in price_fields if old.get(k) is None and bar.get(k) is not None]
                    changes=[k for k in set(old)|set(bar) if k not in {"source_id","available_at","source_url"} and old.get(k) is not None and bar.get(k) is not None and old[k]!=bar[k]]
                    if changes or not filled or not bar.get("available_at"):
                        raise Conflict("Known market observations are immutable; only sourced missing-field completion is allowed")
                    replacement={**old,**{k:v for k,v in bar.items() if v is not None}}
                    validate_market_data({"calendar":merged,"bars":[replacement]})
                    if old.get("available_at") and datetime.fromisoformat(bar["available_at"].replace("Z","+00:00"))<=datetime.fromisoformat(old["available_at"].replace("Z","+00:00")):
                        raise Conflict("Completion requires a later availability time")
                    for version in (old,replacement):
                        digest=sha(canonical(version))
                        known=conn.execute(select(bar_versions.c.digest).where(and_(bar_versions.c.owner==owner,bar_versions.c.digest==digest))).scalar()
                        if not known:
                            conn.execute(bar_versions.insert().values(owner=owner,digest=digest,code=bar["code"],date=bar["date"],created_at=utcnow(),document=version))
                    conn.execute(update(bars).where(where).values(document=replacement))
                    completed+=1
                if old is None:
                    conn.execute(bars.insert().values(owner=owner, code=bar["code"], date=bar["date"], document=bar))
                    inserted += 1
        return {"calendar_days": len(merged), "bars_inserted": inserted,"bars_completed":completed}

    def market_data(self, owner, code=None):
        with self.engine.connect() as conn:
            dates = conn.execute(select(calendars.c.dates).where(calendars.c.owner == owner)).scalar() or []
            query = select(bars.c.document).where(bars.c.owner == owner)
            if code:
                query = query.where(bars.c.code == code)
            records = list(conn.execute(query.order_by(bars.c.date, bars.c.code)).scalars())
        return dates, records

    def evaluation_inputs(self, owner, conn=None):
        if conn is None:
            with self.transaction(owner) as connection:
                return self.evaluation_inputs(owner, connection)
        calendar = conn.execute(select(calendars.c.dates).where(calendars.c.owner == owner)).scalar() or []
        prices = list(conn.execute(select(bars.c.document).where(bars.c.owner == owner)
                                  .order_by(bars.c.date, bars.c.code)).scalars())
        revisions = list(conn.execute(select(bar_versions.c.document).where(bar_versions.c.owner == owner)
                                     .order_by(bar_versions.c.date, bar_versions.c.code, bar_versions.c.digest)).scalars())
        return {"calendar": calendar, "bars": prices, "bar_revisions": revisions}

    def budget(self, owner, month=None, conn=None):
        from zoneinfo import ZoneInfo
        month = month or datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
        def calculate(connection):
            rows = connection.execute(select(reservations).where(and_(reservations.c.owner == owner, reservations.c.month == month))).mappings()
            used, held = Decimal("0"), Decimal("0")
            for row in rows:
                used += row["actual_cny"] or 0
                if row["status"] == "reserved":
                    held += row["upper_cny"]
            return {"month":month,"limit_cny":300.0,"used_cny":float(used),"reserved_cny":float(held),"remaining_cny":float(Decimal("300")-used-held)}
        if conn is not None:
            return calculate(conn)
        with self.engine.connect() as connection:
            return calculate(connection)

    def record_data_expense(self, owner, payload, receipt, *, fx_receipt=None):
        from .accounting import validate_data_expense

        document = validate_data_expense(payload, receipt, fx_receipt=fx_receipt)
        amount = money(document["actual_cny"])
        expense_id = sha(canonical([owner, "data-expense", document["vendor"], document["expense_ref"]]))
        with self.transaction(owner) as conn:
            old = conn.execute(select(cost_evidence.c.document).where(
                cost_evidence.c.reservation_id == expense_id)).scalar()
            if old is not None:
                if old != document:
                    raise Conflict("Expense reference already records different evidence")
            else:
                conn.execute(reservations.insert().values(id=expense_id, owner=owner, month=document["month"],
                    upper_cny=amount, actual_cny=amount, status="settled", category="data"))
                conn.execute(cost_evidence.insert().values(reservation_id=expense_id, document=document))
        return {"reservation_id": expense_id, **document}

    def cost_ledger(self, owner, month=None):
        from .accounting import SHANGHAI

        month = month or datetime.now(SHANGHAI).strftime("%Y-%m")
        if datetime.strptime(month, "%Y-%m").strftime("%Y-%m") != month:
            raise ValueError("Budget month must be YYYY-MM")
        journal = reservations.outerjoin(cost_evidence, reservations.c.id == cost_evidence.c.reservation_id)
        query = (select(reservations, cost_evidence.c.document).select_from(journal)
                 .where(reservations.c.owner == owner, reservations.c.month == month)
                 .order_by(reservations.c.id))
        with self.transaction(owner) as conn:
            records = conn.execute(query).mappings()
            entries = [dict(reservation_id=row["id"], category=row["category"], status=row["status"],
                            upper_cny=format(row["upper_cny"], ".6f"), actual_cny=format(row["actual_cny"], ".6f"),
                            evidence=row["document"]) for row in records]
            return {"budget": self.budget(owner, month, conn), "items": entries}

    def reserve(self, owner, reservation_id, upper_cny, *, category="llm", month=None):
        upper = money(upper_cny)
        with self.transaction(owner) as conn:
            old = conn.execute(select(reservations).where(reservations.c.id == reservation_id)).mappings().first()
            budget = self.budget(owner, month, conn)
            if old:
                if (old["owner"] != owner or old["upper_cny"] != upper or old["category"] != category
                        or month is not None and old["month"] != budget["month"]):
                    raise Conflict("Reservation ID collision")
                return dict(old)
            if upper > Decimal(str(budget["remaining_cny"])):
                raise Conflict("Monthly budget is insufficient")
            record = dict(id=reservation_id, owner=owner, month=budget["month"], upper_cny=upper, actual_cny=Decimal("0"), status="reserved", category=category)
            conn.execute(reservations.insert().values(**record))
            return record

    def settle(self, owner, reservation_id, actual_cny):
        actual = money(actual_cny)
        with self.transaction(owner) as conn:
            old = conn.execute(select(reservations).where(and_(reservations.c.id == reservation_id, reservations.c.owner == owner))).mappings().first()
            if not old:
                raise KeyError("reservation")
            if old["status"] == "settled":
                if old["actual_cny"] != actual:
                    raise Conflict("Settlement is immutable")
                return
            if actual > old["upper_cny"]:
                raise Conflict("Charge exceeds reserved upper bound; reconciliation required")
            conn.execute(update(reservations).where(reservations.c.id == reservation_id).values(actual_cny=actual, status="settled"))

    @staticmethod
    def _research_note_key(owner, code):
        if not isinstance(code, str) or not code.isascii() or not _CODE.fullmatch(code):
            raise ValueError("Stock code must be six digits followed by .SH or .SZ")
        return (research_notes.c.owner == owner, research_notes.c.code == code)

    def get_research_note(self, owner, code):
        query = select(research_notes.c.text, research_notes.c.updated_at, research_notes.c.version)
        with self.engine.connect() as conn:
            note = conn.execute(query.where(*self._research_note_key(owner, code))).mappings().one_or_none()
        return dict(note) if note is not None else {"text": "", "updated_at": None, "version": 0}

    def save_research_note(self, owner, code, text, expected_version):
        key = self._research_note_key(owner, code)
        if not isinstance(text, str) or len(text) > 20_000 or "\x00" in text:
            raise ValueError("Research note must be text of at most 20000 characters without null characters")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Research note must be valid Unicode text") from None
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("A non-negative expected_version is required")
        with self.transaction(owner) as conn:
            version = conn.execute(select(research_notes.c.version).where(*key)).scalar_one_or_none()
            if (version or 0) != expected_version:
                raise Conflict("Research note version changed")
            note = {"text": text, "updated_at": utcnow(), "version": expected_version + 1}
            if version is None:
                conn.execute(research_notes.insert().values(owner=owner, code=code, **note))
            else:
                conn.execute(research_notes.update().where(*key).values(**note))
        return note

    def get_review(self, owner, idempotency_key):
        rid=sha(owner+"\0"+idempotency_key)
        with self.engine.connect() as conn:
            return conn.execute(select(reviews.c.document).where(and_(reviews.c.owner==owner,reviews.c.id==rid))).scalar()

    def list_public_reviews(self, owner, run_id, code=None):
        fields = ("id", "run_id", "code", "status", "created_at", "snapshot_id",
                  "profile_revision", "binding_revision", "error_code")
        query = select(reviews.c.document).where(reviews.c.owner == owner, reviews.c.run_id == run_id)
        if code:
            query = query.where(reviews.c.code == code)
        with self.engine.connect() as conn:
            documents = list(conn.execute(query).scalars())
        items = []
        for document in documents:
            item = {field: document[field] for field in fields if field in document}
            if document["status"] == "accepted" and "output" in document:
                item["output"] = document["output"]
            items.append(item)
        return sorted(items, key=lambda item: item.get("created_at", ""), reverse=True)

    @staticmethod
    def _current_daily_review_run(conn, owner, trade_date):
        query = select(runs.c.id).where(runs.c.owner == owner, runs.c.status == "succeeded",
                                        runs.c.trade_date == trade_date)
        return conn.execute(query.order_by(runs.c.finished_at.desc(), runs.c.id.desc()).limit(1)).scalar()

    def admit_review(self, owner, record, *, upper_cny, max_distinct_codes=5):
        from zoneinfo import ZoneInfo
        upper=money(upper_cny)
        if max_distinct_codes!=5:
            raise ValueError("Daily review limit is fixed at five stocks")
        key=record.get("idempotency_key")
        if not isinstance(key,str) or not 1<=len(key)<=128:
            raise ValueError("Review requires an idempotency key")
        kind = record.get("review_kind", "manual")
        if kind not in {"manual", "daily"}:
            raise ValueError("Unknown review admission kind")
        rid=sha(owner+"\0"+key)
        with self.transaction(owner) as conn:
            old=conn.execute(select(reviews.c.document).where(and_(reviews.c.owner==owner,reviews.c.id==rid))).scalar()
            if old:
                if (old.get("input_sha256") != record.get("input_sha256") or old["run_id"] != record["run_id"]
                        or old["code"] != record["code"]
                        or old.get("pricing_quote_sha256") != record.get("pricing_quote_sha256")):
                    raise Conflict("Review idempotency collision")
                return old,False
            succeeded = select(runs).where(and_(runs.c.owner == owner, runs.c.status == "succeeded"))
            run = conn.execute(succeeded.where(runs.c.id == record["run_id"])).mappings().first()
            if not run or run["trade_date"]!=record.get("trade_date"):
                raise ValueError("Review must bind a completed owned run")
            review_day=datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            if kind == "daily":
                from .review import daily_review_plan

                latest = self._current_daily_review_run(conn, owner, review_day)
                if (latest != run["id"]
                        or key != f"daily-{review_day}-{record['code']}"):
                    raise ReviewAdmissionPaused("prior_revision", "Daily review requires today's current run")
                changes = conn.execute(select(events.c.document).where(
                    events.c.owner == owner, events.c.run_id == run["id"]).order_by(events.c.seq)).scalars()
                plan = daily_review_plan(run, changes)
                if not any(item["code"] == record["code"] and item["status"] == "eligible" for item in plan):
                    raise ValueError("Stock is outside the eligible daily plan")
            elif record["code"] not in {row["code"] for values in run["result"]["pools"].values() for row in values}:
                raise ValueError("Review stock is not a qualified candidate")
            existing=list(conn.execute(select(reviews.c.code).where(and_(reviews.c.owner==owner,reviews.c.document["review_day"].as_string()==review_day))).scalars())
            if record["code"] not in set(existing) and len(set(existing))>=5:
                raise ReviewAdmissionPaused("daily_limit", "Daily review limit reached")
            budget=self.budget(owner,conn=conn)
            if upper>Decimal(str(budget["remaining_cny"])):
                raise ReviewAdmissionPaused("budget_paused", "Monthly budget is insufficient")
            conn.execute(reservations.insert().values(id=rid,owner=owner,month=budget["month"],upper_cny=upper,
                                                     actual_cny=0,status="reserved",category="llm"))
            pricing_quote = record.get("pricing_quote")
            if pricing_quote is not None:
                from .price_policy import validate_cost_quote

                pricing_quote = validate_cost_quote(pricing_quote, as_of=datetime.now(timezone.utc))
                if (money(pricing_quote["upper_cny"]) != upper
                        or sha(canonical(pricing_quote)) != record.get("pricing_quote_sha256")):
                    raise ValueError("Review reservation does not match its pricing quote")
                evidence = dict(schema_version="stock-review-cost-evidence.v1", pricing_quote=pricing_quote,
                                quote_sha256=record["pricing_quote_sha256"], run_id=record["run_id"],
                                code=record["code"], execution_binding=record["execution_binding"])
                conn.execute(cost_evidence.insert().values(reservation_id=rid, document=evidence))
            saved=dict(record,id=rid,revision=1,status="admitted",reservation_id=rid,review_day=review_day)
            conn.execute(reviews.insert().values(id=rid,owner=owner,run_id=record["run_id"],code=record["code"],document=saved))
            return saved,True

    def save_review(self, owner, record, *, expected_revision):
        with self.transaction(owner) as conn:
            old=conn.execute(select(reviews.c.document).where(and_(reviews.c.owner==owner,reviews.c.id==record["id"]))).scalar()
            if not old:
                raise KeyError("review")
            if old["revision"]!=expected_revision:
                raise Conflict("Review revision changed")
            for field in ("id","idempotency_key","run_id","code","trade_date","input_sha256","reservation_id","review_day",
                          "input","business_ref","execution_binding","profile_revision","binding_revision","upper_cny",
                          "agent_idempotency_key","request_fingerprint","review_kind","pricing_quote","pricing_quote_sha256"):
                if old.get(field)!=record.get(field):
                    raise Conflict("Review binding is immutable")
            if old.get("review_kind") == "daily" and record["status"] == "submitting":
                latest = self._current_daily_review_run(conn, owner, old["trade_date"])
                if latest != old["run_id"]:
                    raise ReviewAdmissionPaused("prior_revision", "Daily review requires today's current run")
            saved=dict(record,revision=expected_revision+1)
            conn.execute(update(reviews).where(and_(reviews.c.owner==owner,reviews.c.id==record["id"])).values(document=saved))
            return saved

    def schedule_state(self,owner,trade_date):
        with self.engine.connect() as conn:
            return conn.execute(select(schedules.c.document).where(and_(schedules.c.owner==owner,schedules.c.trade_date==trade_date))).scalar()

    def save_schedule_state(self,owner,trade_date,document):
        with self.transaction(owner) as conn:
            where=and_(schedules.c.owner==owner,schedules.c.trade_date==trade_date)
            found=conn.execute(select(schedules.c.trade_date).where(where)).scalar()
            conn.execute(update(schedules).where(where).values(document=document) if found else schedules.insert().values(owner=owner,trade_date=trade_date,document=document))

    def _observation_path(self, owner, digest):
        return self.root / "source-observations" / (sha(owner + "\0" + digest) + ".json")

    def archive_source_observation(self, owner, trade_date, report, *, now=None):
        from .cli import MAX_INPUT_BYTES
        from .features import _instant, _source_index
        from .providers import _publish_immutable
        from .scheduler import CHINA, is_incomplete_source_report

        observed = now if now is not None else datetime.now(timezone.utc)
        if observed.tzinfo is None or observed.astimezone(CHINA).date().isoformat() != trade_date:
            raise ValueError("Forward source observations require the current Shanghai trade date")
        if not isinstance(report, dict) or not is_incomplete_source_report(report):
            raise ValueError("Forward source observation requires an incomplete source report")
        bundle = report.get("bundle", report)
        if not isinstance(bundle, dict) or not isinstance(bundle.get("calendar"), list) or trade_date not in bundle["calendar"]:
            raise ValueError("Source observation date is absent from the supplied calendar")
        sources = _source_index(bundle)
        captured = [_instant(item[field]) for item in sources.values()
                    for field in ("fetched_at", "available_at", "published_at") if item.get(field) is not None]
        if any(instant > observed for instant in captured):
            raise ValueError("Source observation cannot predate its collected materials")
        raw = canonical(report).encode("utf-8")
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("Source observation exceeds 16 MiB")
        digest = hashlib.sha256(raw).hexdigest()
        identity = sha(trade_date + "\0" + digest)
        prices = bundle.get("bars", [])
        if not isinstance(prices, list):
            raise ValueError("Source observation bars must be a list")
        same_day_bars = sum(1 for row in prices if isinstance(row, dict) and row.get("date") == trade_date)
        audit = {
            "schema_version": "stock-source-observation.v1", "id": identity,
            "trade_date": trade_date, "observed_at": observed.astimezone(timezone.utc).isoformat(),
            "latest_source_time": max(captured).isoformat() if captured else None,
            "source_count": len(sources), "report_sha256": digest,
            "same_day_bar_count": same_day_bars,
            "status": "partial_source",
        }
        with self.transaction(owner) as conn:
            existing = conn.execute(select(source_observations.c.document).where(
                source_observations.c.owner == owner, source_observations.c.id == identity)).scalar()
            path = self._observation_path(owner, digest)
            path.parent.mkdir(parents=True, exist_ok=True)
            _publish_immutable(path, raw)
            if existing:
                return existing
            conn.execute(source_observations.insert().values(
                owner=owner, id=identity, observed_at=audit["observed_at"], document=audit))
        return audit

    def list_source_observations(self, owner):
        with self.engine.connect() as conn:
            return list(conn.execute(select(source_observations.c.document).where(
                source_observations.c.owner == owner).order_by(
                    source_observations.c.observed_at.desc(), source_observations.c.id.desc()).limit(30)).scalars())

    def source_observation_report(self, owner, observation_id):
        with self.engine.connect() as conn:
            entry = conn.execute(select(source_observations.c.document).where(
                source_observations.c.owner == owner, source_observations.c.id == observation_id)).scalar()
        if entry is None:
            raise KeyError("source observation")
        try:
            content = self._observation_path(owner, entry["report_sha256"]).read_bytes()
        except FileNotFoundError:
            raise Conflict("Source observation file unavailable") from None
        if hashlib.sha256(content).hexdigest() != entry["report_sha256"]:
            raise Conflict("Source observation integrity check failed")
        return content

    def save_evaluation_batch(self,owner,document):
        identity=sha(owner+"\0"+canonical(document))
        with self.transaction(owner) as conn:
            existing=conn.execute(select(evaluation_batches.c.id).where(and_(evaluation_batches.c.id==identity,evaluation_batches.c.owner==owner))).scalar()
            if not existing:
                conn.execute(evaluation_batches.insert().values(id=identity,owner=owner,created_at=utcnow(),document=document))
        return identity

    def evaluation_batch(self, owner, batch_id):
        with self.engine.connect() as conn:
            document = conn.execute(select(evaluation_batches.c.document).where(
                evaluation_batches.c.owner == owner, evaluation_batches.c.id == batch_id)).scalar()
        if document is None:
            raise KeyError("evaluation")
        return dict(document, batch_id=batch_id)
