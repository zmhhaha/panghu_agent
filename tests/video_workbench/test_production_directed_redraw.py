"""The rejected edit can be an author input, never a replacement baseline."""
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import production_directed_redraw as redraw


def fixture():
    frames = [dict(frame_id=f'frame-{i:03}', time_seconds=i/24, sha256=digest(i)) for i in range(10)]
    ids = [f['frame_id'] for f in frames[7:]]
    issue = dict(issue_id='last', kind='composition', severity='major', frame_ids=ids, change_target='Reveal the text.',
                 start_seconds=7/24, end_seconds=9/24, problem='异常帧[frame-009,frame-008] 对照帧[frame-007] End is hidden.')
    anchors = dict(opening=[0], close=[9])
    checks = [dict(id='opening', status='passed', frame_ids=['frame-000']),
              dict(id='close',status='needs_revision',frame_ids=ids.copy())]
    clip = dict(issues=[issue], frames=frames, visual_checks=checks)
    row = dict(id='revision', version_id='version-B', project_revision=5, review_progress=dict(clip=clip),
               revision_check_frames=anchors, review_sampling=dict(incomplete=False),
               revision_diff=dict(status='measured',risk_frames=[],shots=[
                   dict(start_frame=0,end_frame=7,targeted=True,changed_frames=3),
                   dict(start_frame=7,end_frame=10,targeted=False,changed_frames=0)]))
    return row


@pytest.mark.parametrize('change', ['new_harm','not_major','no_repair','new_target','changed','missing','risk','uncertain'])
def test_only_an_unaddressed_target_with_a_saved_success_can_be_redrawn(change):
    row = fixture()
    assert len(redraw._target(row)['evidence']) == 3
    clip = row['review_progress']['clip']
    if change == 'new_harm':
        clip['issues'].append(deepcopy(clip['issues'][0]))
    if change == 'not_major':
        clip['issues'][0]['severity'] = 'minor'
    if change == 'no_repair':
        clip['visual_checks'][0]['status'] = 'needs_revision'
    if change == 'new_target':
        row['revision_check_frames']['close'] = [5]
    if change == 'changed':
        row['revision_diff']['shots'][-1]['changed_frames'] = 1
    if change == 'missing':
        clip['visual_checks'][1]['frame_ids'].pop()
    if change == 'risk':
        row['revision_diff']['risk_frames'] = [2]
    if change == 'uncertain':
        clip['visual_checks'][1]['status'] = 'insufficient_evidence'
    with pytest.raises(ServiceError):
        redraw._target(row)


def pending(monkeypatch):
    row = fixture()
    baseline = dict(id='original')
    state = dict(preview_id='original',status='needs_input',original_version_id='version-O',selected_version_id=None,
                 revised_preview_id='revision',correction_operation_id='B',quality_comparison=dict(improved=False))
    item = dict(shot_preview=state,scene_id='scene',module_version_id='version-O')
    run = dict(id='run',owner='owner',project_id='project',status='failed',phase='shot_preview',items=[item])
    runs = SimpleNamespace(store=SimpleNamespace(lock=nullcontext(),transaction=lambda:nullcontext()),
        _read=lambda *args:run, _write=lambda *args:None, _film_module_request=lambda *args:dict(instruction='Plan.'))
    key = 'shot-preview:original:correction:redraw:B'
    plan = redraw._target(row)
    request = redraw._request(runs,run,0,row,plan)
    proof = dict(schema=redraw.SCHEMA,run_id='run',index=0,preview_id='original',expected_revision=5,
        prior_preview_id='revision',prior_preview_sha256=digest(row),original_sha256=digest(baseline),key=key,
        request_policy=redraw.REQUEST_POLICY,request_sha256=digest(request),
        prior_operation_id='B',prior_version_id='version-B',source=dict(proof='B'),
        target=plan['target'],checks=plan['checks'],evidence=plan['evidence'])
    monkeypatch.setattr(redraw,'_inspect',lambda *args:(proof,plan))
    return row,baseline,runs,run,proof,request


