"""Publish an approved private candidate into a real local Git workspace."""
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from test_art_library import repository
from test_canvas_commission import OWNER, env, setup_project
from test_production_runs import children
from video_workbench.art_agent import ArtAgent
from video_workbench.canvas_publication import publish
from video_workbench.character_studies import matches_published_character
from video_workbench.film_direction import inputs


SOURCE = 'export function draw(ctx,frame,options={}){ctx.fillRect(42,55,10,18)}'


@pytest.fixture
def approved(env,tmp_path):
    studio,pid,body = setup_project(env)
    env.runs.directions = studio
    env.runs.character_studies = studio.studies
    repo = studio.studies.repository = env.creation.art_repository = repository(tmp_path)
    ArtAgent(env.store,None)
    project = env.store.project(OWNER,pid)
    direction = project['joint_plan']['direction']
    cid = '5'*32
    target = dict(namespace='actor_5',module_id='actor_5',transition_target=None)
    c = dict(character_id='actor_5',project_id=pid,request_key='canvas-author:'+cid,request=dict(target=target))
    doc = dict(target=target)
    role = 'modules/actor_5/art/character.mjs'
    char_sha = sha256(SOURCE.encode()).hexdigest()
    module = dict(files={role:SOURCE, 'modules/actor_5/scene.mjs':'private scene'},
                  engine='canvas',files_sha256={role:char_sha})
    op = dict(input_sha256=digest(doc),request_key=c['request_key'],project_id=pid,
              request_sha256=digest(c['request']),status='completed',job_id='author',version_id='author-version')
    studio.film = SimpleNamespace(get_module=lambda owner,key:op,
        module_package=lambda owner,key:dict(input_document=doc,result=dict(module=module)))
    review = dict(passed=True,decision='keep',character_sha256=char_sha,input_sha256=digest(doc))
    job = dict(id=cid,status='active',phase='canvas_publication',version=project['joint_plan']['version_id'],
        commission=c,commission_sha256=digest(c),intent=dict(creation_method='canvas-author',approve_review=True,
        lead=direction['lead'],publish_cast=False),canvas_version_id=op['version_id'],canvas_operation_id='op',
        source_sha256=digest(inputs(project)),character_sha256=char_sha, input_sha256=digest(doc),
        canvas_observations=dict(author_job='author'),canvas_review=review,canvas_images={},plan=direction['plan'],
        plan_sha256=digest(direction['plan']),direction_sha256=direction['sha256'])
    with env.store.transaction() as db:
        for view,mode in [('blind','art-review'), ('context','performance-review')]:
            sheet=view.encode()
            checksum=sha256(sheet).hexdigest()
            job['canvas_images'][view]=checksum
            db.execute('INSERT INTO canvas_review_sheets VALUES(?,?,?,?)',(cid,view,checksum,sheet))
            result=dict(passed=view=='context')
            receipt=dict(job_id=view,operation_id=mode,mode=mode,skill_sha256='a'*64,
                         model_image_evidence=dict(images=[dict(model_request_completed=True,sha256=checksum)]))
            review[view]=dict(result=result,receipt=receipt,sheet_sha256=checksum)
            db.execute('INSERT INTO art_studio_calls VALUES(?,?,?,?,?,?,?,?,?)',
                       (mode,cid,mode,'b'*64,'a'*64,view,'completed',digest(result),digest(receipt)))
        job['canvas_consent']=dict(approve=True,key='select-once',character_sha256=char_sha,
                                   review_sha256=digest(review))
        db.execute("INSERT INTO film_directions VALUES(?,?,?,?,?,?,'working',0,NULL)",
                   (cid,OWNER,pid,'idem','fingerprint',json.dumps(job)))
    return studio,pid,job,repo,module,role


def test_recover_lost_response_and_freeze_ready_lock(env,approved,monkeypatch):
    studio,pid,job,repo,_,_=approved
    publish_git=repo.publish
    published=[]
    def lost(manifest,files):
        published.append(publish_git(manifest,files)['commit'])
        raise ServiceError('timeout',503)
    monkeypatch.setattr(repo,'publish',lost)
    with pytest.raises(ServiceError,match='timeout'):
        publish(studio,OWNER,pid,job)
    assert 'canvas_lock' not in job
    with pytest.raises(ServiceError,match='not_published'):
        studio.studies.lock_for(OWNER,pid,job['id'])
    repo.git.publish('projects/another/one',{'workspace.json':b'{}'})
    monkeypatch.setattr(repo,'publish',publish_git)
    cid=publish(studio,OWNER,pid,job)
    job.update(status='ready',phase='ready',candidate_id=cid)
    with env.store.transaction() as db:
        db.execute("UPDATE film_directions SET status='ready',document=? WHERE id=?",(json.dumps(job),cid))
    lock=studio.studies.lock_for(OWNER,pid,cid)
    actor=lock['modules']['character']
    assert actor['commit']==published[0] and actor['allowed_projects']==[pid]
    assert actor['interface']['online_character']=='canvas-author.v1' and 'rig' not in actor['interface']
    assert repo.locked_files(lock)=={'character':{'character.mjs':SOURCE.encode()}}
    monkeypatch.setattr('video_workbench.canvas_publication.GUIDE','updated guide for new releases')
    assert studio.studies.lock_for(OWNER,pid,cid)==lock
    with env.store.transaction() as db:
        assert not matches_published_character(db,OWNER,'other',lock)
        assert not matches_published_character(db,'other',pid,lock)
        assert matches_published_character(db,OWNER,pid,lock)
    with pytest.raises(ServiceError,match='remote_version_conflict'):
        repo.git.publish('art/'+lock['series_id'],{'manifest.json':b'{}'})
    request=dict(expected_revision=env.store.project(OWNER,pid)['revision'], direction_id=cid,
                 joint_plan_version_id=job['version'], audio_mode='silent',production_scope={'mode':'trial'})
    run=env.runs.start(OWNER,pid,request,'canvas-approved')
    assert run['character_candidate_id']==cid
    env.runs.tick()
    child,=children(env,'film_module_operations')
    doc=env.creation.prepare_module(child['id'],env.adapter)['document']
    binding=doc['constraints']['online_characters']
    path='assets/art/'+lock['series_id']+'/character/character.mjs'
    assert binding==dict(sources={path:SOURCE},authored=[path],required=True)
    assert 'Import {draw}' in doc['scene']['instruction']
    assert 'drawCharacter' not in doc['scene']['instruction']


@pytest.mark.parametrize('corrupt', ['consent','denial','review','source','evidence','operation','stale'])
def test_publication_fails_closed_before_git(env,approved,monkeypatch,corrupt):
    studio,pid,job,repo,module,path=approved
    monkeypatch.setattr(repo,'publish',lambda *_:pytest.fail('no external writes allowed'))
    if corrupt=='source':
        module['files'][path]+='// changed'
    elif corrupt=='operation':
        studio.film.get_module(OWNER,'op')['project_id']='other'
    elif corrupt=='consent':
        del job['canvas_consent']
    elif corrupt=='denial':
        job['human_rejection']=True
    elif corrupt=='review':
        job['canvas_review']['passed']=False
    elif corrupt=='stale':
        job['version']='outdated'
    else:
        with env.store.transaction() as db:
            db.execute('DELETE FROM art_studio_calls')
    with pytest.raises(ServiceError):
        publish(studio,OWNER,pid,job)
    assert 'canvas_lock' not in job
