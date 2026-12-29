import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createGpuFilmStability} from '../../video_workbench/motion_renderer/gpu_film_stability.mjs';
import {framePlan} from '../../video_workbench/motion_renderer/gpu_film_capture.mjs';
import {gpuRealmGuard,launchGpuBrowser} from '../../video_workbench/motion_renderer/gpu_film_browser.mjs';

function fixture() {
 const bytes=Buffer.from('one frame');
 return {
  bytes, screens:0, dwell:[], paints:0,
  async screenshot(opts) {
   assert.deepEqual(opts,{type:'png',animations:'allow'});
   this.screens++;
   return Buffer.from(this.bytes);
  },
  async waitForTimeout(ms){assert.equal(ms,100);this.dwell.push(this.screens);},
  async evaluate(){this.paints++;}
 };
}

test('GPU seek window preserves all frames and the established last/first/middle repeat order',async()=>{
 const plan=framePlan(130,{start_frame:7,end_frame:70});
 assert.deepEqual(plan.repeats,[69,7,38]);
 assert.deepEqual(plan.frames,[...Array.from({length:63},(_,i)=>7+i),69,7,38]);
 const stability=createGpuFilmStability(plan.frames);
 const page=fixture();
 for(const n of plan.frames) {
  const image=await stability.capture(page,n,{root_module_order:[n<22?'A':'B']});
  assert.deepEqual(image,page.bytes);
 }
 const result=stability.finish();
 assert.equal(result.compared_frames,66);
 assert.equal(page.screens,132);
 assert.equal(result.screenshots,page.screens);
 assert.deepEqual(page.dwell.map(s=>plan.frames[(s-1)/2]),[7,22,31,38,55,69,69,7,38]);
 assert.equal(result.full_dwell_frames,9);
 assert.equal(result.next_paint_frames,57);
 assert.equal(page.paints,57);
});

test('a one-frame scene retains three separate reconstruction checks',async()=>{
 const {frames}=framePlan(1);
 assert.deepEqual(frames,[0,0,0,0]);
 const stable=createGpuFilmStability(frames);
 const page=fixture();
 for(const frame of frames) await stable.capture(page,frame,{root_module_order:['A']});
 assert.equal(stable.finish().full_dwell_frames,4);
 assert.equal(page.screens,8);
});

test('a changed image is rejected even at a fast non-anchor position',async()=>{
 const page=fixture(),stable=createGpuFilmStability([0,1,2,3]);
 const observation={root_module_order:['A']};
 await stable.capture(page,0,observation);
 page.evaluate=async()=>{page.bytes=Buffer.from('delayed change');};
 await assert.rejects(stable.capture(page,1,observation),/autonomous_frame_changed/);
 assert.throws(()=>stable.finish(),/capture_incomplete/);
});

test('GPU capture rejects incomplete, unordered and out-of-bounds schedules',async()=>{
 for(const [start_frame,end_frame] of [[-1,2],[0,101],[1,1],[2.2,4]]) {
  assert.throws(()=>framePlan(100,{start_frame,end_frame}),/frame_window_invalid/);
 }
 const stable=createGpuFilmStability([8,9]);
 await assert.rejects(stable.capture(fixture(),9,{}),/frame_order/);
 assert.throws(()=>stable.finish(),/capture_incomplete/);
});

test('hardware policy accepts only the original local guard as input',()=>{
 const original=readFileSync(new URL('../../video_workbench/motion_renderer/hyperframes_film_realm_guard.mjs',import.meta.url));
 const expected=Buffer.from(original);
 const guard=gpuRealmGuard(original).toString('utf8');
 assert.deepEqual(original,expected);
 for(const key of ['RTX 2070 SUPER','Direct3D11','if(native.software||','native.context_lost',
   'native.gl_error!==0','film_realm_autonomous_animation','film_realm_pending_animation_frame']) {
  assert.ok(guard.includes(key),key);
 }
 assert.throws(()=>gpuRealmGuard(Buffer.concat([expected,Buffer.from(' ')])),/guard_binding/);
});

test('GPU profile fails closed on software rendering or missing accelerated Canvas',async()=>{
 const hardware='ANGLE (NVIDIA GeForce RTX 2070 SUPER Direct3D11)';
 for(const [gpu,canvas,ok] of [[hardware,'enabled',true],['SwiftShader','enabled',false],
  [hardware,'disabled_software',false]]) {
  let closed=false;
  const chromium={async launch(options){
   assert.equal(options.chromiumSandbox,true);
   assert.ok(options.args.includes('--use-angle=d3d11'));
   return {
    async newContext(){return {newPage:async()=>({evaluate:async()=>gpu}),close:async()=>{}};},
    async newBrowserCDPSession(){return {send:async()=>({gpu:{featureStatus:{
     '2d_canvas':canvas,webgl:'enabled',gpu_compositing:'enabled'}}}),detach:async()=>{}};},
    version:()=> 'test',close:async()=>{closed=true;}
   };
  }};
  if(ok) {
   const {browser,device}=await launchGpuBrowser(chromium,'trusted-chrome');
   assert.equal(device.encoder,'h264_nvenc');
   await browser.close();
  } else await assert.rejects(launchGpuBrowser(chromium,'trusted-chrome'),/unavailable/);
  assert.equal(closed,true);
 }
});
