from copy import deepcopy
import json
from types import SimpleNamespace
from hashlib import sha256
import pytest

from agent_service.contracts import ServiceError, digest
from test_character_art_handoff import canvas_creation
from test_production_film_runs import current_plan_fixture, env
from test_production_runs import OWNER, children
from video_workbench.character_studies import CharacterStudies
from video_workbench.direction_studio import DirectionStudio
from video_workbench.film_direction import inputs, validate, direction_for, bindings, resolve


def plan(source, brief, cast, **kwargs):
    return dict(guide=dict(style=brief, continuity='Same warm light and proportions',
        assets=[dict(id='pencil',kind='prop',brief='red pencil')]),
        scenes=[dict(action='lift', blocking='approach desk', handoff='turn left', actor=bool(cast),
        uses=['pencil'], shots=[dict(at=0, camera='wide'),dict(at=0.65, camera='insert')])
        for _ in source['scenes']])


def prepare(env,lead='',publish_cast=False,late=False, *, revision='2'):
    canvas_creation(env,None,revision=revision)
    project = current_plan_fixture(env.store,env.joint,env.project,engines=('canvas',))
    studio = env.runs.directions = DirectionStudio(env.store,CharacterStudies(env.store,None))
    pid = project['id']
    guide = plan(inputs(project),'Ink',lead)
    if late:
        guide['scenes'][0].update(actor=False,action='establishing')
    direction = dict(plan=guide,lead=lead,depth='performance' if lead else 'assets',reason='test')
    with env.store.transaction() as db:
        project = env.store._project(db,OWNER,pid)
        project['joint_plan']['direction'] = dict(direction,sha256=digest(direction))
        env.store._save(db, project)
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE project_id=?',
                   (env.joint._binding(project),pid))
    body = dict(expected_revision=project['revision'],publish_cast=publish_cast)
    if not lead:
        with pytest.raises(ServiceError,match='direction_plan_required'):
            studio.create(OWNER,pid,body,'direct')
        assert studio.list(OWNER,pid)==[]
        return studio,project,project['joint_plan']['direction']
    job = studio.create(OWNER,pid,body,'direct')
    assert studio.create(OWNER,pid,body,'direct') == job
    with pytest.raises(ServiceError, match='idempotency_conflict'):
        studio.create(OWNER,pid,dict(body,publish_cast=not publish_cast),'direct')
    with pytest.raises(ServiceError, match='direction_changed'):
        studio.freeze(OWNER,pid,job['id'])
    return studio,project,job


def test_directed_trial_freezes_same_plan_in_real_module_input(env):
    studio,project,job = prepare(env)
    request = dict(expected_revision=project['revision'],
        joint_plan_version_id='adopted-plan-1',audio_mode='silent',production_scope={'mode':'trial'})
    run = env.runs.start(OWNER, project['id'], request,'directed')
    assert run['direction_id'] == job['sha256'] and run['direction_sha256'] == digest(job['plan'])
    assert env.runs.start(OWNER,project['id'],request,'directed')['id'] == run['id']
    env.runs.tick()
    child, = children(env,'film_module_operations')
    assert child['request']['current_scene_index'] == 0
    op = env.creation.prepare_module(child['id'],env.adapter)
    doc = op['document']
    assert doc['art_direction'] == child['request']['art_direction']
    assert doc['art_direction']['assets'][0]['id'] == 'pencil'
    assert doc['art_direction']['scene_plan']['shots'][1]['camera'] == 'insert'
    assert digest(doc) == op['input_sha256']


def test_formal_empty_shot_has_no_performance_guidance(env):
    _, project, _ = prepare(env, revision='4')
    request = dict(expected_revision=project['revision'],
        joint_plan_version_id='adopted-plan-1', audio_mode='silent', production_scope={'mode':'trial'})
    env.runs.start(OWNER, project['id'], request, 'formal-no-art')
    env.runs.tick()
    child, = children(env, 'film_module_operations')
    op = env.creation.prepare_module(child['id'], env.adapter)
    doc = op['document']
    instruction = doc['scene']['instruction']
    assert 'Shot staging:' not in instruction
    assert 'no independent performing character' in instruction
    assert doc['art_direction'] == child['request']['art_direction']
    assert digest(doc) == op['input_sha256']


