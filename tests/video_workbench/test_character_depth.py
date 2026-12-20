"""Three-quarter actor occlusion and contact on a real, transparent Canvas."""
import math
from pathlib import Path

import pytest

from video_workbench import character_rig as rig
from test_character_art import artwork


@pytest.fixture(scope='module')
def page():
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).exists():
            pytest.skip('Chromium not installed')
        browser = driver.chromium.launch(headless=True)
        try:
            yield browser.new_page(offline=True)
        finally:
            browser.close()


@pytest.fixture(params=['pixel', 'classic'])
def actor(request):
    # An isolated chest badge measures actual overdraw even on a solid-colour top.
    if request.param == 'pixel':
        design = artwork()
        design['art']['colors']['a'] = '#FF00FF'
        design['art']['body'][-1] = ['a', 10, 8, 4, 4]
    else:
        design = rig.example_design()
        design['details'] = [dict(part='chest', color='#FF00FF',
                                  points=[[42,33],[58,33],[58,50],[42,50]])]
    return design


_CANVAS = """async ([source, poses]) => {
  const url = URL.createObjectURL(new Blob([source], {type:'text/javascript'}));
  const {drawCharacter} = await import(url);
  URL.revokeObjectURL(url);
  const ctx = new OffscreenCanvas(640,360).getContext('2d', {willReadFrequently:true});
  const badge = () => {
    const pixels=ctx.getImageData(230,70,180,200).data;
    let count=0;
    for(let i=0;i<pixels.length;i+=4)
      if(pixels[i]===255 && pixels[i+1]===0 && pixels[i+2]===255) count++;
    return count;
  };
  const visible = ([x,y]) => ctx.getImageData(Math.round(x)-2,Math.round(y)-2,4,4)
    .data.some((value,i)=> i%4===3 && value>128);
  const connected = ({root,joint,tip}) => [root,tip].every(([x,y]) => {
    const n=Math.ceil(Math.hypot(x-joint[0],y-joint[1]));
    for(let k=0;k<n;k++){
      if(!visible([x+(joint[0]-x)*k/n, y+(joint[1]-y)*k/n])) return false;
    }
    return visible(joint);
  });
  return poses.map(pose=>{
    ctx.clearRect(0,0,640,360);
    const {arms}=drawCharacter(ctx,pose);
    const single=badge(), joined=arms.every(connected);
    ctx.clearRect(0,0,640,360);
    drawCharacter(ctx,{...pose,part:'body'});
    const body=badge();
    drawCharacter(ctx,{...pose,part:'arms'});
    const split=badge(), splitJoined=arms.every(connected);
    ctx.clearRect(0,0,640,360);
    drawCharacter(ctx,{...pose,part:'arms'});
    const wrists=arms.map(arm=>visible(arm.tip));
    ctx.clearRect(0,0,640,360);
    drawCharacter(ctx,{...pose,part:'grip'});
    return {arms,single,body,split,joined,splitJoined,wrists,grip:visible(arms[1].tip)};
  });
}"""


def _world(point, facing):
    x, y = point
    return [320+2*facing*x, 332+2*y]


def _poses(p):
    near, far = rig._preflight_pose(p, [0, 0, 0, 0])[::2]
    length = p['upperArm']+p['forearm']
    # In local space the leading wrist travels out from the hip toward a high prop.
    for step in range(17):
        angle = .2+step*1.35/16
        x, y = far[0]
        target = x+.84*length*math.sin(angle), y+.84*length*math.cos(angle)
        arm = rig._ik(far[0], target, p['upperArm'], p['forearm'], -1)
        for side in (1, -1):
            yield dict(x=320, y=332, facing=side, scale=2, hands=[None, _world(target, side)]), (near, arm)
    for action, name in enumerate(('stand', 'run', 'press', 'reach', 'lift')):
        for t in (0, .5, 1):
            expected = rig._preflight_pose(p, [action, t, 0, int(name == 'run')])[::2]
            for side in (1, -1):
                yield dict(x=320, y=332, facing=side, scale=2, action=name, progress=t), expected


