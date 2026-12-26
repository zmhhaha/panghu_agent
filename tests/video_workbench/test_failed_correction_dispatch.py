"""A failed correction can be redelivered without re-authoring the shot."""
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.film_revision_evidence import freeze_revision_evidence, validate_revision_evidence
from video_workbench import production_correction_retry as retry
from video_workbench.production_creative_revision import POLICY_REVISION
from video_workbench.production_revision_budgets import ProductionRevisionBudgetStore
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.store import Store


@pytest.fixture
def dispatch(tmp_path):
    store = Store(tmp_path / 'workbench.db')
    project = store.create_project('owner', dict(title='trial', script='write'))
    issue = dict(kind='clarity', severity='minor', frame_ids=['frame'])
    first = dict(id='preview', version_id='base', status='completed', creative_revision_policy=POLICY_REVISION,
        clip=dict(sha256='a' * 64), original_film_sha256='b' * 64, snapshot_sha256='c' * 64,
        snapshot_manifest=dict(frame_window=dict(start_frame=0, end_frame=24)),
        review_progress=dict(clip=dict(issues=[issue], sampling_manifest_sha256='d' * 64)))
    state = dict(preview_id=first['id'], original_version_id='base', selected_version_id=None,
        status='correction_queued', creative_revision_policy=POLICY_REVISION, revision_issues=[issue],
        revision_evidence=dict(frame_ids=['frame']), correction_revision=project['revision'])
    item = dict(scene_id='scene', module_version_id='base', shot_preview=state)
    run = dict(id='run', project_id=project['id'], owner='owner', shot_preview_indices=[0],
        film_sha256=first['original_film_sha256'], frozen=dict(scenes=[{}]), items=[item])
    request = dict(expected_revision=project['revision'], current_scene_index=0, film_sha256=run['film_sha256'],
        base_module_version_id='base', instruction='Preserve original context and the exact approved brief.')
    raw = bytes.fromhex('89504e470d0a1a0a')
    evidence = freeze_revision_evidence(source=ProductionShotPreviews._correction_source(run, item, first),
        frames=[dict(frame_id='frame', time_seconds=.5, raw=raw, sha256=sha256(raw).hexdigest())])
    old_key = retry.correction_key(state, first['id'])
    failed = dict(id='failed', kind='module', owner='owner', project_id=project['id'], scene_id='scene',
        request_key=old_key, status='failed', error='agent_failed', stop_proven=True, cancel_requested=False,
        request=request, request_sha256=digest(request), revision_evidence=evidence['manifest'])
    state.update(correction_retry_source_id='failed', correction_retry_key=old_key + ':retry:failed',
        correction_retry_request_sha256=digest(request), correction_retry_evidence_sha256=digest(evidence['manifest']))
    children = {old_key: failed}
    starts, saved, cancelled = [], [], []

    def start(owner, pid, scene, request, key, *, revision_evidence):
        assert key not in children
        starts.append((key, deepcopy(request), deepcopy(revision_evidence)))
        children[key] = dict(id='replacement', kind='module', owner=owner, project_id=pid, scene_id=scene,
            request_key=key, request_sha256=digest(request), status='running', stop_proven=False)

    creation = SimpleNamespace(module_by_request_key=lambda owner, key:children.get(key),
        operation=lambda kind, op_id, owner:deepcopy(failed),
        module_revision_evidence=lambda owner, op_id:validate_revision_evidence(evidence))
    film = SimpleNamespace(creation=creation, start_module=start,
        cancel_module=lambda owner, op_id:cancelled.append(op_id))
    previews = ProductionShotPreviews(store, film, None)
    previews.budgets = ProductionRevisionBudgetStore(store)
    previews.get = lambda *args: first
    runs = SimpleNamespace(_save=lambda run:saved.append(deepcopy(run)))
    return SimpleNamespace(advance=lambda:previews.advance(runs, run, project), previews=previews,
        runs=runs, first=first, item=item, run=run, state=state, failed=failed, evidence=evidence,
        starts=starts, saved=saved, cancelled=cancelled, children=children, key=state['correction_retry_key'])


