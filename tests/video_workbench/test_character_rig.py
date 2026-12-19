"""Empty-project actor contract, measured motion, and real visual evidence."""
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
import subprocess

import pytest

from agent_service.contracts import ServiceError
from video_workbench import character_rig as rig, character_rehearsal as rehearsal


@pytest.mark.parametrize('mutation', [
    lambda d: d.update(script='import("x")'),
    lambda d: d['proportions'].update(headWidth=True),
    lambda d: d['proportions'].update(torso=math.nan),
    lambda d: d['proportions'].update(shin=90),
    lambda d: d['palette'].update(ink='canvas()'),
    lambda d: d['palette'].update(ink=d['palette']['skin'].lower()),
    lambda d: d['features'].update(hair='something / else'),
    lambda d: d['details'][0].update(part='__proto__'),
    lambda d: d['details'][0].update(points=[[0, 0]]*3),
    lambda d: d['details'][0].update(color='url()'),
    lambda d: d.update(details=d['details']*13),
])
def test_no_code_and_bounded_parameters(mutation):
    d = rig.example_design()
    mutation(d)
    with pytest.raises(ServiceError, match='character_design_invalid'):
        rig.compile_module(d)


def test_deterministic_and_extensible():
    a = rig.example_design()
    assert rig.compile_module(a) == rig.compile_module(dict(reversed(list(a.items()))))
    b = rig.validate_design(a)
    b['features'].update(face='oval', hair='bald', outfit='vest', accessory='glasses')
    b['proportions'].update(shoulders=36, torso=41, headWidth=32, headHeight=37)
    b['details'] = [dict(color='#af324c', part='back',
                         points=[[i*10, i*10%50] for i in range(10)])]*12
    assert len(rig.rehearsal_code(b).encode()) <= 24576
    assert rig.rig_interface(a) != rig.rig_interface(b)
    assert rig.compile_module(a) != rig.compile_module(b)
    assert rig.geometry_report(b)['module_sha256'] == sha256(rig.compile_module(b).encode()).hexdigest()
    for side in [0, 2, True, '1']:
        with pytest.raises(ServiceError):
            rig.rehearsal_code(a, side)


def test_proportion_extremes_can_move_without_stretching():
    from itertools import product
    d = rig.example_design()
    keys = ('upperArm', 'forearm', 'thigh', 'shin', 'torso', 'shoulders')
    for choices in product((0, 1), repeat=len(keys)):
        d['proportions'].update({k: rig._SIZE[k][n] for k, n in zip(keys, choices)})
        report = rig.geometry_report(d)
        assert report['passed']
        assert report['trials'][0]['approach'] < report['trials'][1]['approach']


@pytest.mark.skipif(not shutil.which('node'), reason='Node required to execute emitted ESM')
def test_actual_limb_positions_match_geometry_report_on_every_frame():
    d = rig.example_design()
    d['proportions'].update(upperArm=15, forearm=22, thigh=25, shin=18)
    p = d['proportions']
    marks = [mark for side in [1, -1] for mark in rig._walkthrough(p, side)]
    js = rig.compile_module(d) + """
const ctx=new Proxy({}, {get:(o,k)=>o[k]??(()=>{})});
const marks=""" + json.dumps(marks) + """;
const frames=marks.map(([a,progress,x,stride])=>{
  const {arms,legs}=drawCharacter(ctx,{action:['stand','run','press','reach','lift'][a],
      x,progress,stride});
  return [arms[0],legs[0],arms[1],legs[1]];
});
const custom=drawCharacter(ctx,{x:600,y:300,scale:2,facing:-1,hands:[null,[-300,0]]});
console.log(JSON.stringify({frames,custom,count:characterDrawCount()}));
"""
    result = json.loads(subprocess.check_output(
        ['node', '--input-type=module'], input=js.encode(), timeout=12))
    assert result['count'] == 0  # a fake drawing object must not qualify as proof
    assert len(result['frames']) == len(marks) == 192
    for frame, mark in zip(result['frames'], marks):
        for actual, expected in zip(frame, rig._preflight_pose(p, mark)):
            for name, value in zip(('root', 'joint', 'tip', 'miss'), expected):
                assert actual[name] == pytest.approx(value, abs=1e-7)
    for start in (0, 96):
        grip = result['frames'][start+69][2]['tip']
        assert grip == result['frames'][start+72][2]['tip']
        assert result['frames'][start+85][2]['tip'][1] < grip[1]
    arm = result['custom']['arms'][1]
    assert arm['miss'] > 500
    assert math.dist(arm['root'], arm['joint']) == pytest.approx(2*p['upperArm'])
    assert math.dist(arm['joint'], arm['tip']) == pytest.approx(2*p['forearm'])


