"""Story-driven rehearsal on synthetic artwork. No paid model calls."""
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess

from PIL import Image
import pytest

from agent_service.contracts import ServiceError
from video_workbench import character_pixel_media as media, character_rig as rig, character_story as story
from video_workbench import character_studio as studio
from video_workbench.art_library import validate_package
from video_workbench.character_studies import package
from test_character_acting import take
from test_character_art import artwork
from test_character_studio import Model, PASS


def beat():
    poses = [[0, 100, 0, 0, -10, 85, 30, 80], [30, 150, 10, 0, -14, 83, 45, 65],
             [50, 150, 70, 55, 0, 80, 75, 15], [74, 150, 20, 0, 15, 80, 78, -30],
             [95, 150, 10, 0, 15, 80, 75, -34]]
    prop = dict(path=[[50, 192, 110], [74, 190, 90], [85, 190, 90]],
                pixels=[['#22AA66', -3, -12, 7, 26], ['#124455', -1, -10, 2, 21]])
    return dict(take(), motion=dict(poses=poses, prop=prop))


@pytest.mark.parametrize('mutate', [
    lambda m: m.update(code='draw()'),
    lambda m: m.update(poses=m['poses'][:3]),
    lambda m: m['poses'][1].__setitem__(0, 0),
    lambda m: m['poses'][1].__setitem__(2, True),
    lambda m: m['poses'][1].__setitem__(3, 101),
    lambda m: m['prop'].update(path=[[10,1,1],[12,1,1]]),
    lambda m: m['prop'].update(pixels=[['color()', -1,-1,10,10]]),
    lambda m: m['prop'].update(pixels=[['#000000', 5,1,10,10]]),
    lambda m: m['prop'].update(path=[[50,192,110],[50,192,110]]),
    lambda m: m['prop'].update(pixels=[['#222222', 0,0,2,2]]*19),
])
def test_untrusted_motion_never_reaches_canvas(mutate):
    design = dict(artwork(), acting=beat())
    mutate(design['acting']['motion'])
    with pytest.raises(ServiceError, match='character_motion_invalid'):
        rig.compile_module(design)


def test_moving_prop_requires_body_adaptation_and_uses_real_contact_samples():
    d = dict(artwork(), acting=beat())
    geometry = rig.geometry_report(d)
    assert geometry['passed'] and geometry['contact_frames'] == [50, 85]
    assert geometry['max_contact_miss'] == 0
    assert {0, 47, 50, 85, 88, 95} <= set(studio.sample_frames(d))
    assert len(studio.sample_frames(d)) == 12
    motion = d['acting']['motion']
    for mark in motion['prop']['path']:
        mark[1] += 32
    failure = rig.geometry_report(d)
    assert not failure['passed'] and failure['max_contact_miss'] > 20
    assert failure['worst_target']['limb'] == 'right_arm'
    for pose in motion['poses'][1:]:
        pose[1] += 32
    assert rig.geometry_report(d)['passed']
    motion['prop'] = None
    assert rig.geometry_report(d)['contact_frames'] is None
    assert all(len(row)==11 for row in story.track(d))


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for module test')
def test_compiled_actor_matches_preflight_in_all_frames():
    design = dict(artwork(), acting=beat())
    script = rig.compile_module(design) + """
const ctx = {save(){},restore(){},translate(){},scale(){},fillRect(){}};
const frames = Array.from({length:96},(_,f)=>{
  const pose=storyPose(f);
  const {arms,legs}=drawCharacter(ctx,pose);
  drawStoryProp(ctx,f);
  if(pose.contact)drawCharacter(ctx,{...pose,part:'grip'});
  return {pose,limbs:[arms[0],legs[0],arms[1],legs[1]]};
});
console.log(JSON.stringify(frames));
"""
    frames = json.loads(subprocess.check_output(
        ['node', '--input-type=module'], input=script.encode(), timeout=12))
    assert len(frames) == 96
    for i, row in enumerate(story.track(design)):
        frame = frames[i]
        assert frame['pose']['contact'] == (50 <= i <= 85)
        if 50 <= i <= 85:
            assert frame['limbs'][2]['tip'] == pytest.approx(frame['pose']['prop'])
        for limb, expected in zip(frame['limbs'], story.skeleton(design['proportions'], row), strict=True):
            for name, value in zip(('root','joint','tip','miss'), expected):
                assert limb[name] == pytest.approx(value, abs=1e-7)