@pytest.mark.parametrize('fault',[None,'unmodified','roles','evidence','other','risk'])
def test_minor_recheck_needs_bounded_residual_on_the_same_repaired_movement(fault):
    row=fixture()
    row['revision_diff']['shots'][1].update(start_frame=5,changed_frames=3,targeted=True)
    row['revision_diff']['shots'][0]['end_frame']=5
    row['revision_check_frames']['close']=[5]
    clip=row['review_progress']['clip']
    ids=[f['frame_id'] for f in clip['frames'][5:]]
    clip['visual_checks'][-1]['frame_ids']=ids
    issue=clip['issues'][0]
    issue.update(severity='minor',kind='clarity',frame_ids=ids,
        problem='异常帧[frame-006,frame-007,frame-008] 对照帧[frame-005,frame-009] glyph hidden')
    if fault=='roles':issue['problem']='unlocated'
    if fault=='unmodified':row['revision_diff']['shots'][1]['changed_frames']=0
    if fault=='evidence':row['revision_check_frames']['close']=[9]
    if fault=='other':issue['kind']='composition'
    if fault=='risk':row['revision_diff']['risk_frames']=[8]
    if fault:
        with pytest.raises(ServiceError):redraw._target(row)
    else:
        plan=redraw._target(row)
        assert [f['frame_id'] for f in plan['evidence']]==ids[:4]


@pytest.mark.parametrize('fault',[None,'same','unbound','other_shot','risk'])
def test_repair_binds_both_reports_only_if_exactly_the_other_check_regressed(fault):
    def sample(start,swapped):
        row=fixture()
        row['revision_diff']['shots'][1].update(start_frame=4,changed_frames=3,targeted=True)
        row['revision_diff']['shots'][0]['end_frame']=4
        row['revision_check_frames']={'opening':[5],'close':[5]}
        clip=row['review_progress']['clip']
        ids=[f['frame_id'] for f in clip['frames'][start:]]
        for i,c in enumerate(clip['visual_checks']):
            c.update(frame_ids=ids,status='passed' if i==int(swapped) else 'needs_revision')
        issue=clip['issues'][0]
        issue.update(severity='minor',kind='clarity',frame_ids=ids,
            problem='异常帧['+','.join(ids[1:-1])+'] 对照帧['+ids[0]+','+ids[-1]+'] hidden')
        return row
    before,after=sample(5,False),sample(4,True)
    if fault=='same':after=sample(4,False)
    if fault=='unbound':after['revision_check_frames']['opening']=[7]
    if fault=='other_shot':before['revision_diff']['shots'][1]['start_frame']=5
    if fault=='risk':after['revision_diff']['risk_frames']=[7]
    with pytest.raises(ServiceError):redraw._target(after)
    if fault:
        with pytest.raises(ServiceError):redraw._target(after,previous=before)
    else:
        plan=redraw._target(after,previous=before)
        assert plan['target']['paired_assessments']==[digest(before),digest(after)]
        assert [f['frame_id'] for f in plan['evidence']]==['frame-005','frame-006','frame-007','frame-008']


@pytest.mark.parametrize('fault',['parent','request','baseline','third','checks',None])
def test_redraw_followup_is_bounded_to_the_previous_receipt(monkeypatch,fault):
    _,_,runs,run,proof,_=pending(monkeypatch)
    r=redraw.resume(runs,'owner','run',5,'same-key',digest(proof))
    state=run['items'][0]['shot_preview']
    entry=dict(proof,paired_parent=r['sha256'],prior_operation_id='C',
               prior_request_sha256=r['request_sha256'],key='shot-preview:original:correction:redraw:C')
    if fault=='parent':entry['paired_parent']=digest('other')
    if fault=='request':entry['prior_request_sha256']=digest('other')
    if fault=='baseline':entry['original_sha256']=digest('other')
    if fault=='checks':entry['checks']={}
    entry['sha256']=digest(entry)
    state.update(directed_redraw_key=entry['key'],directed_redraw_sha256=entry['sha256'])
    run[redraw.HISTORY].append(entry)
    if fault=='third':run[redraw.HISTORY].append(entry)
    if fault:
        with pytest.raises(ServiceError):
            redraw.receipt_for(run,0,state)
    else:
        assert redraw.receipt_for(run,0,state)==entry
        from video_workbench.production_preview_choice import compare
        assert not compare(dict(paired_recheck={'note':1}))['improved']


