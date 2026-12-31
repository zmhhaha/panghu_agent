"""Exercise the isolated scene preview with original, synthetic scenes."""
import base64
import hashlib
from io import BytesIO
import json
import subprocess
import sys

import pytest

from agent_service import film_preview_renderer as renderer


ENTRY = 'modules/scene/main.mjs'


def scene(source='export function mount() {}', engine='html-svg', assets=()):
    hashes = {'assets/' + name: hashlib.sha256(
        renderer.LIBRARIES['assets/' + name].read_bytes()).hexdigest() for name in assets}
    return dict(start_frame=48, end_frame=72, frames=[0, 1, 23], assets=hashes,
                module=dict(film_sha256='a' * 64, module_id='shot', namespace='scene',
                            role='scene', scene_id='s1', engine=engine, states=dict(entry={}, exit={}),
                            assets=list(hashes), entry=ENTRY, files={ENTRY: source}))


def preview(request):
    return renderer.render(json.dumps(request).encode())


@pytest.mark.parametrize('engine', ['html-svg', 'canvas', 'three'])
def test_only_html_svg_uses_cpu_compositing(engine):
    args = renderer._chromium_args(engine)
    assert '--disable-background-networking' in args
    assert '--host-resolver-rules=MAP * ~NOTFOUND' in args
    assert '--force-webrtc-ip-handling-policy=disable_non_proxied_udp' in args
    assert '--disable-accelerated-2d-canvas' in args
    assert ('--disable-gpu' in args) == (engine == 'html-svg')
    for flag in ('--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'):
        assert (flag in args) == (engine != 'html-svg')


@pytest.mark.parametrize('frames', [[], [-1], [24], [1, 1], [False], [1.5], list(range(7))])
def test_only_distinct_active_local_frames(frames):
    assert preview(dict(scene(), frames=frames)) == {'error': 'preview_invalid_request'}


@pytest.mark.parametrize('name', ['../other.mjs', 'modules/other/scene.mjs',
                                   'modules/scene/../main.mjs', 'modules/scene//main.mjs',
                                   'modules/scene/file.html?param=x', 'modules/scene/private.txt'])
def test_reject_unsafe_paths_before_launch(name):
    req = scene()
    req['module']['files'][name] = 'x'
    assert preview(req) == {'error': 'preview_invalid_request'}


def test_reject_duplicate_keys_oversize_and_unknown_controls():
    invalid = {'error': 'preview_invalid_request'}
    assert renderer.render(b'{"frames":[],"frames":[0]}') == invalid
    assert renderer.render(b'x' * (renderer.MAX_REQUEST + 1)) == invalid
    assert preview(scene('x' * (512 * 1024 + 1))) == invalid
    assert preview(dict(scene(), executable_path='anything')) == invalid


@pytest.mark.parametrize('name', ['assets/three.module.min.js', 'assets/unknown.mjs'])
def test_never_substitute_or_fetch_missing_assets(name):
    req = scene()
    req['assets'][name] = '0' * 64
    req['module']['assets'].append(name)
    assert preview(req) == {'error': 'preview_asset_unavailable'}


@pytest.fixture(scope='module')
def chromium():
    api = pytest.importorskip('playwright.sync_api')
    with api.sync_playwright() as pw:
        try:
            pw.chromium.launch().close()
        except api.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip('Playwright Chromium is not installed')
            raise


