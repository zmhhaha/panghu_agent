"""Exercise manual direction against real films and a local module queue. No external calls."""
import json
import pytest
from agent_service.contracts import ServiceError, digest
from video_workbench.direction_studio import DirectionStudio
from video_workbench.film_direction import inputs
from video_workbench.character_studies import CharacterStudies
from test_film_direction import OWNER, env, plan, children, canvas_creation, current_plan_fixture


def setup_project(env, *, silent=True, actor=True):
    canvas_creation(env, None)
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


def test_one_author_one_module_no_publication(env):
    studio, pid, body = setup_project(env)
    job = studio.create(OWNER,pid,body,'canvas-first')
    assert studio.create(OWNER,pid,body,'canvas-first') == job
    assert job['phase'] == 'canvas_author'
    c = job['commission']
    assert c['engine']=='canvas' and not c['allow_publication'] and c['candidates']==1
    assert 'request' not in c and not children(env,'film_module_operations')
    assert studio.step()
    state, = studio.list(OWNER,pid)
    assert state['status']=='active', state.get('error')
    op, = children(env,'film_module_operations')
    assert state['canvas_operation_id']==op['id'] and c['request_key']==op['request_key']
    core = op['document']['core_task']
    assert core['art_direction']['assets'][0]['kind']=='character'
    assert core['film_context']['predecessor'] is None and not core['art_direction']['components']
    assert core['constraints']['allowed_engines']==['canvas']
    assert 'original child' in core['scene']['instruction'] and 'pixel ink' in core['scene']['instruction']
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