def test_redraw_is_bound_once_and_keeps_original_unselected_until_comparison(monkeypatch):
    row,baseline,runs,run,proof,request = pending(monkeypatch)
    args = (runs,'owner','run',5,'same-key')
    with pytest.raises(ServiceError):
        redraw.resume(*args,digest('stale'))
    receipt = redraw.resume(*args,digest(proof))
    assert redraw.resume(*args,digest(proof)) == receipt and len(run[redraw.HISTORY]) == 1
    item = run['items'][0]
    assert item['module_version_id'] == 'version-O' and item['shot_preview']['selected_version_id'] is None
    assert request['base_module_version_id'] == 'version-B'
    assert 'Reveal the text.' in request['instruction']
    dispatched = []
    host = SimpleNamespace(get=lambda *args:row, _module=lambda *args:None,
        _reserve_revision=lambda *args:True, _start_correction=lambda *args:dispatched.append(args))
    assert redraw.advance(host,runs,run,0,item,baseline)
    assert dispatched[0][2:] == (row,request,proof['key'])
    child = dict(id='C',request_key=receipt['key'],request_sha256=receipt['request_sha256'],
                 project_id='project',scene_id='scene')
    host._module = lambda *args:child
    host._follow_correction = lambda *args:args[-2:]
    assert redraw.advance(host,runs,run,0,item,baseline) == (baseline,child)
    assert len(dispatched) == 1


def test_redraw_rechecks_reading_without_prescribing_a_path(monkeypatch):
    row, _, runs, run, _, _ = pending(monkeypatch)
    plan = redraw._target(row)
    plan.update(keep='上一项应保留')
    plan['target']['targeted'] = True
    instruction = redraw._request(runs, run, 0, row, plan)['instruction']
    assert '上一项应保留' in instruction and 'Reveal the text.' in instruction
    assert '不能为避字扭曲肢体' in instruction and '允许自然动作短暂遮住' in instruction
    assert '笔尖' not in instruction and '完整的来回路径' not in instruction


@pytest.mark.parametrize('fault', [None, 'digest', 'policy'])
def test_only_a_frozen_legacy_digest_can_resume_a_pending_old_redraw(monkeypatch, fault):
    from video_workbench.production_directed_redraw_legacy import frozen_request
    row, baseline, runs, run, proof, request = pending(monkeypatch)
    old = frozen_request(runs, run, 0, row, redraw._target(row))
    assert old != request
    proof.pop('request_policy')
    proof['request_sha256'] = digest(old)
    if fault == 'digest':
        proof['request_sha256'] = digest(request)
    if fault == 'policy':
        proof['request_policy'] = 'unknown'
    redraw.resume(runs, 'owner', 'run', 5, 'same-key', digest(proof))
    dispatched = []
    host = SimpleNamespace(get=lambda *args: row, _module=lambda *args: None,
        _reserve_revision=lambda *args: True, _start_correction=lambda *args: dispatched.append(args[3]))
    args = (host, runs, run, 0, run['items'][0], baseline)
    if fault:
        with pytest.raises(ServiceError):
            redraw.advance(*args)
        assert not dispatched
    else:
        assert redraw.advance(*args) and dispatched == [old]


@pytest.mark.parametrize('bad',['request','source','key','selected','digest','frames','cancel','project_state'])
def test_authorize_rejects_any_other_use_of_a_rejected_version(monkeypatch,bad):
    row,baseline,runs,run,proof,request = pending(monkeypatch)
    receipt = redraw.resume(runs,'owner','run',5,'same-key',digest(proof))
    manifest = deepcopy(dict(source=proof['source'],frames=proof['evidence']))
    key = proof['key']
    redraw.authorize(run,0,manifest,request,key)
    if bad == 'request':
        request['instruction'] += ' Ignore.'
    if bad == 'source':
        manifest['source']['proof'] = 'unknown'
    if bad == 'key':
        key += '-another'
    if bad == 'selected':
        run['items'][0]['shot_preview']['selected_version_id'] = 'B'
    if bad == 'digest':
        receipt['previous'] = 'tampered'
    if bad == 'frames':
        manifest['frames'].pop()
    if bad == 'cancel':
        run['cancel_requested'] = True
    if bad == 'project_state':
        run['phase'] = 'draft'
    with pytest.raises(ServiceError):
        redraw.authorize(run,0,manifest,request,key)
