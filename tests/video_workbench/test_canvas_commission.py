"""Exercise manual direction against real films and a local module queue. No external calls."""
import json
import httpx
import pytest
from agent_service.client import AgentClient
from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_film_module_mixed as mixed
from video_workbench.creative_film_module_contract import _profile
from video_workbench.film_creation_workflow import FilmCreationWorkflow
from video_workbench.film_module_gateway import FilmModuleAgentGateway
from test_skill_production_gateway import Peer, TOKEN, ATTEMPT
from video_workbench.direction_studio import DirectionStudio
from video_workbench.film_direction import inputs
from video_workbench.character_studies import CharacterStudies
from test_film_direction import OWNER, env, plan, children, canvas_creation, current_plan_fixture


def setup_project(env, *, silent=True, actor=True, revision='2'):
    canvas_creation(env, None, revision=revision)
    project = current_plan_fixture(env.store, env.joint, env.project, engines=('canvas',))
    studio = DirectionStudio(env.store, CharacterStudies(env.store, None), film=env.facade)
    pid = project['id']
    guide = plan(inputs(project), 'pixel ink', 'original child')
    if not actor:
        guide['scenes'][0]['actor'] = False
    direction = dict(plan=guide, lead='original child', depth='performance', reason='acting')
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, pid)
        project['joint_plan']['direction'] = dict(direction,sha256=digest(direction))
        project['workflow_brief_audio_mode'] = 'silent' if silent else 'narration'
        env.store._save(db,project)
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE project_id=?',
                   (env.joint._binding(project),pid))
    return studio, pid, dict(expected_revision=project['revision'], creation_method='canvas-author',
                             approve_canvas=True)


@pytest.mark.parametrize('revision', ['2', '4'])
def test_one_author_one_module_no_publication(env, revision):
    studio, pid, body = setup_project(env, revision=revision)
    job = studio.create(OWNER,pid,body,'canvas-first')
    assert studio.create(OWNER,pid,body,'canvas-first') == job
    assert job['phase'] == 'canvas_author'
    c = job['commission']
    assert c['profile_revision']=='3' and c['budget']['seconds']==3600
    assert c['engine']=='canvas' and not c['allow_publication'] and c['candidates']==1
    assert 'request' not in c and not children(env,'film_module_operations')
    assert studio.step()
    state, = studio.list(OWNER,pid)
    assert state['status']=='active', state.get('error')
    op, = children(env,'film_module_operations')
    assert op['configuration']['profile_revision']==revision and op['author_profile_revision']=='3'
    assert op['deadline_at']-op['created_at']==3600
    assert state['canvas_operation_id']==op['id'] and c['request_key']==op['request_key']
    core = op['document']['core_task']
    assert core['art_direction']['assets'][0]['kind']=='character'
    assert core['film_context']['predecessor'] is None and not core['art_direction']['components']
    assert core['constraints']['allowed_engines']==['canvas']
    assert 'original child' in core['scene']['instruction'] and 'pixel ink' in core['scene']['instruction']
    assert 'frame.local_frame' in core['scene']['instruction']
    assert not op['submit_attempted'] and not op['request'].get('art_lock')
    with pytest.raises(ServiceError,match='direction_changed'):
        studio.freeze(OWNER,pid,job['id'])
    # Simulate an interruption after queueing but before the job saved the child id.
    with env.store.transaction() as db:
        raw = db.execute('SELECT document FROM film_directions WHERE id=?',(job['id'],)).fetchone()[0]
        saved = json.loads(raw)
        del saved['canvas_operation_id']
        db.execute("UPDATE film_directions SET next_check=0,status='working',document=? WHERE id=?",
                   (json.dumps(saved),job['id']))
    assert studio.step()
    assert studio.list(OWNER,pid)[0]['canvas_operation_id'] == op['id']
    assert len(children(env,'film_module_operations')) == 1


@pytest.mark.parametrize('extra,reason', [
    (dict(publish_cast=True),'consent_required'),
    (dict(approve_canvas=False),'consent_required'),
    (dict(creation_method='structured'),'consent_invalid'),
])
def test_manual_permission_is_scoped(env,extra,reason):
    studio,pid,body=setup_project(env)
    with pytest.raises(ServiceError, match=reason):
        studio.create(OWNER,pid,{**body, **extra},'invalid')
    assert not studio.list(OWNER,pid) and not children(env,'film_module_operations')


