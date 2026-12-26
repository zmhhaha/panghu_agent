"""Recover an unrendered preview before admitting the next recording-first shot."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from agent_service.contracts import ServiceError
from test_recorded_preparation_retry import current, env, stopped, OWNER, children, journal, snapshot
from video_workbench.production_shot_previews import ProductionShotPreviews
from video_workbench.recorded_preparation_retry import ASSET_ERROR, MEDIA_ERROR, PREVIEW_HISTORY, verify_replacement


@pytest.fixture
def cancelled(env, stopped):
    run, revision = stopped
    run['production_scope']['adopted'].clear()
    run['error'] = ASSET_ERROR
    env.runs.shot_previews = previews = ProductionShotPreviews(env.store, env.facade, object())
    item = run['items'][0]
    old = previews.reserve(run, 0, item['module_version_id'])
    old.update(status='failed', error=MEDIA_ERROR, stop_proven=True, project_revision=revision)
    item['shot_preview'].update(status='failed', error=MEDIA_ERROR, preview_media_ready=False, preview_id=old['id'])
    with env.store.transaction() as db:
        previews._save(db, old)
        env.runs._write(db, run)
    return run, (OWNER, run['id'], revision, 'retry-missing-preview'), old


def test_cancelled_preview_requeues_same_version_without_downstream_admission(env, cancelled):
    run, args, old = cancelled
    before = snapshot(env)
    plan = env.runs.module_retry_preflight(*args[:2])
    assert plan['eligible'], plan.get('reason')
    assert plan['new_shot_previews'] == 1 and plan['preview_version_id'] == old['version_id']
    assert plan['prefix_count'] == 1 and len(plan['recordings']) == 2 and not plan['new_recordings']
    assert before == snapshot(env)
    result = env.runs.retry_module(*args)
    assert result == env.runs.retry_module(*args) and result['phase'] == 'shot_preview'
    saved = journal(env, run['id'])
    receipt, = saved[PREVIEW_HISTORY]
    assert receipt['previous_state'] == run['items'][0]['shot_preview']
    assert receipt['retired_intent'] == run['intents']['module:1'] and 'module:1' not in saved['intents']
    assert 'shot_preview' not in saved['items'][0] and 'creative_inheritance_context' not in saved['items'][1]
    env.runs.tick()
    saved = journal(env, run['id'])
    state = saved['items'][0]['shot_preview']
    previews = env.runs.shot_previews
    new = previews.get(OWNER, run['id'], state['preview_id'])
    assert new['status'] == 'queued' and new['id'] != old['id'] and not state['selected_version_id']
    assert new['version_id'] == old['version_id'] and new['review_stage'] == 'independent'
    assert previews.get(OWNER, run['id'], old['id']) == old
    assert len(children(env, 'film_module_operations')) == 1
    media = b'new preview'
    new.update(status='completed', stop_proven=True, review_stage='professional',
        clip=dict(sha256=sha256(media).hexdigest()), independent_report=dict(summary='Observed.'),
        review_progress=dict(state='completed', clip=dict(issues=[])))
    with env.store.transaction() as db:
        previews._save(db, new)
        db.execute('UPDATE production_shot_previews SET video=? WHERE id=?', (media, new['id']))
    env.runs.tick()
    saved = journal(env, run['id'])
    first, next_shot = children(env, 'film_module_operations')
    assert first['version_id'] == next_shot['request']['predecessor_version_id'] == old['version_id']
    assert saved['items'][0]['shot_preview']['selected_version_id'] == first['version_id']
    assert saved['intents']['module:1']['request_sha256'] == next_shot['request_sha256']
    after = snapshot(env)
    for table in ('audio_operations', 'audio_versions', 'film_module_versions'):
        assert before[table] == after[table]


def test_cancelled_preview_refuses_missing_stop_or_changed_downstream_request(env, cancelled):
    run, args, old = cancelled
    for change in ('stop', 'cancelled', 'intent', 'selected', 'media'):
        preview, changed = deepcopy(old), deepcopy(run)
        if change == 'stop':
            preview['stop_proven'] = False
        if change == 'cancelled':
            preview['cancel_requested'] = True
        if change == 'intent':
            changed['intents']['module:1']['request_sha256'] = '0' * 64
        if change == 'selected':
            changed['items'][0]['shot_preview']['selected_version_id'] = 'other'
        with env.store.transaction() as db:
            env.runs._write(db, changed)
            db.execute('UPDATE production_shot_previews SET document=?,video=? WHERE id=?',
                       (json.dumps(preview), b'exists' if change == 'media' else None, old['id']))
        assert not env.runs.module_retry_preflight(*args[:2])['eligible']
        with pytest.raises(ServiceError):
            env.runs.retry_module(*args)


def test_environment_cancellation_gets_one_new_preview_and_never_selects_failure(env, cancelled):
    run, args, old = cancelled
    previews = env.runs.shot_previews
    item = run['items'][0]
    item['shot_preview'] = dict(preview_id=old['id'], original_version_id=old['version_id'],
                                selected_version_id=None, status='reviewing')
    assert previews._advance(env.runs, run, {}, 0, item)
    state = item['shot_preview']
    assert state['environment_failure_preview_id'] == old['id'] and not state['selected_version_id']
    retry = previews.get(OWNER, run['id'], state['preview_id'])
    assert retry['environment_retry'] and retry['id'] != old['id']
    retry.update(status='failed', error=MEDIA_ERROR, stop_proven=True)
    with env.store.transaction() as db:
        previews._save(db, retry)
    assert not previews._advance(env.runs, run, {}, 0, item)
    assert state['status'] == 'needs_input' and state['error'] == MEDIA_ERROR and not state['selected_version_id']
    assert previews.get(OWNER, run['id'], old['id']) == old


def test_new_selection_invalidates_the_old_downstream_request(env, cancelled):
    source, args, old = cancelled
    env.runs.retry_module(*args)
    env.runs.tick()
    run = journal(env, source['id'])
    item = run['items'][0]
    state = item['shot_preview']
    stale = env.runs._film_module_request(run, 1, args[2])
    item['module_version_id'] = 'corrected'
    state.update(status='completed', selected_version_id='corrected', revised_preview_id='corrected-preview',
                 quality_comparison=dict(improved=True))
    current_request = env.runs._film_module_request(run, 1, args[2])
    assert current_request['predecessor_version_id'] != stale['predecessor_version_id'] == old['version_id']
    media = b'revised'
    revised = dict(old, id='corrected-preview', status='completed', error=None, version_id='corrected',
        baseline_id=state['preview_id'], independent_report=dict(summary='Observed.'), review_stage='professional',
        review_progress=dict(state='completed'), clip=dict(sha256=sha256(media).hexdigest()))
    with env.store.transaction() as db:
        db.execute('INSERT INTO production_shot_previews VALUES(?,?,?,?,?)',
                   (revised['id'], OWNER, run['id'], json.dumps(revised), media))
        with pytest.raises(ServiceError, match='production_run_replacement_preview_required'):
            verify_replacement(db, run, 1, stale)
        verify_replacement(db, run, 1, current_request)
