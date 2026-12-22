"""Execute the shipped ES module in isolated Node processes."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

MODULE = (Path(__file__).resolve().parents[2] / 'video_workbench/motion_renderer/film_pose.mjs').as_uri()


def run(script):
    if not shutil.which('node'):
        pytest.skip('Node is not installed')
    source = f"import * as P from {json.dumps(MODULE)};\n" + script
    result = subprocess.run(['node', '--input-type=module', '-e', source], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_fk_ik_mix_projection_different_body_sizes_and_offline_drawing():
    run("""
      import assert from 'node:assert/strict';
      const dist=(a,b)=>Math.hypot(a[0]-b[0],a[1]-b[1]);
      const ctx={fillRect(){}};
      for (const [id,lengths] of [['small',[12,8]],['large',[80,45]]]) {
        const a=P.createCharacter({id,limbs:{arm:{lengths,anchor:[2,3],joint:[0,2.8]}}});
        for (const mode of ['fk','ik','mix']) {
          const pose=a.solve('arm',{frame:17,root:[10,20],mode,angles:[.2,1],
             target:[10+lengths[0],20+lengths[1]],mix:.4,
             projection:{origin:[20,30],scale:2,depth:100,focal:100,yaw:.7}});
          assert.ok(Object.isFrozen(pose.model[0]));
          assert.ok(Math.abs(dist(pose.model[0],pose.model[1])-lengths[0])<1e-7);
          assert.ok(Math.abs(dist(pose.model[1],pose.model[2])-lengths[1])<1e-7);
          assert.deepEqual(pose.screen[2],P.weakProject(pose.model[2],{origin:[20,30],scale:2,depth:100,focal:100,yaw:.7}));
          const seen=[];
          a.draw(pose,Object.fromEntries(['upper','lower','end'].map(k=>[k,(c,p)=>{seen.push(p);c.fillRect(0,0,1,1)}])),ctx);
          assert.deepEqual(seen,[pose.parts.upper,pose.parts.lower,pose.parts.end]);
        }
        a.hold({frame:25,kind:'offscreen',reason:'out of frame'});
      }
    """)


def test_handoff_layers_collision_and_unreachable_contact():
    run("""
      import assert from 'node:assert/strict';
      const m=P.createPoseMonitor(3), ctx={fillRect(){}};
      const actor=id=>P.createCharacter({id,limbs:{arm:{lengths:[40,40],anchor:[0,0],joint:[0,2.8]}}});
      const a=actor('a'),b=actor('b'), order=[];
      for(let frame=0;frame<3;frame++){
        m.begin(frame);
        const phase=['attach','hold','release'][frame];
        const make=(actor,root)=>actor.solve('arm',{root,contact:{id:'book',point:[40,0],phase},
          layers:{upper:-1,lower:1,end:2},obstacles:frame===1?[{id:'front',a:[0,0],b:[80,0],radius:10,space:'screen',layer:3}]:[]});
        const poses=[make(a,[0,0]),make(b,[80,0])];
        const entries=[];
        for(const pose of poses) for(const part of ['upper','lower','end']) entries.push({pose,part,draw(c){order.push(part);c.fillRect(0,0,1,1)}});
        entries.push({layer:0,draw(){order.push('torso')}});
        P.drawPoseLayers(ctx,entries);m.end();
      }
      const report=m.finish();
      assert.deepEqual(report.errors,[]);
      assert.deepEqual(order.slice(0,7),['upper','upper','torso','lower','lower','end','end']);
      assert.ok(report.risks.some(x=>x.code.startsWith('projected_overlap_')));
      assert.ok(report.events.some(x=>x.code.startsWith('occlusion_change_')));
      assert.ok(report.events.some(x=>x.code.startsWith('contact_release_')));
    """)
    run("""
      import assert from 'node:assert/strict';
      const m=P.createPoseMonitor(1), a=P.createCharacter({id:'a',limbs:{arm:{lengths:[20,10],anchor:[0,0]}}});
      m.begin(0);
      const p=a.solve('arm',{contact:{id:'far',point:[1000,0],phase:'attach'},obstacles:[{id:'wall',a:[0,0],b:[20,0],radius:5,space:'model'}]});
      const d=(c)=>c.fillRect(0,0,1,1);a.draw(p,{upper:d,lower:d,end:d},{fillRect(){}});m.end();
      const r=m.finish();assert.ok(r.errors.some(x=>x.code.startsWith('contact_unreachable_')));
      assert.ok(r.errors.some(x=>x.code.startsWith('body_collision_')));
      assert.ok(Math.abs(Math.hypot(...p.model[2])-30)<.1);
    """)


def test_offscreen_and_exaggeration_need_real_restoration():
    run("""
      import assert from 'node:assert/strict';
      const m=P.createPoseMonitor(3),a=P.createCharacter({id:'a',limbs:{arm:{lengths:[20,20],anchor:[0,0]}}});
      const d=c=>c.fillRect(0,0,1,1),ctx={fillRect(){}};
      m.begin(0);let p=a.solve('arm',{mode:'fk',angles:[0,1],exaggeration:{id:'squash',purpose:'comic stretch',start:0,end:0,recoverBy:2,scale:[1.1,.9]}});
      a.draw(p,{upper:d,lower:d,end:d},ctx);m.end();
      m.begin(1);a.hold({kind:'offscreen',reason:'outside view'});m.end();
      m.begin(2);p=a.solve('arm',{mode:'fk',angles:[0,1]});a.draw(p,{upper:d,lower:d,end:d},ctx);m.end();
      const r=m.finish();assert.deepEqual(r.errors,[]);
      assert.ok(r.risks.some(x=>x.code.startsWith('offscreen_visual_check_')));
      assert.ok(r.events.some(x=>x.code.startsWith('exaggeration_restored_')));
    """)