def test_direction_is_versioned_and_immutable(env):
    studio,p,job = prepare(env,lead='artist')
    with env.store.transaction() as db:
        project = env.store._project(db,OWNER,p['id'])
        project['scenes'][0]['visual_description'] = 'changed'
        env.store._save(db,project)
    assert studio.list(OWNER,p['id'])[0]['current'] is False
    with pytest.raises(ServiceError, match='direction_changed'):
        studio.freeze(OWNER,p['id'],job['id'])
    with pytest.raises(ServiceError):
        studio.list('another',p['id'])


def test_guide_and_scene_calls_use_frozen_data_and_reject_invalid_shots(env):
    source = inputs(env.project)
    example = plan(source,'style','')
    for key, value in [('shots',[dict(at=.1,camera='bad')]),('uses',['other']),('actor',True)]:
        bad = deepcopy(example)
        bad['scenes'][0][key] = value
        with pytest.raises(ServiceError):
            validate(bad,source,'')


def test_earlier_asset_skips_absent_middle_scene_and_is_hash_checked():
    direction = plan(dict(scenes=[0,1,2]),'ink','')
    direction['scenes'][1]['uses'] = []
    run = dict(direction=direction,direction_sha256=digest(direction),
               items=[dict(module_version_id='version1'),{},{}])
    first = direction_for(run,0)
    src = 'export function draw(ctx){}'
    package = dict(input_document=dict(art_direction=first,target=dict(namespace='base')),
                   result=dict(module=dict(files={'modules/base/art/pencil.mjs':src})))
    run['items'][0]['art_components'] = bindings(run,0,package,'version1')
    assert direction_for(run,1)['components'] == {}
    request = dict(art_direction=direction_for(run,2), film_sha256='film',current_scene_index=2,
                   film=dict(scenes=[dict(scene_id=x) for x in ('a','b','c')]))
    version = dict(project_id='pid',film_sha256='film',scene_id='a')
    creation = SimpleNamespace(_version=lambda *a:(version,package))
    component = resolve(creation,None,OWNER,'pid',request)['components']['pencil']
    assert component == dict(source=src,sha256=sha256(src.encode()).hexdigest())
    with pytest.raises(ServiceError,match='direction_component_invalid'):
        resolve(creation,None,OWNER,'other',request)
    request['art_direction']['components']['pencil']['sha256'] = 'a'*64
    with pytest.raises(ServiceError,match='direction_component_changed'):
        resolve(creation,None,OWNER,'pid',request)


def test_adopted_actor_cannot_be_bypassed(env):
    studio,project,job = prepare(env,lead='student')
    with pytest.raises(ServiceError,match='direction_cast_required'):
        env.runs.start(OWNER,project['id'],dict(expected_revision=project['revision'],
            joint_plan_version_id='adopted-plan-1',audio_mode='silent'),'bypass-cast')
    assert not children(env,'film_module_operations')


def ready_cast(env, monkeypatch, tmp_path, *, publish, revision='2'):
    from video_workbench import character_studio
    from test_character_story import beat
    from test_character_art import artwork
    from test_character_studio import Model, PASS
    from test_art_library import repository
    from test_character_studies import render
    model = Model(artwork(), PASS, artwork(), artwork(), beat(), PASS)
    monkeypatch.setattr(model,'close',lambda:None,raising=False)
    monkeypatch.setattr(character_studio,'art_sheet',lambda d:b'art')
    monkeypatch.setattr(character_studio,'render_rehearsal',render)
    studio,p,job = prepare(env,lead='painter',publish_cast=publish,late=publish,revision=revision)
    studio.studies.agent=SimpleNamespace(bind=lambda *args:model)
    pid = p['id']
    repo = repository(tmp_path)
    env.runs.character_studies = studio.studies
    studio.studies.repository = env.creation.art_repository = repo
    def advance():
        with env.store.transaction() as db:
            db.execute('UPDATE film_directions SET next_check=0')
        assert studio.step()
        return studio.list(OWNER,pid)[0]
    assert advance()['artwork_id'] and studio.studies.step()
    assert advance()['phase'] == 'perform'
    assert advance()['perform_id'] and studio.studies.step()
    job = advance()
    assert job['phase'] == 'publication',job
    study = studio.studies.list(OWNER,pid)[0]
    assert study['story_action']=='lift\napproach desk'
    args = (OWNER,pid,job['perform_id'],job['candidate_id'])
    if not publish:
        assert advance()['phase']=='publication'
        studio.studies.publish(*args)
    job = advance()
    assert job['status']=='ready',job
    return p, job, repo


