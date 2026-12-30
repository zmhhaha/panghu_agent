// Shared by the GPU and SwiftShader capture processes, outside the authored realms.
import {createHash} from 'node:crypto';
import {inflateSync} from 'node:zlib';
import {writeFileSync} from 'node:fs';
import {startFilmResourceServer} from './hyperframes_film_browser.mjs';

const hash=buf=>createHash('sha256').update(buf).digest('hex');
const check=(ok,code)=>{if(!ok)throw Error(code);};
const typography=`
svg text,svg tspan {
 text-rendering:geometricPrecision!important;
 font-kerning:none!important;
 font-optical-sizing:none!important;
}
svg text:is([font-family="Georgia,serif" i],[font-family="Georgia, serif" i],[font-family="serif" i]){
 font-family:Arial,"Liberation Sans",sans-serif!important;
}
svg text[font-family="monospace" i]{font-family:"Courier New","Liberation Mono",monospace!important}
`;

function paeth(a,b,c) {
 const p=a+b-c, x=Math.abs(p-a),y=Math.abs(p-b),z=Math.abs(p-c);
 return x<=y&&x<=z?a:y<=z?b:c;
}

// Only decode differing Chromium screenshots. Accept non-interlaced, truecolor
// 8-bit output and never decode uploaded/project PNGs here.
function rgb(buf) {
 check(buf.length>=45&&buf.length<=12*1024**2&&buf.readBigUInt64BE()===0x89504e470d0a1a0an
   &&buf.readUInt32BE(8)===13&&buf.toString('ascii',12,16)==='IHDR','film_compare_png_invalid');
 const width=buf.readUInt32BE(16),height=buf.readUInt32BE(20),channels=buf[25]===2?3:4;
 check(width>0&&width<=1920&&height>0&&height<=1080&&buf[24]===8&&[2,6].includes(buf[25])
   &&!buf[26]&&!buf[27]&&!buf[28],'film_compare_png_invalid');
 const parts=[];
 let at=33,done=false;
 while(at+12<=buf.length) {
  const len=buf.readUInt32BE(at),name=buf.toString('ascii',at+4,at+8);
  check(at+len+12<=buf.length,'film_compare_png_invalid');
  if(name==='IDAT') parts.push(buf.subarray(at+8,at+8+len));
  at+=len+12;
  if(name==='IEND'){done=!len&&at===buf.length;break}
 }
 check(done&&parts.length,'film_compare_png_invalid');
 const stride=width*channels+1,size=stride*height;
 const data=inflateSync(Buffer.concat(parts),{maxOutputLength:size});
 check(data.length===size,'film_compare_png_invalid');
 for(let row=0;row<size;row+=stride) {
  const filter=data[row];
  check(filter<=4,'film_compare_png_invalid');
  if(!filter)continue;
  for(let i=row+1;i<row+stride;i++){
   const left=i>row+channels?data[i-channels]:0,up=row?data[i-stride]:0;
   const diag=row&&i>row+channels?data[i-channels-stride]:0;
   data[i]+=filter===1?left:filter===2?up:filter===3?(left+up)>>1:paeth(left,up,diag);
  }
 }
 return {width,height,channels,data,stride};
}

export function pixelDifference(before,after) {
 const a=rgb(before),b=rgb(after);
 check(a.width===b.width&&a.height===b.height&&a.channels===b.channels,'film_compare_size_changed');
 let changed_pixels=0,max_delta=0,alpha=false;
 for(let row=0;row<a.data.length;row+=a.stride) {
  for(let i=row+1;i<row+a.stride;i+=a.channels) {
   let d=0;
   for(let c=0;c<a.channels;c++) {
    const change=Math.abs(a.data[i+c]-b.data[i+c]);
    if(c===3&&change)alpha=true;
    d=Math.max(d,change);
   }
   if(d) changed_pixels++;
   max_delta=Math.max(max_delta,d);
  }
 }
 const allowed=!alpha&&max_delta<=2&&1000*changed_pixels<=a.width*a.height;
 return {allowed,changed_pixels,max_delta};
}

function mismatch(code,frame,comparison,before,after,diff) {
 const error=Error(code);
 error.failure={schema:'video.render-failure.v1',code,stage:'capture',frame,comparison};
 if(diff)Object.assign(error.failure,{changed_pixels:diff.changed_pixels,max_delta:diff.max_delta});
 error.images=[before,after];
 throw error;
}

