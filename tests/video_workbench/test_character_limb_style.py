"""A character may change sleeve construction without touching its skeleton."""
from hashlib import sha256
import json
import shutil
import subprocess

import pytest

from video_workbench import character_rig as rig, character_story as story
from test_character_art import artwork
from test_character_depth import _CANVAS, _poses, page
from test_character_story import beat


def blocks():
    design = artwork()
    art = design['art']
    art['colors'].update(m='#9B4FEC', n='#BEDC41', o='#9B4600',
                         q='#365678', r='#79BCDF', u='#162543')
    art['limbStyle'] = dict(mode='block', sleeve=list('mno'), pants=list('qru'))
    return design


def test_old_soft_painter_stays_byte_compatible():
    source = rig.compile_module(artwork())
    assert sha256(source.encode()).hexdigest() == '8c9f81b45b9d6c2a891db974f9da2ba831536deca300eaad45852878b3a2da1e'
    assert 'blockSleeve' not in source
    assert 'function dab(' not in rig.compile_module(blocks())


def test_art_directed_faces_and_opaque_rows_at_fractional_zoom(page):
    design = blocks()
    counts = page.evaluate("""async src=>{
      const url=URL.createObjectURL(new Blob([src],{type:'text/javascript'}));
      const {drawCharacter}=await import(url);
      URL.revokeObjectURL(url);
      const ctx=new OffscreenCanvas(500,400).getContext('2d');
      drawCharacter(ctx,{x:240,y:371,scale:2.42});
      const data=ctx.getImageData(0,0,500,400).data, colors={};
      for(let i=0;i<data.length;i+=4)if(data[i+3]===255){
        const key=(data[i]<<16)+(data[i+1]<<8)+data[i+2];
        colors[key]=(colors[key]||0)+1;
      }
      return colors;
    }""",rig.compile_module(design))
    for key in 'mnoqru':
        color = design['art']['colors'][key]
        assert counts[str(int(color[1:], 16))] > 8, key


def test_joint_centres_match_soft_painter_through_occlusion_and_mirroring(page):
    design = blocks()
    poses = [pose for pose, _ in _poses(design['proportions'])]
    rendered = page.evaluate(_CANVAS, [rig.compile_module(design), poses])
    soft = page.evaluate(_CANVAS, [rig.compile_module(artwork()), poses])
    for pose, new, old in zip(poses, rendered, soft, strict=True):
        assert new['arms'] == old['arms'], pose
        assert new['joined'] and new['splitJoined'] and new['grip'], pose


@pytest.mark.parametrize('prop', [True, False])
@pytest.mark.skipif(not shutil.which('node'), reason='Node required for motion verification')
def test_compact_track_matches_every_preflight_coordinate(prop):
    value = dict(blocks(), acting=beat())
    if not prop:
        value['acting']['motion']['prop'] = None
    code = rig.compile_module(value) + '\nconsole.log(JSON.stringify(storyTrack))'
    result = subprocess.check_output(['node', '--input-type=module'], input=code.encode(), timeout=10)
    assert json.loads(result) == story.track(value)
    assert len(rig.rehearsal_code(value).encode()) <= 24576
