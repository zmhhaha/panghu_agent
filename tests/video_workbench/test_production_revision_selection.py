"""Owner approval retains the exact negative comparison and cannot waive a required check."""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import production_revision_selection as selection
from video_workbench.production_run_store import ProductionRunStore


def _candidate():
    binding = dict(start_frame=0, end_frame=5, beats=[dict(beat_id='beat', technique_priority='normal',
        start_fraction=0, end_fraction=1, cue_fraction=0, cue_excerpt='wait', shot_id='shot')])
    binding['sha256'] = digest(binding)
    spatial = [dict(id='spatial', description='Check the paper.')]
    beats, ids = selection.required_beat_checks(binding, 'wait', 7, clip_start_frame=0)
    sampling = dict(incomplete=False, concerns=[dict(frame=0, problem='word'), dict(frame=0, problem='tip')])
    rechecks, anchors = selection.revision_checks(sampling, 6)
    frames = [dict(frame_id=f'frame-{k:03}', time_seconds=k / 24, sha256=digest(k)) for k in range(5)]
    frame_ids = [f['frame_id'] for f in frames]
    issue = dict(issue_id='word', kind='clarity', severity='minor', change_target='Move the pen.',
        problem='异常帧[frame-001,frame-002,frame-003] 对照帧[frame-000,frame-004] ink', frame_ids=frame_ids,
        start_seconds=0, end_seconds=4 / 24)
    checks = spatial + beats + rechecks
    results = [dict(id=c['id'], status='needs_revision' if c['id'] == 'revision_pose_1' else 'passed',
                    frame_ids=frame_ids) for c in checks]
    clip = dict(issues=[issue], visual_checks=results, frames=frames,
                aesthetics=dict(composition=dict(status='visible_harm', frame_ids=frame_ids)))
    return dict(review_progress=dict(clip=clip), staged_review_binding=binding, staged_beat_check_ids=ids,
                required_visual_checks=spatial, review_sampling=sampling, visual_relation='wait',
                review_intent=dict(required_visual_checks=checks), revision_check_frames=anchors,
                snapshot_manifest=dict(frame_window=dict(start_frame=0, end_frame=5)),
                revision_diff=dict(status='measured', risk_frames=[], shots=[
                    dict(start_frame=0, end_frame=5, targeted=True, changed_frames=3)]))


@pytest.mark.parametrize('fault', ['severity', 'kind', 'required', 'action', 'other_harm', 'more_issues',
                                    'different_frames', 'spatial', 'beat', 'missing', 'other_id', 'missing_check'])
def test_only_named_minor_finding_and_its_derived_pose_are_eligible(fault):
    row = _candidate()
    finding, _ = selection._accepted_finding(row, 'word')
    assert finding['recheck']['id'] == 'revision_pose_1'
    clip = row['review_progress']['clip']
    issue = clip['issues'][0]
    if fault == 'severity':
        issue['severity'] = 'major'
    if fault == 'kind':
        issue['kind'] = 'motion'
    if fault == 'required':
        issue['required'] = True
    if fault == 'action':
        issue['problem'] = '【动作物理】' + issue['problem']
    if fault == 'other_harm':
        clip['aesthetics']['depth'] = dict(status='visible_harm')
    if fault == 'different_frames':
        clip['aesthetics']['composition']['frame_ids'] = ['frame-000']
    if fault == 'more_issues':
        clip['issues'].append(deepcopy(issue))
    if fault == 'spatial':
        clip['visual_checks'][0]['status'] = 'needs_revision'
    if fault == 'beat':
        clip['visual_checks'][1]['status'] = 'needs_revision'
    if fault == 'missing':
        clip['visual_checks'][2]['status'] = 'insufficient_evidence'
    if fault == 'other_id':
        issue['issue_id'] = 'different'
    if fault == 'missing_check':
        clip['visual_checks'].pop(0)
    with pytest.raises(ServiceError):
        selection._accepted_finding(row, 'word')