@pytest.mark.parametrize('broad', [False, True])
def test_shirt_and_wrist_visibility_across_mirrored_reach(page, actor, broad):
    p = actor['proportions']
    if broad:
        p.update(shoulders=36, sleeve=13, torso=38, upperArm=21, forearm=18)
    poses, predictions = zip(*_poses(p))
    results = page.evaluate(_CANVAS, [rig.compile_module(actor), poses])
    for pose, result, expected in zip(poses, results, predictions, strict=True):
        assert result['joined'] and result['splitJoined'], pose
        # A running swing across the chest can legitimately hide the badge.
        if pose.get('action') != 'run':
            assert result['body'] > 0 and min(result['single'], result['split']) >= .8*result['body'], pose
        assert result['grip']
        if 'hands' in pose or pose['action'] in ('reach', 'lift'):
            assert all(result['wrists']), pose
        for arm, limb in zip(result['arms'], expected, strict=True):
            for key, point in zip(('root', 'joint', 'tip'), limb[:3]):
                assert arm[key] == pytest.approx(_world(point, pose['facing']), abs=1e-6)
            assert arm['miss'] == pytest.approx(0, abs=1e-6)
            for anchor, bone in (('root', 'upperArm'), ('tip', 'forearm')):
                projected = math.dist(arm[anchor], arm['joint'])
                assert projected == pytest.approx(2*p[bone])
        if 'hands' in pose:
            assert result['arms'][1]['tip'] == pytest.approx(pose['hands'][1])


def test_far_shoulder_stays_behind_shirt_when_hand_crosses_waist(page, actor):
    # Move the badge to the far shoulder seam. Only the forearm should come forward.
    if 'art' in actor:
        actor['art']['body'][-1] = ['a', 17, 6, 4, 4]
    else:
        actor['details'][0]['points'] = [[71, 25], [87, 25], [87, 42], [71, 42]]
    p = actor['proportions']
    x, y = rig._preflight_pose(p, [0, 0, 0, 0])[2][0]
    length = p['upperArm']+p['forearm']
    target = x-.58*length, y+.69*length
    poses = [dict(x=320, y=332, facing=s, scale=2, hands=[None, _world(target, s)]) for s in (1, -1)]
    for result in page.evaluate(_CANVAS, [rig.compile_module(actor), poses]):
        assert result['body'] > 0 and min(result['single'], result['split']) > .5*result['body']
        assert result['wrists'][1] and result['joined'] and result['splitJoined']


def test_depth_order_changes_which_wrist_overlaps_desk_without_moving_grip(page, actor):
    p = actor['proportions']
    for side in (1, -1):
        tip = rig._preflight_pose(p, [3, 1, 0, 0])[2][2]
        target = _world(tip, side)
        pose = dict(x=320, y=332, facing=side, scale=2, hands=[None, target], lean=1, drop=.7)
        poses = [dict(pose, farArm=order) for order in ('behind', 'across')]
        behind, across = page.evaluate(_CANVAS, [rig.compile_module(actor), poses])
        assert behind['wrists'] == [True, False]
        assert across['wrists'] == [True, True]
        for draw in (behind, across):
            assert draw['arms'][1]['tip'] == pytest.approx(target)
            assert draw['joined'] and draw['splitJoined']


def test_lowered_far_elbow_emerges_from_behind_the_torso(page, actor):
    # A story beat holds the down hinge while the lowered arm comes forward.
    # Repainting the hidden forearm in full would leave a detached sleeve on the chest.
    p = actor['proportions']
    shoulder = rig._preflight_pose(p, [0, 0, 0, 0])[2][0]
    length = p['upperArm'] + p['forearm']
    for side in (1, -1):
        poses = []
        for dx in (-.14, .38):
            target = _world((shoulder[0]+dx*length, shoulder[1]+.8*length), side)
            poses.append(dict(x=320, y=332, facing=side, scale=2, farElbow='down',
                              hands=[None, target]))
        poses.extend([dict(poses[0], farArm='across'),
                      dict(poses[0], contact=True, prop=poses[0]['hands'][1])])
        hidden, emerging, across, contact = page.evaluate(_CANVAS, [rig.compile_module(actor), poses])
        for result in (hidden, emerging):
            assert result['joined'] and result['splitJoined']
            assert result['single'] == result['split'] == result['body'] > 0
        assert hidden['wrists'] == [True, False]
        assert emerging['wrists'] == [True, True]
        for result in (across, contact):
            assert result['wrists'] == [True, True]
            assert result['arms'] == hidden['arms']
