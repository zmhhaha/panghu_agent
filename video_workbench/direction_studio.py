"""Reconcile paid creative work with explicit authorization and immutable adopted inputs."""
import json
import logging
import os
import threading
import time
from typing import Literal
from uuid import uuid4

from pydantic import Field
from agent_service.contracts import ServiceError, digest
from .film_direction import Strict, inputs, validate, require_character_work
from .production_layers import require
from .canvas_budget import Authorization as CanvasBudgetAuthorization
from .canvas_director import Decision as CanvasDecision


class Submission(Strict):
    publish_cast: bool = False
    expected_revision: int = Field(ge=1)
    creation_method: Literal['structured','canvas-author'] = 'structured'
    approve_canvas: bool = False
    approve_review: bool = False
    approve_supplement: bool = False
    canvas_budget: CanvasBudgetAuthorization | None = None
    canvas_candidates: Literal[1,2] = 1
    director_policy: Literal['manual','keep','return','derive','evidence'] = 'manual'
    director_scope: list[Literal['expression','body','contact','whole']] | None = None


class CanvasApproval(Strict):
    approve: bool
    character_sha256: str = Field(pattern='^[a-f0-9]{64}$')
    review_sha256: str = Field(pattern='^[a-f0-9]{64}$')


def adopted_direction(project):
    frozen = (project.get('joint_plan') or {}).get('direction')
    if frozen is None:
        return None
    require(type(frozen) is dict and set(frozen) == {'plan','lead','depth','reason','sha256'}
            and digest({k:v for k,v in frozen.items() if k!='sha256'}) == frozen['sha256'],
            'direction_changed',409)
    plan = validate(frozen['plan'],inputs(project),frozen['lead'])
    depth = 'performance' if frozen['lead'] else ('assets' if plan['guide']['assets'] else 'direct')
    require(depth==frozen['depth'], 'direction_changed',409)
    # Validation may normalize 0 to 0.0. Retain the exact bytes signed at adoption.
    require(plan == frozen['plan'], 'direction_changed',409)
    return frozen


