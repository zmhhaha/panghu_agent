// Opt-in real browser/core/opaque-realm technical probe. Never submits a job,
// calls an author/model, creates user media, or evaluates artistic quality.
import assert from 'node:assert/strict';
import {readFileSync,writeFileSync,mkdirSync} from 'node:fs';
import {join,resolve} from 'node:path';
import {createHash} from 'node:crypto';
import {createRequire} from 'node:module';
import {probeFilmBrowser} from '../../motion_renderer/hyperframes_film_browser.mjs';
const args=process.argv.slice(2),arg=name=>{const index=args.indexOf(name);return index<0?undefined:args[index+1];};
const sha=raw=>createHash('sha256').update(raw).digest('hex');
const bundleRoot=resolve(arg('--bundle')),out=resolve(arg('--out'));
const manifest=JSON.parse(readFileSync(join(bundleRoot,'project/manifest.json')));
const moduleOrder=new Map([...manifest.scenes.map(row=>row.module_id),
 ...manifest.boundaries.flatMap(row=>row.transition?[row.transition.module_id]:[])].map((id,index)=>[id,index]));
const packageRoot=arg('--packages')||'C:/Users/4770_2070super/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules';
const {chromium}=createRequire(join(packageRoot,'playwright-core/package.json'))('playwright-core');
const {PNG}=createRequire(join(packageRoot,'pngjs/package.json'))('pngjs');
const executablePath=arg('--browser')||'C:/Users/4770_2070super/AppData/Local/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-win64/chrome-headless-shell.exe';
const hyperFramesDist=arg('--hyperframes-dist')||'D:/codex-work/operations/scene-space-adaptation-20261122/render-npm/node_modules/hyperframes/dist';
const before=args.includes('--expect-order-defect'),frames=[0,21,22,23,24,25,26,30,23,23,47,60,47,22,0,30,25,23,47,0,30,25];
const freshOrdinal=17,hashes=new Map(),pixels=new Map(),mismatches=[],observed=[];
mkdirSync(out,{recursive:false});let ordinal=0;
const pixel=(raw,x,y)=>{const png=PNG.sync.read(raw),index=(y*png.width+x)*4;return [...png.data.subarray(index,index+4)];};
const started=performance.now();
try{
 const result=await probeFilmBrowser({bundleRoot,expectedBundleSha256:arg('--expected-sha'),chromium,
  executablePath,hyperFramesDist,frames,reconstructFromOrdinal:freshOrdinal,
  async onFrame(frame,raw,observation){
   const hash=sha(raw),center=pixel(raw,320,180);
   if(hashes.has(frame)&&hashes.get(frame)!==hash)mismatches.push({ordinal,frame,prior:hashes.get(frame),actual:hash,center});
   else if(!hashes.has(frame)){hashes.set(frame,hash);pixels.set(frame,center);}
   observed.push({ordinal,frame,sha256:hash,center,fresh:ordinal>=freshOrdinal});
   if(!before)assert.deepEqual(observation.root_module_order,
    observation.realms.map(row=>row.module_id).sort((a,b)=>moduleOrder.get(a)-moduleOrder.get(b)),
    'actual DOM root order follows the manifest scene/transition order');
   writeFileSync(join(out,`sample-${ordinal++}-${frame}.png`),raw,{flag:'wx'});
   for(const realm of observation.realms){
    assert.equal(realm.realm_origin,'null');assert.equal(realm.observation.pending_animation_frames,0);
    if(realm.observation.engine==='three'){
     assert(realm.observation.contexts.some(row=>row.kind==='2d'),'Three uses actual Canvas2D texture');
     assert(realm.observation.contexts.some(row=>row.kind==='webgl2'&&row.software&&!row.context_lost&&row.gl_error===0));
    }
   }
  }});
 assert.equal(result.cleanup.remaining_iframes,0);assert.equal(result.cleanup.pending_cleanup_modules,0);
 assert.deepEqual(result.errors,[]);assert.deepEqual(result.blocked,[]);
 assert.notDeepEqual(pixels.get(0),pixels.get(30),'adjacent Canvas and Three affect actual center pixels');
 assert.notDeepEqual(pixels.get(30),pixels.get(60),'adjacent Three and SVG affect actual center pixels');
 if(before)assert(mismatches.some(row=>row.frame===23&&row.ordinal<freshOrdinal),'old root ordering defect reproduced');
 else assert.deepEqual(mismatches,[],'random/reverse/repeated/fresh composite pixels must agree');
 const receipt={schema:'video.mixed-composition-technical-probe.v1',scope:'local_actual_core_opaque_realms_pixels_not_production_admission_or_artistic_acceptance',
  browser:await (async()=>{const b=await chromium.launch({executablePath,headless:true});try{return b.version();}finally{await b.close();}})(),
  retained_runtime_fingerprint_scope:'bundle_packaging_input_not_local_container_runtime_identity',
  bundle_sha256:arg('--expected-sha'),mode:before?'before_expected_defect':'after_fixed',
  frames,fresh_from_ordinal:freshOrdinal,observed,mismatches,cleanup:result.cleanup,
  elapsed_seconds:(performance.now()-started)/1000,model_requests:0,production_posts:0,user_films:0,probe:result};
 writeFileSync(join(out,'evidence.json'),JSON.stringify(receipt,null,2)+'\n',{flag:'wx'});
 console.log(JSON.stringify({status:before?'order_defect_reproduced':'composite_seek_pixels_verified',mismatches:mismatches.length,out}));
}catch(error){writeFileSync(join(out,'failure.json'),JSON.stringify({error:String(error),stack:error.stack,observed},null,2)+'\n',{flag:'wx'});throw error;}
