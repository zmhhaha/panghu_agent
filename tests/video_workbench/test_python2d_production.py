"""Production admission, bounded rendering and unchanged image/Manim offers."""
from pathlib import Path
from types import SimpleNamespace
import os
import time

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.film_creation_store import FilmCreationStore
from video_workbench.production_resource_stage import production_plan
from video_workbench.app import create_app
from video_workbench.python2d_production import PrefabRenderer, create_producer, validate_size
from video_workbench.python2d_renderer import example_recipe
from video_workbench.python2d_resource import plan_node
from video_workbench.resource_producer_catalog import with_image_producer


class Film:
    enabled = True
    git_preview_available = False
    configuration = {'runtime_capabilities': {'assets': []}}

    def readiness(self):
        return True

    def preflight_resources(self, owner):
        return True

    register_python2d_resource = FilmCreationStore.register_python2d_resource


class Probe:
    identity = dict(runtime='test')

    def probe(self):
        pass


def workbench(tmp_path, runtime, film=None):
    film = film or Film()
    app = create_app(db_path=tmp_path/'workbench.db', local_mode=True, background=False,
        film_creation=film, resource_planning_gateway=object(), python2d_renderer=runtime)
    FilmCreationStore.for_recovery(app.state.store)  # initialize the real film persistence tables
    film.store = app.state.store
    return app


def test_live_catalog_and_execution_use_the_same_resource_version(tmp_path):
    app = workbench(tmp_path, Probe())
    stage = app.state.production_run_store.resource_stage
    rows = app.state.joint_plan_store.resource_producer_catalog('owner')
    assert [r['id'] for r in rows] == ['manim', 'python2d']
    assert rows[1]['revision'] == stage.producers['python2d'].revision
    assert set(rows[1]['limits']['backends']) == {'skia', 'pillow'}
    shots = [dict(scene_segment_id='s', segment_id='src', shot_id='shot')]
    assert with_image_producer(rows, revision='v1', shots=shots)[:2] == rows


def test_disable_and_probe_failure_do_not_break_other_producers(tmp_path, monkeypatch):
    monkeypatch.delenv('VIDEO_PYTHON2D_PREFABS', raising=False)
    assert create_producer(SimpleNamespace(path=tmp_path/'a.db')) is None
    def missing():
        raise ServiceError('python2d_render_failed', 502)
    app = workbench(tmp_path, SimpleNamespace(probe=missing))
    assert 'python2d' not in app.state.production_run_store.resource_stage.producers
    assert [r['id'] for r in app.state.joint_plan_store.resource_producer_catalog('o')] == ['manim']


def test_missing_consumer_is_not_advertised(tmp_path):
    film = Film()
    film.register_python2d_resource = None
    app = workbench(tmp_path, Probe(), film)
    assert [r['id'] for r in app.state.joint_plan_store.resource_producer_catalog('o')] == ['manim']


def test_studio_slot_limits_include_frame_bundles(tmp_path):
    stage = workbench(tmp_path, Probe()).state.production_run_store.resource_stage
    nodes = [plan_node('n'+str(i), 's', example_recipe(48,48,96), 'frames') for i in range(5)]
    with pytest.raises(ServiceError, match='module_budget_exceeded'):
        stage.preflight('o', dict(nodes=nodes))
    with pytest.raises(ServiceError, match='run_resource_budget_exceeded'):
        stage.preflight('o', dict(nodes=nodes[:2]))
    stage.film_creation.configuration = {'runtime_capabilities': {'assets': list(range(115))}}
    with pytest.raises(ServiceError, match='run_resource_budget_exceeded'):
        stage.preflight('o', dict(nodes=nodes[:1]))


def test_production_size_and_timeout(tmp_path):
    with pytest.raises(ServiceError, match='frame_budget'):
        validate_size(example_recipe(641,360,2))
    renderer = PrefabRenderer(tmp_path)
    with pytest.raises(ServiceError, match='python2d_stopped'):
        list(renderer.frames(example_recipe(32,32,2),0,2,0))
    with pytest.raises(ServiceError, match='render_failed'):
        renderer.probe()


@pytest.mark.parametrize('backend', ['pillow', 'skia'])
def test_real_child_frames_and_cold_start(backend, tmp_path):
    deps = os.environ.get('PYTHON2D_TEST_DEPS','/opt/python2d')
    if not Path(deps).is_dir():
        pytest.skip('Set PYTHON2D_TEST_DEPS to the pinned private renderer installation')
    runtime = PrefabRenderer(deps)
    app = workbench(tmp_path, runtime)
    stage = app.state.production_run_store.resource_stage
    source = stage.producers['python2d']
    node = plan_node('clip', 's', example_recipe(160,90,52,backend=backend), 'moving clip')
    request = dict(nodes=[node], budget=dict(max_attempts=1,max_attempts_per_node=1),
                   deadline_at=time.time()+120)
    stage.preflight('owner', request)
    stage.ledger.create('owner','project','batch',request)
    task = stage.ledger.claim('owner','batch','clip',source.capabilities())
    assert source.submit(task)['status']=='running'
    assert source.lookup(task)['next_frame']==48
    output = source.lookup(task)['output']
    assert source.validate_output(task, output)
    assert len(output['content']['descriptor']['hashes']) == 52
    assert workbench(tmp_path, runtime).state.production_run_store.resource_stage.producers[
        'python2d'].validate_output(task, output)


def produce(app, project, operation, recipe, start):
    stage = app.state.production_run_store.resource_stage
    node = plan_node('insert', 'scene', recipe, 'Draw a short transparent layer', start_frame=start)
    frozen = dict(scenes=[dict(id='scene')])
    plan = production_plan(dict(nodes=[node]), frozen, deadline_at=time.time()+150, audio_mode='silent')
    run = dict(owner='owner', project_id=project, id=operation, resource_plan=plan, audio_mode='silent',
        frozen=frozen, items=[dict(scene_id='scene', audio_status='not_requested', audio_seconds=0)],
        film=dict(scenes=[dict(scene_id='scene', start_seconds=1, end_seconds=6)], total_seconds=6),
        resource_plan_registration=dict(operation_id=operation, request_sha256=digest(plan), status='pending'))
    stage.preflight('owner', plan)
    stage.validate_timing(run)
    stage.ensure(run)
    for _ in range(8):
        view = stage.advance(run)
        if view['status'] in ('completed', 'failed', 'cancelled'):
            break
    assert view['status'] == 'completed', view['nodes']['insert'].get('error')
    ref, = stage.module_references(run, view)['scene']
    assert ref['placement']['global_start_frame'] == 24 + start
    return ref, view['nodes']['insert']


def test_reposition_reuses_verified_prefab_only_inside_same_project(tmp_path):
    from video_workbench.python2d_pilot import LocalRenderer

    class Local(Probe):
        frames = staticmethod(LocalRenderer.frames)

    app = workbench(tmp_path, Local())
    a, b = [app.state.store.create_project('owner', dict(title=title, script='write'))['id']
            for title in ('a', 'b')]
    recipe = example_recipe(80, 48, 6)
    ref, node = produce(app, a, 'first', recipe, 0)
    assert len(node['attempts']) == 1
    for start in (5, 9):
        moved, hit = produce(app, a, 'shift'+str(start), recipe, start)
        assert hit['attempts'] == [] and hit['reused_from_operation_id'] == 'first'
        assert moved['resource_version_id'] == ref['resource_version_id']
    other, miss = produce(app, b, 'other', recipe, 0)
    assert other['resource_version_id'] != ref['resource_version_id']
    assert miss['attempts'][0]['receipt']['rendered'] == 6