@pytest.mark.parametrize('publish', [False,True])
@pytest.mark.parametrize('revision', ['2', '4'])
def test_cast_rehearsal_and_selected_version_end_to_end(env,monkeypatch,tmp_path,publish,revision):
    p, job, _ = ready_cast(env, monkeypatch, tmp_path, publish=publish, revision=revision)
    pid = p['id']
    request = dict(expected_revision=p['revision'],direction_id=job['id'],
        joint_plan_version_id='adopted-plan-1',audio_mode='silent',production_scope={'mode':'trial'})
    run = env.runs.start(OWNER,pid,request,'with-cast')
    assert run['character_candidate_id']==job['candidate_id']
    env.runs.tick()
    child, = children(env,'film_module_operations')
    doc = env.creation.prepare_module(child['id'],env.adapter)['document']
    assert ('online_characters' in doc['constraints']) == (not publish)
    assert ('Shot staging:' in doc['scene']['instruction']) == (revision == '4' and not publish)
    assert 'assets/film_pose.mjs' not in doc['assets']
    assert doc['art_direction'] == child['request']['art_direction']
    assert doc['art_direction']['scene_plan']['action']==('establishing' if publish else 'lift')
    if publish:
        frozen, = children(env,'production_runs')
        assert 'art_lock' not in child['request']
        frozen['items'][0].update(module_version_id='first',
            art_components={'pencil':dict(version_id='first',sha256='1'*64)})
        second = env.runs._film_module_request(frozen,1,p['revision'])
        assert second['require_online_character'] and second['art_lock']==frozen['art_lock']


def test_directions_http_uses_browser_guard_and_local_alias(tmp_path):
    from video_workbench.app import create_app
    from fastapi.testclient import TestClient
    app = create_app(db_path=tmp_path/'db',local_mode=True,background=False)
    p = app.state.store.create_project('local-developer',{'title':'pilot','script':'pilot'})
    with TestClient(app,base_url='http://127.0.0.1') as client:
        path = '/api/v1/projects/'+p['id']+'/directions'
        assert client.get(path).json()=={'items':[]}
        body = dict(expected_revision=1)
        assert client.post(path,json=body).status_code==403
        headers = {'Origin':'http://127.0.0.1','Idempotency-Key':'direct-http',
                   'X-CSRF-Token':client.get('/api/session').json()['csrf_token']}
        assert client.post(path,headers=headers,json=body).status_code==409
        lesson = path.replace('/directions','/character-studies/s/c/lesson')
        assert client.post(lesson,headers=headers,json={'finding':'private'}).status_code==404
        assert client.post(path,headers=headers,json=dict(body,lead='',publish_cast=1)).status_code==422


def test_director_gets_authoritative_cues_with_silence_not_estimate():
    recording = dict(scene_id='s',segment_id='a',audio_seconds=4,leading_seconds=.5,trailing_seconds=.25)
    shot = dict(shot_id='x',segment_id='a',start_seconds=1,end_seconds=2,
                cue=dict(excerpt='turn',at_seconds=1.25))
    project = dict(scenes=[dict(id='s',title='test',duration_seconds=8)],joint_plan=dict(
        recording_adoption=dict(recordings=[recording]),scene_adaptation=dict(storyboard_shots=[shot])))
    scene, = inputs(project)['scenes']
    assert scene['duration']==4.75
    assert scene['confirmed_cues']==[dict(shot='x',excerpt='turn',onset=1.75,start=1.5,end=2.5)]


