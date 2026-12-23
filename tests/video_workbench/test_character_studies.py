from copy import deepcopy
from hashlib import sha256
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from agent_service.contracts import ServiceError, digest
from video_workbench.app import create_app
from video_workbench.character_author import author
from video_workbench.character_rig import example_design
from video_workbench.character_studies import matches_published_character
from test_art_library import repository


class Model:
    def __init__(self, *, reject=0, lose=False):
        self.reject, self.lose = reject, lose
        self.prompts = []

    def execute(self, mode, system, task, poster):
        self.prompts.append((deepcopy(task), bool(poster)))
        images = []
        if poster and not self.lose:
            images.append(dict(model_request_completed=True,sha256=sha256(poster).hexdigest()))
        if mode == 'performance-review':
            self.reject -= 1
            result = dict(passed=self.reject<0, summary='看过握点', issues=['手指'] if self.reject>=0 else [])
        else:
            result = example_design()
            if 'other_design' in self.prompts[-1][0]:
                result['features']['hair']='crop'
        return result,dict(model_image_evidence=dict(images=images))


def render(design):
    return b'poster',b'movie'


def test_repair_has_image_and_feedback_and_requires_transport_evidence():
    model = Model(reject=1)
    obj = author('a',0,client=model,render=render)
    assert obj['revisions']==1 and obj['review']['passed']
    assert len(obj['history'])==1 and obj['history'][0]['review']['issues']==['手指']
    assert model.prompts[2][1] and model.prompts[2][0]['review']['issues']==['手指']
    with pytest.raises(ServiceError,match='evidence_missing'):
        author('a',0,client=Model(lose=True),render=render)


@pytest.fixture
def studio(tmp_path,monkeypatch):
    monkeypatch.setenv('SERVICE_AUTH_ISSUER','https://issuer.test')
    app = create_app(db_path=tmp_path/'work.db',local_mode=True,background=False,trusted_hosts={'testserver'})
    service = app.state.character_studies
    service.agent = None  # This fixture supplies offline author doubles.
    service.repository = repository(tmp_path)
    model = Model()
    service.author=lambda *args,**kwargs: author(*args,**kwargs,client=model,render=render)
    with TestClient(app,base_url='https://testserver',headers={'Origin':'https://testserver'}) as client:
        client.headers['X-CSRF-Token']=client.get('/api/session').json()['csrf_token']
        client.headers['Idempotency-Key']='character-test-1'
        project=client.post('/api/projects',json=dict(title='new',script='new.')).json()
        yield client, service, model, project['id'], f"/api/v1/projects/{project['id']}/character-studies"


def run_round(service, monkeypatch, seconds):
    with monkeypatch.context() as clock:
        clock.setattr('video_workbench.character_studies.time', SimpleNamespace(time=lambda: 1000.))
        assert service.step() and not service.step()
    with service.store.transaction() as db:
        deadline, = db.execute('SELECT deadline FROM character_studies ORDER BY created DESC LIMIT 1').fetchone()
    assert deadline == 1000 + seconds


