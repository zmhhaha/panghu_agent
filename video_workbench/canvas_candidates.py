"""Independent bounded original drafts; explicit human promotion, never publication."""
from copy import deepcopy
from hashlib import sha256
from .film_direction import require_character_work
import json
import secrets
import time
from uuid import uuid4

from pydantic import Field
from agent_service.contracts import ServiceError,digest
from agent_service.evaluation_skills import validate_binding
from agent_service.profiles.video_art_studio import REVIEWS
from .film_direction import Strict,inputs
from .production_layers import require


class Selection(Strict):
    candidate_id: str | None = None
    rejected_ids: list[str] = Field(default_factory=list,max_length=2)
    selection_sha256: str = Field(pattern='^[a-f0-9]{64}$')
    approve: bool = False


def fingerprint(batch):
    return digest({k:v for k,v in batch.items() if k!='selection_sha256'})


def freeze(job):
    original=deepcopy(job['commission'])
    children=[]
    for _ in range(2):
        child=deepcopy(job)
        child['id']=uuid4().hex
        c=child['commission']
        namespace='actor_'+child['id'][:20]
        c.update(character_id=namespace,request_key='canvas-author:'+child['id'])
        c['request']['target']=dict(namespace=namespace,module_id=namespace,transition_target=None)
        c['budget'].update(preview_renders=2,preview_images=12)
        child.update(commission_sha256=digest(c),canvas_candidate_mode='draft',phase='canvas_prepare')
        children.append(child)
    secrets.SystemRandom().shuffle(children)
    job['canvas_candidates']=dict(items=children,selected_id=None,original_commission=original)
    job['canvas_candidates']['selection_sha256']=fingerprint(job['canvas_candidates'])
    job.update(phase='canvas_candidates')


def public(batch):
    items=[]
    for child in batch['items']:
        review=child.get('draft_review',{})
        shown={k:review[k] for k in ('passed','decision','issues','style_scores') if k in review}
        for stage in ('blind','style'):
            if stage in review:
                shown[stage]=review[stage]['result']
        items.append(dict(id=child['id'],status=child['status'],character_sha256=child.get('character_sha256'),
            version_id=child.get('canvas_version_id'),review=shown or None,
            rejected=child.get('human_rejection',False),error=child.get('error')))
    return dict(items=items,selected_id=batch['selected_id'],selection_sha256=batch['selection_sha256'])


def _sheet(studio,root,child,view,raw=None):
    key='draft:'+child['id']+':'+view
    with studio.store.transaction() as db:
        if raw is not None:
            db.execute('INSERT OR REPLACE INTO canvas_review_sheets VALUES(?,?,?,?)',
                       (root['id'],key,sha256(raw).hexdigest(),raw))
        row=db.execute('SELECT content,sha FROM canvas_review_sheets WHERE direction=? AND view=?',
                       (root['id'],key)).fetchone()
        require(row and sha256(row[0]).hexdigest()==row[1]==child['canvas_images'][view],
                'direction_canvas_evidence_changed',409)
        return bytes(row[0])


def _review(studio,owner,pid,root,child):
    from .art_agent import Commission
    from .canvas_budget import reserve,settle,model_limits
    from .canvas_review import BLIND,FORMAT
    from .character_style import grade
    review=child.setdefault('draft_review',{})
    stage='blind' if 'blind' not in review else 'style'
    binding=validate_binding(child['review_bindings']['artwork'],expected_skill_id=REVIEWS['art-review'])
    require(digest(child['review_bindings'])==child['review_binding_sha256'],'direction_canvas_skill_changed',409)
    agent=studio.studies.agent
    limits=model_limits(studio,root)
    client=Commission(agent,child['id'],0 if stage=='blind' else 1,'art-review',binding,
                     time.time()+agent.gateway.task_timeout_seconds,studio.stopping,model_limits=limits)
    image=_sheet(studio,root,child,'blind')
    task={} if stage=='blind' else dict(style=root['plan']['guide']['style'],character=root['intent']['lead'])
    prompt=BLIND if stage=='blind' else '按冻结委托的画风和身份核实这份静态小稿的整体统一性与适配度。仅评价可见造型，不评价尚未委托的完整动作。不指定坐标，允许保留。'
    operation='draft-review:'+child['id']+':'+stage
    reserve(studio,root,operation,images=1,seconds=agent.gateway.task_timeout_seconds)
    result,receipt=client.execute('art-review',prompt+FORMAT,task,image)
    settle(studio,root,operation,receipt.get('usage_receipt') or {},images=1)
    require(receipt['job_id']!=child['author_job'] and
            (stage=='blind' or receipt['job_id']!=review['blind']['receipt']['job_id']),
            'direction_canvas_review_independence',409)
    review[stage]=dict(result=result,receipt=receipt,sheet_sha256=sha256(image).hexdigest())
    if stage=='style':
        graded=grade(result,pixel=False)
        initial=grade(review['blind']['result'],pixel=False)
        passed=graded['passed'] and initial['passed']
        issues=list(dict.fromkeys(initial['issues']+graded['issues']))
        review.update(passed=passed,decision='keep' if passed else
                      'observe' if issues and all(i.startswith('【补看】') for i in issues) else 'revise',
                      issues=issues,style_scores=graded['style_scores'])
        child.update(status='awaiting_review',phase='draft_ready')