def test_direction_can_be_abandoned_before_manual_publish(env):
    studio,p,job = prepare(env,lead='artist')
    with env.store.transaction() as db:
        job.update(phase='publication')
        db.execute("UPDATE film_directions SET document=? WHERE id=?",(json.dumps(job),job['id']))
    for _ in range(2):
        assert studio.abandon(OWNER,p['id'],job['id'])['status']=='abandoned'
    assert not studio.step()
    assert studio.create(OWNER,p['id'],dict(expected_revision=p['revision']),'revised')['status']=='active'


def test_automatic_project_binds_adopted_assets_without_director_commission(env):
    from video_workbench.formal_workflow import FormalWorkflow
    studio,p,job = prepare(env)
    project = dict(p,workflow_mode='automatic',workflow_brief_confirmed=True,workflow_brief_audio_mode='silent')
    started = []
    runs = SimpleNamespace(directions=studio,start=lambda *args: started.append(args))
    workflow = FormalWorkflow(env.store,None,runs,None,joint_plan_workflow=None,
        production_run_workflow=SimpleNamespace(require_enabled=lambda:None),refinement_workflow=None,editorial_gate=False)
    workflow._advance_plan(OWNER,p['id'],project,
        dict(status='completed',version_id=p['joint_plan']['version_id']),'plan-key','run-key')
    assert not studio.list(OWNER,p['id'])
    owner,pid,body,key = started[0]
    assert key=='run-key' and pid==p['id'] and owner==OWNER and body['audio_mode']=='silent'
    assert body['production_scope']=={'mode':'automatic'} and 'direction_id' not in body


def test_automatic_cast_waits_for_publication_then_resumes_only_selected_job(env):
    from video_workbench.formal_workflow import FormalWorkflow
    studio,p,job = prepare(env,lead='student')
    pid = p['id']
    with env.store.transaction() as db:
        p = env.store._project(db,OWNER,pid)
        p.update(workflow_mode='automatic',workflow_brief_confirmed=True,workflow_brief_audio_mode='silent')
        env.store._save(db,p)
        db.execute("UPDATE film_directions SET status='abandoned' WHERE id=?",(job['id'],))
    version = p['joint_plan']['version_id']
    key = 'formal-direction:' + pid + ':' + version
    with pytest.raises(ServiceError,match='direction_automatic_consent_required'):
        studio.create(OWNER,pid,dict(expected_revision=p['revision'],publish_cast=True),key)
    started = []
    workflow = FormalWorkflow(env.store,None,SimpleNamespace(directions=studio,start=lambda *args: started.append(args)),
        None,joint_plan_workflow=None,production_run_workflow=SimpleNamespace(require_enabled=lambda:None),
        refinement_workflow=None,editorial_gate=False)
    def tick():
        workflow._advance_plan(OWNER,pid,env.store.project(OWNER,pid),dict(status='completed',version_id=version),
                               'plan-key','run-key')
        return env.store.project(OWNER,pid)['workflow_automation']
    assert tick()['state']=='running'
    new_job = studio.list(OWNER,pid)[0]
    assert not new_job['intent']['publish_cast']
    def change(phase,status):
        new_job.update(phase=phase,status=status)
        with env.store.transaction() as db:
            db.execute("UPDATE film_directions SET document=?,status=? WHERE id=?",
                       (json.dumps(new_job),status,new_job['id']))
    change('publication','active')
    assert tick()==dict(state='waiting',phase='production',error='direction_cast_required')
    assert not started
    change('ready','ready')
    assert tick()['state']=='running'
    assert len(started)==1 and started[0][2]['direction_id']==new_job['id']
    assert len(studio.list(OWNER,pid))==2