def test_study_to_publish_without_implicit_production(studio, monkeypatch):
    c,s,m,pid,path = studio
    body=dict(brief='短发',count=2)
    assert c.post(path,json=dict(body,count=3)).status_code==422
    queued=c.post(path,json=body)
    assert queued.status_code==202,queued.text
    assert c.post(path,json=body).json()==queued.json()
    assert c.post(path,json=dict(body,count=1)).status_code==409
    assert not m.prompts
    run_round(s, monkeypatch, 2100)
    study,=c.get(path).json()['items']
    assert study['status']=='completed' and not study['selected_candidate_id'],study
    first,second=study['candidates']
    assert c.get(first['media_url']).content==b'movie'
    assert c.get(first['poster_url']).content==b'poster'
    with pytest.raises(ServiceError):
        s.lock_for('local-developer',pid,first['id'])
    with pytest.raises(ServiceError):
        s.media('stranger',pid,study['id'],first['id'],'mp4')
    url=path+'/'+study['id']+'/publish'
    key={'Idempotency-Key':'publish-idem-1'}
    opt=dict(candidate_id=first['id'])
    out=c.post(url,json=opt,headers=key)
    assert out.status_code==200,out.text
    assert c.post(url,json=opt,headers=key).json()==out.json()
    assert c.post(url,json=dict(candidate_id=second['id']),headers=key).status_code==409
    lock=s.lock_for('local-developer',pid,first['id'])
    assert 'character.mjs' in s.repository.locked_files(lock)['character']
    with s.store.transaction() as db:
        assert not db.execute('SELECT 1 FROM production_runs').fetchone()
        assert matches_published_character(db,'local-developer',pid,lock)
        assert not matches_published_character(db,'other',pid,lock)
        assert not matches_published_character(db,'local-developer','other',lock)
    assert c.post(path,json=dict(brief='a',count=1,base_candidate_id=second['id'],feedback='改帽子'),
                  headers={'Idempotency-Key':'study-idem-2'}).status_code==202
    assert s.step() and m.prompts[-2][1]
    assert m.prompts[-2][0]['feedback']=='改帽子'
    assert len(c.get(path).json()['items'])==2


def test_lost_git_response_reserves_one_candidate_and_recovers_same_commit(studio, monkeypatch):
    c, s, _, pid, path = studio
    assert c.post(path, json=dict(brief='双款', count=2)).status_code == 202
    assert s.step()
    study, = c.get(path).json()['items']
    first, second = study['candidates']
    url = path + '/' + study['id'] + '/publish'
    commits = []
    publish = s.repository.publish

    def lose_response(manifest, files):
        result = publish(manifest, files)
        commits.append(result['commit'])
        if len(commits) == 1:
            raise ServiceError('production_workspace_git_unavailable', 503)
        return result

    monkeypatch.setattr(s.repository, 'publish', lose_response)
    choice = dict(candidate_id=first['id'])
    assert c.post(url, json=choice).status_code == 503
    pending, = c.get(path).json()['items']
    assert pending['pending_candidate_id'] == first['id'] and not pending['selected_candidate_id']
    with pytest.raises(ServiceError, match='character_not_published'):
        s.lock_for('local-developer', pid, first['id'])
    assert c.post(url, json=dict(candidate_id=second['id'])).status_code == 409
    confirmed = c.post(url, json=choice).json()
    assert confirmed['selected_candidate_id'] == first['id'] and not confirmed['pending_candidate_id']
    assert len(commits) == 2 and commits[0] == commits[1]


def test_failed_repair_keeps_rejected_draft_without_publication(studio, monkeypatch):
    c, s, model, _, path = studio
    model.reject = 1
    execute = model.execute

    def interrupt_repair(*args):
        if len(model.prompts) == 2:
            raise ServiceError('art_studio_submission_pending',409)
        return execute(*args)

    monkeypatch.setattr(model, 'execute', interrupt_repair)
    assert c.post(path, json=dict(brief='短发',count=2)).status_code == 202
    assert s.step()
    study, = c.get(path).json()['items']
    candidate, = study['candidates']
    assert study['status'] == 'failed' and study['error'] == 'art_studio_submission_pending'
    assert len(model.prompts)==2
    assert candidate['repair_failed'] and not candidate['review']['passed']
    assert c.get(candidate['media_url']).content == b'movie'
    assert c.post(path+'/'+study['id']+'/publish', json=dict(candidate_id=candidate['id'])).status_code == 409


def test_review_rejection_never_publishes(studio):
    c,s,m,pid,path = studio
    m.reject=10
    assert c.post(path,json=dict(brief='短发')).status_code==202
    s.step()
    study,=c.get(path).json()['items']
    candidate,=study['candidates']
    assert candidate['revisions']==1 and not candidate['review']['passed']
    assert c.post(path+'/'+study['id']+'/publish',json=dict(candidate_id=candidate['id'])).status_code==409
    assert c.get(candidate['media_url']).status_code==200