class DirectionStudio:
    def __init__(self, store, studies, *, film=None, canvas_candidates_enabled=None):
        self.film = film
        self.canvas_candidates_enabled = (os.environ.get("VIDEO_CANVAS_CANDIDATES_ENABLED", "1") == "1"
                                          if canvas_candidates_enabled is None else bool(canvas_candidates_enabled))
        self.sampler = None
        self.store, self.studies = store, studies
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.worker = None
        with store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS film_directions (
                id TEXT PRIMARY KEY,owner TEXT,project TEXT,idem TEXT,fingerprint TEXT,
                document TEXT,status TEXT,next_check REAL,claim TEXT,UNIQUE(owner,idem))""")
            db.execute('CREATE INDEX IF NOT EXISTS film_directions_queue ON film_directions(status,next_check)')
            db.execute('CREATE INDEX IF NOT EXISTS film_directions_project ON film_directions(owner,project)')
            from .canvas_review import initialize
            initialize(db)
            from .canvas_budget import initialize as initialize_budget
            initialize_budget(db)
            db.execute('''CREATE TABLE IF NOT EXISTS canvas_director_decisions(
                owner TEXT NOT NULL,idem TEXT NOT NULL,direction TEXT NOT NULL,fingerprint TEXT NOT NULL,
                result_id TEXT NOT NULL,document TEXT NOT NULL,PRIMARY KEY(owner,idem))''')
            db.execute('''CREATE TABLE IF NOT EXISTS canvas_director_heads(
                root TEXT PRIMARY KEY,current_id TEXT NOT NULL,last_valid_id TEXT)''')

    @staticmethod
    def _view(job, source):
        view = dict(job, current=job['source_sha256'] == digest(source))
        if job.get('canvas_candidates'):
            from .canvas_candidates import public
            view['canvas_candidates']=public(job['canvas_candidates'])
        if 'commission' in view:
            view['commission'] = {k:v for k,v in job['commission'].items() if k != 'request'}
            for key in ('review_bindings','canvas_observations','canvas_consent','canvas_lock'):
                view.pop(key,None)
            if job.get('canvas_review'):
                review = job['canvas_review']
                view['review_sha256'] = digest(review)
                view['canvas_review'] = {k:review[k] for k in ('passed','decision','issues','supplement_error','supplement_frames',
                    'director_recommendation','director_wait_reason') if k in review}
                for stage in ('blind','context','supplement'):
                    if stage in review:
                        view['canvas_review'][stage] = review[stage]['result']
            if job.get('director_decision'):
                view['director_decision']={k:v for k,v in job['director_decision'].items()
                                           if k not in ('source_snippets','source_ranges')}
            if job.get('rollback_selection'):
                selection=dict(job['rollback_selection'])
                selection['decision']={k:v for k,v in selection['decision'].items()
                                       if k not in ('source_snippets','source_ranges')}
                view['rollback_selection']=selection
        return view

    def _view_with_budget(self,db,job,source):
        view=self._view(job,source)
        if job.get('commission'):
            from .canvas_director import head
            current,last=head(db,job)
            if current==job['id'] and job.get('canvas_review',{}).get('passed') is True:
                last=job['id']
            view.update(is_head=current==job['id'],last_valid_direction_id=last)
            view['review_sha256']=digest(job.get('canvas_review') or {})
            if not view.get('character_sha256') and job.get('parent_character_sha256'):
                view['character_sha256']=job['parent_character_sha256']
        if job.get('canvas_budget_id'):
            from .canvas_budget import snapshot
            view['canvas_budget']=snapshot(db,job['canvas_budget_id'])
        return view

    def list(self, owner, pid):
        with self.store.transaction() as db:
            source = inputs(self.store._project(db, owner, pid))
            return [self._view_with_budget(db,json.loads(row[0]), source) for row in db.execute(
                'SELECT document FROM film_directions WHERE owner=? AND project=? ORDER BY rowid DESC LIMIT 40',
                (owner, pid))]

    def create(self, owner, pid, body, idem):
        body = Submission.model_validate(body).model_dump()
        authorization=body.pop('canvas_budget')
        count=body.get('canvas_candidates',1)
        if count==1:
            body.pop('canvas_candidates',None)
        else:
            require(body['creation_method']=='canvas-author' and body['approve_review']
                    and authorization is not None,'canvas_candidates_authorization_required',403)
        policy=body.get('director_policy','manual')
        if policy=='manual':
            body.pop('director_policy')
        if body.get('director_scope') is None:
            body.pop('director_scope')
        require(policy not in ('return','derive','evidence') or authorization is not None
                and body.get('director_scope')==['whole'], 'canvas_director_authorization_required',403)
        require(authorization is None or body['creation_method']=='canvas-author'
                and body['approve_review'], 'direction_canvas_consent_invalid',422)
        require(policy=='manual' or body['creation_method']=='canvas-author' and body['approve_review'],
                'direction_canvas_consent_invalid',422)
        if body['approve_supplement']:
            require(body['creation_method']=='canvas-author' and body['approve_review'],
                    'direction_canvas_consent_invalid',422)
        else:
            del body['approve_supplement']
        if not body['approve_review']:
            del body['approve_review']
        if body['creation_method'] == 'structured':
            require(not body['approve_canvas'] and not body.get('approve_review'), 'direction_canvas_consent_invalid', 422)
            # Retain the original request fingerprint for historical journals.
            del body['creation_method'], body['approve_canvas']
        fp = digest([pid,body] if authorization is None else [pid,body,authorization])
        with self.store.transaction() as db:
            project = self.store._project(db,owner,pid)
            source = inputs(project)
            row = db.execute('SELECT fingerprint,document FROM film_directions WHERE owner=? AND idem=?',
                             (owner,idem)).fetchone()
            if row:
                require(fp == row[0], 'idempotency_conflict', 409)
                return self._view_with_budget(db,json.loads(row[1]), source)
            require(project.get('workflow_brief_visual_cast') != 'none', 'direction_plan_required', 409)
            self.store._revision(project,body.pop('expected_revision'))
            direction = adopted_direction(project)
            require(source['version'] and source['scenes'] and direction and direction['depth']=='performance',
                    'direction_plan_required', 409)
            require(not project.get('workflow_needs_plan'), 'direction_changed',409)
            if project.get('workflow_mode') == 'automatic':
                require(body['publish_cast'] == project.get('auto_publish_cast',False)
                        and idem == 'formal-direction:' + pid + ':' + source['version'],
                        'direction_automatic_consent_required',403)
            require(not db.execute("SELECT 1 FROM film_directions WHERE owner=? AND project=? "
                "AND status IN ('active','working')", (owner,pid)).fetchone(), 'direction_busy',409)
            for pending in db.execute("SELECT document FROM film_directions WHERE owner=? AND project=? "
                                      "AND status='awaiting_review'", (owner,pid)):
                require(json.loads(pending[0])['source_sha256'] != digest(source), 'direction_busy', 409)
            plan = direction['plan']
            intent = dict(body,brief=plan['guide']['style'],lead=direction['lead'])
            job = dict(id=uuid4().hex, source_sha256=digest(source), intent=intent, phase='artwork',
                       plan=plan,plan_sha256=digest(plan),direction_sha256=direction['sha256'],
                       version=source['version'], status='active', created=time.time())
            if body.get('creation_method') == 'canvas-author':
                from .canvas_commission import freeze
                freeze(db, self, owner, project, direction, job)
                if body.get('approve_review'):
                    budget=job['commission']['budget']
                    budget['reviews']=2
                    if body.get('approve_supplement'):
                        budget.update(reviews=3,supplement_renders=1,supplement_frames=24)
                    job.update(phase='canvas_prepare',commission_sha256=digest(job['commission']))
                if authorization is not None:
                    from .canvas_budget import freeze as freeze_budget
                    freeze_budget(db,owner,pid,job,authorization)
                if count==2:
                    require(getattr(self,'canvas_candidates_enabled',True),'canvas_candidates_disabled',409)
                    from .canvas_candidates import freeze as freeze_candidates
                    final=authorization['final_review']
                    timeout=self.studies.agent.gateway.task_timeout_seconds if self.studies.agent else 1200
                    minimum=dict(tasks=3,requests=3*authorization['max_requests_per_task'],renders=4,
                                 images=26,seconds=3600+2*timeout)
                    require(all(final[k]>=v for k,v in minimum.items()),
                            'canvas_candidates_final_budget_required',403)
                    freeze_candidates(job)
            db.execute("INSERT INTO film_directions VALUES(?,?,?,?,?,?,'active',0,NULL)",
                       (job['id'],owner,pid,idem,fp,json.dumps(job)))
        self.wake.set()
        with self.store.transaction() as db:
            return self._view_with_budget(db,job,source)

    def decide_canvas(self,owner,pid,key,body,idem):
        from .canvas_director import decide
        return decide(self,owner,pid,key,body,idem)

    def abandon(self,owner,pid,key):
        with self.store.transaction() as db:
            source = inputs(self.store._project(db,owner,pid))
            row = db.execute('SELECT document FROM film_directions WHERE owner=? AND project=? AND id=?',
                             (owner,pid,key)).fetchone()
            require(row, 'direction_not_found',404)
            job = json.loads(row[0])
            pending = (job['phase']=='publication' and job['status'] in ('active','abandoned')
                       or job['phase'] in ('canvas_review','canvas_candidate_selection')
                       and job['status'] in ('awaiting_review','abandoned'))
            require(self.store._project(db,owner,pid).get('workflow_mode')!='automatic'
                    and pending and not job['intent']['publish_cast'], 'direction_not_pending',409)
            job.update(status='abandoned')
            if job.get('canvas_review'):
                job['human_rejection']=True
            db.execute("UPDATE film_directions SET status='abandoned',document=?,claim=NULL WHERE id=?",
                       (json.dumps(job),key))
            return self._view_with_budget(db,job,source)

    def approve_canvas(self,owner,pid,key,approval,idem):
        with self.store.transaction() as db:
            project=self.store._project(db,owner,pid)
            source=inputs(project)
            require_character_work(project)
            row=db.execute('SELECT document FROM film_directions WHERE id=? AND owner=? AND project=?',
                           (key,owner,pid)).fetchone()
            require(row,'direction_not_found',404)
            job=json.loads(row[0])
            review=job.get('canvas_review') or {}
            require(project.get('workflow_mode')!='automatic' and not project.get('workflow_needs_plan')
                    and digest(source)==job['source_sha256'] and not job.get('human_rejection')
                    and approval.approve and review.get('passed') is True and review.get('decision')=='keep'
                    and job['character_sha256']==approval.character_sha256 and approval.review_sha256==digest(review),
                    'direction_canvas_approval_required',409)
            from .canvas_director import head
            require(head(db,job)[0]==key,'canvas_director_stale_parent',409)
            if job.get('canvas_consent'):
                require(job['canvas_consent']['key']==idem or job['status']=='failed','idempotency_conflict',409)
                if job['status']!='failed':
                    return self._view_with_budget(db,job,source)
                require(job['phase']=='canvas_publication','direction_not_pending',409)
            else:
                require(job['phase']=='canvas_review' and job['status']=='awaiting_review','direction_not_pending',409)
                job['canvas_consent']=dict(approval.model_dump(),key=idem)
            job.pop('error',None)
            job.update(status='active',phase='canvas_publication')
            db.execute("UPDATE film_directions SET status='active',document=?,next_check=0,claim=NULL WHERE id=?",
                       (json.dumps(job),key))
        self.wake.set()
        with self.store.transaction() as db:
            return self._view_with_budget(db,job,source)

    def freeze(self, owner, pid, key):
        with self.store.transaction() as db:
            source = inputs(self.store._project(db, owner, pid))
            row = db.execute('SELECT document FROM film_directions WHERE owner=? AND project=? AND id=?',
                             (owner,pid,key)).fetchone()
            require(row, 'direction_not_found',404)
            job = json.loads(row[0])
            require(job['status'] == 'ready' and digest(source) == job['source_sha256']
                    and digest(job['plan']) == job['plan_sha256'], 'direction_changed',409)
            if job.get('commission'):
                from .canvas_director import head
                require(head(db,job)[0]==key,'canvas_director_stale_parent',409)
            require(bool(job.get('candidate_id')) == bool(job['intent']['lead']), 'direction_cast_required',409)
            require(validate(job['plan'],source,job['intent']['lead']) == job['plan'], 'direction_changed',409)
            return job['plan'], job.get('candidate_id')

    def _advance(self, owner, pid, job, source):
        require(job['source_sha256'] == digest(source), 'direction_changed',409)
        intent = job['intent']
        if job['phase']=='canvas_candidates':
            from .canvas_candidates import advance as advance_candidates
            return advance_candidates(self,owner,pid,job)
        if intent.get('creation_method') == 'canvas-author':
            require(digest(job['commission'])==job['commission_sha256'],'direction_canvas_changed',409)
            if job['phase']=='canvas_author':
                from .canvas_commission import advance
                advance(self, owner, pid, job)
                if job['status']=='awaiting_review' and intent.get('approve_review'):
                    job.update(status='active',phase='canvas_evidence')
                return
            from .canvas_review import advance
            return advance(self,owner,pid,job)
        brief = intent['lead'] + '\n' + job['plan']['guide']['style']
        phase = job['phase']
        art = phase == 'artwork'
        if phase == 'publication':
            if intent['publish_cast']:
                self.studies.publish(owner,pid,job['perform_id'],job['candidate_id'])
            else:
                with self.store.transaction() as db:
                    study = self.studies._get(db,owner,pid,job['perform_id'])
                if not study['selected_candidate_id']:
                    return
                require(study['selected_candidate_id'] == job['candidate_id'], 'direction_changed',409)
            job.update(status='ready', phase='ready')
            return
        if phase + '_id' not in job:
            body = dict(brief=brief, mode=phase, count=2 if art else 1)
            if not art:
                row = next(r for r in job['plan']['scenes'] if r['actor'])
                body.update(base_candidate_id=job['artwork_candidate'],
                            story_action=row['action'] + '\n' + row['blocking'])
            study = self.studies.create(owner,pid,body,'director:' + job['id'] + ':' + phase)
            job[phase + '_id'] = study['id']
            return
        with self.store.transaction() as db:
            study = self.studies._get(db,owner,pid,job[phase + '_id'])
        if study['status'] in ('queued','running'):
            return
        passed = [c for c in study['candidates'] if c['review']['passed'] and c['geometry']['passed']]
        require(study['status'] == 'completed' and passed, study.get('error') or 'direction_cast_failed',409)
        # Prefer a clean pass, with stable order for equal results.
        selected = min(passed,key=lambda c: (c['repair_failed'], c['revisions']))
        if art:
            job.update(artwork_candidate=selected['id'],phase='perform')
        else:
            job.update(candidate_id=selected['id'],phase='publication')

    def step(self):
        claim = uuid4().hex
        with self.store.transaction() as db:
            row = db.execute("SELECT owner,project,document,status FROM film_directions WHERE status IN "
                             "('active','working') AND next_check<=? ORDER BY next_check,rowid LIMIT 1",
                             (time.time(),)).fetchone()
            if not row:
                return False
            owner,pid,raw,status = row
            job = json.loads(raw)
            db.execute("UPDATE film_directions SET status='working',claim=?,next_check=? WHERE id=?",
                       (claim,time.time()+3600,job['id']))
        before = job['phase']
        images = None
        try:
            # Do not replay an interrupted external publication.
            if status == 'working' and before in ('canvas_supplement','canvas_recheck'):
                raise ServiceError('canvas_followup_interrupted',409)
            require(status != 'working' or before in ('artwork','perform','canvas_author','canvas_prepare',
                    'canvas_evidence','canvas_publication','canvas_candidates'), 'direction_interrupted',409)
            with self.store.transaction() as db:
                project = self.store._project(db,owner,pid)
                source = inputs(project)
                direction = adopted_direction(project)
                require(direction and direction['sha256'] == job['direction_sha256']
                        and digest(direction['plan']) == job['plan_sha256'] == digest(job['plan'])
                        and direction['lead'] == job['intent']['lead']
                        and not project.get('workflow_needs_plan'), 'direction_changed',409)
                if before.startswith('canvas_'):
                    from .canvas_commission import _unlocked
                    require(project.get('workflow_mode') != 'automatic', 'direction_canvas_consent_required', 403)
                    ignored=[]
                    if job.get('parent_direction_id'):
                        from .canvas_director import _ancestry
                        ignored=_ancestry(db,owner,pid,job)
                    if job.get('canvas_budget_id') or job.get('rollback_selection'):
                        root=job.get('root_direction_id',job['id'])
                        for row in db.execute('SELECT document FROM film_directions WHERE owner=? AND project=?',(owner,pid)):
                            relative=json.loads(row[0])
                            if relative.get('root_direction_id',relative['id'])==root and relative['id']!=job['id']:
                                ignored.append(relative['id'])
                    _unlocked(db, owner, project, direction,ignore_direction_ids=ignored)
                if project.get('workflow_mode') == 'automatic':
                    require(job['intent']['publish_cast'] == project.get('auto_publish_cast',False),
                            'direction_automatic_consent_required',403)
            images=self._advance(owner,pid,job,source)
        except ServiceError as exc:
            job.update(status='failed', error=exc.code)
        except Exception as exc:
            logging.warning('Film direction %s: %s', job['id'], type(exc).__name__)
            job.update(status='failed', error='direction_failed')
        if before in ('canvas_supplement','canvas_recheck') and job['status']=='failed':
            job['canvas_review'].update(passed=False,decision='observe',supplement_error=job.pop('error'))
            job.update(status='awaiting_review',phase='canvas_review')
        with self.store.transaction() as db:
            delay = (4 if before == job['phase'] else 0)
            saved=db.execute("UPDATE film_directions SET status=?,document=?,claim=NULL,next_check=? WHERE id=? AND claim=?",
                       (job['status'],json.dumps(job),time.time()+delay,job['id'],claim))
            if saved.rowcount and images:
                db.executemany('INSERT INTO canvas_review_sheets(direction,view,sha,content) VALUES(?,?,?,?)',
                               [(job['id'],view,job['canvas_images'][view],raw) for view,raw in images.items()])
        if saved.rowcount and job['status']=='awaiting_review' and job['phase']=='canvas_review':
            from .canvas_director import automatic,decide
            body=automatic(self,owner,pid,job)
            if body:
                try:
                    decide(self,owner,pid,job['id'],body,'canvas-auto-director:'+job['id'],automatic=True)
                except ServiceError as exc:
                    # Evidence and the last viewable version remain available.
                    # Never retry uncertain paid work under another key.
                    with self.store.transaction() as db:
                        row=db.execute('SELECT document FROM film_directions WHERE id=?',(job['id'],)).fetchone()
                        current=json.loads(row[0])
                        current['director_error']=exc.code
                        db.execute('UPDATE film_directions SET document=? WHERE id=?',(json.dumps(current),job['id']))
        return True

    def start(self):
        def work():
            while not self.stopping.is_set():
                self.wake.clear()
                try:
                    if self.step():
                        continue
                except Exception:
                    logging.exception('Direction worker could not reconcile')
                self.wake.wait(4)
        self.stopping.clear()
        self.worker = threading.Thread(target=work,daemon=True,name='film-direction')
        self.worker.start()

    def stop(self):
        self.stopping.set()
        self.wake.set()
        if self.worker:
            self.worker.join(timeout=3)


def register_routes(app, studio, identity, human_mutation, idempotency):
    from fastapi import Depends, Header
    path = '/api/v1/projects/{project_id}/directions'

    @app.get(path)
    @app.get('/api/projects/{project_id}/directions')
    def directions(project_id: str, owner=Depends(identity)):
        return dict(items=studio.list(owner,project_id))

    @app.post(path, status_code=202)
    @app.post('/api/projects/{project_id}/directions', status_code=202)
    def create(project_id: str, body: Submission, owner=Depends(human_mutation),
               key: str | None=Header(default=None, alias='Idempotency-Key')):
        return studio.create(owner,project_id,body.model_dump(),idempotency(key))

    @app.post(path+'/{job_id}/abandon')
    @app.post('/api/projects/{project_id}/directions/{job_id}/abandon')
    def abandon(project_id: str, job_id: str, owner=Depends(human_mutation),
                key: str | None=Header(default=None, alias='Idempotency-Key')):
        idempotency(key)
        return studio.abandon(owner,project_id,job_id)

    @app.get(path+'/{job_id}/canvas/{view}.png')
    def sheet(project_id:str, job_id:str, view:Literal['blind','context','supplement','comparison'], owner=Depends(identity)):
        from fastapi import Response
        from .canvas_review import load_sheet
        return Response(load_sheet(studio,owner,project_id,job_id,view),media_type='image/png',
                        headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    @app.post(path+'/{job_id}/canvas/publish',status_code=202)
    def publish(project_id:str,job_id:str,body:CanvasApproval,owner=Depends(human_mutation),
                key: str | None=Header(default=None, alias='Idempotency-Key')):
        return studio.approve_canvas(owner,project_id,job_id,body,idempotency(key))

    @app.post(path+'/{job_id}/canvas/decision',status_code=202)
    def canvas_decision(project_id:str,job_id:str,body:CanvasDecision,owner=Depends(human_mutation),
                        key: str | None=Header(default=None,alias='Idempotency-Key')):
        return studio.decide_canvas(owner,project_id,job_id,body,idempotency(key))

    from .canvas_candidates import Selection as CanvasCandidateSelection

    @app.post(path+'/{job_id}/canvas/candidates/selection',status_code=202)
    def candidate_selection(project_id:str,job_id:str,body:CanvasCandidateSelection,
                            owner=Depends(human_mutation),
                            key: str | None=Header(default=None,alias='Idempotency-Key')):
        from .canvas_candidates import select
        return select(studio,owner,project_id,job_id,body,idempotency(key))

    @app.get(path+'/{job_id}/canvas/candidates/{candidate_id}/blind.png')
    def candidate_sheet(project_id:str,job_id:str,candidate_id:str,owner=Depends(identity)):
        from fastapi import Response
        from .canvas_candidates import load_sheet
        return Response(load_sheet(studio,owner,project_id,job_id,candidate_id),media_type='image/png',
                        headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})

    @app.get(path+'/{job_id}/canvas/source')
    def canvas_source(project_id:str,job_id:str,owner=Depends(identity)):
        from .canvas_director import source
        return source(studio,owner,project_id,job_id)


# Candidate selection is separate from immutable-asset publication consent.