def advance(studio,owner,pid,job):
    from .canvas_commission import advance as author
    from .canvas_review import _prepare,sheets
    from .canvas_budget import reserve_parallel,model_limits
    batch=job['canvas_candidates']
    require(batch['selection_sha256']==fingerprint(batch),'canvas_candidates_changed',409)
    children=batch['items']
    if all(c['phase']=='canvas_prepare' for c in children):
        # Freeze reviewer skills before either author receives its independent task.
        for child in children:
            _prepare(studio,child)
    if any(c['phase']=='canvas_author' for c in children):
        reserve_parallel(studio,job,[('author:'+c['id'],dict(renders=2,images=12,requests=min(4,model_limits(studio,job)['max_requests']),
            seconds=c['commission']['budget']['seconds'])) for c in children])
    # Poll both authors each pass; submission order confers no selection advantage.
    for child in children:
        if child['phase']=='canvas_author':
            try:
                author(studio,owner,pid,child)
                if child['status']=='awaiting_review':
                    child.update(status='active',phase='draft_observe')
            except ServiceError as exc:
                child.update(status='failed',phase='draft_failed',error=exc.code)
    # Do not start paid reviews until every author's usage has been reconciled.
    if any(c['phase']=='canvas_author' for c in children):
        batch['selection_sha256']=fingerprint(batch)
        return
    from .canvas_budget import snapshot
    with studio.store.transaction() as db:
        usage=snapshot(db,job['canvas_budget_id'])
    for child in children:
        if child['phase']=='draft_observe':
            op=studio.film.get_module(owner,child['canvas_operation_id'])
            evidence=studio.film.gateway.client.character_views(op['job_id'])
            require(op['version_id']==child['canvas_version_id'] and op['input_sha256']==child['input_sha256'],
                    'direction_canvas_changed',409)
            try:
                images,obs=sheets(evidence,child,op['job_id'],{'motion':[0]})
            except (ServiceError,KeyError,ValueError,TypeError,OSError):
                child.update(status='failed',phase='draft_failed',error='direction_canvas_missing_views')
                continue
            child.update(canvas_images={k:sha256(v).hexdigest() for k,v in images.items()},
                         author_job=op['job_id'],draft_observations=obs,phase='draft_review')
            for view,raw in images.items():
                _sheet(studio,job,child,view,raw)
        if child['phase']=='draft_review' and usage['usage_complete']:
            try:
                _review(studio,owner,pid,job,child)
            except ServiceError as exc:
                if exc.code in ('art_studio_result_pending','art_studio_submission_pending'):
                    child['error']=exc.code
                else:
                    child.update(status='failed',phase='draft_failed',error=exc.code)
            break
    if not usage['usage_complete']:
        job.update(status='awaiting_review',phase='canvas_candidate_selection',
                   candidate_error='canvas_budget_usage_unknown')
    if all(c['phase'] in ('draft_ready','draft_failed') for c in children):
        job.update(status='awaiting_review',phase='canvas_candidate_selection')
    batch['selection_sha256']=fingerprint(batch)