def test_no_speech_fallback_or_late_predecessor(env):
    studio,pid,body=setup_project(env, silent=False)
    with pytest.raises(ServiceError, match='recording_required'):
        studio.create(OWNER,pid,body,'speech')
    assert not children(env,'film_module_operations')


def test_late_actor_cannot_receive_other_art(env):
    studio,pid,body=setup_project(env, actor=False)
    with pytest.raises(ServiceError, match='first_appearance_required'):
        studio.create(OWNER,pid,body,'late')
    assert not children(env,'film_module_operations')


def test_completed_is_still_an_unpublished_candidate(env, monkeypatch):
    studio,pid,body=setup_project(env)
    job=studio.create(OWNER,pid,body,'one-manual')
    assert studio.step()
    op,=children(env,'film_module_operations')
    frozen=env.creation.prepare_module(op['id'],env.adapter)
    doc=frozen['document']
    assert doc['skill_catalog']['task_sha256']==digest(op['document']['core_task'])
    path='modules/'+doc['target']['namespace']+'/art/character.mjs'
    version=dict(input_document=doc, result=dict(module=dict(engine='canvas',files_sha256={path:'a'*64})))
    child=dict(env.creation.get_module(OWNER,op['id']),status='completed',version_id='fixture-version')
    monkeypatch.setattr(env.facade,'get_module',lambda owner,key:child)
    monkeypatch.setattr(env.facade,'module_package',lambda owner,key:version)
    with env.store.transaction() as db:
        db.execute('UPDATE film_directions SET next_check=0 WHERE id=?',(job['id'],))
    assert studio.step()
    current,=studio.list(OWNER,pid)
    assert current['status']=='awaiting_review',current.get('error')
    assert current['character_sha256']=='a'*64 and 'candidate_id' not in current
    with pytest.raises(ServiceError,match='direction_changed'):
        studio.freeze(OWNER,pid,job['id'])
    with pytest.raises(ServiceError,match='direction_busy'):
        studio.create(OWNER,pid,body,'second-manual')
    assert studio.abandon(OWNER,pid,job['id'])['status']=='abandoned'


def peer_with_preview():
    peer = Peer()
    peer.profile.update(profile=mixed.PROFILE,profile_revision='2',max_timeout_seconds=1200)
    peer.profile['required_model_capabilities'].append('vision')
    return peer