def test_remote_only_in_cluster(monkeypatch):
    monkeypatch.setenv('KUBERNETES_SERVICE_HOST', 'example')
    monkeypatch.delenv('VIDEO_LAYER_RUNTIME_URL', raising=False)
    d = rig.example_design()
    with pytest.raises(ServiceError, match='layer_renderer_unavailable'):
        rehearsal.render_rehearsal(d)
    monkeypatch.setenv('VIDEO_LAYER_RUNTIME_URL', 'http://layer')
    calls = []

    def remote(url, recipe, count):
        calls.append((url, recipe, count))
        for _ in range(count):
            yield rehearsal._PNG + bytes.fromhex('0000028000000168')

    monkeypatch.setattr(rehearsal, 'remote_frames', remote)
    monkeypatch.setattr(rehearsal, '_encode', lambda movie, sheet: (len(movie), len(sheet)))
    movie, sheet = rehearsal.render_rehearsal(d)
    assert (movie, sheet) == (192*24, 12*24)
    assert [url for url, _, _ in calls] == ['http://layer']*2
    assert [c[1]['code'] for c in calls] == [rig.rehearsal_code(d, s) for s in (1, -1)]
    monkeypatch.setattr(rehearsal, 'remote_frames', lambda *a: iter([b'broken']))
    with pytest.raises(ServiceError, match='png_invalid'):
        rehearsal.render_rehearsal(d)
    monkeypatch.setattr(rehearsal, 'remote_frames', lambda *a: iter([]))
    with pytest.raises(ServiceError, match='frame_missing'):
        rehearsal.render_rehearsal(d)


def test_reject_missing_opaque_frames(monkeypatch):
    monkeypatch.setattr(rehearsal, '_media', lambda *a: b'\x00'+b'\xff'*191)
    with pytest.raises(ServiceError, match='frame_missing'):
        rehearsal._encode(b'', b'')


def test_media_timeout_is_recoverable(monkeypatch):
    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs['timeout'])

    monkeypatch.setattr(subprocess, 'run', hang)
    with pytest.raises(ServiceError, match='character_rehearsal_timeout'):
        rehearsal._encode(b'', b'')


def test_actual_browser_and_ffmpeg_rehearsal(monkeypatch):
    playwright = pytest.importorskip('playwright.sync_api')
    if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
        pytest.skip('FFmpeg required')
    with playwright.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip('Chromium not installed')
    monkeypatch.delenv('VIDEO_LAYER_RUNTIME_URL', raising=False)
    monkeypatch.delenv('KUBERNETES_SERVICE_HOST', raising=False)
    sheet, movie = rehearsal.render_rehearsal(rig.example_design())
    assert sheet.startswith(rehearsal._PNG) and len(sheet) > 10000
    assert movie[4:8] == b'ftyp' and len(movie) > 10000


def test_browser_counts_visible_draws_and_grasp_reaches_the_prop():
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip('Chromium not installed')
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(offline=True)
            module = rig.compile_module(rig.example_design())
            counts = page.evaluate("""async source => {
                const url = URL.createObjectURL(new Blob([source], {type:'text/javascript'}))
                const {drawCharacter,characterDrawCount} = await import(url)
                const canvas = document.createElement('canvas')
                canvas.width=320; canvas.height=180
                const ctx=canvas.getContext('2d'), pose={x:140,y:166,action:'reach',progress:1}
                const first = drawCharacter(ctx,pose).arms[1].tip
                ctx.globalAlpha=0
                drawCharacter(ctx,pose)
                ctx.globalAlpha=1
                ctx.translate(500,0)
                drawCharacter(ctx,pose)
                ctx.resetTransform()
                ctx.scale(0,0)
                drawCharacter(ctx,pose)
                const alt = new OffscreenCanvas(320,180).getContext('2d')
                const mirrored=drawCharacter(alt,{...pose,facing:-1}).arms[1].tip
                return [characterDrawCount(), first, mirrored]
            }""", module)
        finally:
            browser.close()
    n, first, mirror = counts
    assert n == 2
    assert first == pytest.approx([140+.36*36+.44*28+.9*37, 166-.987*44-4-36+8.8+.14*37])
    assert mirror == pytest.approx([280-first[0], first[1]])