def test_recover_interrupted_without_repaying(studio):
    c,s,m,pid,path=studio
    assert c.post(path,json=dict(brief='短发')).status_code==202
    with s.store.transaction() as db:
        db.execute("UPDATE character_studies SET status='running',deadline=0")
    assert not s.step() and not m.prompts
    assert c.get(path).json()['items'][0]['status']=='failed'


def test_sibling_failure_keeps_first_and_checks_media(studio):
    c,s,m,pid,path=studio
    old=s.author
    def failing(brief,index,**kw):
        if index:
            raise ServiceError('test_failure')
        return old(brief,index,**kw)
    s.author=failing
    assert c.post(path,json=dict(brief='双款',count=2)).status_code==202
    assert s.step()
    study,=c.get(path).json()['items']
    candidate,=study['candidates']
    assert study['error']=='test_failure'
    with s.store.transaction() as db:
        db.execute("UPDATE character_drafts SET video=X'00'")
    assert c.get(candidate['media_url']).status_code==409
    assert c.post(path+'/'+study['id']+'/publish',json=dict(candidate_id=candidate['id'])).status_code==409


@pytest.fixture
def directors(monkeypatch):
    # Keep API tests independent of model credentials and the render service.
    state = SimpleNamespace(calls=[], approved=True, redraw=False)

    def candidate(kind, design):
        source, video = (b'', b'') if kind == 'artwork' else (b'export const actor = 1', b'movie')
        return dict(id=uuid4().hex, kind=kind, label=kind, design=design, revisions=0,
                    geometry=dict(passed=True, module_sha256=sha256(source).hexdigest()),
                    review=dict(passed=state.approved), poster=b'poster', video=video, source=source,
                    design_sha256=digest(design), poster_sha256=sha256(b'poster').hexdigest(),
                    video_sha256=sha256(video).hexdigest(), source_sha256=sha256(source).hexdigest())

    def draw(brief, index, *, base, feedback, previous):
        state.calls.append(('artwork', index, base and base['id'], feedback, previous))
        return candidate('artwork', dict(art=dict(hair=feedback or str(index)), proportions={}))

    def perform(brief, index, *, base, feedback, previous):
        state.calls.append(('perform', index, base['id'], feedback, base['design']))
        if state.redraw:
            base['design']['art']['hair'] = 'unauthorized'
        return candidate('performance', dict(base['design'], acting=dict(note=feedback)))

    state.design_artwork = draw
    state.perform_artwork = perform
    monkeypatch.setitem(sys.modules, 'video_workbench.character_studio', state)
    return state