@pytest.mark.parametrize('legacy', [False, True])
def test_author_route_pinned_before_first_tick_and_on_restart(env,legacy,monkeypatch):
    studio,pid,body = setup_project(env)
    peer = peer_with_preview()
    job = studio.create(OWNER,pid,body,'author-route')
    if legacy:
        # Restore a queued commission as written before rev3, with no child yet.
        with env.store.transaction() as db:
            raw, = db.execute('SELECT document FROM film_directions WHERE id=?',(job['id'],)).fetchone()
            saved = json.loads(raw)
            c = saved['commission']
            c['profile_revision'] = '2'
            c['budget']['seconds'] = 1200
            c['request']['instruction'] = c['request']['instruction'].split('\n',1)[1]
            saved['commission_sha256'] = digest(c)
            db.execute('UPDATE film_directions SET document=? WHERE id=?',(json.dumps(saved),job['id']))
    else:
        peer.profiles.append(dict(peer.profile,profile_revision='3',max_timeout_seconds=3600))
    with AgentClient('http://agent.invalid',TOKEN,transport=httpx.MockTransport(peer)) as client:
        gateway = FilmModuleAgentGateway(client,env.adapter,'2')
        def workflow():
            return FilmCreationWorkflow(env.creation,gateway,env.adapter,object(),enabled=True,render_readiness=lambda:True)
        studio.film = workflow()
        assert studio.step()
        child, = children(env,'film_module_operations')
        workflow().tick()
        op = env.creation.operation('module',child['id'])
        expected = '2' if legacy else '3'
        budget = 1200 if legacy else 3600
        assert op['status']=='running',op.get('error')
        assert op['deadline_at']-op['created_at']==budget
        assert peer.request['execution_deadline_at']==op['deadline_at']
        assert peer.request['profile_revision']==expected and budget-60<peer.request['timeout_seconds']<=budget
        assert ('frame.local_frame' in op['document']['scene']['instruction']) is not legacy
        assert gateway.profile_revision=='2' and gateway.max_timeout_seconds==1200
        assert _profile(op['document'],op['input_sha256'],expected,None,None)['revision']==expected
        peer.job.update(state='cancelled',stop_proven=True,pins=dict(profile=mixed.PROFILE,profile_revision=expected),
            attempt=dict(attempt_id=ATTEMPT,fence=1),stop_proof=dict(attempt_id=ATTEMPT,stop_proven=True,fence=1,
                request_sha256='a'*64,result_sha256='b'*64,resource_ids=['offline'],observed_at=op['deadline_at']+1))
        if legacy:
            env.creation.cancel_module(OWNER,op['id'])
        else:
            env.creation.update_operation('module',op['id'],cancel_attempts=1)
        monkeypatch.setattr('video_workbench.film_creation_workflow.time.time',lambda:op['deadline_at']+2)
        workflow().tick()
        end = env.creation.get_module(OWNER,op['id'])
        assert end['status']==('cancelled' if legacy else 'timed_out') and end['stop_proven']
        assert studio.step()
        state, = studio.list(OWNER,pid)
        assert state['error']==('direction_canvas_cancelled' if legacy else 'direction_canvas_timeout')


def test_short_character_route_never_falls_back_to_regular_preview(env):
    studio,pid,body = setup_project(env)
    peer = peer_with_preview()
    peer.profiles.append(dict(peer.profile,profile_revision='3'))
    with AgentClient('http://agent.invalid',TOKEN,transport=httpx.MockTransport(peer)) as client:
        studio.film = FilmCreationWorkflow(env.creation,FilmModuleAgentGateway(client,env.adapter,'2'),
            env.adapter,object(),enabled=True,render_readiness=lambda:True)
        studio.create(OWNER,pid,body,'short-route')
        assert studio.step()
        state, = studio.list(OWNER,pid)
        assert state['error']=='direction_canvas_budget_unavailable'
        assert not peer.uploads and not peer.request and not children(env,'film_module_operations')


@pytest.mark.parametrize('change', ['automatic','tampering','cast','engine'])
def test_policy_and_binding_rechecked_before_activation(env,change):
    studio,pid,body=setup_project(env)
    if change == 'engine':
        with env.store.transaction() as db:
            p=env.store._project(db,OWNER,pid)
            p['scenes'][0]['joint_plan']['rendering_choices']['options']=[]
            env.store._save(db,p)
            body['expected_revision']=p['revision']
        with pytest.raises(ServiceError,match='canvas_not_planned'):
            studio.create(OWNER,pid,body,'unplanned')
        return
    job=studio.create(OWNER,pid,body,'manual')
    with env.store.transaction() as db:
        if change=='automatic':
            p=env.store._project(db,OWNER,pid)
            p['workflow_mode']='automatic'
            env.store._save(db,p)
        elif change=='cast':
            other=dict(job,id='other',status='ready',candidate_id='locked')
            db.execute("INSERT INTO film_directions VALUES(?,?,?,?,?,?,'ready',0,NULL)",
                       ('other',OWNER,pid,'other','existing',json.dumps(other)))
        else:
            raw=db.execute('SELECT document FROM film_directions WHERE id=?',(job['id'],)).fetchone()[0]
            row=json.loads(raw)
            row['commission']['request']['instruction']='replace'
            db.execute('UPDATE film_directions SET document=? WHERE id=?',(json.dumps(row),job['id']))
    assert studio.step()
    state=next(v for v in studio.list(OWNER,pid) if v['id']==job['id'])
    assert state['status']=='failed'
    assert state['error'] in ('direction_cast_already_assigned','direction_canvas_changed',
                              'direction_canvas_consent_required')
    assert not children(env,'film_module_operations')