def test_dispatch_restores_original_request_bytes_and_cancels_only_replacement(dispatch):
    f = dispatch
    before = deepcopy(f.failed)
    assert f.advance() and f.advance() and f.advance()
    assert f.starts == [(f.key, before['request'], f.evidence)]
    assert f.state['correction_operation_id'] == 'replacement'
    assert f.item['module_version_id'] == 'base' and not f.state['selected_version_id']
    assert f.previews.cancel(f.run) and f.cancelled == ['replacement']
    assert f.failed == before


@pytest.mark.parametrize('change', ('request', 'manifest', 'preview', 'bytes', 'source', 'active', 'collision'))
def test_changed_source_or_wrong_child_cannot_dispatch_or_be_adopted(dispatch, change):
    f = dispatch
    if change == 'request':
        f.failed['request']['instruction'] = 'modified'
        f.failed['request_sha256'] = digest(f.failed['request'])
    if change == 'manifest':
        f.state['correction_retry_evidence_sha256'] = 'f' * 64
    if change == 'preview':
        f.first['snapshot_sha256'] = 'f' * 64
    if change == 'bytes':
        f.evidence['files']['frame-01.png'] = b'corrupt'
    if change == 'source':
        f.failed['scene_id'] = 'other'
    if change == 'active':
        f.failed['stop_proven'] = False
    if change == 'collision':
        f.children[f.key] = f.failed
    with pytest.raises(ServiceError):
        f.advance()
    assert not f.starts and not f.saved and not f.state['selected_version_id']


@pytest.mark.parametrize('mode', ('missing', 'unconfigured', 'unquoted', 'exhausted', 'available'))
def test_budget_does_not_reuse_failed_reservation_or_double_charge(dispatch, mode):
    f = dispatch
    budgets = f.previews.budgets
    scope = ('owner', f.run['project_id'], 'scene')
    f.state['correction_retry_requires_budget'] = True
    if mode == 'missing':
        f.previews.budgets = None
    elif mode != 'unconfigured':
        limits = dict(max_rounds=1 if mode == 'exhausted' else 2, max_cost_micros=200)
        if mode != 'unquoted':
            limits.update(reservation_micros=100)
        budgets.configure(*scope, limits)
    if mode in ('exhausted', 'available'):
        old = deepcopy(f.item)
        assert f.previews._reserve_revision(f.run, old, f.first, f.state['revision_issues'], f.failed['request_key'])
        f.previews._settle_revision(f.run, old['shot_preview'], None, [])
    if mode != 'available':
        assert not f.advance() and not f.starts
        assert f.state['status'] == 'needs_input' and not f.state['selected_version_id']
        return
    assert f.advance()
    assert f.saved[-1]['items'][0]['shot_preview']['revision_attempt_id'] != old['shot_preview']['revision_attempt_id']
    # Recover after a process stops between the budget transaction and admission.
    f.children.pop(f.key)
    assert f.advance() and f.advance()
    f.children[f.key].update(status='failed', stop_proven=True, error='agent_failed')
    assert not f.advance()
    assert budgets.get(*scope)['used'] == dict(rounds=2, cost_micros=200)
    assert f.state['status'] == 'needs_input' and f.state['error'] == retry.ERROR
    assert f.state['selected_version_id'] is None


@pytest.mark.parametrize('aligned', (False, True))
def test_replacement_still_needs_preview_comparison(dispatch, monkeypatch, aligned):
    f = dispatch
    assert f.advance()
    f.children[f.key].update(status='completed', version_id='revised', stop_proven=True)
    second = dict(id='second', version_id='revised', status='queued')
    f.previews.reserve = lambda *a, **kw: second
    assert f.advance() and f.state['status'] == 'comparing' and not f.state['selected_version_id']
    second.update(status='completed', review_progress=dict(clip=dict(issues=[]),
        comparison=dict(baseline=f.first['review_progress']['clip'], aligned_frames=['frame'] if aligned else [])))
    monkeypatch.setattr('video_workbench.creative_film_module_contract.validate_module_package', lambda p:p)
    f.previews.film.module_package = lambda *a:dict()
    f.runs._bind_module_result = lambda *a:f.item.update(module_version_id='revised')
    assert not f.advance()
    if aligned:
        assert f.state['selected_version_id'] == 'revised' and f.item['module_operation_id'] == 'replacement'
    else:
        assert not f.state['selected_version_id'] and f.state['status'] == 'needs_input'
        assert f.item['module_version_id'] == 'base'