def select(studio,owner,pid,key,body,idem):
    from .canvas_budget import snapshot
    fp=digest(body.model_dump())
    # External evidence lookup precedes the mutation transaction. The signed
    # selection snapshot is rechecked atomically before applying the result.
    if body.approve:
        with studio.store.transaction() as db:
            observed_project=studio.store._project(db,owner,pid)
            row=db.execute('SELECT document FROM film_directions WHERE id=? AND owner=? AND project=?',
                           (key,owner,pid)).fetchone()
            require(row,'direction_not_found',404)
            observed=json.loads(row[0])
        batch=observed.get('canvas_candidates') or {}
        replay=next((v for v in batch.get('selection_history',[]) if v['key']==idem),None)
        if not replay:
            require_character_work(observed_project)
            winner=next((c for c in batch.get('items',[]) if c['id']==body.candidate_id),None)
            require(winner and not winner.get('human_rejection') and winner.get('draft_review',{}).get('passed') is True,
                    'canvas_candidate_selection_required',409)
            verify(studio,owner,pid,observed,winner)
    with studio.store.transaction() as db:
        project=studio.store._project(db,owner,pid)
        source=inputs(project)
        row=db.execute('SELECT document FROM film_directions WHERE id=? AND owner=? AND project=?',
                       (key,owner,pid)).fetchone()
        require(row,'direction_not_found',404)
        job=json.loads(row[0]); batch=job.get('canvas_candidates')
        require(batch,'canvas_candidates_required',409)
        previous=next((v for v in batch.get('selection_history',[]) if v['key']==idem),None)
        if previous:
            require(previous['sha256']==fp,'idempotency_conflict',409)
            return studio._view_with_budget(db,job,source)
        require_character_work(project)
        require(project.get('workflow_mode')!='automatic' and digest(source)==job['source_sha256']
                and not project.get('workflow_needs_plan') and job['status']=='awaiting_review'
                and job['phase']=='canvas_candidate_selection'
                and body.selection_sha256==batch['selection_sha256']==fingerprint(batch),
                'canvas_candidates_changed',409)
        candidates={c['id']:c for c in batch['items']}
        require(set(body.rejected_ids)<=candidates.keys() and len(set(body.rejected_ids))==len(body.rejected_ids),
                'canvas_candidate_invalid',422)
        for cid in body.rejected_ids:
            candidates[cid]['human_rejection']=True
        if body.approve:
            winner=candidates.get(body.candidate_id)
            require(winner and not winner.get('human_rejection') and winner.get('draft_review',{}).get('passed') is True
                    and winner['phase']=='draft_ready','canvas_candidate_selection_required',409)
            state=snapshot(db,job['canvas_budget_id'])
            require(state['usage_complete'],'canvas_budget_usage_unknown',409)
            c=deepcopy(batch['original_commission'])
            c.update(character_id=winner['commission']['character_id'])
            c['request']['target']=deepcopy(winner['commission']['request']['target'])
            c['request']['base_module_version_id']=winner['canvas_version_id']
            job.update(commission=c,commission_sha256=digest(c),canvas_candidate_mode='promotion',
                       promoted_character_sha256=winner['character_sha256'],phase='canvas_prepare',status='active')
            batch['selected_id']=winner['id']
        else:
            require(body.candidate_id is None,'canvas_candidate_selection_required',422)
        batch.setdefault('selection_history',[]).append(dict(key=idem,sha256=fp))
        batch['selection_sha256']=fingerprint(batch)
        db.execute('UPDATE film_directions SET document=?,status=?,next_check=0,claim=NULL WHERE id=?',
                   (json.dumps(job),job['status'],key))
        result=studio._view_with_budget(db,job,source)
    studio.wake.set()
    return result


def load_sheet(studio,owner,pid,key,candidate):
    with studio.store.transaction() as db:
        row=db.execute('SELECT document FROM film_directions WHERE id=? AND owner=? AND project=?',
                       (key,owner,pid)).fetchone()
        require(row,'direction_not_found',404)
        root=json.loads(row[0])
    child=next((c for c in root.get('canvas_candidates',{}).get('items',[]) if c['id']==candidate),None)
    require(child,'canvas_candidate_not_found',404)
    return _sheet(studio,root,child,'blind')


def verify(studio,owner,pid,root,child):
    """Recheck service custody, pixels, independent model receipts and exact source before promotion."""
    from .canvas_review import sheets
    from .character_style import grade
    op=studio.film.get_module(owner,child['canvas_operation_id'])
    package=studio.film.module_package(owner,child['canvas_version_id'])
    require(op['status']=='completed' and op['version_id']==child['canvas_version_id']
            and op['input_sha256']==child['input_sha256'] and op['job_id']==child['author_job']
            and package['input_sha256']==child['input_sha256']
            and digest(package['input_document'])==child['input_sha256'], 'canvas_candidates_changed',409)
    path='modules/'+child['commission']['character_id']+'/art/character.mjs'
    module=package['result']['module']
    require(sha256(module['files'][path].encode()).hexdigest()==module['files_sha256'][path]
            ==child['character_sha256'],'canvas_candidate_source_changed',409)
    evidence=studio.film.gateway.client.character_views(op['job_id'])
    require(digest(evidence)==child['draft_observations']['evidence_sha256'],
            'direction_canvas_evidence_changed',409)
    # Read the original host-shuffled sheet; re-shuffling it would change reviewer input.
    image=_sheet(studio,root,child,'blind')
    seen={op['job_id']}
    for stage in ('blind','style'):
        review=child['draft_review'][stage]; receipt=review['receipt']
        require(receipt['job_id'] not in seen and receipt['result_sha256']==digest(review['result'])
                and review['sheet_sha256']==sha256(image).hexdigest()
                and any(item.get('sha256')==review['sheet_sha256']
                        and item.get('model_request_completed') is True
                        and item.get('media_type')=='image/png'
                        for item in receipt.get('model_image_evidence',{}).get('images',[]))
                and grade(review['result'],pixel=False)['passed'],
                'direction_canvas_review_independence',409)
        seen.add(receipt['job_id'])
