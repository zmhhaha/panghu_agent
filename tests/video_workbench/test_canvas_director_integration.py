"""Director decisions use real SQLite, M1 receipt records and private parent views."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import canvas_budget
from video_workbench.direction_studio import CanvasApproval
from test_canvas_commission import OWNER, env
from test_canvas_publication import approved
from test_canvas_revision_integration import ACTOR, SOURCE, package, observations
from test_canvas_budget_integration import quota


@pytest.fixture
def reviewed_parent(env, approved):
    studio, pid, job, _, _, _ = approved
    parent = package()
    views = observations(parent, 'author')
    job['canvas_observations']['evidence_sha256'] = digest(views)
    checksum = parent['result']['module']['files_sha256'][ACTOR]
    job.update(status='awaiting_review', phase='canvas_review', character_sha256=checksum,
               input_sha256=parent['input_sha256'], canvas_version_id='parent-version')
    job['commission'].update(character_id='actor', timeline_sha256='a'*64)
    job['commission']['request']['instruction'] = 'Synthetic original instruction'
    job['commission_sha256'] = digest(job['commission'])
    job['canvas_review'].update(character_sha256=checksum, input_sha256=parent['input_sha256'], issues=[])
    job.pop('canvas_consent', None)
    op = dict(status='completed', version_id='parent-version', input_sha256=parent['input_sha256'], job_id='author')
    studio.film = SimpleNamespace(module_package=lambda owner, key: deepcopy(parent),
        get_module=lambda owner, key: deepcopy(op),
        gateway=SimpleNamespace(client=SimpleNamespace(character_views=lambda key: deepcopy(views))))
    grant = dict(limits=quota(8, 16, 8, 100, 5000), final_review=quota(1, 2, 1, 5, 30),
                 recovery=quota(1, 2, 1, 5, 30), max_requests_per_task=2)
    with env.store.transaction() as db:
        canvas_budget.freeze(db, OWNER, pid, job, grant)
        db.execute("UPDATE film_directions SET status='awaiting_review',document=? WHERE id=?",
                   (json.dumps(job), job['id']))
        db.execute('INSERT INTO film_module_versions VALUES(?,?,?,?,?,?,?)',
                   ('parent-version',OWNER,pid,'scene','op',json.dumps({}),json.dumps(parent)))
    return studio,pid,job,parent,views


def decision(job, action, **extra):
    return dict(action=action, character_sha256=job['character_sha256'],
                review_sha256=digest(job['canvas_review']), motivation='改善实景眼神', **extra)


def test_derived_head_replay_and_rollback_keep_parent_private(env, reviewed_parent):
    studio,pid,parent,package_,views = reviewed_parent
    body = decision(parent,'derive',scope=['expression'],source_snippets=['calm'])
    child = studio.decide_canvas(OWNER,pid,parent['id'],body,'derive-once')
    assert child['parent_direction_id']==parent['id'] and child['status']=='active'
    assert child['canvas_revision']['parent_package_sha256']==digest(package_)
    assert studio.decide_canvas(OWNER,pid,parent['id'],body,'derive-once')['id']==child['id']
    with pytest.raises(ServiceError,match='idempotency_conflict'):
        studio.decide_canvas(OWNER,pid,parent['id'],dict(body,motivation='other'),'derive-once')
    approval=CanvasApproval(approve=True,character_sha256=parent['character_sha256'],
                            review_sha256=digest(parent['canvas_review']))
    with pytest.raises(ServiceError):
        studio.approve_canvas(OWNER,pid,parent['id'],approval,'old-version-publish')
    # Simulate failed execution without creating a model call; the ancestor stays intact.
    with env.store.transaction() as db:
        row=db.execute('SELECT document FROM film_directions WHERE id=?',(child['id'],)).fetchone()
        saved=json.loads(row[0]); saved.update(status='failed',error='canvas_budget_usage_unknown')
        db.execute("UPDATE film_directions SET status='failed',document=? WHERE id=?",(json.dumps(saved),child['id']))
    rolled=studio.decide_canvas(OWNER,pid,child['id'],dict(action='rollback',
        character_sha256=parent['character_sha256'],review_sha256=digest({}),
        motivation='保留较好的原稿',target_direction_id=parent['id']),'rollback-once')
    assert rolled['id']==parent['id'] and rolled['status']=='awaiting_review'
    assert rolled['canvas_review']['passed'] and not rolled.get('candidate_id')
    assert studio.approve_canvas(OWNER,pid,parent['id'],approval,'explicit-parent-publish')['phase']=='canvas_publication'


def test_step_reaches_child_admission_with_reviewed_parent_still_saved(env, reviewed_parent):
    studio,pid,parent,_,_ = reviewed_parent
    # Supply the real frozen-commission fields required by the author worker.
    from video_workbench.character_drawing import EXPRESSION_STUDY
    parent['commission'].update(profile_revision='3', allow_publication=False,
        budget={'seconds':3600, 'preview_renders':4, 'preview_images':24, 'reviews':2},
        scene_id='scene', instruction_sha256=digest(EXPRESSION_STUDY))
    parent['commission_sha256']=digest(parent['commission'])
    with env.store.transaction() as db:
        db.execute('UPDATE film_directions SET document=? WHERE id=?', (json.dumps(parent),parent['id']))
    child=studio.decide_canvas(OWNER,pid,parent['id'],decision(parent,'derive',scope=['whole']),'derive-step')
    def unavailable(owner, key):
        raise ServiceError('fixture_admission_reached',503)
    studio.film.module_by_request_key=unavailable
    assert studio.step()
    state=next(row for row in studio.list(OWNER,pid) if row['id']==child['id'])
    assert state['status']=='failed' and state['error']=='fixture_admission_reached'
    assert next(row for row in studio.list(OWNER,pid) if row['id']==parent['id'])['status']=='awaiting_review'


@pytest.mark.parametrize('suggestion,decision,passed,expected', [
    ('【导演建议：保留】画风成立','keep',True,'keep'),
    ('【导演建议：退回作者】眼神需改善','revise',False,'return'),
    ('【导演建议：导演派生】接触需改善','revise',False,'derive'),
    ('【导演建议：导演派生】不应与通过矛盾','keep',True,None),
    ('没有建议','revise',False,None),
    ('【导演建议：导演派生】补看不足','observe',False,None),
    ('【导演建议：导演派生】一【导演建议：退回作者】二','revise',False,None),
])
def test_automatic_recommendations_require_compatible_unambiguous_review(suggestion,decision,passed,expected):
    from video_workbench.canvas_director import automatic
    issues=[] if passed else ['【修订】眼神']
    result=dict(summary='【风格评分 3/3/3】'+suggestion,passed=passed,issues=issues)
    job=dict(intent=dict(director_policy='evidence',director_scope=['whole']),character_sha256='a'*64,
        canvas_review=dict(passed=passed,decision=decision,issues=issues,context=dict(result=result)))
    action=automatic(None,None,None,job)
    assert (action and action['action']) == expected
    if action and action['action']!='keep':
        job['parent_direction_id']='parent'
        assert automatic(None,None,None,job) is None


def test_http_decision_route_uses_the_real_director_and_sqlite(env,reviewed_parent):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from video_workbench.direction_studio import register_routes
    studio,pid,parent,_,_=reviewed_parent
    app=FastAPI()
    register_routes(app,studio,lambda:OWNER,lambda:OWNER,lambda key:key)
    path=f"/api/v1/projects/{pid}/directions/{parent['id']}/canvas/decision"
    body=decision(parent,'derive',scope=['expression'],source_snippets=['calm'])
    with TestClient(app) as client:
        response=client.post(path,json=body,headers={'Idempotency-Key':'route-derive'})
        assert response.status_code==202,response.text
        assert response.json()['parent_direction_id']==parent['id']
        replay=client.post(path,json=body,headers={'Idempotency-Key':'route-derive'})
        assert replay.json()['id']==response.json()['id']
    with env.store.transaction() as db:
        assert db.execute("SELECT count(*) FROM film_directions WHERE project=?",(pid,)).fetchone()[0]==2
