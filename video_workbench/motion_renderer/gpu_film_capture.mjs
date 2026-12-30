// Offline GPU film entry point. Only the local launcher supplies configuration.
import {createHash} from 'node:crypto';
import {existsSync,readFileSync,writeFileSync} from 'node:fs';
import {isAbsolute,resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {readFilmBrowserBundle} from './hyperframes_film_browser.mjs';
import {probeGpuFilmBrowser} from './gpu_film_browser.mjs';
import {recordFailure} from './film_stability.mjs';
import {createGpuFilmEncoder,maxFilmFrames} from './gpu_film_stream.mjs';

const sha=bytes=>createHash('sha256').update(bytes).digest('hex');
const check=(ok,code)=>{if(!ok)throw Error(code);};

export function framePlan(sourceCount,frameWindow) {
 check(Number.isInteger(sourceCount)&&sourceCount>0&&sourceCount<=maxFilmFrames,'film_capture_duration_budget');
 let start=0,end=sourceCount;
 if(frameWindow!==undefined){
  check(frameWindow&&typeof frameWindow==='object'
    &&Object.keys(frameWindow).sort().join(',')==='end_frame,start_frame','film_capture_frame_window_invalid');
  ({start_frame:start,end_frame:end}=frameWindow);
  check(Number.isInteger(start)&&Number.isInteger(end)&&start>=0&&start<end&&end<=sourceCount,
   'film_capture_frame_window_invalid');
 }
 const count=end-start;
 const repeats=[end-1,start,start+Math.floor(count/2)];
 const frames=Array.from({length:count},(_,i)=>start+i);
 return {start,count,repeats,frames:[...frames,...repeats]};
}

export async function captureGpuFilm(config,chromium) {
 const {bundleRoot,expectedBundleSha256,executablePath,hyperFramesDist,ffmpegPath,audioInput,frameWindow}=config;
 check([bundleRoot,executablePath,hyperFramesDist,ffmpegPath,audioInput]
  .every(path=>typeof path==='string'&&isAbsolute(path)),'gpu_film_absolute_paths_required');
 check(['video.mp4','capture.json','gpu-device.json'].every(name=>!existsSync(name)),'gpu_film_output_exists');
 const verified=readFilmBrowserBundle(bundleRoot,expectedBundleSha256);
 const {width,height,capture_lifecycle:lifecycle}=verified.config;
 const sourceCount=verified.project.clock?.frame_count;
 const mode=verified.config.capture_mode??(sourceCount>1440?'streaming-png-v2':'frame-files-png-v1');
 const persistent=mode==='streaming-png-v2';
 check((persistent&&lifecycle==='persistent-active-modules-v1')||
       (mode==='frame-files-png-v1'&&sourceCount<=1440&&lifecycle===undefined),'film_capture_frozen_mode_invalid');
 check(verified.project.narration_tracks?.length||sourceCount<=300*24,'film_capture_duration_budget');
 const {start,count,repeats,frames}=framePlan(sourceCount,frameWindow);
 const encoder=await createGpuFilmEncoder({ffmpegPath,audioInput,outputPath:resolve('video.mp4'),
  width,height,frameCount:count});
 let ordinal=0,total=0;
 const samples=[];
 try{
  const {probe,device,gpu_stability}=await probeGpuFilmBrowser({
   verified,chromium,executablePath,hyperFramesDist,frames,
   ...(persistent?{reconstructFromOrdinal:count}:{}),
   async onFrame(frame,bytes,row) {
    const checksum=sha(bytes);
    if(ordinal<count) {
     check(frame===start+ordinal,'film_capture_frame_order');
     await encoder.write(bytes);
     total+=bytes.length;
     samples.push({frame:ordinal,path:'frame-'+String(ordinal).padStart(6,'0')+'.png',
      bytes:bytes.length,sha256:checksum});
    } else {
     check(frame===repeats[ordinal-count]&&(row.repeat_difference?.reference_sha256??checksum)===samples[frame-start].sha256,
      'film_capture_repeat_mismatch');
    }
    ordinal++;
   }
  });
  check(ordinal===count+3&&samples.length===count,'film_capture_incomplete');
  const storage=await encoder.finish();
  const capture={schema:'video.hyperframes-film-frame-capture.'+(persistent?'v2':'v1'),
   bundle_sha256:expectedBundleSha256,capture_mode:mode,
   ...(frameWindow===undefined?{}:{frame_window:frameWindow}),
   project_manifest_sha256:verified.bundle.project_manifest_sha256,film_sha256:verified.project.film_sha256,
   fps:24,width,height,frame_count:count,frame_bytes:total,frames:samples,probe,storage,gpu_stability,
   evidence_scope:frameWindow===undefined?'actual_whole_project_frames_not_agent_quality_or_production_admission'
     :'actual_frame_window_not_agent_quality_or_production_admission'};
  writeFileSync('gpu-device.json',JSON.stringify(device),{flag:'wx'});
  writeFileSync('capture.json',JSON.stringify(capture),{flag:'wx'});
  return capture;
 }catch(error){await encoder.abort();throw error;}
}

if(process.argv[1]&&import.meta.url===pathToFileURL(resolve(process.argv[1])).href){
 const config=JSON.parse(readFileSync(process.argv[2],'utf8'));
 const driver=process.env.PANGHU_LOCAL_PLAYWRIGHT;
 check(driver&&isAbsolute(driver),'gpu_film_local_driver_required');
 const {chromium}=await import(pathToFileURL(driver).href);
 try{await captureGpuFilm(config,chromium)}catch(error){recordFailure(error);throw error}
}