def test_only_selected_artwork_reaches_acting_and_publication(studio, directors, monkeypatch):
    c, s, m, pid, path = studio
    request = dict(mode='artwork', brief='灯笼匠', count=2)
    assert c.post(path, json=request).status_code == 202
    run_round(s, monkeypatch, 7200)
    study, = c.get(path).json()['items']
    assert study['mode'] == 'artwork' and study['status'] == 'completed'
    first, selected = study['candidates']
    assert selected['kind'] == 'artwork' and 'media_url' not in selected
    assert c.get(selected['poster_url']).content == b'poster'
    assert c.get(selected['poster_url'][:-3] + 'mp4').status_code == 404
    assert c.post(path+'/'+study['id']+'/publish', json=dict(candidate_id=first['id'])).status_code == 409
    assert directors.calls[1][-1]['art'] == {'hair': '0'}
    assert not m.prompts and len(directors.calls) == 2
    selected_id = selected['id']
    selection = dict(mode='perform', brief='灯笼匠', base_candidate_id=selected_id)
    key = {'Idempotency-Key': 'perform-first'}
    submitted = c.post(path, json=selection, headers=key)
    assert submitted.status_code == 202
    assert c.post(path, json=selection, headers=key).json() == submitted.json()
    assert c.post(path, json=dict(selection, base_candidate_id=first['id']), headers=key).status_code == 409
    run_round(s, monkeypatch, 7200)
    acting, _ = c.get(path).json()['items']
    assert acting['mode'] == 'perform' and acting['base_candidate_id'] == selected_id
    perf, = acting['candidates']
    assert perf['kind'] == 'performance' and perf['artwork_candidate_id'] == selected_id
    assert c.get(perf['media_url']).content == b'movie'
    assert directors.calls[-1] == ('perform', 0, selected_id, None, {'art': {'hair': '1'}, 'proportions': {}})
    revision = dict(selection, base_candidate_id=perf['id'], feedback='先看笔，再伸手')
    assert c.post(path, json=revision, headers={'Idempotency-Key':'revise-acting'}).status_code == 202
    assert s.step()
    revised = c.get(path).json()['items'][0]
    child, = revised['candidates']
    assert revised['base_candidate_id'] == perf['id'] and child['artwork_candidate_id'] == selected_id
    assert directors.calls[-1][2:4] == (perf['id'], revision['feedback'])
    assert len(directors.calls) == 4
    # The API hands the exact design to the rig and keeps the chosen source ID in Git metadata.
    from video_workbench import character_rig
    monkeypatch.setattr(character_rig, 'rig_interface', lambda design: dict(hair=design['art']['hair']))
    # Do not publish an older rehearsal with a newer painter's interface.
    monkeypatch.setattr(character_rig, 'compile_module', lambda design: 'export const actor = 2')
    assert c.post(path+'/'+revised['id']+'/publish', json=dict(candidate_id=child['id'])).status_code == 409
    monkeypatch.setattr(character_rig, 'compile_module', lambda design: 'export const actor = 1')
    assert c.post(path+'/'+revised['id']+'/publish', json=dict(candidate_id=child['id'])).status_code == 200
    lock = s.lock_for('local-developer', pid, child['id'])
    assert lock['modules']['character']['source']['artwork_candidate_id'] == selected_id
    assert lock['modules']['character']['interface']['rig']['hair'] == '1'
    with s.store.transaction() as db:
        assert not db.execute('SELECT 1 FROM production_runs').fetchone()


def test_story_action_is_optional_scoped_to_performance_and_retained_on_retry(studio, monkeypatch):
    from video_workbench import character_studio
    from test_character_story import beat
    from test_character_art import artwork
    from test_character_studio import Model as StoryModel, PASS

    client, service, _, _, path = studio
    model = StoryModel(artwork(), PASS, beat(), PASS, beat(), PASS)
    from types import SimpleNamespace
    service.agent = SimpleNamespace(bind=lambda *args:model)
    monkeypatch.setattr(model, 'close', lambda: None, raising=False)
    monkeypatch.setattr(character_studio, 'art_sheet', lambda d: b'art')
    monkeypatch.setattr(character_studio, 'render_rehearsal', render)
    art = dict(mode='artwork', brief='画家')
    assert client.post(path, json=dict(art, story_action='挥手')).status_code == 422
    assert client.post(path, json=art).status_code == 202 and service.step()
    original = client.get(path).json()['items'][0]['candidates'][0]
    submit = dict(mode='perform', brief='画家', base_candidate_id=original['id'])
    for bad in ('   ', 'x'*1601, True):
        assert client.post(path, json=dict(submit, story_action=bad)).status_code == 422
    action = '弯腰拿起画笔'
    client.headers['Idempotency-Key'] = 'story-choose'
    assert client.post(path, json=dict(submit, story_action=action)).status_code == 202
    assert client.post(path, json=dict(submit, story_action='挥手')).status_code == 409
    assert service.step()
    first = client.get(path).json()['items'][0]
    assert first['story_action'] == action and first['status'] == 'completed'
    child = dict(submit, base_candidate_id=first['candidates'][0]['id'], feedback='动作柔和些')
    client.headers['Idempotency-Key'] = 'story-revise'
    queued = client.post(path, json=child).json()
    assert queued['story_action'] == action and client.post(path, json=child).json() == queued
    assert service.step()
    revision = client.get(path).json()['items'][0]
    assert revision['status'] == 'completed' and revision['story_action'] == action
    assert revision['candidates'][0]['artwork_candidate_id'] == original['id']
    assert model.prompts[-2][1]['story_action'] == action


