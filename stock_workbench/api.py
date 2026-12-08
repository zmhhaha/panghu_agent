"""Same-origin research API; calculations run through a durable local queue."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
import logging
from pathlib import Path
import threading
from urllib.parse import urlsplit
from sqlalchemy import select

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from .auth import authenticate, csrf_token
from .cli import _reject_constant, _unique_object, MAX_INPUT_BYTES
from .settings import Settings
from .storage import Conflict, Store, canonical, sha, runs, source_observations
from .governance import heads

log = logging.getLogger(__name__)


def source_ids(feature):
    values=feature.get("input_source_ids",[])
    values=values if isinstance(values,list) else []
    return sorted({s for s in [feature.get("source_id"),*values] if isinstance(s,str) and s})


def source_evidence(snapshot):
    declared=snapshot.get("source_evidence",[])
    declared=declared if isinstance(declared,list) else []
    index = {}
    duplicates = set()
    for item in declared:
        if isinstance(item, dict) and isinstance(identity := item.get("source_id"), str):
            if identity in index:
                duplicates.add(identity)
            index[identity] = item
    return {identity: item for identity, item in index.items() if identity not in duplicates}


def verified_content(source):
    content = source.get("raw_content")
    digest = source.get("raw_sha256")
    if isinstance(content, str) and isinstance(digest, str):
        try:
            if sha(content) == digest:
                return content
        except UnicodeError:
            pass
    return None


def public_sources(snapshot,feature):
    index = source_evidence(snapshot)
    result=[]
    for identity in source_ids(feature):
        raw=index.get(identity,{})
        item={key:raw[key] for key in ("title","provider","interface","fetched_at","published_at","available_at","artifact_kind") if key in raw and isinstance(raw[key],(str,type(None)))}
        item.setdefault("published_at", None)
        item.update(source_id=identity, artifact_available=verified_content(raw) is not None)
        if item["artifact_available"]:
            item["raw_sha256"] = raw["raw_sha256"]
        url=raw.get("url") or raw.get("source_url") or raw.get("documentation_url")
        if isinstance(url,str):
            try:
                parsed=urlsplit(url)
            except ValueError:
                parsed = None
            if parsed and parsed.scheme=="https" and parsed.hostname and not parsed.username and not parsed.password:
                item["url"]=parsed._replace(query="",fragment="").geturl()
                item["reference_kind"]="documentation" if not(raw.get("url") or raw.get("source_url")) else "source"
                if item["reference_kind"]=="documentation":
                    item["title"]=identity+" · 接口说明"
        result.append(item)
    return result


async def document(request):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_INPUT_BYTES:
            raise HTTPException(413, detail={"code": "input_too_large"})
    try:
        value = json.loads(body.decode("utf-8-sig"), parse_constant=_reject_constant, object_pairs_hook=_unique_object)
        if not isinstance(value, dict):
            raise ValueError("JSON object required")
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(422, detail={"code": "invalid_json"}) from None


class QueueWorker:
    def __init__(self, store, settings):
        self.store, self.stop_event, self.thread = store, threading.Event(), None
        self.settings=settings

    def start(self):
        self.store.recover_interrupted()
        self.thread = threading.Thread(target=self.loop, daemon=True, name="stock-screening-worker")
        self.thread.start()

    def loop(self):
        while not self.stop_event.is_set():
            try:
                if self.settings.schedule_input:
                    from .scheduler import MAX_SCHEDULE_INPUT_BYTES, load_json, run_due
                    try:
                        calendar=load_json(self.settings.schedule_calendar)
                        run_due(self.store,self.settings.schedule_owner,calendar,
                                lambda:load_json(self.settings.schedule_input, max_bytes=MAX_SCHEDULE_INPUT_BYTES))
                    except Exception:
                        log.exception("Scheduled update is unavailable; manual queue remains enabled")
                for pending in self.store.pending():
                    if self.stop_event.is_set():
                        break
                    try:
                        self.store.process(pending["owner"], pending["id"])
                    except Exception:
                        log.exception("Stock screening run failed: %s", pending["id"])
            except Exception:
                log.exception("Stock queue polling failed")
            self.stop_event.wait(0.5)

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=30)


class ScheduledReviewWorker:
    """Follow completed scheduled runs without sharing the screening queue."""

    def __init__(self, store, owner, review):
        self.store, self.owner, self.review = store, owner, review
        self.stop_event = threading.Event()
        self.thread = None
        self.last_result = (None, {})

    def start(self):
        self.thread = threading.Thread(target=self.loop, daemon=True, name="stock-review-worker")
        self.thread.start()

    def run_once(self):
        from zoneinfo import ZoneInfo

        today = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        state = self.store.schedule_state(self.owner, today)
        run_id = state.get("run_id") if state and state["status"] == "queued" else None
        if self.stop_event.is_set() or not run_id or run_id == self.last_result[0]:
            return
        run = self.store.run(self.owner, run_id)
        if run["status"] != "succeeded" or run["trade_date"] != today:
            return
        self.last_result = (run_id, {})
        try:
            result = self.review(self.owner, run_id, self.stop_event.is_set)
            statuses = {item["code"]: item["status"] for item in result}
        except Exception:
            from .review import daily_review_plan

            log.warning("Scheduled stock review is unavailable for run %s", run_id)
            plan = daily_review_plan(run, self.store.all_events(self.owner, run_id=run_id))
            statuses = {item["code"]: "review_unavailable" if item["status"] == "eligible" else item["status"]
                        for item in plan}
        self.last_result = (run_id, statuses)

    def loop(self):
        while not self.stop_event.is_set():
            try:
                self.run_once()
            except Exception:
                log.warning("Scheduled stock review state is unavailable")
            self.stop_event.wait(2)

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=30)


def create_app(settings=None, store=None, *, start_worker=True, scheduled_review=None):
    settings = settings or Settings.from_env()
    store = store or Store(settings.database_url, settings.data_root)
    worker = QueueWorker(store,settings)
    if scheduled_review is not None and (not callable(scheduled_review) or not settings.schedule_owner):
        raise ValueError("Scheduled review requires a callback and a configured screening schedule")
    review_worker = (ScheduledReviewWorker(store, settings.schedule_owner, scheduled_review)
                     if scheduled_review is not None else None)

    @asynccontextmanager
    async def lifespan(app):
        if start_worker:
            worker.start()
            if review_worker:
                review_worker.start()
        try:
            yield
        finally:
            if review_worker:
                review_worker.close()
            worker.close()

    app = FastAPI(title="A 股研究工作台", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings, app.state.store = settings, store
    if settings.auth_mode == "oidc":
        import jwt
        app.state.jwks_client = jwt.PyJWKClient(settings.oidc_jwks_url, cache_keys=True, timeout=10)

    @app.middleware("http")
    async def boundaries(request, call_next):
        allowed_hosts = {urlsplit(o).hostname for o in settings.allowed_origins}
        if request.url.hostname not in allowed_hosts:
            return JSONResponse({"detail":{"code":"untrusted_host"}}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; object-src 'none'"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Conflict)
    async def conflict_handler(request, exc):
        return JSONResponse({"detail":{"code":"conflict","message":str(exc)}}, status_code=409)

    @app.exception_handler(ValueError)
    async def value_handler(request, exc):
        return JSONResponse({"detail":{"code":"invalid_input","message":str(exc)}}, status_code=422)

    @app.exception_handler(KeyError)
    async def missing_handler(request, exc):
        return JSONResponse({"detail":{"code":"not_found"}}, status_code=404)

    @app.get("/healthz")
    def health():
        return {"status":"ok"}

    @app.get("/readyz")
    def ready():
        try:
            with store.engine.connect() as conn:
                conn.execute(select(runs.c.id).limit(1))
                conn.execute(select(heads.c.owner).limit(1))
                conn.execute(select(source_observations.c.id).limit(1))
            return {"status":"ready","worker_mode":"single-process"}
        except Exception:
            return JSONResponse({"status":"database_unavailable"},status_code=503)

    @app.get("/api/v1/me")
    def me(owner=Depends(authenticate)):
        return {"owner":owner,"display_name":"个人研究者","csrf_token":csrf_token(settings, owner),"auth_mode":settings.auth_mode}

    @app.get("/api/v1/runs")
    def get_runs(owner=Depends(authenticate)):
        return {"items":store.list_runs(owner)}

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id, owner=Depends(authenticate)):
        return store.run(owner, run_id)

    @app.get("/api/v1/runs/{run_id}/snapshot")
    def download_snapshot(run_id,owner=Depends(authenticate)):
        payload=store.snapshot(owner,run_id)
        return JSONResponse(payload,headers={"Content-Disposition":f'attachment; filename="snapshot-{run_id}.json"'})

    @app.post("/api/v1/snapshots", status_code=202)
    async def import_snapshot(request: Request, owner=Depends(authenticate)):
        payload = await document(request)
        result = await asyncio.to_thread(store.enqueue, owner, payload, request.headers.get("idempotency-key"))
        return dict(result, run_id=result["id"])

    @app.post("/api/v1/market-data")
    async def market_data(request: Request, owner=Depends(authenticate)):
        payload = await document(request)
        return await asyncio.to_thread(store.import_market_data, owner, payload)

    @app.get("/api/v1/candidates")
    def candidates(pool: str | None=None, include_history: bool=True, owner=Depends(authenticate)):
        if pool not in {None, "B", "C"}:
            raise ValueError("pool must be B or C")
        items = store.candidates(owner, pool, include_history)
        current = store.latest_successful(owner)
        names = {}
        if current:
            for rows in current["result"]["pools"].values():
                for row in rows:
                    names[(row["code"],row["pool"])] = row
        return {"items":[dict(item, **{k:v for k,v in names.get((item["code"],item["pool"]),{}).items() if k not in item}) if item["state"]!="exited" and current and item["last_trade_date"]==current["trade_date"] else item for item in items]}

    @app.get("/api/v1/events")
    def get_events(after: int=0, run_id: str | None=None, owner=Depends(authenticate)):
        if after < 0:
            raise ValueError("after must not be negative")
        if run_id:
            store.run(owner, run_id)
        return store.event_page(owner, after, run_id=run_id)

    @app.get("/api/v1/diagnostics")
    def diagnostics(pool: str|None=None, status: str|None=None, offset: int=0, owner=Depends(authenticate)):
        if pool not in {None,"B","C"} or status not in {None,"qualified","excluded","missing","suspended"} or offset<0:
            raise ValueError("Invalid diagnostic filters")
        current=store.latest_successful(owner)
        rows=current["result"]["diagnostics"] if current else []
        rows=[r for r in rows if (pool is None or r["pool"]==pool) and (status is None or r["status"]==status)]
        return {"items":rows[offset:offset+500],"total":len(rows),"next_offset":offset+500 if offset+500<len(rows) else None}

    def evaluation_result(owner):
        from .evaluation import evaluate_signal, summarize_evaluations
        market = store.evaluation_inputs(owner)
        calendar, prices = market["calendar"], market["bars"]
        current = store.latest_successful(owner)
        if not current:
            return {"items":[],"summary":{},"status":"insufficient_data"}
        records = []
        evaluation_as_of=datetime.now().astimezone().replace(microsecond=0).isoformat()
        for episode in store.candidates(owner):
            run_id = episode.get("entry_run_id") or episode.get("run_id")
            baseline = None
            snapshot = None
            if run_id:
                try:
                    snapshot = store.snapshot(owner, run_id)
                    entry = store.run(owner, run_id)
                    baseline = (entry.get("result") or {}).get("base_universe_codes")
                except KeyError:
                    pass
            signal=dict(episode)
            if snapshot:
                signal["snapshot_id"]=snapshot["snapshot_id"]
                signal["source_ids"]=sorted({identity for r in snapshot["stocks"] if r["code"]==episode["code"] for identity in source_ids(r)})
            if episode["entered_on"] not in calendar:
                from .evaluation import HORIZONS
                for horizon in HORIZONS[episode["pool"]]:
                    records.append({"schema_version":"stock-signal-evaluation.v1","signal_id":episode["id"],"code":episode["code"],"pool":episode["pool"],
                                    "horizon":horizon,"entered_on":episode["entered_on"],"rule_version":episode["rule_version"],
                                    "snapshot_id":signal.get("snapshot_id"),"source_ids":signal.get("source_ids",[]),"run_id":run_id,
                                    "status":"not_evaluable","reasons":["entry_date_missing_from_calendar"],
                                    "as_of":evaluation_as_of,"return":None,"max_drawdown":None,"excess_return":None})
                continue
            calculated=evaluate_signal(signal, calendar, prices, as_of=evaluation_as_of,
                                       benchmark_members=baseline, bar_revisions=market["bar_revisions"])
            for row in calculated:
                row.update(snapshot_id=signal.get("snapshot_id"),source_ids=signal.get("source_ids",[]),run_id=run_id)
            records.extend(calculated)
        batch={"schema_version":"stock-evaluation-batch.v1","items":records,
               "summary":summarize_evaluations(records),"status":"available" if calendar and prices else "insufficient_data",
               "as_of":evaluation_as_of,"evaluation_version":"stock-signal-evaluation.v1",
               "market_input_sha256":sha(canonical(market)),"raw_source_verified":False}
        batch["batch_id"]=store.save_evaluation_batch(owner,batch)
        return batch

    @app.get("/api/v1/evaluations")
    def evaluations(owner=Depends(authenticate)):
        return evaluation_result(owner)

    @app.get("/api/v1/evaluations/{batch_id}")
    def evaluation_batch(batch_id, owner=Depends(authenticate)):
        return store.evaluation_batch(owner, batch_id)

    @app.get("/api/v1/rules")
    def rules(owner=Depends(authenticate)):
        return store.rules_view(owner)

    @app.post("/api/v1/rules/candidates", status_code=201)
    async def create_rule(request: Request, owner=Depends(authenticate)):
        payload = await document(request)
        if set(payload) != {"config", "expected_revision"}:
            raise ValueError("Rule creation requires config and expected_revision")
        return await asyncio.to_thread(store.create_rule_candidate, owner, **payload,
                                       idempotency_key=request.headers.get("idempotency-key"))

    @app.post("/api/v1/rules/candidates/{candidate_id}/validate")
    async def validate_rule(candidate_id: str, request: Request, owner=Depends(authenticate)):
        payload = await document(request)
        required = {"snapshot_run_id", "selection_interval", "validation_interval", "expected_revision"}
        if set(payload) - {"snapshot_run_end_id"} != required:
            raise ValueError("Validation requires a snapshot run, both intervals and expected_revision")
        return await asyncio.to_thread(store.validate_rule_candidate, owner, candidate_id, **payload,
                                       idempotency_key=request.headers.get("idempotency-key"))

    @app.post("/api/v1/rules/candidates/{candidate_id}/adopt")
    async def adopt_rule(candidate_id: str, request: Request, owner=Depends(authenticate)):
        payload = await document(request)
        if set(payload) != {"validation_id", "expected_revision"}:
            raise ValueError("Adoption requires validation_id and expected_revision")
        return await asyncio.to_thread(store.adopt_rule_candidate, owner, candidate_id, **payload,
                                       idempotency_key=request.headers.get("idempotency-key"))

    def schedule_today(owner):
        if not settings.schedule_input or settings.schedule_owner != owner:
            return None
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        return store.schedule_state(owner, today)

    @app.get("/api/v1/status")
    def status(owner=Depends(authenticate)):
        from .scheduler import scheduled_data_status

        history = store.list_runs(owner)
        latest = history[0] if history else None
        completed = store.latest_successful(owner)
        schedule_state = schedule_today(owner)
        return {"latest_run":latest,"budget":store.budget(owner),
                "source_verification":"caller-supplied-data","agent_status":"not_configured",
                "review":{"configured":False,"ready":False,"reason":"not_configured"},
                "schedule":"enabled" if settings.schedule_input and settings.schedule_owner == owner else "not_enabled",
                "schedule_state":schedule_state,
                "source_observations":store.list_source_observations(owner),
                "data_status":scheduled_data_status(store, owner, schedule_state, latest, completed)}

    @app.get("/api/v1/source-observations/{observation_id}")
    def source_observation(observation_id, owner=Depends(authenticate)):
        return Response(store.source_observation_report(owner, observation_id),
                        media_type="application/json",
                        headers={"Content-Disposition":'attachment; filename="source-observation.json"'})

    @app.get("/api/v1/dashboard")
    def dashboard(owner=Depends(authenticate)):
        from .review import highlight_daily_changes
        from .scheduler import scheduled_data_status

        history = store.list_runs(owner)
        latest = history[0] if history else None
        completed = store.latest_successful(owner)
        result = completed["result"] if completed else {}
        today = store.all_events(owner, run_id=completed["id"]) if completed else []
        highlights = highlight_daily_changes(today)
        if completed and review_worker and review_worker.owner == owner:
            reviewed_run, statuses = review_worker.last_result
            if reviewed_run == completed["id"]:
                for item in highlights:
                    item["review_status"] = statuses.get(item["code"], "not_reviewed")
        data_status = scheduled_data_status(store, owner, schedule_today(owner), latest, completed)
        return {"latest_run":latest,"last_successful_run":completed,
                "coverage":result.get("coverage",{}),"pools":result.get("pools",{"B":[],"C":[]}),
                "highlights":highlights,"events":today,"total_changes":len(today),
                "data_status":data_status,
                "budget":store.budget(owner),"agent_status":"not_configured"}

    def stock_context(owner, code, run_id):
        completed = store.run(owner, run_id) if run_id else store.latest_successful(owner)
        if not completed or completed["status"] != "succeeded":
            return None, None, None
        snapshot = store.snapshot(owner, completed["id"])
        feature = next((row for row in snapshot["stocks"] if row["code"] == code), None)
        return completed, snapshot, feature

    @app.get("/api/v1/reviews")
    def list_reviews(run_id: str, owner=Depends(authenticate)):
        store.run(owner, run_id)
        return {"items":store.list_public_reviews(owner, run_id)}

    @app.get("/api/v1/stocks/{code}/research-note")
    def get_research_note(code: str, owner=Depends(authenticate)):
        return store.get_research_note(owner, code)

    @app.post("/api/v1/stocks/{code}/research-note")
    async def save_research_note(code: str, request: Request, owner=Depends(authenticate)):
        payload = await document(request)
        if set(payload) != {"text", "expected_version"}:
            raise ValueError("Research note requires text and expected_version")
        return await asyncio.to_thread(store.save_research_note, owner, code, payload["text"], payload["expected_version"])

    @app.get("/api/v1/stocks/{code}/sources/{source_id:path}")
    def download_source(code, source_id, run_id: str | None=None, owner=Depends(authenticate)):
        completed, snapshot, feature = stock_context(owner, code, run_id)
        source = next((item for item in public_sources(snapshot, feature)
                       if item["source_id"] == source_id), None) if feature else None
        if not source:
            raise KeyError("source")
        response = {"run_id":completed["id"],"snapshot_id":snapshot["snapshot_id"],
                    "code":code,"source":source,"raw_source_verified":False}
        if source["artifact_available"]:
            response["raw_content"] = verified_content(source_evidence(snapshot)[source_id])
        return JSONResponse(response,headers={"Content-Disposition":'attachment; filename="stock-source.json"'})

    @app.get("/api/v1/stocks/{code}")
    def stock(code, run_id: str | None=None, owner=Depends(authenticate)):
        completed, snapshot, feature = stock_context(owner, code, run_id)
        eps = [e for e in store.candidates(owner) if e["code"] == code]
        if feature is None and (run_id or not eps):
            raise KeyError("stock")
        _, prices = store.market_data(owner, code)
        if run_id:
            prices = [bar for bar in prices if bar["date"] <= completed["trade_date"]]
            eps = [episode for episode in eps if episode["entered_on"] <= completed["trade_date"]]
        selected_run_id = completed["id"] if completed else None
        reviews = store.list_public_reviews(owner, selected_run_id, code) if selected_run_id else []
        return {"code":code,"name":(feature or {}).get("name",""),"features":feature,
                "run_id":selected_run_id,"trade_date":completed["trade_date"] if completed else None,
                "snapshot_id":snapshot["snapshot_id"] if snapshot else None,
                "rule_version":completed["rule_version"] if completed else None,
                "config_sha256":completed["config_sha256"] if completed else None,
                "sources":public_sources(snapshot,feature) if feature else [],
                "episodes":eps,"events":store.all_events(owner,code=code,run_id=run_id),
                "bars":prices,"reviews":reviews,"raw_source_verified":False}

    @app.get("/{path:path}")
    def frontend(path=""):
        root = settings.web_root
        if root and root.is_dir():
            target = (root / path).resolve()
            index = (root / "index.html").resolve()
            if target != index and target.is_relative_to(root.resolve()) and target.is_file():
                return FileResponse(target)
            if path.startswith("api/"):
                raise HTTPException(404)
            if index.is_file():
                html = index.read_text(encoding="utf-8").replace(
                    'name="stock-auth-mode" content="local"',
                    f'name="stock-auth-mode" content="{settings.auth_mode}"', 1,
                )
                return HTMLResponse(html, headers={"Cache-Control": "no-store"})
        raise HTTPException(404, detail="Build stock_workbench/web first")

    return app
