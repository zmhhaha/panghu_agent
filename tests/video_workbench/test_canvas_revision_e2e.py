"""Offline HTTP -> real module persistence -> independent comparison -> rollback."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_film_module_mixed_contract as contract
from agent_service.skill_tool_evidence import SkillToolObserver
from video_workbench import canvas_budget, canvas_review
from video_workbench.art_agent import ArtAgent
from video_workbench.direction_studio import register_routes
from video_workbench.film_creation_workflow import FilmCreationWorkflow
from test_canvas_budget_integration import quota, usage
from test_canvas_commission import OWNER, env
from test_canvas_review import evidence as review_evidence
from test_canvas_revision_store_wire import make_film_pair


def test_http_derive_review_and_rollback_with_real_module_store(env,monkeypatch):
    state=make_film_pair(env)
    studio,pid,initial=state['studio'],state['pid'],state['job']
    package,views=state['parent'],state['views']
    parent_id=initial['id']; version=state['pending']['id']
    parent_op=env.creation.operation('module',version)
    images,obs=canvas_review.sheets(views,dict(input_sha256=package['input_sha256'],
        character_sha256=views['source_sha256']),'synthetic-parent',state['doc']['art_direction']['character_windows'])
    ArtAgent(env.store,None)
    with env.store.transaction() as db:
        raw=db.execute('SELECT document FROM film_directions WHERE id=?',(parent_id,)).fetchone()[0]
        parent=json.loads(raw)
        parent.update(status='awaiting_review',phase='canvas_review',canvas_version_id=parent_op['version_id'],
            canvas_operation_id=version,input_sha256=package['input_sha256'],character_sha256=views['source_sha256'],
            canvas_observations=obs,canvas_images={name:sha256(image).hexdigest() for name,image in images.items()},
            review_bindings={'artwork':{},'perform':{}})
        parent['review_binding_sha256']=digest(parent['review_bindings'])
        parent['intent']['approve_review']=True
        parent['commission']['budget']['reviews']=2
        parent['commission_sha256']=digest(parent['commission'])
        review=dict(passed=True,decision='keep',issues=[],character_sha256=parent['character_sha256'],
                    input_sha256=parent['input_sha256'])
        for stage,mode in [('blind','art-review'),('context','performance-review')]:
            checksum=parent['canvas_images'][stage]
            result=dict(summary='【风格评分 3/3/3】成立',passed=True,issues=[])
            receipt=dict(job_id='parent-'+stage,operation_id='parent-op-'+stage,mode=mode,skill_sha256='a'*64,
                model_image_evidence={'images':[dict(model_request_completed=True,sha256=checksum)]})
            review[stage]=dict(result=result,receipt=receipt,sheet_sha256=checksum)
            db.execute('INSERT INTO art_studio_calls VALUES(?,?,?,?,?,?,?,?,?)',
                (receipt['operation_id'],parent_id,mode,'b'*64,'a'*64,receipt['job_id'],'completed',digest(result),digest(receipt)))
            db.execute('INSERT INTO canvas_review_sheets VALUES(?,?,?,?)',(parent_id,stage,checksum,images[stage]))
        parent['canvas_review']=review
        grant=dict(limits=quota(10,20,12,100,10000),final_review=quota(1,2,1,2,30),
            recovery=quota(1,2,1,2,30),max_requests_per_task=2,max_output_tokens_per_request=1000)
        canvas_budget.freeze(db,OWNER,pid,parent,grant)
        db.execute("UPDATE film_directions SET status='awaiting_review',document=? WHERE id=?",(json.dumps(parent),parent_id))

    returned_views={'synthetic-parent':views}
    class AgentBoundary:
        profile='video.animation-film-module.v2'; profile_revision='2'
        client=None
        def __init__(self): self.client=self
        def preflight(self,*args): return None
        def for_profile_revision(self,*args): return self
        def with_model_limits(self,*args): return self
        def character_views(self,key): return deepcopy(returned_views[key])
        def get_job(self,key): return usage(key)
    gateway=AgentBoundary()
    studio.film=FilmCreationWorkflow(env.creation,gateway,env.adapter,object(),enabled=True,render_readiness=lambda:True)
    studio.studies.agent=SimpleNamespace(gateway=SimpleNamespace(task_timeout_seconds=30))
    monkeypatch.setattr(canvas_review,'validate_binding',lambda binding,**kwargs:binding)
    review_calls=[]
    def review_execute(self,mode,prompt,task,image):
        name='child-'+mode; checksum=sha256(image).hexdigest(); review_calls.append((mode,task,image))
        result=dict(summary='【风格评分 3/3/3】通过',passed=True,issues=[])
        receipt=dict(job_id=name,operation_id=name,mode=mode,skill_sha256='a'*64,
            model_image_evidence={'images':[dict(model_request_completed=True,sha256=checksum)]},usage_receipt=usage(name))
        with env.store.transaction() as db:
            db.execute('INSERT INTO art_studio_calls VALUES(?,?,?,?,?,?,?,?,?)',
                (name,self.study,mode,'b'*64,'a'*64,name,'completed',digest(result),digest(receipt)))
        return result,receipt
    monkeypatch.setattr(canvas_review.Commission,'execute',review_execute)
    from fastapi.responses import JSONResponse
    app=FastAPI()
    @app.exception_handler(ServiceError)
    async def service_error(request,exc):
        return JSONResponse(status_code=exc.status,content={'detail':{'code':exc.code}})
    register_routes(app,studio,lambda:OWNER,lambda:OWNER,lambda key:key)
    root=f'/api/v1/projects/{pid}/directions'
    body=dict(action='derive',character_sha256=parent['character_sha256'],review_sha256=digest(review),
              motivation='改善实景',scope=['whole'])
    with TestClient(app) as client:
        response=client.post(root+'/'+parent_id+'/canvas/decision',json=body,headers={'Idempotency-Key':'derive-e2e'})
        assert response.status_code==202,response.text
        child_id=response.json()['id']
        assert studio.step()
        child=next(row for row in studio.list(OWNER,pid) if row['id']==child_id)
        assert child['status']=='active',child.get('error')
        op=env.creation.operation('module',child['canvas_operation_id'])
        prepared=env.creation.prepare_module(op['id'],env.adapter); document=prepared['document']
        delivery=env.adapter.freeze(OWNER,'video-film-module:'+op['id'],op['document']['core_task'],['canvas'])
        observer=SkillToolObserver(delivery['catalog'],delivery['packages'],input_sha256=digest(document))
        proof=observer.finish(str(uuid4()))
        raw=deepcopy(state['raw']); raw['input_sha256']=digest(document)
        raw['module']['files'][state['actor']]=state['source'].replace('5,5','6,5')
        result=contract.normalize_agent_result(raw,document,tool_evidence_sha256=proof['sha256'])
        env.creation.update_operation('module',op['id'],job_id='synthetic-child')
        complete=env.creation.complete_module(op['id'],dict(result=result,evidence=proof,skill_delivery=delivery))
        child_package=env.creation.module_package(OWNER,complete['version_id'])
        after=review_evidence(dict(job_id='synthetic-child',input_sha256=digest(document)),document['art_direction']['character_windows'])
        after['source_sha256']=child_package['result']['module']['files_sha256'][state['actor']]
        for view in after['views']: view['source_sha256']=after['source_sha256']
        returned_views['synthetic-child']=after
        for _ in range(4):
            with env.store.transaction() as db: db.execute('UPDATE film_directions SET next_check=0 WHERE id=?',(child_id,))
            assert studio.step()
        child=next(row for row in studio.list(OWNER,pid) if row['id']==child_id)
        assert child['status']=='awaiting_review' and child['canvas_review']['passed'],child
        assert review_calls[0][1]=={} and review_calls[1][1]['parent_comparison']['parent_direction_id']==parent_id
        assert len(review_calls)==2 and sha256(review_calls[1][2]).hexdigest()==child['canvas_images']['comparison']
        rollback=dict(action='rollback',character_sha256=child['character_sha256'],review_sha256=child['review_sha256'],
                      motivation='保留原稿',target_direction_id=parent_id)
        response=client.post(root+'/'+child_id+'/canvas/decision',json=rollback,headers={'Idempotency-Key':'rollback-e2e'})
        assert response.status_code==202,response.text
        assert response.json()['id']==parent_id and response.json()['canvas_review']['passed']
        publish=dict(approve=True,character_sha256=parent['character_sha256'],review_sha256=digest(review))
        old=client.post(root+'/'+child_id+'/canvas/publish',json=dict(approve=True,
            character_sha256=child['character_sha256'],review_sha256=child['review_sha256']),
            headers={'Idempotency-Key':'old-head'})
        assert old.status_code>=400
        chosen=client.post(root+'/'+parent_id+'/canvas/publish',json=publish,headers={'Idempotency-Key':'fresh-approval'})
        assert chosen.status_code==202,chosen.text