def test_missed_contact_triggers_repair_even_if_visual_review_passes(monkeypatch):
    monkeypatch.setattr(studio, 'art_sheet', lambda d: b'art')
    painted = studio.design_artwork('student', 0, client=Model(artwork(), PASS))
    monkeypatch.setattr(studio, 'render_rehearsal', lambda d: (b'rehearsal', b'film'))
    missed = beat()
    missed['motion']['prop']['path'][0][1] += 32
    client = Model(missed, PASS, beat(), PASS)
    role = studio.perform_artwork('student', 0, base=painted, story_action='拿起铅笔', client=client)
    assert role['revisions'] == 1 and role['geometry']['passed']
    assert all(task['story_action']=='拿起铅笔' and img for _, task, img in client.prompts)
    assert client.prompts[2][1]['geometry']['max_contact_miss'] > 20
    assert 'wand' not in client.prompts[1][0] and 50 in client.prompts[1][1]['frames']
    assert role['design'] == dict(painted['design'], acting=beat())
    role.update(artwork_candidate_id=painted['id'], artwork_sha256=painted['design_sha256'])
    manifest, files = package('test',role)
    validate_package(manifest, files)
    guide = manifest['modules'][0]['interface']['guide']
    assert 'storyPose' in guide and 'press 31-44' not in guide
    assert files['character.mjs'] == rig.compile_module(role['design']).encode()
    with pytest.raises(ServiceError, match='character_acting_invalid_motion'):
        studio.perform_artwork('student', 0, base=role, feedback='看向铅笔', client=Model(take(),take()))


def test_story_sheet_keeps_head_torso_and_extended_arms_in_same_frame():
    design = dict(artwork(), acting=beat())
    p = design['proportions']
    p.update(upperArm=21, forearm=21, headHeight=62)
    motion = design['acting']['motion']
    motion.update(prop=None, poses=[[f,x,lean,0,-95,0,95,0] for f,x,lean in
                                    [(0,60,0),(30,140,100),(60,180,0),(95,250,100)]])
    rows = story.track(design)
    samples, expected = {}, []
    for frame in media.sample_frames(design):
        row = rows[frame]
        near, leg, far, _ = story.skeleton(p, row)
        image = Image.new('RGB',(640,360),'white')
        points = [(row[0],leg[0][1]), (row[0],leg[0][1]-p['torso']-p['headHeight']),
                  near[1], near[2], far[1], far[2]]
        colors = {(frame,20+i,150) for i in range(len(points))}
        for (x,y), color in zip(points, sorted(colors)):
            x,y = round(x*2),round(y*2)
            image.paste(color,(x-3,y-3,x+3,y+3))
        buf = BytesIO()
        image.save(buf,'PNG')
        samples[frame] = buf.getvalue()
        expected.append(colors)

    sheet = Image.open(BytesIO(media.acting_sheet(design,samples)))
    assert sheet.size == (3*664,4*292) and max(sheet.size) <= 2000
    for n, colors in enumerate(expected):
        x,y = n%3*664,n//3*292
        for view in (sheet.crop((x,y+42,x+368,y+249)), sheet.crop((x+372,y+2,x+660,y+290))):
            pixels = {c for _,c in view.getcolors()}
            assert colors <= pixels
            assert (0,0,0) not in pixels  # No padding from cropping beyond the stage.


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='FFmpeg required')
def test_story_frames_render_with_dynamic_sheet_and_prop(monkeypatch):
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).exists():
            pytest.skip('Chromium required')
    monkeypatch.delenv('VIDEO_LAYER_RUNTIME_URL', raising=False)
    monkeypatch.delenv('KUBERNETES_SERVICE_HOST', raising=False)
    design = dict(artwork(), acting=beat())
    sheet, movie = studio.render_rehearsal(design)
    frame = Image.open(BytesIO(sheet)).convert('RGB')
    assert max(frame.size) <= 2000 and b'ftyp' in movie[:32]
    assert (34,170,102) in {color for _, color in frame.crop((0,42,368,249)).getcolors()}
    n = media.sample_frames(design).index(50)
    x,y = n%3*664,n//3*292
    detail = frame.crop((x+372,y+2,x+660,y+290))
    assert {(34,170,102), (113,55,49)} <= {color for _,color in detail.getcolors()}  # Prop and hair.
