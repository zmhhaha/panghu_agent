"""Real production journals with stopped synthetic modules; no models or render service."""
from copy import deepcopy
import pytest
from agent_service.contracts import ServiceError, digest
from test_production_film_runs import env, begin, audio_phase, module_phase, finish_render, OWNER, children
from video_workbench.canvas_continuity import CHECKS, wait_for_review


def test_sync_module_reads_authenticated_workflow_gateway_client(env):
    from types import SimpleNamespace
    from test_production_film_runs import finish_module
    run=begin(env)
    audio_phase(env)
    operation=children(env,'film_module_operations')[0]
    finish_module(env,operation['id'])
    child=env.creation.get_module(OWNER,operation['id'])
    # The real gateway belongs to FilmCreationWorkflow, not its underlying store.
    package=env.creation.module_package(OWNER,child['version_id'])
    package['input_document']['constraints']['online_characters']={'required':True}
    evidence=dict(schema='canvas-character-calls.v1',job_id='authenticated-job',input_sha256=package['input_sha256'],
        module_sha256=digest(package['result']['module']),calls=[])
    called=[]
    env.facade.gateway=SimpleNamespace(client=SimpleNamespace(character_views=lambda job:
        called.append(job) or evidence))
    child['job_id']='authenticated-job'
    with env.store.transaction() as db:
        saved=env.runs._read(db,run['id'],OWNER)
    saved.update(art_lock={'present':True},art_lock_sha256='a'*64)
    # Normal package remains untouched: package validation and normal result binding
    # run first, then the receipt is rejected if the host claims another version.
    env.runs._sync_module(saved,saved['intents']['module:0'],child)
    assert called==['authenticated-job']
    assert saved['items'][0]['character_calls']['status']=='not_referenced'


def test_explicit_upgrade_preserves_recordings_unrelated_module_clock_and_retry_keys(env,monkeypatch):
    from video_workbench import canvas_publication
    run=begin(env)
    audio_phase(env)
    module_phase(env)
    finish_render(env,children(env,'film_render_operations')[0]['id'])
    env.runs.tick()
    with env.store.transaction() as db:
        saved=env.runs._read(db,run['id'],OWNER)
        assert saved['status']=='completed'
        lock=dict(series_id='old',manifest_sha256='a'*64,modules={'character':dict(entry='character.mjs',
            files={'character.mjs':'b'*64},source={'character_id':'actor_old'})})
        new=deepcopy(lock)
        new.update(series_id='new',manifest_sha256='c'*64)
        new['modules']['character']['source']['character_id']='actor_new'
        saved.update(art_lock=lock,art_lock_sha256=lock['manifest_sha256'])
        first=saved['items'][0]
        receipt=dict(calls=[dict(path='assets/art/old/character/character.mjs',source_sha256='b'*64,frames=[1])])
        first['character_calls']=dict(status='verified',lock_sha256=lock['manifest_sha256'],
            module_version_id=first['module_version_id'],receipt=receipt,sha256=digest(receipt))
        env.runs._write(db,saved)
    monkeypatch.setattr(canvas_publication,'published_lock',lambda db,owner,pid,cid,**kw:
        lock if cid=='old' else new)
    before=deepcopy(saved)
    revision=env.store.project(OWNER,env.project['id'])['revision']
    request=dict(expected_revision=revision,old_candidate_id='old',new_candidate_id='new',
        confirm_same_character=True,approve_reproduction=True)
    response=env.runs.upgrade_character(OWNER,run['id'],request,'upgrade-first')
    assert response['character_upgrade']['affected_indices']==[0]
    assert 'previous_intents' not in response['character_upgrade']
    with env.store.transaction() as db:
        current=env.runs._read(db,run['id'],OWNER)
    assert current['items'][1]['module_version_id']==before['items'][1]['module_version_id']
    assert current['production_timeline']==before['production_timeline']
    assert current['film']==before['film']
    for old,item in zip(before['items'],current['items']):
        assert item['audio_version_id']==old['audio_version_id']
        assert item['audio_sha256']==old['audio_sha256']
    assert current['intents']['module:0']['key']!=before['intents']['module:0']['key']
    assert current['intents']['draft']['key']!=before['intents']['draft']['key']
    assert env.runs.upgrade_character(OWNER,run['id'],request,'upgrade-first')==response
    with pytest.raises(ServiceError,match='idempotency_conflict'):
        env.runs.upgrade_character(OWNER,run['id'],dict(request,new_candidate_id='other'),'upgrade-first')
    with pytest.raises(ServiceError):
        env.runs.upgrade_character('unrelated-owner',run['id'],request,'upgrade-other')
    # A stopped replacement's receipt is required before the six-dimensional
    # human review can reopen the existing scheduler, never a bare approval.
    current['items'][0]['module_version_id']='rebuilt-version'
    receipt=dict(calls=[dict(path='new-path',source_sha256='d'*64,frames=[1])])
    current['items'][0]['character_calls']=dict(status='verified',lock_sha256=new['manifest_sha256'],
        module_version_id='rebuilt-version',receipt=receipt,sha256=digest(receipt))
    assert wait_for_review(current)
    with env.store.transaction() as db:
        env.runs._write(db,current)
    checks={key:dict(passed=True,observation='Verified matching actual shot evidence') for key in CHECKS}
    review=dict(expected_revision=revision,upgrade_sha256=digest(current['character_upgrade']),
        scenes=[dict(scene_id=current['items'][0]['scene_id'],receipt_sha256=digest(receipt),checks=checks)],
        seams=[dict(indices=[0,1],module_version_ids=[item['module_version_id'] for item in current['items']],checks=checks)])
    bad=deepcopy(review)
    bad['scenes'][0]['checks']['gaze']['passed']=False
    with pytest.raises(ServiceError,match='six_checks_required'):
        env.runs.review_character_continuity(OWNER,run['id'],bad)
    bad=deepcopy(review)
    bad['seams'][0]['module_version_ids'][0]='another-version'
    with pytest.raises(ServiceError,match='seams_changed'):
        env.runs.review_character_continuity(OWNER,run['id'],bad)
    reviewed=env.runs.review_character_continuity(OWNER,run['id'],review)
    assert reviewed['status']=='queued'
    assert reviewed['character_upgrade']['status']=='reviewed'