export function recordFailure(error) {
 const name=String(error?.message).split(':')[0];
 const code=/^film_[a-z0-9_]{1,90}$/.test(name)?name:'film_capture_failed';
 const report=error?.failure??{schema:'video.render-failure.v1',code,
  stage:/encoder|stream/.test(code)?'encode':'capture',frame:error?.frame??null,comparison:null};
 try{
  writeFileSync('render-failure.json',JSON.stringify(report),{flag:'wx',mode:0o600});
  if(error?.images){
   writeFileSync('failure-before.png',error.images[0],{flag:'wx',mode:0o600});
   writeFileSync('failure-after.png',error.images[1],{flag:'wx',mode:0o600});
  }
 }catch{ /* Preserve the original exception. */ }
}

export function createFilmStability(sequence,fullDwell=false) {
 check(Array.isArray(sequence)&&sequence.length>0&&sequence.every(n=>Number.isSafeInteger(n)&&n>=0&&n<14400),
       'gpu_film_invalid_schedule');
 const frames=[...sequence],first=frames[0],last=Math.max(...frames),middle=first+Math.floor((last-first+1)/2);
 const repeats=new Map(),seen=new Set();
 let ordinal=0,long=0,previousScene,retries=0,tolerated=0,worst=0;
 return {
  async capture(page,frame,observation) {
   check(ordinal<frames.length&&frames[ordinal]===frame,'film_capture_frame_order');
   const scene=JSON.stringify(observation?.root_module_order);
   const anchor=fullDwell||!scene||scene!==previousScene||frame===middle||frame===last||
      (frame-first)%24===0||frame!==frames[ordinal-1]+1||seen.has(frame);
   const shot=()=>page.screenshot({type:'png',animations:'allow'});
   let image=await shot();
   if(anchor)await page.waitForTimeout(100);
   else await page.evaluate(()=>new Promise(resolve=>{
     const timer=setTimeout(resolve,100);
     requestAnimationFrame(()=>{clearTimeout(timer);resolve()});
   }));
   let candidate=await shot();
   if(!image.equals(candidate)) {
    let diff;
    try{diff=pixelDifference(image,candidate)}catch{}
    if(!diff)mismatch('film_browser_autonomous_frame_changed',frame,'idle',image,candidate);
    if(diff.allowed){
     tolerated++;worst=Math.max(worst,diff.max_delta);
    }else{
     // A late font or decoded image can invalidate the first paint. Require
     // two more matches, without seeking again or resetting the sandbox.
     for(let extra=0;extra<2;extra++){
      await page.waitForTimeout(100);
      const next=await shot();retries++;
      if(!next.equals(candidate)){
       const change=pixelDifference(candidate,next);
       if(!change.allowed)mismatch('film_browser_autonomous_frame_changed',frame,'idle',candidate,next,change);
       tolerated++;worst=Math.max(worst,change.max_delta);
      }
     }
     image=candidate;
    }
   }
   if(anchor)long++;
   previousScene=scene;seen.add(frame);ordinal++;
   return image;
  },
  repeat(frame,bytes) {
   if(frame!==first&&frame!==last&&frame!==middle)return;
   if(!repeats.has(frame)){repeats.set(frame,bytes);return}
   const prior=repeats.get(frame);
   if(prior.equals(bytes))return;
   const diff=pixelDifference(prior,bytes);
   if(!diff.allowed)mismatch('film_capture_repeat_mismatch',frame,'repeat',prior,bytes,diff);
   tolerated++;worst=Math.max(worst,diff.max_delta);
   return {reference_sha256:hash(prior),observed_sha256:hash(bytes),
    changed_pixels:diff.changed_pixels,max_delta:diff.max_delta};
  },
  finish(){
   check(ordinal===frames.length,'film_capture_incomplete');
   return {schema:'video.gpu-film-stability.v1',compared_frames:ordinal,screenshots:2*ordinal+retries,
    full_dwell_ms:100,full_dwell_frames:long,next_paint_frames:ordinal-long,
    settle_screenshots:retries,tolerated_pairs:tolerated,max_delta:worst};
  }
 };
}