@pytest.fixture
def stopped(tmp_path, monkeypatch):
    path = tmp_path / 'selection.sqlite'
    previous = dict(status='needs_input', correction_operation_id='D', revised_preview_id='preview-D',
                    quality_comparison=dict(improved=False, reason='strength'))
    item = dict(scene_id='scene', module_operation_id='A', module_version_id='version-A', shot_preview=previous)
    run = dict(owner='owner', project_id='project', id='run', film_sha256='film', status='failed',
               phase='shot_preview', finished_at=5, error='creative_revision_required_unresolved', items=[item],
               directed_redraws=[dict(index=0, prior_preview_id='preview-B'), dict(index=0, prior_preview_id='preview-C')])
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE production_runs(id,owner,document)')
        db.execute('INSERT INTO production_runs VALUES(?,?,?)', ('run', 'owner', json.dumps(run)))
    db.close()

    @contextmanager
    def transaction():
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    runs = SimpleNamespace(store=SimpleNamespace(path=path, lock=nullcontext(), transaction=transaction),
                           _read=ProductionRunStore._read, _write=ProductionRunStore._write)

    def inspect(runs, db, run, revision, preview_id, issue_id, reason, calls):
        selection.require(run['status'] == 'failed')
        item = run['items'][0]
        previous = item['shot_preview']
        choice = dict(improved=False, reason='原问题未在指定帧复核通过')
        state = dict(status='completed', selected_version_id='version-B', correction_operation_id='B',
                     revised_preview_id='preview-B', quality_comparison=choice)
        item.update(module_version_id='version-B', module_operation_id='B', shot_preview=state,
                    module_sha256='module', module_package_sha256='package')
        return dict(schema=selection.SCHEMA, index=0, owner='owner', run_id='run', project_id='project',
                    film_sha256='film', scene_id='scene', expected_revision=revision, preview_id=preview_id,
                    operation_id='B', version_id='version-B', module_sha256='module', package_sha256='package',
                    clip_sha256='clip', accepted_issue_id=issue_id, accepted_finding=dict(issue_id=issue_id),
                    reason=reason, quality_comparison=choice, previous_state=previous, selected_state_sha256=digest(state))

    monkeypatch.setattr(selection, '_inspect', inspect)
    monkeypatch.setattr(selection, '_no_orphans', lambda db, run: None)
    return runs, 'owner', 'run', 34, 'preview-B', 'word', 'Accept the minor text occlusion.'


def _read(runs):
    with runs.store.transaction() as db:
        return runs._read(db, 'run', 'owner')


def test_read_only_preflight_stale_proof_and_replay(stopped):
    runs = stopped[0]
    before = _read(runs)
    result = selection.preflight(*stopped)
    proof = result['proof_sha256']
    assert _read(runs) == before and result['submissions'] == 0
    with pytest.raises(ServiceError):
        selection.resume(*stopped, 'approve', digest('stale'))
    with pytest.raises(ServiceError):
        selection.resume(*stopped[:-1], 'changed', 'approve', proof)
    assert _read(runs) == before
    receipt = selection.resume(*stopped, 'approve', proof)
    assert selection.resume(*stopped, 'approve', proof) == receipt
    with pytest.raises(ServiceError):
        selection.resume(*stopped[:-1], 'changed', 'approve', proof)
    after = _read(runs)
    assert after['status'] == 'queued' and after['phase'] == 'shot_preview'
    assert after['directed_redraws'] == before['directed_redraws']
    assert after[selection.HISTORY] == [receipt]
    assert receipt['previous_state'] == before['items'][0]['shot_preview']
    assert after['items'][0]['shot_preview']['quality_comparison']['improved'] is False
    assert selection.selected_indices(after) == [0]


@pytest.mark.parametrize('fault', ['run', 'item', 'marker', 'receipt', 'review', 'reason'])
def test_frozen_selection_rejects_detached_or_altered_receipts(stopped, fault):
    proof = selection.preflight(*stopped)['proof_sha256']
    selection.resume(*stopped, 'approve', proof)
    run = _read(stopped[0])
    if fault == 'run':
        run['id'] = 'different'
    if fault == 'item':
        run['items'][0]['module_version_id'] = 'version-D'
    if fault == 'marker':
        run['items'][0]['shot_preview'].pop('manual_selection_sha256')
    if fault == 'receipt':
        run[selection.HISTORY].clear()
    if fault == 'review':
        run['items'][0]['shot_preview']['quality_comparison']['improved'] = True
    if fault == 'reason':
        run[selection.HISTORY][0]['reason'] = 'changed'
    with pytest.raises(ServiceError):
        selection.selected_indices(run)
