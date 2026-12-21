"""Real film module storage and revision admission with synthetic Agent delivery."""
from copy import deepcopy
from hashlib import sha256
from uuid import uuid4

from agent_service.contracts import digest
from agent_service.profiles import video_animation_film_module_mixed_contract as contract
from agent_service.skill_tool_evidence import SkillToolObserver
from video_workbench import canvas_revision
from test_canvas_commission import OWNER, children, env, setup_project
from test_canvas_review import evidence as review_evidence


def make_film_pair(env):
    studio,pid,body=setup_project(env)
    job=studio.create(OWNER,pid,body,'store-parent')
    assert studio.step()
    pending,=children(env,'film_module_operations')
    prepared=env.creation.prepare_module(pending['id'],env.adapter)
    doc=prepared['document']
    target=doc['target']; ns=target['namespace']
    actor=f'modules/{ns}/art/character.mjs'; entry=f'modules/{ns}/entry.mjs'
    source='export function draw(ctx,frame){ctx.fillRect(5,5,8,8)}'
    module=dict(schema=contract.MODULE_SCHEMA,module_id=target['module_id'],namespace=ns,role='scene',
        scene_id=doc['scene']['scene_id'],film_sha256=doc['film_context']['film_sha256'],engine='canvas',entry=entry,
        files={entry:"import {draw} from './art/character.mjs'; export function mount(){}; export function renderAt(){}; export function dispose(){}",actor:source},
        lifecycle=deepcopy(contract.LIFECYCLE),assets=[],states=dict(entry={},exit={}))
    raw=dict(schema=contract.RESULT_SCHEMA,input_sha256=digest(doc),module=module,
        strategy=dict(description='Synthetic character',tradeoffs='No model call'),incoming_boundary=None,skill_decisions=[],
        rendering_selection=dict(primary_engine='canvas',techniques=[dict(engine='canvas',purpose='Draw character')],reason='Canvas drawing'))
    delivery=env.adapter.freeze(OWNER,'video-film-module:'+pending['id'],pending['document']['core_task'],['canvas'])
    observer=SkillToolObserver(delivery['catalog'],delivery['packages'],input_sha256=digest(doc))
    tool_evidence=observer.finish(str(uuid4()))
    result=contract.normalize_agent_result(raw,doc,tool_evidence_sha256=tool_evidence['sha256'])
    env.creation.update_operation('module',pending['id'],job_id='synthetic-parent')
    completed=env.creation.complete_module(pending['id'],dict(result=result,evidence=tool_evidence,skill_delivery=delivery))
    parent=env.creation.module_package(OWNER,completed['version_id'])
    views=review_evidence(dict(job_id='synthetic-parent',input_sha256=digest(doc)),doc['art_direction']['character_windows'])
    checksum=sha256(source.encode()).hexdigest(); views['source_sha256']=checksum
    for view in views['views']: view['source_sha256']=checksum
    control=canvas_revision.freeze(completed['version_id'],parent,parent_evidence=views,parent_job_id='synthetic-parent',
        actor='director',motivation='Refine a mark',scope=['whole'],expected_files_sha256={actor:checksum})
    request=deepcopy(pending['request']); request['base_module_version_id']=completed['version_id']
    request['instruction']+='\nRefine the mark.'
    child=env.creation.start_module(OWNER,pid,pending['scene_id'],request,'canvas-author:revision-test',
        character_revision='3',canvas_revision=control,canvas_parent_evidence=views,
        canvas_model_limits=dict(max_requests=2,max_output_tokens=1000))
    stored=env.creation.operation('module',child['id'])
    core=stored['document']['core_task']
    assert core['base_module']==parent['result']['module']
    assert core['constraints']['canvas_revision']==control
    assert core['film_context']==doc['film_context'] and core['art_direction']==doc['art_direction']
    assert env.creation.module_package(OWNER,completed['version_id'])==parent
    child_prepared=env.creation.prepare_module(child['id'],env.adapter)
    child_doc=child_prepared['document']
    child_delivery=env.adapter.freeze(OWNER,'video-film-module:'+child['id'],
        stored['document']['core_task'],['canvas'])
    child_observer=SkillToolObserver(child_delivery['catalog'],child_delivery['packages'],input_sha256=digest(child_doc))
    child_tools=child_observer.finish(str(uuid4()))
    raw_child=deepcopy(raw)
    raw_child['input_sha256']=digest(child_doc)
    raw_child['module']['files'][actor]=source.replace('5,5','6,5')
    child_result=contract.normalize_agent_result(raw_child,child_doc,tool_evidence_sha256=child_tools['sha256'])
    env.creation.update_operation('module',child['id'],job_id='synthetic-child')
    child_done=env.creation.complete_module(child['id'],dict(result=child_result,evidence=child_tools,skill_delivery=child_delivery))
    new_package=env.creation.module_package(OWNER,child_done['version_id'])
    after=review_evidence(dict(job_id='synthetic-child',input_sha256=digest(child_doc)),doc['art_direction']['character_windows'])
    after['source_sha256']=new_package['result']['module']['files_sha256'][actor]
    for view in after['views']: view['source_sha256']=after['source_sha256']
    verified=canvas_revision.verify_observations(parent,new_package,views,after,
        parent_job_id='synthetic-parent',child_job_id='synthetic-child')
    assert verified['diff']['redraw_count']==1
    assert env.creation.operation('module',child['id'])['canvas_revision_diff']==verified['diff']
    return dict(studio=studio,pid=pid,job=job,pending=pending,parent=parent,views=views,doc=doc,raw=raw,
                source=source,actor=actor,new_package=new_package,after=after,child_done=child_done,child=child)


def test_real_film_store_private_parent_and_revision_admission(env):
    make_film_pair(env)
