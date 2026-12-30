from copy import deepcopy
import pytest

from video_workbench.production_run_store import ProductionRunStore
from video_workbench import production_shot_pipeline as pipeline
from test_production_film_runs import env, begin, audio_phase, finish_module
from test_production_runs import OWNER, children


class PreviewGate:
    available = True
    waiting = True

    def select(self, run):
        return [0, 1]

    def advance(self, service, run, project):
        first = run['items'][0]
        if not first.get('module_version_id'):
            return False
        state = first.setdefault('shot_preview', dict(status='reviewing',
            preview_id='first', selected_version_id=None))
        if self.waiting:
            return True
        state.update(status='completed', selected_version_id=first['module_version_id'])
        return False

    def cancel(self, run):
        return False


def start(env, monkeypatch, enabled=True):
    monkeypatch.setenv('VIDEO_WORKBENCH_SHOT_LOOKAHEAD', str(int(enabled)))
    env.runs.shot_previews = PreviewGate()
    run = begin(env)
    audio_phase(env)
    first, = children(env, 'film_module_operations')
    finish_module(env, first['id'])
    env.runs.tick()
    return env.runs.get(OWNER, run['id'])


def test_pipeline_creates_one_child_without_binding_before_review_and_survives_restart(env, monkeypatch):
    run = start(env, monkeypatch)
    assert run['shot_pipeline']['candidate']['index'] == 1
    assert run['items'][1]['module_operation_id'] is None
    first, second = children(env, 'film_module_operations')
    assert second['request']['predecessor_version_id'] == first['version_id']
    finish_module(env, second['id'])
    resumed = ProductionRunStore(env.store, env.joint, env.motion, env.production, film_creation=env.facade)
    resumed.shot_previews = PreviewGate()
    resumed.tick()
    ready = resumed.get(OWNER, run['id'])
    assert ready['shot_pipeline']['candidate']['status'] == 'ready'
    assert not ready['items'][1]['module_version_id']
    assert not children(env, 'film_render_operations')
    resumed.shot_previews.waiting = False
    resumed.tick()
    result = resumed.get(OWNER, run['id'])
    assert result['items'][1]['module_operation_id'] == second['id']
    assert result['items'][1]['module_version_id']
    assert result['shot_pipeline']['candidate'] is None
    assert len(children(env, 'film_module_operations')) == 2


def test_disabled_stays_serial(env, monkeypatch):
    run = start(env, monkeypatch, False)
    assert run['shot_pipeline']['candidate'] is None
    assert len(children(env, 'film_module_operations')) == 1


def test_cancel_drains_unbound_operation(env, monkeypatch):
    run = start(env, monkeypatch)
    second = children(env, 'film_module_operations')[1]
    env.runs.cancel(OWNER, run['id'])
    assert ('module', second['id']) in env.facade.cancel_calls
    assert not env.runs.get(OWNER, run['id'])['items'][1]['module_version_id']


@pytest.mark.parametrize('change', ['pause', 'disabled', 'stale', 'error'])
def test_scheduler_withdraws_before_return_or_promotion(env, monkeypatch, change):
    from agent_service.contracts import ServiceError
    run = start(env, monkeypatch)
    second = children(env, 'film_module_operations')[1]
    stops = []
    monkeypatch.setattr(env.runs.shot_previews, 'cancel', lambda r: stops.append(r['id']) or False)
    env.runs.shot_previews.waiting = False
    if change == 'disabled':
        monkeypatch.setenv('VIDEO_WORKBENCH_SHOT_LOOKAHEAD', '0')
    elif change == 'pause':
        with env.store.transaction() as db:
            current = env.runs._read(db, run['id'])
        current['production_scope'] = dict(paused=True, authorized_indices=[0, 1])
        env.runs._save(current)
    elif change == 'stale':
        monkeypatch.setattr(env.runs, '_matches', lambda *a: False)
    else:
        def fail(*args):
            raise ServiceError('test_preview_failure', 409)
        monkeypatch.setattr(env.runs.shot_previews, 'advance', fail)
        env.runs.tick()
    env.runs.tick()
    assert ('module', second['id']) in env.facade.cancel_calls
    assert bool(stops) == (change in ('stale', 'error'))
    with env.store.transaction() as db:
        current = env.runs._read(db, run['id'])
    assert 'module:1' not in current['intents']
    assert not current['items'][1]['module_operation_id']


@pytest.mark.parametrize('change', ['revision', 'version', 'scope', 'pause', 'repair'])
def test_changing_predecessor_discards_without_binding(env, monkeypatch, change):
    run = start(env, monkeypatch)
    with env.store.transaction() as db:
        actual = env.runs._read(db, run['id'])
    previous = actual['items'][0]
    second = children(env, 'film_module_operations')[1]
    if change in ('revision', 'version'):
        if change == 'version':
            previous['module_version_id'] = 'different-version'
        previous['shot_preview'].update(status='completed', selected_version_id=previous['module_version_id'])
        request = deepcopy(second['request'])
        if change == 'revision':
            request['expected_revision'] += 1
        assert pipeline.promote(env.runs, actual, 1, request)
    else:
        if change == 'scope':
            actual['production_scope'] = {'authorized_indices': [0]}
        elif change == 'pause':
            actual['production_scope'] = {'paused': True}
        else:
            previous['shot_preview']['status'] = 'comparing'
        pipeline.advance(env.runs, actual, 1)
    assert ('module', second['id']) in env.facade.cancel_calls
    assert 'module:1' not in actual['intents']
    assert not actual['items'][1]['module_version_id']


def test_handoffs_only_match_identical_approved_pixels_at_boundary():
    def image(sha, sid, start):
        return dict(candidate=dict(png=dict(sha256=sha), placements=[
            dict(scene_id=sid, start_frame=start, frame_count=24)]))
    run = dict(adopted_image_manifest_sha256='approved', film=dict(scenes=[dict(start_seconds=0,end_seconds=1),{}]),
        items=[dict(scene_id='A'), dict(scene_id='B')],
        image_manifest=dict(images=[image('photo','A',0), image('other','B',0), image('photo','B',28)]))
    assert pipeline.handoffs(run)[0]['status'] == 'check'
    run['items'][1]['incoming_transition'] = True
    assert pipeline.handoffs(run)[0]['status'] == 'transition'
    run['image_manifest']['images'].append(image('photo','B',0))
    assert pipeline.handoffs(run)[0]['status'] == 'shared'