def test_script_returns_ordered_pixels_with_real_clock_and_bounded_jpegs(chromium):
    image = pytest.importorskip('PIL.Image')
    req = scene("""
        import {color} from './palette.js';
        let ctx, count = 0;
        export function mount(root, frame) {
          if (root.clientWidth !== 1280 || root.clientHeight !== 720 ||
              frame.start_frame !== 48 || frame.end_frame !== 72 || frame.global_frame !== 48 ||
              frame.phase !== 'active' || !Object.isFrozen(frame.states.entry) ||
              window.origin !== 'null' || navigator.serviceWorker !== undefined) throw Error();
          const canvas = document.createElement('canvas');
          canvas.width = 1280; canvas.height = 720;
          root.appendChild(canvas);
          ctx = canvas.getContext('2d');
        }
        export async function renderAt(frame) {
          if (frame.global_frame !== 48 + frame.local_frame ||
              frame.time.numerator * 24 !== frame.global_frame * frame.time.denominator) throw Error();
          ctx.fillStyle = color(frame.local_frame);
          ctx.fillRect(0, 0, 1280, 720);
          count++;
        }
        export function dispose() { if (count !== 3) throw Error(); }
    """, engine='canvas')
    req['module']['files']['modules/scene/palette.js'] = (
        "export const color = f => f === 0 ? '#ff0000' : f === 1 ? '#00ff00' : '#0000ff';")
    process = subprocess.run([sys.executable, '-I', '-B', renderer.__file__], check=True,
                             input=json.dumps(req).encode(), capture_output=True, timeout=35)
    result = json.loads(process.stdout)
    assert set(result) == {'images'} and len(result['images']) == 3
    for channel, encoded in enumerate(result['images']):
        raw = base64.b64decode(encoded, validate=True)
        assert len(raw) <= renderer.MAX_IMAGE
        with image.open(BytesIO(raw)) as img:
            assert img.format == 'JPEG' and img.size == (640, 360)
            for point in ((0, 0), (320, 180), (639, 359)):
                pixel = img.getpixel(point)
                assert pixel[channel] > 245 and sum(pixel) < 265


def test_local_three_module_uses_real_webgl_canvas(chromium):
    req = scene("""
        import * as THREE from '/project/assets/three.module.min.js';
        let renderer;
        export function mount(root) {
          renderer = new THREE.WebGLRenderer();
          renderer.setSize(1280, 720);
          root.appendChild(renderer.domElement);
        }
        export function renderAt(frame) {
          renderer.setClearColor(frame.local_frame === 0 ? 0xff0000 : 0x0000ff);
          renderer.clear();
        }
        export function dispose() { renderer.dispose(); }
    """, engine='three', assets=('three.module.min.js', 'three.LICENSE.txt'))
    result = preview(req)
    assert 'images' in result and result['images'][0] != result['images'][1]


def test_html_scene_loads_only_admitted_anime_modules(chromium):
    req = scene("""
        import {createFrameTimeline} from '/project/assets/anime_timeline.mjs';
        let el;
        export function mount(root) {
          if (typeof createFrameTimeline !== 'function') throw Error();
          el = root;
        }
        export function renderAt(f) { el.style.background = f.local_frame ? 'blue' : 'red'; }
        export function dispose() {}
    """, assets=('anime_timeline.mjs', 'anime.esm.min.js', 'animejs.LICENSE.txt'))
    result = preview(req)
    assert 'images' in result and result['images'][0] != result['images'][1]


def test_pinned_composition_uses_root_asset_and_layer_lifecycle(chromium):
    req = scene("""
        import {createComposition} from '/project/assets/film_composition.mjs';
        let layers;
        export function mount(root) {
          layers = createComposition(root, {layers: [{id: 'background', order: 0}]});
        }
        export function renderAt(f) {
          layers.layer('background').style.background = f.local_frame ? 'green' : 'red';
        }
        export async function dispose() { await layers.dispose(); }
    """, assets=('film_composition.mjs',))
    result = preview(req)
    assert 'images' in result and result['images'][0] != result['images'][1]


@pytest.mark.parametrize('statement', [
    "await fetch('https://external.invalid/').catch(() => {})",
    "await fetch('file:///not-an-asset').catch(() => {})",
    "await fetch('/project/assets/not-in-the-bundle').catch(() => {})",
    "location.href = 'https://external.invalid/'",
])
def test_scene_cannot_reach_network_files_or_unlisted_resources(chromium, statement):
    req = scene('export async function mount() {' + statement + '}'
                'export function renderAt() {} export function dispose() {}')
    assert preview(req) == {'error': 'preview_policy_blocked'}


@pytest.mark.parametrize('method, code', [
    ('mount', 'preview_mount_failed'),
    ('renderAt', 'preview_render_failed'),
    ('dispose', 'preview_dispose_failed'),
])
def test_runtime_failure_never_echoes_module_output(chromium, method, code):
    module = ''.join('export function ' + name + '(){'
                     + ('throw Error("scene text must not be returned")' if name == method else '')
                     + '}' for name in ('mount', 'renderAt', 'dispose'))
    assert preview(scene(module)) == {'error': code}
