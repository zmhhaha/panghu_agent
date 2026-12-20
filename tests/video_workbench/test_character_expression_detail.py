"""Expression art is authored separately from performance, posture and gaze."""
from copy import deepcopy
import json
import shutil
import subprocess

import pytest

from agent_service.contracts import ServiceError
from test_character_acting import take
from test_character_art import artwork
from video_workbench import character_rig as rig


def detailed():
    value = artwork()
    value['art'].update(
        expressions={'wow': [-2, 0, -1, 2, -2, 0], 'happy': [0, 1, 0, 0, 2, 2]},
        faceColors=['w', 'a', 'b'])
    return value


@pytest.mark.parametrize('change', [
    {'faceColors': 'wab'}, {'faceColors': ['w', 'a']}, {'faceColors': ['w', 'a', 'z']},
    {'faceColors': ['i', 'i', 'i']}, {'faceColors': [[], 'a', 'b']},
    {'expressions': None}, {'expressions': {}}, {'expressions': {'__proto__': [0]*6}},
    {'expressions': {'happy': [0]*7}}, {'expressions': {'focus': [True, 0, 0, 0, 0, 0]}},
    {'expressions': {'wow': [0, 1, 0, 3, 0, 0]}},
    {'expressions': {'pant': [0, 1, 0, -2, -4, 0]}},
    {'expressions': {'worried': [0, 1, 0, -2, -3, 'paint()']}},
])
def test_reject_invalid_face_programs_before_compiling(change):
    design = detailed()
    design['art'].update(change)
    with pytest.raises(ServiceError, match='character_art_invalid') as err:
        rig.compile_module(design)
    assert err.value.status == 422


def test_authored_details_are_frozen_and_bounded_in_the_rehearsal():
    design = detailed()
    frozen = rig.validate_design(design)
    design['art']['expressions']['happy'][0] = 2
    assert frozen == detailed()
    assert frozen == rig.validate_design(frozen)
    assert rig.rig_interface(design)['appearance']['design_sha256'] != (
        rig.rig_interface(frozen)['appearance']['design_sha256'])
    assert rig.rig_interface(artwork())['anchors'] == rig.rig_interface(frozen)['anchors']
    assert len(rig.rehearsal_code(dict(frozen, acting=take())).encode()) <= 24576


def paint(design, poses):
    if not shutil.which('node'):
        pytest.skip('Node required to exercise compiled renderer')
    # The solid head in the synthetic fixture is the last large skin block.
    code = rig.compile_module(design) + """
    const poses=""" + json.dumps(poses) + """;
    const out=poses.map(pose=>{
      const ops=[];
      const ctx={save(){},restore(){},translate(){},scale(){},
        fillRect(...args){ops.push([this.fillStyle,...args])}};
      const geometry=drawCharacter(ctx,pose);
      const start=ops.findIndex(([color,x,y,w,h])=>color===design.art.colors.s&&w===54&&h===52);
      if(start<0)throw Error('test head not painted');
      return {geometry,face:ops.slice(start)};
    });
    console.log(JSON.stringify(out));
    """
    return json.loads(subprocess.check_output(
        ['node', '--input-type=module'], input=code.encode(), timeout=10))


def test_authored_eye_and_mouth_shapes_respect_blinks_gaze_and_speech():
    design = detailed()
    roles = design['art']['colors']
    poses = [dict(expression='wow', **kw) for kw in (
        {}, {'blink': 1}, {'talk': 0}, {'look': -1}, {'look': 1})]
    opened, blinked, closed, left, right = paint(design, poses)

    def blocks(sample, key):
        return [op[1:] for op in sample['face'] if op[0] == roles[key]]

    assert len(blocks(opened, 'w')) == len(blocks(opened, 'a')) == 2
    assert blocks(opened, 'b') and not blocks(closed, 'b')
    assert not blocks(blinked, 'w') and not blocks(blinked, 'a')
    assert blocks(left, 'a')[0][0] < blocks(right, 'a')[0][0]
    assert opened['geometry'] == blinked['geometry'] == closed['geometry']
    # Look and blink are animated independently of the authored brow pose.
    assert blocks(opened, 'i')[:2] == blocks(blinked, 'i')[:2]


def test_customization_only_affects_chosen_emotions_and_preserves_posture():
    design = detailed()
    del design['art']['faceColors']
    poses = [{'expression': e} for e in ('neutral', 'happy', 'wow', 'focus', 'worried', 'pant')]
    basic = paint(artwork(), poses)
    variants = paint(design, poses)
    for pose, old, new in zip(poses, basic, variants):
        assert old['geometry'] == new['geometry']
        assert (old['face'] != new['face']) == (pose['expression'] in design['art']['expressions'])
    asymmetrical = deepcopy(design)
    asymmetrical['art']['expressions']['happy'][0] = -2
    changed, = paint(asymmetrical, [poses[1]])
    assert changed != variants[1]


def test_facial_track_drives_the_same_authored_shapes_as_direct_poses():
    design = dict(detailed(), acting=take())
    frame, mood, look, down, blink, x, y, brow, mouth = design['acting']['keys'][8]
    sampled, requested = paint(design, [
        dict(actingFrame=frame),
        dict(expression=mood, look=look, down=down, blink=blink,
             headX=x, headY=y, brow=brow, mouth=mouth),
    ])
    assert sampled == requested
