"""Formal module authoring, frame custody and HyperFrames export with local peers."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError
from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot
from video_workbench.python2d_pilot import LocalRenderer
from video_workbench.python2d_renderer import example_recipe
from video_workbench.python2d_resource import Python2DProducer, plan_node
from test_production_film_resources import plan, request, resources
from test_production_film_runs import env, audio_phase, finish_module, RUNTIME
from test_production_runs import OWNER, children


def second_shot(env, *, mixed=False, frames=12):
    env.runs.resource_stage.producers['python2d'] = Python2DProducer(env.path/'p.db', LocalRenderer())
    recipe = example_recipe(80, 48, frames)
    node = plan_node('ink', env.project['scenes'][1]['id'], recipe, 'Wind', start_frame=5)
    selected = plan(env)
    selected['nodes'] = ([*selected['nodes'], node] if mixed else [node])
    selected['budget']['max_attempts'] = len(selected['nodes'])
    env.runs.start(OWNER, env.project['id'], request(env, selected), 'offline-paint')
    audio_phase(env, seconds=(1, 2 if frames == 12 else 5))
    if mixed:
        env.client.state, env.client.proven = 'completed', True
    for _ in range(4):
        env.runs.tick()
        if children(env, 'film_module_operations'):
            break
    first, = children(env, 'film_module_operations')
    finish_module(env, first['id'])
    env.runs.tick()
    return children(env, 'film_module_operations')[1]


def offer(instruction, engine):
    return json.loads(instruction.split('APP-FROZEN-' + engine + '-FILM-RESOURCE\n', 1)[1]
                      .split('\nEND-APP-FROZEN-' + engine + '-FILM-RESOURCE', 1)[0])


def film_archive(env, monkeypatch, mixed, *, frames=12):
    import test_production_film_runs as fixtures
    op = second_shot(env, mixed=mixed, frames=frames)
    core = op['document']['core_task']
    text = core['scene']['instruction']
    py = offer(text, 'PYTHON2D')
    assert py['placement']['global_start_frame'] == 47
    assert len(py['assets']) == 2 + (frames + 7) // 8
    assets = py['assets'].copy()
    if mixed:
        native = offer(text, 'MANIM')
        assets += [name for name in native['assets'] if not name.endswith('manim_method_frames.mjs')]
        manim_setup = ("const manifest = await (await fetch('/project/%s')).json(); "
                       "nativeLayer = createManimFrameLayer(root, manifest, {placementStartFrame: %s});"
                       % (native['manifest_path'], native['placement']['global_start_frame']))
    else:
        manim_setup = ''
    original = fixtures.raw_result

    def author(task):
        result = original(task)
        module = result['module']
        module['assets'] = assets
        module['files'][module['entry']] = """
