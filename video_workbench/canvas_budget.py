"""Durable, shared Canvas author/director/reviewer admission accounting.

Task admissions and supplier model requests are deliberately separate counters.
Unknown billing is displayed as unknown; only an explicitly monetary grant makes
unknown billing a spending blocker. Incomplete supplier usage always blocks.
"""
import json
import math

from pydantic import BaseModel, ConfigDict, Field
from agent_service.contracts import digest
from .production_layers import require


class Quota(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    tasks: int = Field(ge=0, le=1000)
    requests: int = Field(ge=0, le=100000)
    renders: int = Field(ge=0, le=10000)
    images: int = Field(ge=0, le=100000)
    seconds: float = Field(ge=0, le=10000000)


class Authorization(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    limits: Quota
    final_review: Quota
    recovery: Quota
    # This is a supplier-enforced per-job ceiling, never an estimated usage.
    max_requests_per_task: int = Field(ge=1, le=1000)
    max_output_tokens_per_request: int = Field(default=8192, ge=1, le=131072)
    cost_usd: float | None = Field(default=None, ge=0, le=1000000)


FIELDS = ('tasks', 'requests', 'renders', 'images', 'seconds')


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS canvas_budget_accounts(
        id TEXT PRIMARY KEY,owner TEXT NOT NULL,project TEXT NOT NULL,authorization TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS canvas_budget_calls(
        account TEXT NOT NULL,operation TEXT NOT NULL,fingerprint TEXT NOT NULL,
        document TEXT NOT NULL,PRIMARY KEY(account,operation))''')


def freeze(db, owner, pid, job, authorization):
    grant = Authorization.model_validate(authorization).model_dump()
    require(all(grant['final_review'][k] + grant['recovery'][k] <= grant['limits'][k] for k in FIELDS),
            'canvas_budget_reserve_invalid', 422)
    db.execute('INSERT INTO canvas_budget_accounts VALUES(?,?,?,?)',
               (job['id'], owner, pid, json.dumps(grant)))
    job['canvas_budget_id'] = job['id']


def _load(db, account):
    row = db.execute('SELECT authorization FROM canvas_budget_accounts WHERE id=?', (account,)).fetchone()
    require(row, 'canvas_budget_required', 403)
    grant = json.loads(row[0])
    calls = [json.loads(r[0]) for r in db.execute(
        'SELECT document FROM canvas_budget_calls WHERE account=?', (account,))]
    return grant, calls


def snapshot(db, account):
    grant, calls = _load(db, account)
    used = {k: sum(c.get('actual', c['reserved']).get(k, 0) for c in calls) for k in FIELDS}
    unknown = [c['operation'] for c in calls if c['state'] != 'settled']
    costs = [c.get('actual', {}).get('cost_usd') for c in calls]
    cost = sum(costs) if all(v is not None for v in costs) else None
    return dict(authorization=grant, used=used,
        remaining={k:max(0, grant['limits'][k]-used[k]) for k in FIELDS},
        actual_cost_usd=cost, cost_status='known' if cost is not None else 'unknown',
        pending=unknown, usage_complete=not unknown,
        resource_accounting='reserved_upper_bounds; requests=verified_supplier_actuals',calls=calls)


def model_limits(studio, job):
    if not job.get('canvas_budget_id'):
        return None
    with studio.store.transaction() as db:
        grant,_ = _load(db,job['canvas_budget_id'])
    return dict(max_requests=min(grant['max_requests_per_task'],4) if job.get('canvas_candidate_mode')=='draft'
                else grant['max_requests_per_task'],
                max_output_tokens=grant['max_output_tokens_per_request'])


def reserve(studio, job, operation, *, tasks=1, renders=0, images=0, seconds=0, final=False):
    """Commit before any paid admission. Replays only recover this same intent."""
    account = job.get('canvas_budget_id')
    if not account:
        require(not job.get('parent_direction_id'), 'canvas_budget_required', 403)
        return None
    with studio.store.transaction() as db:
        grant, _ = _load(db, account)
        reserved = dict(tasks=tasks, requests=(min(grant['max_requests_per_task'],4)
                            if job.get('canvas_candidate_mode')=='draft' else grant['max_requests_per_task']) if tasks else 0,
                        renders=renders, images=images, seconds=seconds)
        fp = digest([operation, reserved, final])
        old = db.execute('SELECT fingerprint,document FROM canvas_budget_calls WHERE account=? AND operation=?',
                         (account, operation)).fetchone()
        if old:
            require(old[0] == fp, 'idempotency_conflict', 409)
            return json.loads(old[1])
        state = snapshot(db, account)
        require(state['usage_complete'], 'canvas_budget_usage_unknown', 409)
        require(grant['cost_usd'] is None or state['actual_cost_usd'] is not None,
                'canvas_budget_cost_unknown', 409)
        # USD grants cannot safely admit a task without a supplier-enforced
        # monetary cap. Quota grants remain useful while billing is unknown.
        require(grant['cost_usd'] is None, 'canvas_budget_cost_limit_unavailable', 409)
        hold = {k:grant['recovery'][k] + (0 if final else grant['final_review'][k]) for k in FIELDS}
        require(all(reserved[k]+hold[k] <= state['remaining'][k] for k in FIELDS),
                'canvas_budget_exhausted', 409)
        call = dict(operation=operation,state='reserved',reserved=reserved)
        db.execute('INSERT INTO canvas_budget_calls VALUES(?,?,?,?)',
                   (account,operation,fp,json.dumps(call)))
        return call


def settle(studio, job, operation, remote, *, renders=0, images=0, seconds=None):
    """Only service-owned, stopped all-attempt evidence closes supplier usage."""
    if not job.get('canvas_budget_id'):
        return
    with studio.store.transaction() as db:
        row = db.execute('SELECT document FROM canvas_budget_calls WHERE account=? AND operation=?',
                         (job['canvas_budget_id'], operation)).fetchone()
        require(row, 'canvas_budget_changed', 409)
        call = json.loads(row[0])
        if call['state'] == 'settled':
            require(call.get('job_id') == remote.get('job_id'), 'canvas_budget_changed',409)
            return
        evidence = remote.get('usage_evidence') or {}
        count = evidence.get('request_count')
        attempt=remote.get('attempt') or {}
        proof=remote.get('stop_proof') or {}
        valid = (evidence.get('job_id') == remote.get('job_id') and remote.get('stop_proven') is True
                 and evidence.get('stop_proven') is True and proof.get('stop_proven') is True
                 and evidence.get('attempt_id')==attempt.get('attempt_id')==proof.get('attempt_id')
                 and bool(attempt.get('attempt_id')) and type(attempt.get('fence')) is int
                 and evidence.get('fence')==attempt['fence']==proof.get('fence')
                 and evidence.get('authoritative') is True and evidence.get('all_attempts') is True
                 and evidence.get('completeness') == 'complete' and type(count) is int and count >= 0
                 and evidence.get('model_limits_verified') is True
                 and evidence.get('model_limits') == remote.get('model_limits')
                 == dict(max_requests=call['reserved']['requests'],
                         max_output_tokens=_load(db,job['canvas_budget_id'])[0]['max_output_tokens_per_request']))
        if renders:
            # The author host's render ceiling is per attempt. Additional
            # attempts need their own complete host accounting before reuse.
            valid = valid and evidence.get('attempt_count') == 1
        if seconds is None:
            # Charge the admitted wall-time ceiling unless a trustworthy
            # elapsed time is exposed. Never convert absent time to zero.
            seconds = call['reserved']['seconds']
        require(type(seconds) in (int,float) and math.isfinite(seconds) and seconds >= 0,
                'canvas_budget_usage_unknown',409)
        actual = dict(tasks=call['reserved']['tasks'],requests=count if valid else None,
                      renders=renders,images=images,seconds=seconds)
        cost = evidence.get('reported_cost')
        actual['cost_usd'] = (cost if evidence.get('cost_status') == 'known'
            and evidence.get('currency') == 'USD' and type(cost) in (int,float)
            and math.isfinite(cost) and cost >= 0 else None)
        valid = valid and all(actual[k] <= call['reserved'][k] for k in FIELDS)
        call.update(state='settled' if valid else 'unknown',job_id=remote.get('job_id'),
                    evidence_sha256=digest(evidence),resource_accounting=dict(
                        requests='verified_supplier_actual',seconds='charged_authorized_upper_bound',
                        renders='charged_authorized_upper_bound',images='charged_authorized_upper_bound'))
        if valid:
            call['actual'] = actual
        db.execute('UPDATE canvas_budget_calls SET document=? WHERE account=? AND operation=?',
                   (json.dumps(call),job['canvas_budget_id'],operation))


def settle_render(studio, job, operation, result, *, frames, evidence):
    """Rendering has no model requests; require measured renderer usage too."""
    if job.get('canvas_budget_id'):
        with studio.store.transaction() as db:
            row=db.execute('SELECT document FROM canvas_budget_calls WHERE account=? AND operation=?',
                           (job['canvas_budget_id'],operation)).fetchone()
            require(row,'canvas_budget_changed',409)
            call=json.loads(row[0])
            verified=(type(result.get('sha256')) is str and len(result['sha256'])==64
                and evidence.get('sampling_id') and evidence.get('manifest_sha256')
                and len(evidence.get('image_sha256s',[]))==len(frames)
                and len(frames)<=call['reserved']['images'] and call['reserved']['renders']==1
                and call['reserved']['requests']==0 and call['reserved']['tasks']==0)
            call.update(state='settled' if verified else 'unknown',media_sha256=result.get('sha256'),
                        evidence_sha256=digest(evidence))
            if verified:
                call['actual']=dict(tasks=0,requests=0,renders=1,images=len(frames),
                    seconds=call['reserved']['seconds'],cost_usd=None)
                call['time_accounting']='charged_authorized_upper_bound'
            else:
                call['reason']='renderer_usage_unavailable'
            db.execute('UPDATE canvas_budget_calls SET document=? WHERE account=? AND operation=?',
                       (json.dumps(call),job['canvas_budget_id'],operation))

def reserve_parallel(studio, job, operations):
    """Admit an entire frozen independent-author group atomically before submission.

    This is the only exception to serial unknown-usage admission: both requests
    share one known, bounded grant and neither consumes the other's output.
    """
    account = job.get('canvas_budget_id')
    require(account, 'canvas_budget_required', 403)
    with studio.store.transaction() as db:
        grant, calls = _load(db, account)
        old = {c['operation']:c for c in calls}
        names = {name for name,_ in operations}
        require(len(names)==len(operations), 'canvas_budget_changed',409)
        pending = [c for c in calls if c['state']=='unknown' or
                   c['state']!='settled' and c['operation'] not in names]
        require(not pending, 'canvas_budget_usage_unknown',409)
        state=snapshot(db,account)
        require(grant['cost_usd'] is None, 'canvas_budget_cost_limit_unavailable',409)
        new=[]
        for name,resources in operations:
            reserved=dict(tasks=1,requests=grant['max_requests_per_task'],**{k:v for k,v in resources.items() if k!='requests'})
            reserved['requests']=resources.get('requests',grant['max_requests_per_task'])
            require(type(reserved['requests']) is int and 1<=reserved['requests']<=grant['max_requests_per_task'],
                    'canvas_budget_changed',409)
            fp=digest([name,reserved,False])
            row=db.execute('SELECT fingerprint FROM canvas_budget_calls WHERE account=? AND operation=?',
                           (account,name)).fetchone()
            if row:
                require(row[0]==fp,'idempotency_conflict',409)
            else:
                new.append((name,fp,dict(operation=name,state='reserved',reserved=reserved)))
        hold={k:grant['recovery'][k]+grant['final_review'][k] for k in FIELDS}
        require(all(sum(c['reserved'][k] for _,_,c in new)+hold[k]<=state['remaining'][k]
                    for k in FIELDS),'canvas_budget_exhausted',409)
        db.executemany('INSERT INTO canvas_budget_calls VALUES(?,?,?,?)',
                       [(account,name,fp,json.dumps(call)) for name,fp,call in new])