export async function probeStableBrowser({verified,chromium,executablePath,hyperFramesDist,
 frames,onFrame,reconstructFromOrdinal,launch}) {
 const server=await startFilmResourceServer(verified,{hyperFramesDist});
 let browser,device;const errors=[],blocked=[],observations=[];
 try{
  if(launch){
   ({browser,device}=await launch(chromium,executablePath));
  }else{
   browser=await chromium.launch({headless:true,executablePath,args:['--no-sandbox','--disable-setuid-sandbox',
   // Cached ink canvases can stall accelerated Canvas2D screenshots. Keep
   // Canvas2D on the CPU while retaining the admitted WebGL SwiftShader path.
   '--disable-dev-shm-usage','--disable-background-networking','--disable-accelerated-2d-canvas',
   '--use-gl=angle','--use-angle=swiftshader','--enable-unsafe-swiftshader']});
  }
  const context=await browser.newContext({viewport:{width:verified.config.width,height:verified.config.height},
   deviceScaleFactor:1,acceptDownloads:false,permissions:[]});
  await context.addInitScript(css=>{
   document.addEventListener('DOMContentLoaded',()=>{
    const style=document.createElement('style');style.textContent=css;document.head.append(style);
   },{once:true});
  },typography);
  await context.routeWebSocket('**/*',ws=>ws.close());
  // Playwright's serviceWorkers=block helper reads the accessor on opaque
  // documents and itself raises SecurityError. Disable it before any script;
  // opaque origin and worker-src none provide additional independent denial.
  await context.addInitScript(()=>Object.defineProperty(Navigator.prototype,'serviceWorker',{
   value:undefined,writable:false,configurable:false}));
  await context.route('**/*',route=>{
   if(route.request().method()==='GET'&&server.allows(route.request().url()))return route.continue();
   if(blocked.length<32)blocked.push('external_or_undeclared_resource');return route.abort();
  });
  const page=await context.newPage();page.on('pageerror',error=>errors.push(error.message.slice(0,240)));
  page.on('console',message=>{if(message.type()==='error'&&/Content Security Policy|violates.*directive|Refused to/i.test(message.text())
   &&errors.length<32)errors.push('film_browser_security_policy_error:'+message.text().slice(0,500));});
  page.on('popup',popup=>{errors.push('popup_not_allowed');popup.close();});page.on('dialog',dialog=>dialog.dismiss());
  await page.goto(server.origin+'/host/index.html',{waitUntil:'networkidle',timeout:30000});
  await page.waitForFunction(()=>typeof window.__trustedFilmBrowser?.seekFrame==='function',null,{timeout:30000});
  const serviceWorkerDisabled=await page.evaluate(()=>navigator.serviceWorker===undefined);
  check(serviceWorkerDisabled,'film_browser_service_worker_exposed');
  let ordinal=0;
  const stability=createFilmStability(frames,!launch);
  for(const frame of frames){
   try{
   const fresh=Number.isInteger(reconstructFromOrdinal)&&ordinal>=reconstructFromOrdinal;
   const observation=reconstructFromOrdinal===undefined
    ?await page.evaluate(frame=>window.__trustedFilmBrowser.seekFrame(frame),frame)
    :await page.evaluate(({frame,fresh})=>window.__trustedFilmBrowser.seekFrame(frame,{fresh}),{frame,fresh});
   check(errors.length===0,'film_browser_page_error:'+JSON.stringify(errors));
   check(blocked.length===0,'film_browser_network_blocked:'+JSON.stringify(blocked));
   const image=await stability.capture(page,frame,observation);
   const repeat=stability.repeat(frame,image);
   const row={...observation,frame_sha256:hash(image)};
   if(repeat)row.repeat_difference=repeat;
   observations.push(row);
   if(onFrame)await onFrame(frame,image,row);
   ordinal++;
   }catch(error){error.frame=frame;throw error}
  }
  const cleanup=await page.evaluate(()=>window.__trustedFilmBrowser.close());
  check(cleanup.remaining_iframes===0&&cleanup.pending_cleanup_modules===0,'film_browser_cleanup_incomplete');
  check(errors.length===0&&blocked.length===0&&server.blocked.length===0,
   'film_browser_late_failure:'+JSON.stringify({errors,blocked,server:server.blocked}));
  const probe={schema:'video.hyperframes-film-technical-probe.v1',bundle_sha256:verified.expectedBundleSha256,
   ...(verified.config.capture_lifecycle?{lifecycle_mode:verified.config.capture_lifecycle}:{}),
   core_sha256:server.artifact.core_sha256,observations,cleanup,errors,blocked,
   service_worker_accessor_disabled:serviceWorkerDisabled,
   loaded_resources:[...server.loaded].sort(),evidence_scope:'real_core_and_technical_fixture_not_agent_visual_or_formal_delivery'};
  const stats=stability.finish();
  probe.stability=stats;
  return {probe,device,gpu_stability:stats};
 }finally{try{await browser?.close();}finally{await server.close();}}
}
