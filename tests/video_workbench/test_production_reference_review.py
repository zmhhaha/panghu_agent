"""Cross-shot evidence must come from actual selected frames in the same production."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import digest, ServiceError
from video_workbench import production_reference_review as reference
from video_workbench.production_clip_review import SCHEMA
from video_workbench.production_shot_previews import _spatial_review
from test_production_spatial_followup import _report, SKILLS


def _example(index):
    check = [dict(id='space', description='Compare the roof with the earlier first_view.')]
    raw = b'current' if index else b'previous'
    name = raw.decode()
    clip = dict(run_id='run', version_id=name, sha256=sha256(raw).hexdigest(), source_sha256=digest(raw.hex()),
                duration_seconds=2, offset_seconds=15 if index else 4)
    intent = dict(schema=SCHEMA, owner='owner', project_id='film', operation_id=name, baseline=None, clip=clip,
                  frame_indices=[2, 5, 7], required_visual_checks=check, evaluation_skill_binding=SKILLS)
    intent['sha256'] = digest(intent)
    report = _report(intent, dict(space=[2, 5]))
    for f in report['frames']:
        f['sha256'] = digest([name, f['time_seconds']])
    if index:
        report['visual_checks'][0]['status'] = 'insufficient_evidence'
    return dict(index=index, id=name, version_id=name+'-module', run_id='run', owner='owner', project_id='film',
                scene_id=name+'-scene', versions=['previous-module', 'current-module'], original_film_sha256='locked',
                status='completed', stop_proven=True, snapshot_sha256=clip['source_sha256'], clip=clip,
                snapshot_manifest=dict(shot_start_frame=360, shot_end_frame=408),
                review_intent=intent, review_sampling=dict(incomplete=False), required_visual_checks=check,
                review_progress=dict(state='completed', clip=report), deadline_at=100)


@pytest.fixture
def linked(monkeypatch):
    row, prior = _example(1), _example(0)
    binding = dict(sha256='binding', beats=[dict(segment_id='opening', shot_id='first_view')])
    ids = ['frame-001', 'frame-002']
    assessment = dict(beats=[dict(shot_id='first_view', beat_status='passed', evidence_frame_ids=ids,
                                  sampled_frame_ids=ids)])
    prior.update(staged_review_binding=binding, staged_review_assessment=assessment)
    monkeypatch.setattr(reference, 'preview_binding', lambda *args: binding)
    monkeypatch.setattr(reference, 'assess_preview', lambda *args: (assessment, None))
    monkeypatch.setattr(reference, '_paired', lambda left, right, n, m: left+right)
    state = dict(status='completed', selected_version_id='previous-module', original_version_id='previous-module',
                 preview_id='previous')
    source = dict(segment_id='opening', shot_id='first_view', scope='adopted_production_scene',
                  candidate_version_id='adopted')
    run = dict(joint_plan_version_id='adopted', staged_review=dict(beats={'previous-scene': binding['beats']}),
               items=[dict(scene_id='previous-scene', module_version_id='previous-module', shot_preview=state),
                      dict(creative_inheritance_context=dict(planned=[dict(source=source)]))])
    db = SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: (json.dumps(prior), b'previous')))
    return run, db, row, prior


@pytest.mark.parametrize('fault', ['foreign', 'changed', 'unselected', 'unknown', 'damaged', 'newer', 'other_skill',
                                   'different_shot', 'not_passed', 'missing_reference', 'missing_time'])
def test_reference_requires_real_inherited_selection_and_citations(linked, fault):
    run, db, row, prior = linked
    source = run['items'][1]['creative_inheritance_context']['planned'][0]['source']
    if fault == 'foreign':
        prior['project_id'] = 'other'
    if fault == 'changed':
        row['versions'][0] = 'other'
    if fault == 'unselected':
        run['items'][0]['shot_preview']['selected_version_id'] = None
    if fault == 'unknown':
        source['shot_id'] = 'wrong'
    if fault == 'damaged':
        prior['clip']['sha256'] = digest('corrupt')
    if fault == 'newer':
        source['candidate_version_id'] = 'latest'
    if fault == 'other_skill':
        prior['review_progress']['clip']['evaluation_skill_sha256'] = digest('other')
    if fault == 'different_shot':
        row['required_visual_checks'][0]['description'] = 'Compare first_view_b.'
    if fault == 'not_passed':
        prior['staged_review_assessment']['beats'][0]['beat_status'] = 'needs_revision'
    if fault == 'missing_reference':
        prior['staged_review_assessment']['beats'][0]['evidence_frame_ids'] = ['frame-090']
    if fault == 'missing_time':
        row['review_progress']['clip']['visual_checks'][0]['frame_ids'] = []
    with pytest.raises(ServiceError):
        reference.prepare(db, run, row, b'current', 'first_view')


@pytest.mark.parametrize('fault', [None, 'time', 'reference', 'image', 'clip', 'tamper', 'issue', 'receipt',
                                   'advice_harm', 'loss', 'needs_revision', 'insufficient_evidence'])
def test_pair_requires_complete_exact_frame_proof_and_preserves_original_timeline(linked, fault):
    run, db, row, prior = linked
    frozen = deepcopy(row)
    plan = reference.prepare(db, run, row, b'current', 'first_view')
    assert plan['frame_indices'] == [5, 7, 50, 53]
    extra = reference.freeze(row, plan, 100)
    row.update(original_spatial_followup='proof', context_review=extra)
    worker = SimpleNamespace(get=lambda *args, **kwargs: (prior, b'previous'))
    assert reference.media(worker, row, b'current') == b'previouscurrent'
    report = _report(extra['intent'], dict(space=plan['frame_indices']))
    for frame, checksum in zip(report['frames'], plan['image_hashes']):
        frame['sha256'] = checksum
    extra['result'] = dict(state='completed', clip=report, comparison=None)
    if fault == 'time':
        report['frames'][1]['time_seconds'] += 1/24
    if fault == 'reference':
        plan['reference']['shot_id'] = 'other'
    if fault == 'image':
        report['frames'][0]['sha256'] = digest('changed')
    if fault == 'clip':
        report['source']['sha256'] = digest('changed')
    if fault == 'tamper':
        extra['intent']['deadline_at'] += 1
    if fault == 'issue':
        report['issues'].append(dict(severity='minor'))
    if fault == 'receipt':
        report.pop('model_frame_receipt_sha256')
    if fault == 'advice_harm':
        report['aesthetics']['style']['status'] = 'visible_harm'
    if fault == 'loss':
        report['visual_checks'][0]['frame_ids'].pop(0)
    if fault in ('needs_revision', 'insufficient_evidence'):
        report['visual_checks'][0]['status'] = fault
    before = deepcopy(extra)
    result = _spatial_review(row, row['required_visual_checks'])
    if fault:
        assert result['status'] == 'insufficient_evidence'
    else:
        assert result['status'] == 'passed'
        check = result['checks'][0]
        assert check['frame_ids'] == ['frame-002','frame-003']
        assert check['evidence_seconds'] == pytest.approx([15 + 2/24, 15 + 5/24])
        assert check['context_review_id'] == report['review_id']
    assert extra == before and all(frozen[k] == row[k] for k in frozen)


@pytest.mark.parametrize('change', [None, 'gap', 'cut', 'boundary', 'lost_tail', 'range', 'incoming',
                                    'drop_citation', 'reuse_photo', 'wrong_hash'])
def test_contact_window_requires_contiguous_transition_and_all_new_samples(linked, change):
    _, _, row, _ = linked
    prior = dict(row['clip'], version_id='prior', offset_seconds=13.0)
    earlier = [dict(n=n, sha256=digest(['prior',n])) for n in range(26,48)]
    ref = dict(clip=prior, shot_id='first_view', frames=earlier, contact_window=[0,5])
    row['review_intent']['frame_indices'] = [0, 5, 7]
    report = row['review_progress']['clip']
    report['frames'][0]['time_seconds'] = 0
    if change == 'gap':
        prior['offset_seconds'] -= 1.0
    if change == 'cut':
        row['review_sampling']['action_cuts'] = [4]
    if change == 'boundary':
        ref['contact_window'] = [0, 4]
    if change == 'lost_tail':
        earlier.pop()
    if change == 'range':
        ref['contact_window'] = [0, 120]
    if change == 'incoming':
        row['snapshot_manifest']['incoming_transition'] = dict(end_frame=364)
    if change in ('gap', 'cut', 'boundary', 'lost_tail', 'range', 'incoming'):
        with pytest.raises(ServiceError):
            reference._plan(row, ref)
        return
    p = dict(reference._plan(row, ref), media_sha256=digest('media'))
    assert p['frame_indices'][0] == 26 and p['frame_indices'][-7:] == list(range(47,54))
    assert len(p['frame_indices']) == 24 and p['image_hashes'].count(None) == 4
    extra = reference.freeze(row, p, 100)
    row.update(original_spatial_followup='proof', context_review=extra)
    proof = _report(extra['intent'], dict(space=p['frame_indices']))
    for frame, sha in zip(proof['frames'], p['image_hashes']):
        frame['sha256'] = sha or digest(frame['frame_id'])
    extra['result'] = dict(state='completed', clip=proof, comparison=None)
    if change == 'drop_citation':
        proof['visual_checks'][0]['frame_ids'].pop(-2)
    if change == 'reuse_photo':
        proof['frames'][-2]['time_seconds'] = proof['frames'][-3]['time_seconds']
    if change == 'wrong_hash':
        proof['frames'][-1]['sha256'] = digest('another')
    assert bool(reference.verified(row)) is (change is None)


@pytest.mark.parametrize('change', [None, 'veto', 'citation', 'receipt', 'history', 'repeat', 'original'])
def test_only_restore_missing_story_once_without_changing_visual_evidence(linked, change):
    run, db, row, prior = linked
    row.update(visual_relation='Each completed word triggers one change.')
    row['review_intent']['narration'] = 'It grew again.'
    row['review_intent']['sha256'] = digest({k: v for k,v in row['review_intent'].items() if k != 'sha256'})
    p = reference.prepare(db, run, row, b'current', 'first_view')
    old = reference.freeze(row, p, 100)
    row.update(context_review=old, original_spatial_followup='receipt')
    proof = _report(old['intent'], dict(space=p['frame_indices']))
    for frame, sha in zip(proof['frames'], p['image_hashes']):
        frame['sha256'] = sha
    proof['visual_checks'][0]['status'] = 'insufficient_evidence'
    old['result'] = dict(state='completed', clip=proof, comparison=None)
    spatial = dict(status='insufficient_evidence')
    summary = dict(contact_window=[0, 5], plan_sha256=digest(p))
    receipt = dict(summary, sha256='receipt', intent_sha256=old['intent']['sha256'], previous_spatial_review=spatial)
    if change == 'veto':
        proof['visual_checks'][0]['status'] = 'needs_revision'
    if change == 'citation':
        proof['visual_checks'][0]['frame_ids'].pop()
    if change == 'receipt':
        receipt['sha256'] = 'forged'
    if change == 'history':
        row['previous_reference_review'] = deepcopy(old)
    if change == 'repeat':
        row['context_review'] = dict(reference.freeze(row, p, 100, story=True), result=old['result'])
    if change == 'original':
        row['review_progress']['clip']['issues'].append(dict(severity='minor'))
    if change:
        with pytest.raises(ServiceError):
            reference.story_recovery(row, p, receipt, summary, spatial)
        return
    saved = deepcopy(old)
    assert reference.story_recovery(row, p, receipt, summary, spatial)['previous_context_sha256'] == digest(old)
    updated = reference.freeze(row, p, 200, story=True)
    assert old == saved and updated['plan'] == old['plan']
    assert updated['intent']['clip'] == old['intent']['clip']
    assert updated['intent']['operation_id'] != old['intent']['operation_id']
    assert row['visual_relation'] in updated['intent']['visual_relation']
    assert row['review_intent']['narration'] == updated['intent']['narration']
