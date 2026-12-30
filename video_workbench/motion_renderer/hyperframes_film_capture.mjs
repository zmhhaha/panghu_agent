// Offline whole-project capture. Production submission/admission is separate.
import {mkdirSync,writeFileSync,readFileSync,lstatSync} from 'node:fs';
import {resolve,join,dirname} from 'node:path';
import {pathToFileURL} from 'node:url';
import {createHash} from 'node:crypto';
import {readFilmBrowserBundle} from './hyperframes_film_browser.mjs';
import {probeStableBrowser,recordFailure} from './film_stability.mjs';
import {createFilmPngEncoder,maxFilmFrames} from './hyperframes_film_stream.mjs';

const sha=raw=>createHash('sha256').update(raw).digest('hex');
const check=(value,code)=>{if(!value)throw Error(code);};
export async function captureFilmFrames({bundleRoot,expectedBundleSha256,framesRoot,
 chromium,executablePath,hyperFramesDist,streamEncoding,frameWindow}={}){
 const verified=readFilmBrowserBundle(bundleRoot,expectedBundleSha256);
 const sourceCount=verified.project.clock?.frame_count;
 const streaming=streamEncoding!==undefined;
 const streamingLimit=verified.project.narration_tracks?.length?maxFilmFrames:300*24;
 check(Number.isInteger(sourceCount)&&sourceCount>0&&sourceCount<=(streaming?streamingLimit:1440),'film_capture_duration_budget');
 const explicitMode=Object.hasOwn(verified.config,'capture_mode');
 const mode=explicitMode?verified.config.capture_mode:(sourceCount>1440?'streaming-png-v2':'frame-files-png-v1');
 check((mode==='streaming-png-v2'&&verified.config.capture_lifecycle==='persistent-active-modules-v1'
    &&(explicitMode||sourceCount>1440))
  ||(mode==='frame-files-png-v1'&&sourceCount<=1440&&!Object.hasOwn(verified.config,'capture_lifecycle')),
  'film_capture_frozen_mode_invalid');
 check(streaming===(mode==='streaming-png-v2'),'film_capture_mode_mismatch');
 if(streaming)check(verified.config.capture_lifecycle==='persistent-active-modules-v1','film_capture_stream_lifecycle_required');
 framesRoot=resolve(framesRoot);
 for(let ancestor=dirname(framesRoot);;ancestor=dirname(ancestor)){
  const stat=lstatSync(ancestor);
  check(stat.isDirectory()&&!stat.isSymbolicLink(),'film_capture_output_ancestor_invalid');
  if(dirname(ancestor)===ancestor)break;
 }
 mkdirSync(framesRoot);check(!lstatSync(framesRoot).isSymbolicLink(),'film_capture_output_invalid');
 let start=0,end=sourceCount;
 if(frameWindow!==undefined){
  check(frameWindow!==null&&typeof frameWindow==='object'
   &&Object.keys(frameWindow).sort().join(',')==='end_frame,start_frame','film_capture_frame_window_invalid');
  ({start_frame:start,end_frame:end}=frameWindow);
  check(Number.isInteger(start)&&Number.isInteger(end)&&0<=start&&start<end&&end<=sourceCount,
   'film_capture_frame_window_invalid');
 }
 const count=end-start;
 const frames=Array.from({length:count},(_,index)=>start+index);
 const repeats=[end-1,start,start+Math.floor(count/2)];
 let ordinal=0,total=0;const samples=[];
 let encoder,storage,probe;
 try{
 if(streaming)encoder=await createFilmPngEncoder({...streamEncoding,width:verified.config.width,
  height:verified.config.height,frameCount:count});
 ({probe}=await probeStableBrowser({verified,chromium,executablePath,hyperFramesDist,
  frames:[...frames,...repeats],...(streaming?{reconstructFromOrdinal:count}:{}),async onFrame(frame,bytes,row){
   const checksum=sha(bytes);
   if(ordinal<count){
    check(frame===start+ordinal,'film_capture_frame_order');total+=bytes.length;
    check(bytes.length<=12*1024*1024&&total<=(streaming?16*1024*1024*1024:512*1024*1024),'film_capture_storage_budget');
    const path='frame-'+String(ordinal).padStart(6,'0')+'.png';
    if(streaming)await encoder.write(bytes);else writeFileSync(join(framesRoot,path),bytes,{flag:'wx'});
    samples.push({frame:ordinal,path,bytes:bytes.length,sha256:checksum});
   }else check(frame===repeats[ordinal-count]&&(row.repeat_difference?.reference_sha256??checksum)===samples[frame-start].sha256,'film_capture_repeat_mismatch');
   ordinal++;
  }}));
 if(streaming)storage=await encoder.finish();
 }catch(error){await encoder?.abort();throw error;}
 check(ordinal===count+repeats.length&&samples.length===count,'film_capture_incomplete');
 return {schema:'video.hyperframes-film-frame-capture.'+(streaming?'v2':'v1'),bundle_sha256:expectedBundleSha256,
  ...(explicitMode?{capture_mode:mode}:{}),
  ...(frameWindow===undefined?{}:{frame_window:frameWindow}),
  project_manifest_sha256:verified.bundle.project_manifest_sha256,film_sha256:verified.project.film_sha256,
  fps:24,width:verified.config.width,height:verified.config.height,frame_count:count,
  frame_bytes:total,frames:samples,probe,...(streaming?{storage}:{}),
  evidence_scope:frameWindow===undefined
   ?'actual_whole_project_frames_not_agent_quality_or_production_admission'
   :'actual_frame_window_not_agent_quality_or_production_admission'};
}

if(process.argv[1]&&import.meta.url===pathToFileURL(resolve(process.argv[1])).href){
 const config=JSON.parse(readFileSync(process.argv[2],'utf8'));
 const {chromium}=await import(config.playwright_module||'playwright-core');
 let receipt;
 try{receipt=await captureFilmFrames({...config,chromium})}catch(error){recordFailure(error);throw error}
 process.stdout.write(JSON.stringify(receipt));
}