import {mountPython2DFrameLayer} from '/project/assets/python2d-frame-layer.mjs';
let rootLayer, nativeLayer;
export async function mount(root, context) {
    const canvas = document.createElement('canvas');
    canvas.id = 'subject';
    root.append(canvas);
    rootLayer = await mountPython2DFrameLayer(canvas, %s, %s);
    %s
}
export async function renderAt(context) {
    await rootLayer.renderAt(context);
    if (nativeLayer) await nativeLayer.renderAt(context);
}
export async function dispose() {
    rootLayer.dispose();
    if (nativeLayer) nativeLayer.dispose();
}
""" % (json.dumps(py['resource_version_id']), json.dumps(py['placement']), manim_setup)
        if mixed:
            module['files'][module['entry']] = (
                "import {createManimFrameLayer} from '/project/assets/manim_frame_layer.mjs';\n"
                + module['files'][module['entry']])
        return result

    monkeypatch.setattr(fixtures, 'raw_result', author)
    finish_module(env, op['id'])
    env.runs.tick()
    render, = children(env, 'film_render_operations')
    snapshot = env.creation.render_snapshot(render['id'])
    files = decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'],
        runtime_fingerprint=RUNTIME, trusted_host_sha256=env.creation.hosts, image=env.creation.image)
    assert all('project/' + path in files for path in assets)
    return py, files


@pytest.mark.parametrize('mixed', [True, False])
def test_frozen_resources_ship_in_full_film(resources, monkeypatch, mixed):
    py, files = film_archive(resources, monkeypatch, mixed)
    assert ('project/assets/manim_frame_layer.mjs' in files) == mixed
    descriptor = json.loads(files['project/' + py['manifest_path']])
    assert descriptor['frame_count'] == 12 and len(descriptor['hashes']) == 12


def test_four_second_sequence_fits_asset_budget(resources, monkeypatch):
    py, files = film_archive(resources, monkeypatch, False, frames=96)
    base = 'project/' + py['manifest_path'].rsplit('/', 1)[0]
    assert len(py['assets']) == 14
    assert all(len(json.loads(files[f'{base}/{i}.json'])) == 8 for i in range(12))


def test_incomplete_frame_declaration_blocks_acceptance(resources, monkeypatch):
    import test_production_film_runs as fixtures
    op = second_shot(resources)
    names = offer(op['document']['core_task']['scene']['instruction'], 'PYTHON2D')['assets']
    original = fixtures.raw_result

    def missing_first_batch(task):
        result = original(task)
        result['module']['assets'] = [name for name in names if not name.endswith('/0.json')]
        return result

    monkeypatch.setattr(fixtures, 'raw_result', missing_first_batch)
    with pytest.raises(ServiceError, match='film_resource_not_declared_by_module'):
        finish_module(resources, op['id'])
    assert not children(resources, 'film_render_operations')


def test_tampering_and_placement(resources):
    op = second_shot(resources)
    ref, = op['resource_references']
    project = resources.project['id']
    with resources.store.transaction() as db:
        fetch = lambda r: resources.creation._prepared_records(db, OWNER, project, [r])
        assert fetch(ref)
        bad = deepcopy(ref)
        bad['placement']['binding'] = '0' * 64
        with pytest.raises(ServiceError, match='film_python2d_placement_invalid'):
            fetch(bad)
        with pytest.raises(ServiceError, match='not_found'):
            resources.creation._prepared_records(db, 'someone-else', project, [ref])
        db.execute('UPDATE film_prepared_resources SET envelope=? WHERE resource_version_id=?',
                   ('[["AA=="]]', ref['resource_version_id']))
        with pytest.raises(ServiceError, match='film_prepared_resource_changed'):
            fetch(ref)


def test_exported_mixed_module_renders_transparent_layer_and_seeks(resources, monkeypatch):
    from pathlib import Path
    from urllib.parse import urlparse
    api = pytest.importorskip('playwright.sync_api')
    py, files = film_archive(resources, monkeypatch, True)
    entry, = [k for k in files if k.startswith('project/modules/') and k.endswith('/entry.mjs')
              and b'mountPython2DFrameLayer' in files[k]]
    with api.sync_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).exists():
            pytest.skip('No locally installed Chromium')
        browser = runtime.chromium.launch()
        page = browser.new_page()

        def serve(route):
            key = urlparse(route.request.url).path[1:]
            if not key:
                return route.fulfill(content_type='text/html', body='<body></body>')
            if key not in files:
                return route.abort()
            mime = {'json': 'application/json', 'mjs': 'text/javascript', 'png': 'image/png'}
            route.fulfill(content_type=mime[key.rsplit('.', 1)[-1]], body=files[key])

        page.route('**/*', serve)
        page.goto('https://offline.invalid/')
        result = page.evaluate("""async entry => {
            const shot = await import('/' + entry);
            await shot.mount(document.body, {});
            const c = document.querySelector('canvas');
            const img = document.querySelector('img');
            const samples = [];
            for (const global_frame of [46,47,48,58,47,59,60]) {
                await shot.renderAt({global_frame});
                const pixels = c.getContext('2d').getImageData(0,0,c.width,c.height).data;
                const visible = pixels.some((v,i)=>i%4===3 && v>0);
                samples.push([visible,img.style.display!=='none',c.toDataURL()]);
            }
            await shot.dispose();
            return samples;
        }""", entry)
        browser.close()
    assert [r[:2] for r in result] == [[False,False],[True,False],[True,True],[True,True],
                                       [True,False],[False,True],[False,False]]
    assert result[1][2] == result[4][2] != result[3][2]
