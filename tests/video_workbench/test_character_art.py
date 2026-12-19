"""Synthetic designs for the authored pixel painter and its shared skeleton."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from agent_service.contracts import ServiceError
from video_workbench import character_rig as rig
from video_workbench.character_art import validate_artwork


def artwork():
    return dict(
        proportions=dict(headWidth=54, headHeight=52, shoulders=29, torso=30,
                         upperArm=16, forearm=17, thigh=20, shin=18, sleeve=12, legWidth=11),
        art=dict(colors=dict(i='#211E39', s='#D59261', t='#246183', p='#475073', e='#563E28',
                             a='#FAAC24', b='#DA3A87', h='#713731', w='#FFF8ED'),
                 head=[['s', 0, 0, 32, 32], ['h', 0, 0, 32, 11, 2, -2, 5, 3]],
                 body=[['t', 0, 0, 24, 24], ['a', 8, 8, 6, 6]],
                 back=[['b', 0, 0, 16, 20]], shoe=[['w', 0, 0, 12, 8]],
                 hand=[['s', 0, 0, 8, 8]], eyes=[11, 23, 19, 7, 6],
                 mouth=[18, 27, 7], style=[1, 4, 2]))


@pytest.mark.parametrize('change', [
    lambda d: d.update(code='paint()'),
    lambda d: d['proportions'].update(legWidth=True),
    lambda d: d['proportions'].update(headWidth=63),
    lambda d: d['proportions'].update(torso=22),
    lambda d: d['art'].update(texture='url(data:)'),
    lambda d: d['art']['colors'].update(b='url(file:)'),
    lambda d: d['art']['colors'].update(e='#d59261'),
    lambda d: d['art'].update(eyes=[12, 18, 19, 7, 6]),
    lambda d: d['art'].update(mouth=[17, 30, 7]),
    lambda d: d['art'].update(style=[0, 3, 2]),
    lambda d: d['art'].update(head=[['s', 0, 0, 4, 4]] * 80),
    lambda d: d['art'].update(back=[['b', -5, 0, 20, 20]]),
    lambda d: d['art'].update(shoe=[['w', 0, 0, 17, 8]]),
    lambda d: d['art'].update(hand=[['s', 0, 0, 8, 8, 0, 0, -1, 1]]),
    lambda d: d['art'].update(hand=[['s', 0, 0, 8, 8, 1]]),
    lambda d: d['art'].update(hand=[['s', 0, 0, 8, 8.0]]),
    lambda d: d['art'].update(body=[['q', 0, 0, 24, 24]]),
    lambda d: d['art'].update(body=[['t', 0, 0, 24, 24], ['a'] + [0, 0, 1, 1] * 119]),
])
def test_reject_invalid_art_before_compiling(change):
    value = artwork()
    change(value)
    with pytest.raises(ServiceError, match='character_art_invalid') as error:
        rig.compile_module(value)
    assert error.value.status == 422


def test_art_geometry_and_interface_identify_the_compiled_module():
    d = artwork()
    d['art']['head'][1][1:5] = [-4, -4, 40, 12]
    assert validate_artwork(d) == d
    module = rig.compile_module(d)
    report = rig.geometry_report(d)
    assert report['passed']
    assert report['module_sha256'] == sha256(module.encode()).hexdigest()
    assert rig.rig_interface(d)['appearance']['art'] == d['art']
    assert set(rig.rig_interface(d)['expressions']) == {'neutral', 'happy', 'focus', 'worried', 'wow', 'pant'}
    d['art']['back'][0][0] = 'a'
    assert rig.geometry_report(d)['module_sha256'] != report['module_sha256']


def test_actual_static_art_sheet_has_back_accessory_silhouette_and_six_faces(monkeypatch):
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).exists():
            pytest.skip('Chromium required')
    from PIL import Image
    from PIL.ImageColor import getrgb
    from video_workbench.character_pixel_media import art_sheet
    monkeypatch.delenv('VIDEO_LAYER_RUNTIME_URL', raising=False)
    monkeypatch.delenv('KUBERNETES_SERVICE_HOST', raising=False)
    d = artwork()
    im = Image.open(BytesIO(art_sheet(d))).convert('RGB')
    assert im.size == (1228, 476)
    palette = d['art']['colors']
    def colors(box):
        return {rgb for _, rgb in im.crop(box).getcolors(maxcolors=im.width * im.height)}

    assert getrgb(palette['b']) in colors((0, 0, 320, 432))
    # Fractional scaling gives boundary pixels intermediate shades of ink.
    silhouette = colors((323, 234, 469, 432))
    assert getrgb(palette['i']) in silhouette
    assert not any(getrgb(palette[c]) in silhouette for c in 'stpab')
    # Crop inside the face so the alternating background cannot count as an expression.
    faces = set()
    for n in range(6):
        x, y = 480 + n % 3 * 250, n // 3 * 240
        faces.add(im.crop((x + 65, y + 88, x + 200, y + 200)).tobytes())
    assert len(faces) == 6


def test_shoulder_cannot_cover_face_in_split_desk_pass():
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).exists():
            pytest.skip('Chromium required')
        browser = driver.chromium.launch()
        page = browser.new_page()
        script = rig.compile_module(artwork()).replace('export function ', 'function ')
        # The same frame must have the same face with and without an interleaved desk layer.
        result = page.evaluate('''() => {
        ''' + script + '''
          const c = document.createElement('canvas');
          c.width=320;c.height=180;
          const ctx=c.getContext('2d');
          const pose={x:140,y:166,action:'press',progress:1,headY:3};
          drawCharacter(ctx,pose);
          const once=c.toDataURL();
          ctx.clearRect(0,0,c.width,c.height);
          drawCharacter(ctx,{...pose,part:'body'});
          drawCharacter(ctx,{...pose,part:'arms'});
          return c.toDataURL()===once;
        }''')
        browser.close()
    assert result


@pytest.mark.skipif(not shutil.which('node'), reason='Node required to execute the emitted module')
def test_compiled_acting_preserves_the_preflight_joints_for_both_approaches():
    from test_character_acting import take
    from video_workbench.character_acting import sample_acting

    d = dict(artwork(), acting=take())
    p = d['proportions']
    marks = [mark for side in (1, -1) for mark in rig._walkthrough(p, side)]
    js = rig.compile_module(d) + """
const ctx = {save(){},restore(){},translate(){},scale(){},fillRect(){}};
const marks = """ + json.dumps(marks) + """;
const result = marks.map(([a,progress,x,stride],index)=>{
  const pose = {action:['stand','run','press','reach','lift'][a],progress,x,stride};
  const {arms,legs,head}=drawCharacter(ctx,{...pose,actingFrame:index%96});
  const origin = drawCharacter(ctx,pose).head;
  return {limbs:[arms[0],legs[0],arms[1],legs[1]],delta:head.map((v,i)=>v-origin[i])};
});
console.log(JSON.stringify(result));
"""
    frames = json.loads(subprocess.check_output(
        ['node', '--input-type=module'], input=js.encode(), timeout=12))
    assert len(frames) == len(marks) == 192
    for index, (sample, mark) in enumerate(zip(frames, marks)):
        offset = sample_acting(d['acting'], index % 96)
        assert sample['delta'] == pytest.approx([offset['headX'], offset['headY']], abs=5.1e-5)
        for limb, expected in zip(sample['limbs'], rig._preflight_pose(p, mark), strict=True):
            for name, value in zip(('root', 'joint', 'tip', 'miss'), expected):
                assert limb[name] == pytest.approx(value, abs=1e-7)
