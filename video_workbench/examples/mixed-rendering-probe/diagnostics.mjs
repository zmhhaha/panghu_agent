// Pixel contribution checks for the same synthetic scene under controlled
// component omissions. This is not a quality score or a creative video.
import assert from 'node:assert/strict';
import {readFileSync,writeFileSync,mkdirSync} from 'node:fs';
import {join,resolve} from 'node:path';
import {createRequire} from 'node:module';
import {createHash} from 'node:crypto';
import {probeFilmBrowser} from '../../motion_renderer/hyperframes_film_browser.mjs';
const args=process.argv.slice(2),arg=name=>{const i=args.indexOf(name);return i<0?undefined:args[i+1];};
const sha=raw=>createHash('sha256').update(raw).digest('hex'),root=resolve(arg('--root')),out=resolve(arg('--out'));
const packages=arg('--packages')||'C:/Users/4770_2070super/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules';
const {chromium}=createRequire(join(packages,'playwright-core/package.json'))('playwright-core');
const {PNG}=createRequire(join(packages,'pngjs/package.json'))('pngjs');
const executablePath=arg('--browser')||'C:/Users/4770_2070super/AppData/Local/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-win64/chrome-headless-shell.exe';
const hyperFramesDist=arg('--hyperframes-dist')||'D:/codex-work/operations/scene-space-adaptation-20261122/render-npm/node_modules/hyperframes/dist';
mkdirSync(out,{recursive:false});const images={},probes={};
for(const variant of ['complete','no-texture','no-svg','no-geometry','owner-overlay']){
 const bundleRoot=join(root,variant,'bundle'),expectedBundleSha256=sha(readFileSync(join(bundleRoot,'browser-manifest.json')));
 const probe=await probeFilmBrowser({bundleRoot,expectedBundleSha256,chromium,executablePath,hyperFramesDist,
  frames:[30],onFrame(frame,raw){images[variant]=PNG.sync.read(raw);writeFileSync(join(out,variant+'.png'),raw,{flag:'wx'});}});
 assert.equal(probe.cleanup.remaining_iframes,0);assert.equal(probe.cleanup.pending_cleanup_modules,0);
 assert.equal(probe.errors.length,0);probes[variant]={bundle_sha256:expectedBundleSha256,probe};
}
const pixel=(variant,x,y)=>{const image=images[variant],i=(y*image.width+x)*4;return [...image.data.subarray(i,i+4)];};
const differences={};
for(const variant of ['no-texture','no-svg','no-geometry','owner-overlay']){
 const baseline=images.complete,other=images[variant];let count=0,left=640,top=360,right=-1,bottom=-1;
 for(let y=0;y<360;y++)for(let x=0;x<640;x++){
  const i=(y*640+x)*4;
  if([0,1,2,3].some(channel=>baseline.data[i+channel]!==other.data[i+channel])){
   count++;left=Math.min(left,x);top=Math.min(top,y);right=Math.max(right,x);bottom=Math.max(bottom,y);
  }
 }
 assert(count>(variant==='owner-overlay'?200:variant==='no-svg'?1000:20000),variant+' must materially contribute actual pixels');
 differences[variant]={changed_pixels:count,bounds:[left,top,right+1,bottom+1]};
}
assert.deepEqual(pixel('complete',259,132),[45,228,114,255],'projected world marker lands at the analytic perspective position');
assert.deepEqual(pixel('complete',359,180),[255,255,255,255],'explicit overlay remains visible over nearer geometry');
assert.deepEqual(pixel('complete',351,180),pixel('no-svg',351,180),'geometry-owner occluded marker is absent');
assert.deepEqual(pixel('owner-overlay',351,180),[239,40,216,255],'forced owner-visible control exposes the occluded marker');
assert.deepEqual(pixel('complete',560,30),[239,139,34,255],'screen anchor layer covers the native surface');
assert.notDeepEqual(pixel('complete',560,30),pixel('no-svg',560,30));
writeFileSync(join(out,'evidence.json'),JSON.stringify({schema:'video.mixed-composition-pixel-diagnostics.v1',
 scope:'local_actual_pixels_component_contributions_projection_occlusion_not_artistic_acceptance_or_production_admission',
 model_requests:0,production_posts:0,user_films:0,differences,checks:{canvas_texture:true,webgl_geometry:true,
 svg_screen_and_world_annotations:true,geometry_owner_visibility:true,overlay_over_nearer_geometry:true,
 exact_analytic_projection:true,owned_resource_disposal:true},probes},null,2)+'\n',{flag:'wx'});
console.log(JSON.stringify({status:'actual_component_pixels_verified',differences,out}));
