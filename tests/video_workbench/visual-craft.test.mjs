import assert from 'node:assert/strict';
import test from 'node:test';
import {buildCommissionRequest} from '../../video_workbench/animation_lab_web/method-gallery.mjs';
import {buildPictureProject} from '../../video_workbench/animation_lab_web/picture-model.mjs';
import {craftPlan} from '../../video_workbench/animation_lab_web/visual-craft.mjs';
import {compareSeries} from '../../video_workbench/animation_lab_web/picture-series.mjs';

const id='362352cc-6414-4992-8c4b-28fced285c3a';
const base={title:'剧场', goal:'幕布沿弧线揭开', duration_seconds:8, max_rounds:1, max_minutes:10};
test('default briefs unchanged and combinations retain user standards and conflict checks',()=>{
  const normal=buildCommissionRequest(base,id);
  assert.equal(normal.goal,base.goal);
  assert.ok(!('criteria' in normal));
  const request=buildCommissionRequest({...base,craft_primary:'reveal', craft_secondary:'metal',criteria_text:'幕布没有跳变'},id);
  assert.equal(request.criteria[0].requires_motion,true);
  assert.deepEqual(request.criteria.slice(1).map(row=>row.id),['craft-reveal','craft-metal','craft-pair']);
  assert.ok(request.criteria.slice(1).every(row=>row.requires_motion===false));
  assert.match(request.criteria[1].description,/4、/);
  assert.match(request.criteria[3].description,/4 秒.*遮挡.*冲突/);
  assert.equal(buildCommissionRequest({...base,base_commission_id:id,feedback:'只调光',craft_primary:'glass'},id).goal,base.goal);
});
test('still criteria and bounds, invalid combinations fail before submitting',()=>{
  const request=buildPictureProject({...base,craft_primary:'paper',craft_secondary:'type'},['ref'],id);
  assert.equal(request.criteria.length,3);
  assert.ok(request.criteria.every(line=>!line.includes(' 秒')));
  assert.throws(()=>craftPlan(['pan']));
  assert.throws(()=>craftPlan(['ink','ink'],8));
  assert.throws(()=>buildCommissionRequest({...base,craft_primary:'pan',criteria_text:Array(16).fill('测试').join('\n')},id));
  assert.throws(()=>buildCommissionRequest({...base,goal:'光'.repeat(8000),craft_primary:'pan'},id));
});
test('series compares different originals only and distinguishes illumination from edge density',()=>{
  function sample(id,luma) {
    const pixels=new Uint8ClampedArray(96*96*4);
    for (let i=0;i<96*96;i++) {
      const value=luma(i);
      pixels.set([value,value,value,255],i*4);
    }
    return {id,sha256:id.repeat(64),pixels};
  }
  const a=sample('a',()=>0), b=sample('b',()=>255), c=sample('c',i=>i%2*255);
  const [white,stripes]=compareSeries([a,b,c]);
  assert.equal(white.palette,0);
  assert.ok(Math.abs(white.brightness-1)<1e-10);
  assert.equal(white.texture,0);
  assert.ok(Math.abs(stripes.palette-.5)<.001 && stripes.texture>.4);
  assert.throws(()=>compareSeries([a]));
  assert.throws(()=>compareSeries([a,{...b,id:a.id}]));
  assert.throws(()=>compareSeries([a,{...b,sha256:a.sha256}]));
});