def test_altered_direction_cannot_submit_artwork(env):
    studio,p,job = prepare(env,lead='student')
    job['plan']['guide']['style']='altered'
    with env.store.transaction() as db:
        db.execute("UPDATE film_directions SET document=? WHERE id=?",(json.dumps(job),job['id']))
    assert studio.step()
    assert studio.list(OWNER,p['id'])[0]['error']=='direction_changed'
    assert studio.studies.list(OWNER,p['id'])==[]


def test_consistency_review_and_cut_samples_include_lead_in():
    from video_workbench.film_direction import review_context
    from video_workbench.production_shot_sampling import shot_sampling
    guide = plan(dict(scenes=[0,1]),'gouache','actor')
    run = dict(direction=guide,direction_sha256=digest(guide))
    row = review_context(run,1,'test')
    assert all(word in row['visual_relation'] for word in ('gouache','turn left','red pencil','lift'))
    row['snapshot_manifest'] = dict(shot_start_frame=40,shot_end_frame=140,
        frame_window={'start_frame':30,'end_frame':140})
    assert {74,75,76} <= set(shot_sampling(row)['frame_indices'])


def test_review_allows_reblocking_but_preserves_user_constraints_and_contact_evidence():
    from video_workbench.film_direction import ACTOR_STAGING_REVIEW, review_context
    guide = plan(dict(scenes=[0, 1]), 'ink', 'actor')
    guide['guide']['continuity'] = '用户明确指定左手持笔'
    guide['scenes'][1].update(actor=False, action='笔尖特写')
    run = dict(direction=guide, direction_sha256=digest(guide))
    first = review_context(run, 0, '取笔' * 2000)
    text = first['visual_relation']
    assert ACTOR_STAGING_REVIEW in text[:2200] and len(text) <= 3500
    assert all(s in text for s in ('用户明确指定左手持笔', '未指定时', '画面左右', '无故换手', '证据不足'))
    assert first['directed_cuts'] == [0.65]
    second = review_context(run, 1, '笔尖')
    assert ACTOR_STAGING_REVIEW not in second['visual_relation']
    assert digest(guide) == run['direction_sha256']


def test_explicit_no_cast_blocks_independent_direction_bypass_and_keeps_props():
    source = dict(scenes=[dict(id='one')], visual_cast='none')
    with pytest.raises(ServiceError, match='visual_cast_forbidden'):
        validate(plan(source, 'Ink', 'unrequested presenter'), source, 'unrequested presenter')
    checked = validate(plan(source, 'Ink', ''), source, '')
    assert checked['guide']['assets'][0]['kind'] == 'prop'
    assert not checked['scenes'][0]['actor']


@pytest.mark.parametrize('scope', ['none', 'direct', 'assets'])
def test_no_cast_scope_blocks_fresh_character_studies_before_authoring(env, scope):
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        if scope == 'none':
            project['workflow_brief_visual_cast'] = 'none'
        else:
            project['joint_plan'] = dict(direction=dict(lead='', depth=scope))
        env.store._save(db, project)
    studies = CharacterStudies(env.store, None)
    with pytest.raises(ServiceError, match='character_not_in_visual_plan'):
        studies.create(OWNER, project['id'], dict(brief='invent host', count=1), 'no-cast')
    assert studies.list(OWNER, project['id']) == []



def test_explicit_no_cast_is_frozen_into_new_formal_module_instruction(env):
    _, project, _ = prepare(env)
    with env.store.transaction() as db:
        current = env.store._project(db, OWNER, project['id'])
        current['workflow_brief_visual_cast'] = 'none'
        env.store._save(db, current)
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE project_id=?',
                   (env.joint._binding(current), current['id']))
    run = env.runs.start(OWNER, project['id'], dict(expected_revision=current['revision'],
        joint_plan_version_id='adopted-plan-1', audio_mode='silent', production_scope={'mode':'trial'}),
        'explicit-no-cast-formal')
    env.runs.tick()
    child, = children(env, 'film_module_operations')
    assert 'not an instruction to add a host' in child['request']['instruction']
    assert not child['request'].get('require_online_character')
