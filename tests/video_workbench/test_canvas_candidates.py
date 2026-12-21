"""Offline real workbench -> module store -> independent drafts -> explicit promotion."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from agent_service.contracts import ServiceError,digest
from agent_service.profiles import video_animation_film_module_mixed_contract as contract
from agent_service.skill_tool_evidence import SkillToolObserver
from video_workbench import canvas_candidates as candidates,canvas_review,canvas_budget
from video_workbench.art_agent import ArtAgent,Commission
from video_workbench.film_creation_workflow import FilmCreationWorkflow
from test_canvas_budget_integration import quota,usage
from test_canvas_commission import OWNER,env,setup_project,children
from test_canvas_review import evidence as review_evidence


def grant():
    return dict(limits=quota(12,24,12,100,20000),final_review=quota(3,6,4,26,4000),
        recovery=quota(1,2,1,2,30),max_requests_per_task=2,max_output_tokens_per_request=1000)


def tick(env,studio,key):
    with env.store.transaction() as db:
        db.execute('UPDATE film_directions SET next_check=0 WHERE id=?',(key,))
    assert studio.step()
    state=studio.list(OWNER,env.project['id'])[0]
    assert state['status']!='failed',state.get('error')
    return state


def author_complete(env,op,views):
    doc=env.creation.prepare_module(op['id'],env.adapter)['document']
    target=doc['target']; ns=target['namespace']
    actor=f'modules/{ns}/art/character.mjs'; entry=f'modules/{ns}/entry.mjs'
    source='export function draw(ctx,frame){ctx.fillRect(5,5,8,8)}'
    module=dict(schema=contract.MODULE_SCHEMA,module_id=target['module_id'],namespace=ns,role='scene',
        scene_id=doc['scene']['scene_id'],film_sha256=doc['film_context']['film_sha256'],engine='canvas',entry=entry,
        files={entry:"import {draw} from './art/character.mjs'; export function mount(){}; export function renderAt(){}; export function dispose(){}",actor:source},
        lifecycle=deepcopy(contract.LIFECYCLE),assets=[],states=dict(entry={},exit={}))
    raw=dict(schema=contract.RESULT_SCHEMA,input_sha256=digest(doc),module=module,
        strategy=dict(description='Offline draft',tradeoffs='No provider call'),incoming_boundary=None,skill_decisions=[],
        rendering_selection=dict(primary_engine='canvas',techniques=[dict(engine='canvas',purpose='Draw')],reason='Canvas'))
    delivery=env.adapter.freeze(OWNER,'video-film-module:'+op['id'],op['document']['core_task'],['canvas'])
    proof=SkillToolObserver(delivery['catalog'],delivery['packages'],input_sha256=digest(doc)).finish(str(uuid4()))
    result=contract.normalize_agent_result(raw,doc,tool_evidence_sha256=proof['sha256'])
    name='author-'+op['id'];env.creation.update_operation('module',op['id'],job_id=name)
    done=env.creation.complete_module(op['id'],dict(result=result,evidence=proof,skill_delivery=delivery))
    ev=review_evidence(dict(job_id=name,input_sha256=digest(doc)),doc['art_direction']['character_windows'])
    ev['source_sha256']=sha256(source.encode()).hexdigest()
    for view in ev['views']:view['source_sha256']=ev['source_sha256']
    views[name]=ev
    return done,doc


@pytest.fixture
def batch_env(env,monkeypatch):
    studio,pid,body=setup_project(env)
    views={}
    class Gateway:
        profile='video.animation-film-module.v2';profile_revision='2'
        def __init__(self):self.client=self
        def preflight(self,*args):return None
        def for_profile_revision(self,*args):return self
        def with_model_limits(self,*args):return self
        def character_views(self,key):return deepcopy(views[key])
        def get_job(self,key):return usage(key)
    studio.film=FilmCreationWorkflow(env.creation,Gateway(),env.adapter,object(),enabled=True,render_readiness=lambda:True)
    binding=dict(content_version='commit',catalog_sha256='c'*64,
        files={'references/guidance.md':'【保留】【补看】【修订】【技术阻断】'})
    studio.studies.agent=SimpleNamespace(bind=lambda *args:SimpleNamespace(binding=deepcopy(binding)),
        gateway=SimpleNamespace(task_timeout_seconds=120))
    ArtAgent(env.store,None)
    monkeypatch.setattr(candidates,'validate_binding',lambda b,**kw:b)
    calls=[]
    def execute(self,role,prompt,task,image):
        calls.append((self.study,self.index,task))
        result=dict(summary='【风格评分 3/3/3】保留',passed=True,issues=[])
        checksum=sha256(image).hexdigest();name=self.study+':'+str(self.index)
        receipt=dict(job_id=name,result_sha256=digest(result),model_image_evidence={'images':[
            dict(model_request_completed=True,media_type='image/png',sha256=checksum)]},usage_receipt=usage(name))
        return result,receipt
    monkeypatch.setattr(Commission,'execute',execute)
    return studio,pid,dict(body,approve_review=True,canvas_candidates=2,canvas_budget=grant()),views,calls


def test_parallel_drafts_real_queue_isolation_review_and_source_locked_promotion(env,batch_env):
    studio,pid,body,views,calls=batch_env
    job=studio.create(OWNER,pid,body,'drafts')
    state=tick(env,studio,job['id'])
    ops=children(env,'film_module_operations')
    assert len(ops)==2 and len({o['request']['target']['namespace'] for o in ops})==2
    a,b=ops
    assert a['request']['instruction']==b['request']['instruction']
    for op in ops:
        core=op['document']['core_task']
        assert core['constraints']['canvas_candidate']=='draft'
        assert core['art_direction']['character_windows']=={'motion':[0]}
        assert core['base_module'] is None and not core['art_direction']['components']
        assert b['request']['target']['namespace'] not in a['request']['instruction']
        author_complete(env,op,views)
    for _ in range(4):state=tick(env,studio,job['id'])
    assert state['phase']=='canvas_candidate_selection' and len(calls)==4
    assert [c[2] for c in calls if c[1]==0]==[{},{}]
    items=state['canvas_candidates']['items']
    assert all(item['review']['passed'] for item in items)
    assert all('receipt' not in json.dumps(item['review']) for item in items)
    # Reject first, then promote the other with a distinct authorization.
    reject=candidates.Selection(rejected_ids=[items[0]['id']],selection_sha256=state['canvas_candidates']['selection_sha256'])
    denied=candidates.select(studio,OWNER,pid,job['id'],reject,'reject-one')
    assert candidates.select(studio,OWNER,pid,job['id'],reject,'reject-one')==denied
    choose=candidates.Selection(candidate_id=items[1]['id'],approve=True,
        selection_sha256=denied['canvas_candidates']['selection_sha256'])
    selected=candidates.select(studio,OWNER,pid,job['id'],choose,'promote-one')
    assert selected['phase']=='canvas_prepare' and selected['canvas_candidates']['selected_id']==items[1]['id']
    assert candidates.select(studio,OWNER,pid,job['id'],choose,'promote-one')==selected
    tick(env,studio,job['id']);tick(env,studio,job['id'])
    promoted=[o for o in children(env,'film_module_operations') if o['request_key']=='canvas-author:'+job['id']]
    assert len(promoted)==1
    core=promoted[0]['document']['core_task']
    assert core['base_module'] is not None
    assert core['art_direction']['character_windows']!={'motion':[0]}
    doc=env.creation.prepare_module(promoted[0]['id'],env.adapter)['document']
    paths=contract.art_paths(doc);actor=paths['character']
    changed=dict(doc['base_module']['files']);changed[actor]+='\n//different'
    with pytest.raises(ServiceError,match='source_changed'):
        contract.art_sources(doc,changed,paths)
    # The promoted actor can subsequently enter the actual M2 revision store.
    # Its former draft identity must not freeze the approved revision ranges.
    from video_workbench import canvas_revision
    done,full_doc=author_complete(env,promoted[0],views)
    parent=env.creation.module_package(OWNER,done['version_id'])
    parent_op=env.creation.operation('module',promoted[0]['id'])
    proof=views[parent_op['job_id']]
    control=canvas_revision.freeze(done['version_id'],parent,parent_evidence=proof,
        parent_job_id=parent_op['job_id'],actor='director',motivation='Refine authorized mark',
        scope=['whole'],expected_files_sha256={actor:parent['result']['module']['files_sha256'][actor]})
    request=deepcopy(parent_op['request']);request['base_module_version_id']=done['version_id']
    request['instruction']+='\nRefine authorized mark.'
    revision=env.creation.start_module(OWNER,pid,parent_op['scene_id'],request,'canvas-author:after-promotion',
        character_revision='3',canvas_candidate='promotion',canvas_revision=control,canvas_parent_evidence=proof,
        canvas_model_limits=dict(max_requests=2,max_output_tokens=1000))
    revised=env.creation.prepare_module(revision['id'],env.adapter)['document']
    assert revised['constraints']['canvas_revision']==control
    assert revised['art_direction']==full_doc['art_direction']
    assert not revised['art_direction']['components']
    # Host still enforces the M2 range/digest boundary; source lock no longer
    # incorrectly forbids an explicitly commissioned edit.
    accepted=contract.art_sources(revised,changed,contract.art_paths(revised))
    assert accepted[actor]==changed[actor]



def test_disable_creation_preserves_frozen_replay_and_recovery(env,batch_env):
    studio,pid,body,views,_=batch_env
    job=studio.create(OWNER,pid,body,'frozen')
    studio.canvas_candidates_enabled=False
    assert studio.create(OWNER,pid,body,'frozen')['id']==job['id']
    assert tick(env,studio,job['id'])['phase']=='canvas_candidates'
    assert len(children(env,'film_module_operations'))==2
    # Crash after remote queue admission but before saving the candidate ids.
    with env.store.transaction() as db:
        raw=db.execute('SELECT document FROM film_directions WHERE id=?',(job['id'],)).fetchone()[0]
        saved=json.loads(raw)
        for child in saved['canvas_candidates']['items']:child.pop('canvas_operation_id',None)
        saved['canvas_candidates']['selection_sha256']=candidates.fingerprint(saved['canvas_candidates'])
        db.execute("UPDATE film_directions SET status='working',document=?,next_check=0 WHERE id=?",(json.dumps(saved),job['id']))
    assert studio.step()
    assert len(children(env,'film_module_operations'))==2


def test_disabled_new_entry_and_insufficient_second_author_budget(env,batch_env):
    studio,pid,body,_,_=batch_env
    studio.canvas_candidates_enabled=False
    with pytest.raises(ServiceError,match='disabled'):studio.create(OWNER,pid,body,'disabled')
    assert not children(env,'film_module_operations')
    studio.canvas_candidates_enabled=True
    body['canvas_budget']['final_review']['tasks']=1
    with pytest.raises(ServiceError,match='final_budget_required'):studio.create(OWNER,pid,body,'too-small')
    assert not children(env,'film_module_operations')


def test_parallel_budget_unknown_group_cannot_extend(env,batch_env):
    studio,pid,body,_,_=batch_env
    job=studio.create(OWNER,pid,body,'budget')
    with env.store.transaction() as db:
        raw=db.execute('SELECT document FROM film_directions WHERE id=?',(job['id'],)).fetchone()[0]
    job=json.loads(raw)
    ops=[('author:'+c['id'],dict(renders=2,images=12,seconds=3600)) for c in job['canvas_candidates']['items']]
    canvas_budget.reserve_parallel(studio,job,ops)
    canvas_budget.settle(studio,job,ops[0][0],usage(complete=False),renders=2,images=12)
    with pytest.raises(ServiceError,match='usage_unknown'):canvas_budget.reserve_parallel(studio,job,ops)



def test_blind_failure_cannot_be_overridden_by_style_pass(env,batch_env,monkeypatch):
    studio,pid,body,views,_=batch_env
    original=Commission.execute
    def execute(self,*args,**kwargs):
        result,receipt=original(self,*args,**kwargs)
        if self.index==0:
            result.update(passed=False,issues=['【修订】造型误读'])
            receipt['result_sha256']=digest(result)
        return result,receipt
    monkeypatch.setattr(Commission,'execute',execute)
    job=studio.create(OWNER,pid,body,'blind-fail')
    tick(env,studio,job['id'])
    for op in children(env,'film_module_operations'):author_complete(env,op,views)
    for _ in range(4):state=tick(env,studio,job['id'])
    assert all(not c['review']['passed'] for c in state['canvas_candidates']['items'])
    chosen=candidates.Selection(candidate_id=state['canvas_candidates']['items'][0]['id'],approve=True,
        selection_sha256=state['canvas_candidates']['selection_sha256'])
    with pytest.raises(ServiceError,match='selection_required'):
        candidates.select(studio,OWNER,pid,job['id'],chosen,'invalid-choice')
    assert len(children(env,'film_module_operations'))==2
    assert studio.abandon(OWNER,pid,job['id'])['status']=='abandoned'
    with pytest.raises(ServiceError,match='changed'):
        candidates.select(studio,OWNER,pid,job['id'],candidates.Selection(
            rejected_ids=[],selection_sha256=state['canvas_candidates']['selection_sha256']),'after-abandon')


def test_missing_one_draft_evidence_preserves_other_visible_candidate(env,batch_env):
    studio,pid,body,views,_=batch_env
    job=studio.create(OWNER,pid,body,'one-missing')
    tick(env,studio,job['id'])
    ops=children(env,'film_module_operations')
    for op in ops:author_complete(env,op,views)
    views['author-'+ops[0]['id']]['source_sha256']='0'*64
    for _ in range(2):state=tick(env,studio,job['id'])
    items=state['canvas_candidates']['items']
    assert sorted(c['status'] for c in items)==['awaiting_review','failed']
    winner=next(c for c in items if c['status']=='awaiting_review')
    assert winner['review']['passed']
    assert candidates.load_sheet(studio,OWNER,pid,job['id'],winner['id']).startswith(b'\x89PNG')
    selected=candidates.select(studio,OWNER,pid,job['id'],candidates.Selection(
        candidate_id=winner['id'],approve=True,selection_sha256=state['canvas_candidates']['selection_sha256']),'choose-valid')
    assert selected['phase']=='canvas_prepare'