def test_selection_requires_project_approval_and_unchanged_artwork(studio, directors):
    c, s, m, pid, path = studio
    directors.approved = False
    assert c.post(path, json=dict(mode='artwork', brief='灯笼匠')).status_code == 202
    assert s.step()
    study, = c.get(path).json()['items']
    art, = study['candidates']
    c.headers['Idempotency-Key'] = 'next-request'
    choice = dict(mode='perform', brief='灯笼匠', base_candidate_id=art['id'])
    assert c.post(path, json=choice).status_code == 409
    assert c.post(path, json=dict(choice, mode='classic', feedback='重画')).status_code == 409
    assert c.post(path, json=dict(choice, feedback='跳过美术评审')).status_code == 409
    assert c.post(path, json=dict(choice, count=2)).status_code == 422
    assert c.post(path, json=dict(mode='perform', brief='未选')).status_code == 422
    assert not s.step() and len(directors.calls) == 1 and not m.prompts
    directors.approved = True
    assert c.post(path, json=dict(choice, mode='artwork', feedback='短发')).status_code == 202
    assert s.step()
    fixed = c.get(path).json()['items'][0]
    assert directors.calls[-1][2:4] == (art['id'], '短发')
    choice['base_candidate_id'] = fixed['candidates'][0]['id']
    c.headers['Idempotency-Key'] = 'perform-revised'
    assert c.post(path, json=dict(choice, brief='不同人物')).status_code == 409
    other = c.post('/api/projects', json=dict(title='other', script='other.')).json()['id']
    assert c.post(path.replace(pid,other), json=choice).status_code == 404
    with pytest.raises(ServiceError):
        s.create('stranger', pid, dict(choice, count=1), 'foreign-upload')
    directors.redraw = True
    assert c.post(path, json=choice).status_code == 202
    assert s.step()
    rejected = c.get(path).json()['items'][0]
    assert rejected['status'] == 'failed' and rejected['error'] == 'character_snapshot_changed'
    assert rejected['candidates'] == []
    assert c.get(fixed['candidates'][0]['poster_url']).content == b'poster'


@pytest.mark.parametrize('change,code', [('poster', 'character_media_changed'),
                                         ('design', 'character_snapshot_changed')])
def test_selection_rechecks_snapshot_before_work_and_does_not_restart_interrupted_calls(studio, directors,
                                                                                         change, code):
    c, s, _, _, path = studio
    assert c.post(path, json=dict(mode='artwork', brief='灯笼匠', count=2)).status_code == 202
    assert s.step()
    study, = c.get(path).json()['items']
    first, second = study['candidates']
    choice = dict(mode='perform', brief='灯笼匠', base_candidate_id=first['id'])
    assert c.post(path, json=choice, headers={'Idempotency-Key':'select-a'}).status_code == 202
    with s.store.transaction() as db:
        if change == 'poster':
            db.execute("UPDATE character_drafts SET poster=X'00' WHERE id=?", (first['id'],))
        else:
            raw, = db.execute('SELECT document FROM character_drafts WHERE id=?', (first['id'],)).fetchone()
            document = json.loads(raw)
            document['design']['art']['hair'] = 'changed'
            document['design_sha256'] = digest(document['design'])
            db.execute('UPDATE character_drafts SET document=? WHERE id=?', (json.dumps(document), first['id']))
    assert s.step()
    assert c.get(path).json()['items'][0]['error'] == code
    choice['base_candidate_id'] = second['id']
    assert c.post(path, json=choice, headers={'Idempotency-Key':'select-b'}).status_code == 202
    with s.store.transaction() as db:
        db.execute("UPDATE character_studies SET status='running', deadline=0 WHERE status='queued'")
    assert not s.step() and len(directors.calls) == 2
    failed, _, original = c.get(path).json()['items']
    assert failed['error'] == 'character_author_interrupted' and failed['status'] == 'failed'
    assert original == study
    assert c.get(second['poster_url']).content == b'poster'
