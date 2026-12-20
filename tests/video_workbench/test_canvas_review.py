"""Private sheet generation, two independent passes, and explicit, version-bound publication."""
import base64
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace

from PIL import Image
import pytest
from agent_service.contracts import digest, ServiceError
from video_workbench import canvas_review as review
from video_workbench.direction_studio import CanvasApproval
from test_canvas_commission import env, setup_project, children, OWNER


def evidence(op, windows):
    stream=BytesIO()
    canvas=Image.new('RGB',(640,360),'yellow')
    for i in range(5):
        canvas.paste((i*40,40,90),(213*(i%3),60+120*(i//3),213*(i%3+1),180+120*(i//3)))
    canvas.save(stream,'JPEG')
    raw=stream.getvalue()
    def view(name,frames):
        return dict(view=name,frames=frames,painted_frames=frames,source_sha256='a'*64,
                    output_sha256='b'*64,image_sha256s=[sha256(raw).hexdigest()]*len(frames),
                    images=[base64.b64encode(raw).decode()]*len(frames))
    return dict(schema='canvas-character-views.v1',job_id=op['job_id'],input_sha256=op['input_sha256'],
                source_sha256='a'*64,attempt_id='current',output_sha256='b'*64,windows=windows,
                views=[view('study',[0]),*[view('scene',frames) for frames in windows.values()]])


def test_wrong_version_or_missing_poses_never_become_a_review():
    w={'gait':[0,2,4,6,8],'contact':[10,11,12]}
    job=dict(input_sha256='c'*64,character_sha256='a'*64,job_id='author')
    sample=evidence(job,w)
    for violation in ('empty','actor','image','frame'):
        changed=deepcopy(sample)
        if violation=='empty':
            changed['views'].pop()
        elif violation=='actor':
            changed['input_sha256']='d'*64
        elif violation=='image':
            changed['views'][0]['image_sha256s'][0]='d'*64
        else:
            changed['views'][1]['painted_frames']=[]
        with pytest.raises(ServiceError):
            review.sheets(changed,job,'author',w)


@pytest.mark.parametrize('decision,extra',[
    ('keep',False),('observe',False),('revise',True),('blocked',True),('keep',True),
    ('observe',True),('observe','missing'),('observe','again')])
def test_blind_then_scene_then_authorization(env,monkeypatch,decision,extra):
    studio,pid,body=setup_project(env)
    job=studio.create(OWNER,pid,dict(body,approve_review=True,approve_supplement=bool(extra)),'casting')
    calls=[]
    binding=dict(content_version='commit',catalog_sha256='c'*64,
                 files={'references/guidance.md':'【保留】【补看】【修订】【技术阻断】'})
    studio.studies.agent=SimpleNamespace(bind=lambda *args:SimpleNamespace(binding=binding),
                                          gateway=SimpleNamespace(task_timeout_seconds=120))
    monkeypatch.setattr(review,'validate_binding',lambda b,**kw:b)

    def execute(client,role,system,task,image):
        assert image.startswith(b'\x89PNG')
        calls.append((role,task))
        issues={'keep':[],'observe':['【补看】呼吸动作'],'revise':['【修订】抬手'],'blocked':['【技术阻断】断臂']}
        problems=['【补看】需要实景'] if role=='art-review' else issues[decision]
        if client.index==2:
            assert role=='performance-review' and task['questions']==['【补看】呼吸动作']
            assert task['frames']==[0,1,2] and task['previous_frames']
            if extra!='again':
                problems=[]
            role='supplement'
        return dict(summary='【风格评分 3/3/3】安静',passed=not problems,issues=problems),dict(job_id=role)

    monkeypatch.setattr(review.Commission,'execute',execute)
    def tick():
        with env.store.transaction() as db:
            db.execute('UPDATE film_directions SET next_check=0 WHERE id=?',(job['id'],))
        assert studio.step()
        state,=studio.list(OWNER,pid)
        assert state['status']!='failed', state.get('error')
        return state
    assert tick()['phase']=='canvas_author'
    tick()
    op,=children(env,'film_module_operations')
    doc=env.creation.prepare_module(op['id'],env.adapter)['document']
    path='modules/'+doc['target']['namespace']+'/art/character.mjs'
    package=dict(input_document=doc,result=dict(module=dict(engine='canvas',files_sha256={path:'a'*64})))
    child=dict(env.creation.get_module(OWNER,op['id']),status='completed',version_id='v1',job_id='author')
    monkeypatch.setattr(env.facade,'get_module',lambda *a:child)
    monkeypatch.setattr(env.facade,'module_package',lambda *a:package)
    transport=evidence(child,doc['art_direction']['character_windows'])
    monkeypatch.setattr(env.facade,'gateway',SimpleNamespace(client=SimpleNamespace(
        character_views=lambda j:transport)),raising=False)
    assert tick()['phase']=='canvas_evidence'
    assert tick()['phase']=='canvas_blind'
    assert tick()['phase']=='canvas_context'
    state=tick()
    if extra and decision=='observe':
        assert state['phase']=='canvas_supplement' and state['commission']['budget']['reviews']==3
        def generate(studio,owner,pid,job):
            if extra=='missing':
                raise ServiceError('canvas_followup_media_changed',409)
            data=review.load_sheet(studio,owner,pid,job['id'],'context')
            r=job['canvas_review']
            r.update(supplement_source=dict(context_sha256=digest(r['context']),
                     timeline_sha256=job['commission']['timeline_sha256'],version_id='v1'),
                     supplement_frames=[0,1,2])
            job['phase']='canvas_recheck'
            job['canvas_images']['supplement']=sha256(data).hexdigest()
            return {'supplement':data}
        monkeypatch.setattr('video_workbench.canvas_supplement.generate',generate)
        state=tick()
        if extra=='missing':
            assert state['canvas_review']['supplement_error']=='canvas_followup_media_changed'
        else:
            assert state['phase']=='canvas_recheck'
            state=tick()
            assert state['canvas_review']['context']['issues']==['【补看】呼吸动作']
            assert state['canvas_review']['supplement_frames']==[0,1,2]
            assert review.load_sheet(studio,OWNER,pid,job['id'],'supplement')
            if extra!='again':
                decision='keep'
    assert len(calls)==(3 if 'supplement' in state['canvas_review'] else 2)
    assert state['status']=='awaiting_review' and state['canvas_review']['decision']==decision
    assert calls[0]==('art-review',{}) and calls[1][1]['character']=='original child'
    assert calls[1][1]['blind_to_original']!=list(range(5))
    assert 'review_bindings' not in state and 'canvas_observations' not in state
    assert review.load_sheet(studio,OWNER,pid,job['id'],'context')
    with pytest.raises(ServiceError):
        review.load_sheet(studio,'other',pid,job['id'],'blind')
    approval=CanvasApproval(approve=True,character_sha256=state['character_sha256'],review_sha256=state['review_sha256'])
    with pytest.raises(ServiceError,match='approval_required'):
        studio.approve_canvas(OWNER,pid,job['id'],approval.model_copy(update={'review_sha256':'0'*64}),'wrong')
    if decision=='keep':
        pending=studio.approve_canvas(OWNER,pid,job['id'],approval,'manual-approval')
        assert pending['phase']=='canvas_publication' and 'candidate_id' not in pending
        assert studio.approve_canvas(OWNER,pid,job['id'],approval,'manual-approval')==pending
    else:
        with pytest.raises(ServiceError,match='approval_required'):
            studio.approve_canvas(OWNER,pid,job['id'],approval,'reject')
        assert studio.abandon(OWNER,pid,job['id'])['human_rejection']
