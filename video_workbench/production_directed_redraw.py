"""One explicit redraw of a proved, unresolved finding on an already reviewed correction."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from agent_service.contracts import digest
from .production_correction_retry import inspect, require
from .production_creative_revision import REPAIR_PRIORITIES, incidental_occlusion
from .production_preview_choice import compare
from .production_recording_reuse import _prefix
from .production_review_retry import _verified_clip
from .production_revision_evidence import revision_instruction, revision_selection
from .production_shot_previews import ProductionShotPreviews
from .production_clip_review import ProductionClipReview

SCHEMA = 'video.directed-redraw.v1'
HISTORY = 'directed_redraws'
REQUEST_POLICY = 'visual-priorities-v1'


def _history(run):
    for receipt in run.get(HISTORY, []):
        require(receipt['run_id'] == run['id'] and receipt['schema'] == SCHEMA
                and digest({k:v for k,v in receipt.items() if k != 'sha256'}) == receipt['sha256'])
        yield receipt


def receipt_for(run, index, state):
    rows = [r for r in _history(run) if r['index'] == index]
    require(len(rows) in (1,2) and 'paired_parent' not in rows[0])
    r = rows[-1]
    if len(rows)==2:
        require(r.get('paired_parent')==rows[0]['sha256'] and r['preview_id']==rows[0]['preview_id']
                and r['original_sha256']==rows[0]['original_sha256'] and r['checks']==rows[0]['checks']
                and r['prior_request_sha256']==rows[0]['request_sha256']
                and r['prior_operation_id']!=rows[0]['prior_operation_id'])
    require(r['sha256'] == state['directed_redraw_sha256'] and r['preview_id'] == state['preview_id']
            and r['key'] == state['directed_redraw_key'] == 'shot-preview:' + r['preview_id'] + ':correction:redraw:' + r['prior_operation_id']
            and not state.get('correction_retry_key') and not state.get('correction_retry_source_id'))
    return r


def _preview(db, run, index, identity, version, baseline):
    item = run['items'][index]
    saved = db.execute('SELECT document,video FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                       (identity, run['owner'], run['id'])).fetchone()
    require(saved and saved[1])
    row = json.loads(saved[0])
    intent = row['review_intent']
    ProductionClipReview._check_intent(intent)
    require(row['id'] == identity and row['owner'] == run['owner'] and row['run_id'] == run['id']
            and row['index'] == index and row['project_id'] == run['project_id']
            and row['scene_id'] == item['scene_id'] and row['version_id'] == version
            and row['original_film_sha256'] == run['film_sha256'] and row.get('baseline_id') == baseline
            and row['status'] == row['review_progress']['state'] == 'completed' and row.get('stop_proven') is True
            and row.get('review_stage') == 'professional' and row.get('independent_report')
            and not row.get('cancel_requested') and not row.get('error')
            and intent['clip'] == row['clip'] and intent['owner'] == run['owner']
            and row['clip']['sha256'] == sha256(saved[1]).hexdigest()
            and _verified_clip(intent, row['review_progress']['clip']))
    return row


def _target(row,*,previous=None):
    """Target a missed shot or a residual obstruction on the repaired movement."""
    clip = row['review_progress']['clip']
    checks = {c['id']:c for c in clip['visual_checks']}
    anchors = row['revision_check_frames']
    rejected = [k for k in anchors if checks[k]['status'] == 'needs_revision']
    require(len(rejected) == 1 and any(checks[k]['status'] == 'passed' for k in anchors)
            and all(checks[k]['status'] == 'passed' for k in anchors if k not in rejected)
            and len(clip['issues']) == 1 and not row['review_sampling']['incomplete'])
    issue = dict(clip['issues'][0], source='ordinary')
    frame_ids = set(issue['frame_ids'])
    frames = {f['frame_id']:round(f['time_seconds']*24) for f in clip['frames']}
    times = {frames[f] for f in frame_ids}
    residual = issue['severity']=='minor' and issue['kind']=='clarity'
    swapped=previous is not None
    require((residual or not swapped and issue['severity']=='major' and issue['kind'] in ('composition','clarity'))
            and issue.get('issue_id') and issue['change_target'].strip()
            and 2 <= len(times) <= (6 if swapped else 5 if residual else 4) and set(anchors[rejected[0]]) <= times
            and frame_ids <= set(checks[rejected[0]]['frame_ids']))
    diff = row['revision_diff']
    shots = [s for s in diff['shots'] if s['start_frame'] <= min(times) and max(times) < s['end_frame']]
    require(diff['status']=='measured' and len(shots)==1 and not diff.get('risk_frames'))
    selection = revision_selection([issue], clip['frames'], prefer_symptoms=True)
    if residual:
        from .production_revision_evidence import _frame_roles
        symptoms,controls=_frame_roles(issue,frame_ids) or ([],[])
        if swapped and len(symptoms)==4:
            issue['frame_ids']=symptoms
            selection=revision_selection([issue],clip['frames'],prefer_symptoms=True)
        selected=set(selection['frame_ids'])
        require(shots[0]['targeted'] and shots[0]['changed_frames']>0
                and all(c['status']=='passed' for k,c in checks.items() if k!=rejected[0])
                and 2<=len(symptoms)<=(4 if swapped else 3) and len(controls)==2 and set(symptoms+controls)==frame_ids
                and set(symptoms)<=selected<=frame_ids and (len(symptoms)==4 or selected.intersection(controls))
                and set(anchors[rejected[0]])<={frames[f] for f in selected}
                and min(times)==min(frames[f] for f in controls)
                and max(times)==max(frames[f] for f in controls))
        frame_ids=selected
    else:
        require(shots[0]['changed_frames']==0 and not shots[0]['targeted'])
    require(set(selection['frame_ids']) == frame_ids and not selection['blocking_unassessed_issue_indices'])
    evidence = [{k:f[k] for k in ('frame_id','time_seconds','sha256')} for f in clip['frames'] if f['frame_id'] in frame_ids]
    plan=dict(issue=issue,checks=anchors,target=shots[0],evidence=evidence)
    if swapped:
        old=_target(previous)
        before={c['id']:c['status'] for c in previous['review_progress']['clip']['visual_checks']}
        require(old['issue']['severity']=='minor' and old['checks']==anchors and len(anchors)==2
                and old['target']['start_frame']==shots[0]['start_frame']
                and old['target']['end_frame']==shots[0]['end_frame']
                and all({before[k],checks[k]['status']}=={'passed','needs_revision'} for k in anchors)
                and {e['time_seconds'] for e in old['evidence']}&{e['time_seconds'] for e in evidence})
        plan['keep']=old['issue']['change_target']
        plan['target']=dict(shots[0],paired_assessments=[digest(previous),digest(row)])
    return plan


def _paired_target(row):
    """A newly observed obstruction and a separate, unobservable action in a full paired review."""
    from .production_revision_grid import _plan, freeze, _frames
    extra=row['context_review']
    prior=extra['plan']
    ref,grid=prior['reference'],prior['paired_grid']
    required=prior['required_frames']
    report=extra['result']['clip']
    require(extra['result']['state']=='completed' and extra['result'].get('comparison') is None
            and _verified_clip(extra['intent'],report) and prior==_plan(row,ref,grid)
            and extra==dict(freeze(row,prior,row['deadline_at']),result=extra['result'])
            and len(report['issues'])==1 and len(required)==len(report['visual_checks'])==2)
    checks={c['id']:c for c in report['visual_checks']}
    ids=[f['frame_id'] for f in report['frames']]
    require(set(checks)==set(required) and all(set(c['frame_ids'])==set(ids) for c in checks.values())
            and {c['status'] for c in checks.values()}=={'passed','insufficient_evidence'})
    missing=next(c for c in checks.values() if c['status']=='insufficient_evidence')
    note=report['issues'][0]
    require(note['severity']=='minor' and note['kind'] in ('composition','clarity')
            and note['change_target'].strip() and missing['reason'].strip())
    offset=_frames(ref['clip'])
    page_frames={k:[t['frame']-offset for t in page['tiles']] for k,page in zip(ids,grid['pages'],strict=True)}
    region=sorted(n for k in note['frame_ids'] for n in page_frames[k])
    require(region and region[0]>=0)
    end=grid['coverage']['last']+1-offset
    cuts=row['review_sampling']['action_cuts']
    require(end in cuts and 0<cuts.index(end) and region[-1]<cuts[cuts.index(end)-1])
    begin=cuts[cuts.index(end)-1]
    full=row['review_progress']['clip']['frames']
    frames={round(f['time_seconds']*24):f for f in full}
    affected=[n for n in region if n in frames]
    middle=[n for n in frames if begin<n<end-1]
    require(affected and middle and begin in frames and end-1 in frames)
    anchors=[affected[0],begin,min(middle,key=lambda n:abs(n-(begin+end)/2)),end-1]
    issue=dict(issue_id=note['issue_id'],severity=note['severity'],source='ordinary',kind=note['kind'],
               problem=note['problem'],change_target=note['change_target'],frame_ids=[frames[n]['frame_id'] for n in anchors])
    issue['problem']=('异常帧['+','.join(issue['frame_ids'][1:])+'] 对照帧['+issue['frame_ids'][0]+'] '
                      +missing['reason'][-180:]+' 另见跨段图版：'+note['problem'])
    selection=revision_selection([issue],full,prefer_symptoms=True)
    require(set(selection['frame_ids'])==set(issue['frame_ids']))
    evidence=[{k:frames[n][k] for k in ('frame_id','time_seconds','sha256')} for n in anchors]
    target=dict(start_frame=region[0],end_frame=end,offset=offset,region_end=region[-1],begin=begin,
                review_id=report['review_id'],reference=ref['shot_id'],context_sha256=digest(extra))
    return dict(issue=issue,checks=row['revision_check_frames'],target=target,evidence=evidence,
                missing=missing['reason'],description=next(c['description'] for c in row['required_visual_checks']
                                                          if c['id']==missing['id']))


def _request(runs, run, index, row, plan):
    req = runs._film_module_request(run, index, row['project_revision'])
    req['base_module_version_id'] = row['version_id']
    req['instruction'] += '\n' + REPAIR_PRIORITIES
    target = plan['target']
    if 'missing' in plan:
        issue=plan['issue']
        req['instruction'] += (
            f"\n仅修订当前稿的两处取景与遮挡。其余帧保持原样，保留现有美术、表演、空间关系、镜头边界与时钟。"
            f"审阅记录中的 F 是原对照图版编号，减去 {target['offset']} 才是本段帧号。附件为本段定位参考，"
            f"请自己逐帧预览。第一处仅在本段 {target['start_frame']}–{target['region_end']} 帧处理。"
            f"观察：{issue['problem'][:450]}。修改方向：{issue['change_target'][:350]}。"
            f"第二处仅在本段 {target['begin']}–{target['end_frame']-1} 帧调整取景，按必检项要求呈现可核对的关系。"
            f"条件为「{plan['description'][:500]}」。上一版的问题为「{plan['missing'][-550:]}」。"
            "采用连贯的自然构图，适当拉宽并让主体在画幅内尽量大，保持关键细节清晰。不要叠加小窗、分屏或额外解说。")
        require(len(req['instruction'])<=9000)
        return req
    text = ('\n在这份修订稿上局部重绘。保留已通过的动作、镜头、构图与时钟。'
            f"只修改片段第 {target['start_frame']} 至 {target['end_frame']-1} 帧这一镜内的列明问题。"
            '上次并未改到此镜头。请实际预览和核对每个证据帧，验证问题已消除。\n')
    if target['targeted']:
        text=('\n在这份修订稿上局部再修。保留已通过的动作、构图、手势、其他镜头和时钟。'
              f"本段仅第 {target['start_frame']}–{target['end_frame']-1} 帧这一镜可调整。"
              "逐帧核对动作与物体的空间关系，确保观众在需要阅读时能看清关键信息。"
              "保留原节奏和末态。\n")
    if 'keep' in plan:
        text+=("上两次修订各解决了一项问题。请同时核对两项的实际效果。"
               "上次修订建议仅供定位「"+plan['keep'][:520]+"」。"
               "保留自然表演、节奏与末态，确保动作和叙事仍清楚。逐帧检查两项结果再提交。\n")
    req['instruction'] += text + revision_instruction([plan['issue']], row['review_progress']['clip']['frames'], limit=2400)
    require(len(req['instruction']) <= 9000)
    return req


def _inspect(runs, db, run, expected_revision):
    project = runs.store._project(db, run['owner'], run['project_id'])
    runs.store._revision(project, expected_revision)
    index, prior, recordings = inspect(runs, db, run, project, for_redraw=True)
    item = run['items'][index]
    state = item['shot_preview']
    paired=state.get('directed_redraw_sha256')
    history=[r for r in _history(run) if r['index']==index]
    require((not paired and not history or paired and len(history)==1)
            and not any(state.get(k) for k in ('revision_attempt_id','revision_remaining','structure_anchors',
                                               'selection_receipt_sha256'))
            and not any(t.get('module_operation_id') or t.get('module_version_id') for t in run['items'][index+1:]))
    first = _preview(db, run, index, state['preview_id'], item['module_version_id'], None)
    row = _preview(db, run, index, state['revised_preview_id'], prior['version_id'], first['id'])
    choice = compare(row, first, mandatory=True)
    paired_grid=bool(paired and row.get('context_review'))
    require(choice == state['quality_comparison'] == dict(improved=False, reason='同镜补查证据未通过' if paired_grid else '原问题未在指定帧复核通过')
            and row['review_intent']['baseline'] == first['clip'] and row['project_revision'] == expected_revision
            and row['staged_review_assessment'] == state.get('revised_staged_review')
            and row['staged_review_assessment']['action'] in ('continue','observe_remaining_beats')
            and (not row.get('context_review') or paired_grid and resolved(run,index,state,row))
            and not any(row.get(k) for k in ('expanded_context_review','review_recovery','strength_review')))
    service = runs._film_service()
    source = service.module_reuse_material(db,run['owner'],prior['version_id'])
    package, version = source['package'], source['version']
    require(version['operation_id'] == prior['id'] and version['scene_id'] == item['scene_id']
            and version['project_id'] == run['project_id'] and version['id'] == prior['version_id']
            and package['input_document'] == prior['document'] and digest(package) == version['package_sha256'])
    prefix = _prefix(runs,db,run,index if paired else index+1)
    if paired:
        parent=history[0]
        require(parent['original_sha256']==digest(first) and parent['request_sha256']==prior['request_sha256']
                and item['module_version_id']==state['original_version_id'] and parent['checks']==row['revision_check_frames'])
        require(first['version_id']==item['module_version_id'])
    if paired and not paired_grid:
        earlier=_preview(db,run,index,parent['prior_preview_id'],parent['prior_version_id'],first['id'])
        require(digest(earlier)==parent['prior_preview_sha256'])
        plan=_target(row,previous=earlier)
    else:
        plan = _paired_target(row) if paired_grid else _target(row)
    request = _request(runs, run, index, row, plan)
    key = 'shot-preview:' + first['id'] + ':correction:redraw:' + prior['id']
    require(not db.execute('SELECT 1 FROM film_module_operations WHERE owner=? AND idem=?',(run['owner'],key)).fetchone())
    return dict(**(dict(paired_parent=paired) if paired else {}),
        schema=SCHEMA,run_id=run['id'],index=index,preview_id=first['id'],original_sha256=digest(first),
        prior_operation_id=prior['id'],prior_operation_sha256=digest(prior),prior_preview_id=row['id'],
        prior_preview_sha256=digest(row),prior_version_id=row['version_id'],prior_package_sha256=version['package_sha256'],
        prior_request_sha256=prior['request_sha256'],prior_evidence=state['revision_evidence'],
        previous_comparison=choice,expected_revision=expected_revision,previous_finished_at=run['finished_at'],
        key=key,request_policy=REQUEST_POLICY,request_sha256=digest(request),target=plan['target'],
        evidence=plan['evidence'],checks=plan['checks'],
        issue_id=plan['issue']['issue_id'],previous_state_sha256=digest(state),prefix_sha256=digest(prefix),
        source=ProductionShotPreviews._correction_source(run,item,row),recordings_sha256=digest(recordings)), plan


def preflight(runs, owner, run_id, expected_revision):
    path = Path(runs.store.path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        proof, _ = _inspect(runs,db,runs._read(db,run_id,owner),expected_revision)
    return dict(eligible=True,proof_sha256=digest(proof),index=proof['index'],target=proof['target'],
        prior_preview_id=proof['prior_preview_id'],issue_id=proof['issue_id'],frames=proof['evidence'],
        new_recordings=0,new_scene_modules=0,new_correction_modules=1,submissions=0)


def resume(runs, owner, run_id, expected_revision, idem, proof_sha256):
    require(type(idem) is str and 1 <= len(idem) <= 128)
    with runs.store.lock, runs.store.transaction() as db:
        run = runs._read(db,run_id,owner)
        for receipt in _history(run):
            if receipt['request_id'] == idem:
                require(receipt['proof_sha256'] == proof_sha256 and receipt['expected_revision'] == expected_revision,
                        'idempotency_conflict')
                return receipt
        proof, plan = _inspect(runs,db,run,expected_revision)
        require(digest(proof) == proof_sha256)
        receipt = dict(proof, request_id=idem, proof_sha256=proof_sha256, created_at=time.time())
        receipt['sha256'] = digest(receipt)
        run.setdefault(HISTORY,[]).append(receipt)
        state = run['items'][receipt['index']]['shot_preview']
        for k in ('correction_operation_id','revised_preview_id','quality_comparison','revised_media_ready',
                  'revised_staged_review','revised_aesthetics','revision_evidence','error','advisory_issues'):
            state.pop(k,None)
        state.update(status='correction_queued', directed_redraw_sha256=receipt['sha256'],
                     directed_redraw_key=receipt['key'], revision_issues=[plan['issue']])
        run.update(status='queued', error=None, finished_at=None)
        runs._write(db,run)
        return receipt


def authorize(run, index, manifest, request, key):
    """The rejected version is an input of this one correction, never selected."""
    code = 'film_revision_evidence_task_mismatch'
    item = run['items'][index]
    state = item.get('shot_preview') or {}
    require(state.get('directed_redraw_sha256') and not state.get('selected_version_id'), code)
    r = receipt_for(run,index,state)
    require(run['status'] in ('queued','running') and run['phase'] == 'shot_preview'
            and key == r['key'] and digest(request) == r['request_sha256'] and manifest['source'] == r['source']
            and item['module_version_id'] == state['original_version_id'] and not run.get('cancel_requested')
            and [{k:f[k] for k in ('frame_id','time_seconds','sha256')} for f in manifest['frames']] == r['evidence'],code)


def advance(previews, runs, run, index, item, original):
    state = item['shot_preview']
    receipt = receipt_for(run,index,state)
    key = receipt['key']
    prior = previews.get(run['owner'],run['id'],receipt['prior_preview_id'])
    require(digest(original) == receipt['original_sha256'] and digest(prior) == receipt['prior_preview_sha256'])
    child = previews._module(run['owner'],key)
    if child:
        require(child['request_sha256'] == receipt['request_sha256'] and child['project_id'] == run['project_id']
                and child['scene_id'] == item['scene_id'] and child['request_key'] == key
                and child['id'] != receipt['prior_operation_id'])
        return previews._follow_correction(runs,run,index,item,original,child)
    if 'paired_assessments' in receipt['target']:
        parent,=[r for r in _history(run) if r['sha256']==receipt['paired_parent']]
        earlier=previews.get(run['owner'],run['id'],parent['prior_preview_id'])
        require(digest(earlier)==parent['prior_preview_sha256'])
        plan=_target(prior,previous=earlier)
    else:
        plan = _paired_target(prior) if 'paired_parent' in receipt else _target(prior)
    require(state['revision_issues'] == [plan['issue']] and plan['target'] == receipt['target'])
    if 'request_policy' in receipt:
        require(receipt['request_policy'] == REQUEST_POLICY)
        request = _request(runs,run,index,prior,plan)
    else:
        # Only pre-existing queued receipts can reach this path. Their original
        # digest must match before any budget is reserved or work submitted.
        from .production_directed_redraw_legacy import frozen_request
        request = frozen_request(runs,run,index,prior,plan)
    require(digest(request) == receipt['request_sha256'])
    if not state.get('revision_attempt_id') and not previews._reserve_revision(run,item,prior,state['revision_issues'],key):
        return False
    previews._start_correction(run,item,prior,request,key)
    return True


def resolved(run, index, state, final):
    r = receipt_for(run,index,state)
    if final.get('revision_check_frames') != r['checks'] or final.get('baseline_id') != r['preview_id']:
        return False
    clip = final['review_progress']['clip']
    positions = {f['frame_id']:round(f['time_seconds']*24) for f in clip['frames']}
    checks = {c['id']:c for c in clip['visual_checks']}
    return (all(incidental_occlusion(i) for i in clip['issues'])
            and all(checks.get(k,{}).get('status') == 'passed' and set(v) <=
            {positions.get(f) for f in checks[k]['frame_ids']} for k,v in r['checks'].items()))
