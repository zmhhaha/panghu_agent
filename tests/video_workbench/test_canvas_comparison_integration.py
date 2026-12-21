"""Independent review and publication must bind the same original comparison pixels."""
from hashlib import sha256
from io import BytesIO
import json
import random
from types import SimpleNamespace

from PIL import Image
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import canvas_review, canvas_publication
from test_canvas_commission import env
from test_canvas_director_integration import reviewed_parent
from test_canvas_publication import approved


def png(color):
    out=BytesIO(); Image.new('RGB',(320,180),color).save(out,format='PNG'); return out.getvalue()


def test_comparison_contains_unscaled_original_pixels():
    old,new=png('red'),png('blue')
    with Image.open(BytesIO(canvas_review.comparison(old,new))) as board:
        assert board.size==(640,204)
        assert board.getpixel((20,40))==(255,0,0)
        assert board.getpixel((340,40))==(0,0,255)
    # A previous comparison has different dimensions and cannot be nested as a parent.
    with pytest.raises(ServiceError):
        canvas_review.comparison(canvas_review.comparison(old,new),new)


def test_large_detailed_comparison_fits_the_actual_agent_image_protocol():
    from agent_service.profiles.video_animation_review import _image_header, MAX_IMAGE_BYTES
    rng=random.Random(1234)
    images=[]
    for color in ('red','blue'):
        picture=Image.frombytes('RGB',(960,720),rng.randbytes(960*720*3))
        picture.paste(color,(300,250,660,470))
        out=BytesIO(); picture.save(out,format='PNG'); images.append(out.getvalue())
    assert all(len(image)<MAX_IMAGE_BYTES for image in images)
    output=canvas_review.comparison(*images)
    assert len(output)<=MAX_IMAGE_BYTES
    _image_header(output,'comparison.png')
    assert canvas_review.comparison(*images)==output
    with Image.open(BytesIO(output)) as board:
        board=board.convert('RGB'); w=board.width//2; y=24+(board.height-24)//2
        red,blue=board.getpixel((w//2,y)),board.getpixel((w+w//2,y))
        assert red[0]>200 and red[2]<50 and blue[2]>200 and blue[0]<50
        assert w>=640


@pytest.mark.parametrize('tamper',[None,'parent','child','comparison','receipt'])
def test_publication_rebuilds_the_comparison_and_checks_model_receipt(env,reviewed_parent,tamper):
    studio,pid,parent,_,_=reviewed_parent
    old,new=png('red'),png('blue'); image=canvas_review.comparison(old,new)
    hashes={key:sha256(raw).hexdigest() for key,raw in [('parent',old),('context',new),('comparison',image)]}
    parent['canvas_images']['context']=hashes['parent']
    parent['canvas_observations'].update(frames=[0,1],windows={'motion':[0,1]})
    child=dict(id='synthetic-child',parent_direction_id=parent['id'],source_sha256=parent['source_sha256'],
        commission={'project_id':pid},canvas_observations={'author_job':'child-author','frames':[0,1],'windows':{'motion':[0,1]}},
        canvas_images={'context':hashes['context'],'comparison':hashes['comparison']},canvas_review={},
        canvas_comparison=dict(parent_direction_id=parent['id'],parent_context_sha256=hashes['parent'],
            child_context_sha256=hashes['context'],comparison_sha256=hashes['comparison']))
    blind=png('green'); child['canvas_images']['blind']=sha256(blind).hexdigest()
    with env.store.transaction() as db:
        db.execute('UPDATE film_directions SET document=? WHERE id=?',(json.dumps(parent),parent['id']))
        db.execute("UPDATE canvas_review_sheets SET content=?,sha=? WHERE direction=? AND view='context'",
                   (old,hashes['parent'],parent['id']))
        for name,mode,raw in [('blind','art-review',blind),('context','performance-review',image)]:
            view='comparison' if name=='context' else name
            checksum=sha256(raw).hexdigest()
            result=dict(passed=True,issues=[])
            receipt=dict(job_id='review-'+name,operation_id='child-'+name,mode=mode,skill_sha256='a'*64,
                model_image_evidence={'images':[dict(model_request_completed=True,sha256=checksum)]})
            child['canvas_review'][name]=dict(result=result,receipt=receipt,sheet_sha256=checksum,sheet_view=view)
            db.execute('INSERT INTO art_studio_calls VALUES(?,?,?,?,?,?,?,?,?)',
                ('child-'+name,child['id'],mode,'b'*64,'a'*64,'review-'+name,'completed',digest(result),digest(receipt)))
            db.execute('INSERT INTO canvas_review_sheets VALUES(?,?,?,?)',(child['id'],view,checksum,raw))
        db.execute('INSERT INTO canvas_review_sheets VALUES(?,?,?,?)',(child['id'],'context',hashes['context'],new))
        if tamper=='parent': db.execute("UPDATE canvas_review_sheets SET content=? WHERE direction=? AND view='context'",(new,parent['id']))
        if tamper=='child': db.execute("UPDATE canvas_review_sheets SET content=? WHERE direction=? AND view='context'",(old,child['id']))
        if tamper=='comparison': child['canvas_comparison']['comparison_sha256']='0'*64
        if tamper=='receipt': child['canvas_review']['context']['receipt']['model_image_evidence']['images'][0]['sha256']='0'*64
        if tamper:
            with pytest.raises(ServiceError): canvas_publication._verified_evidence(db,child)
        else:
            canvas_publication._verified_evidence(db,child)


def test_reviewer_receives_blind_then_the_actual_two_version_comparison(env,reviewed_parent,monkeypatch):
    studio,pid,parent,_,_=reviewed_parent
    old,new,blind=png('red'),png('blue'),png('green')
    combined=canvas_review.comparison(old,new)
    hashes={name:sha256(raw).hexdigest() for name,raw in [('context',new),('blind',blind),('comparison',combined)]}
    parent_sha=sha256(old).hexdigest()
    parent['canvas_images']['context']=parent_sha
    parent['canvas_observations'].update(frames=[0,1],windows={'motion':[0,1]})
    parent['canvas_review']['context']['result']['summary']='previous review'
    parent['canvas_review']['context']['receipt']['model_image_evidence']['images'][0]['sha256']=parent_sha
    parent['canvas_review']['context']['sheet_sha256']=parent_sha
    child=dict(id='next-version',parent_direction_id=parent['id'],source_sha256=parent['source_sha256'],
        intent=parent['intent'],plan=parent['plan'],commission=parent['commission'],canvas_budget_id=parent['canvas_budget_id'],
        canvas_observations=dict(author_job='child-author',frames=[0,1],windows={'motion':[0,1]},order=[1,0]),
        canvas_images=hashes,canvas_review={},parent_review_sha256=digest(parent['canvas_review']),
        canvas_revision=dict(scope=['expression'],motivation='refine'),review_bindings={'artwork':{},'perform':{}})
    child['review_binding_sha256']=digest(child['review_bindings'])
    child['canvas_comparison']=dict(parent_direction_id=parent['id'],parent_context_sha256=parent_sha,
        child_context_sha256=hashes['context'],comparison_sha256=hashes['comparison'])
    with env.store.transaction() as db:
        db.execute('UPDATE film_directions SET document=? WHERE id=?',(json.dumps(parent),parent['id']))
        db.execute("UPDATE canvas_review_sheets SET content=?,sha=? WHERE direction=? AND view='context'",(old,parent_sha,parent['id']))
        item=parent['canvas_review']['context']; receipt=item['receipt']
        db.execute('UPDATE art_studio_calls SET result_sha=?,receipt_sha=? WHERE operation=?',
            (digest(item['result']),digest(receipt),receipt['operation_id']))
        db.execute("INSERT INTO film_directions VALUES(?,?,?,?,?,?,'active',0,NULL)",
            (child['id'],'local-developer',pid,'child-test','fingerprint',json.dumps(child)))
        for name,raw in [('blind',blind),('context',new),('comparison',combined)]:
            db.execute('INSERT INTO canvas_review_sheets VALUES(?,?,?,?)',(child['id'],name,hashes[name],raw))
    calls=[]
    monkeypatch.setattr(canvas_review,'validate_binding',lambda binding,**kwargs:binding)
    studio.studies.agent=SimpleNamespace(gateway=SimpleNamespace(task_timeout_seconds=30))
    def execute(self,role,prompt,task,image):
        calls.append((role,task,image))
        limits=self.model_limits
        receipt=dict(job_id='review-'+role,usage_receipt=dict(job_id='review-'+role,stop_proven=True,model_limits=limits,
            attempt=dict(attempt_id='one',fence=1),stop_proof=dict(attempt_id='one',fence=1,stop_proven=True),
            usage_evidence=dict(job_id='review-'+role,authoritative=True,all_attempts=True,completeness='complete',
                request_count=1,model_limits_verified=True,model_limits=limits,attempt_id='one',fence=1,stop_proven=True,attempt_count=1)))
        return dict(summary='【风格评分 3/3/3】成立',passed=True,issues=[]),receipt
    monkeypatch.setattr(canvas_review.Commission,'execute',execute)
    canvas_review._review(studio,'local-developer',pid,child,'blind')
    canvas_review._review(studio,'local-developer',pid,child,'context')
    assert calls[0][1]=={} and calls[0][2]==blind
    assert calls[1][2]==combined and calls[1][1]['parent_comparison']['same_scene_frames']==[0,1]
    assert child['canvas_review']['context']['sheet_view']=='comparison'
    assert child['canvas_review']['decision']=='keep'
