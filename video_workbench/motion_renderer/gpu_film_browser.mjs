// GPU lane for trusted local HyperFrames packages. No browser options are supplied by authored content.
import {readFileSync} from 'node:fs';
import {createHash} from 'node:crypto';
import {startFilmResourceServer} from './hyperframes_film_browser.mjs';
import {createGpuFilmStability} from './gpu_film_stability.mjs';

const hash=raw=>createHash('sha256').update(raw).digest('hex');
const check=(ok,code)=>{if(!ok)throw Error(code);};
const guardName='hyperframes_film_realm_guard.mjs';
const original=readFileSync(new URL(guardName,import.meta.url));

export function gpuRealmGuard(source) {
 // Derive the hardware policy exclusively from the local trusted guard. First
 // check its exact bytes against the authenticated server bundle.
 check(Buffer.isBuffer(source)&&source.equals(original),'gpu_film_guard_binding');
 const text=original.toString('utf8');
 const before='if(!native.software||native.context_lost||native.gl_error!==0)';
 check(text.split(before).length===2,'gpu_film_guard_revision');
 const after='if(native.software||!apply(test,/RTX 2070 SUPER/i,[renderer])||'
    +'!apply(test,/Direct3D11/i,[renderer])||native.context_lost||native.gl_error!==0)';
 return Buffer.from(text.replace(before,after));
}

export async function launchGpuBrowser(chromium,executablePath) {
 const browser=await chromium.launch({executablePath,headless:true,chromiumSandbox:true,
  args:['--disable-background-networking','--disable-component-update','--no-first-run',
    '--enable-gpu','--use-gl=angle','--use-angle=d3d11','--disable-partial-raster','--force-color-profile=srgb',
    '--disable-features=CanvasOopRasterization','--disable-extensions','--disable-sync',
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']});
 try {
  const ctx=await browser.newContext({offline:true,acceptDownloads:false});
  const page=await ctx.newPage();
  const gpu=await page.evaluate(()=>{
   const gl=document.createElement('canvas').getContext('webgl2');
   const ext=gl?.getExtension('WEBGL_debug_renderer_info');
   return ext && gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
  });
  const session=await browser.newBrowserCDPSession();
  const {gpu:{featureStatus}}=await session.send('SystemInfo.getInfo');
  await session.detach();
  await ctx.close();
  check(/RTX 2070 SUPER/i.test(gpu)&&/Direct3D11/i.test(gpu)&&!/swiftshader/i.test(gpu),'gpu_backend_unavailable');
  const canvas=featureStatus['2d_canvas']??featureStatus.canvas;
  const webgl=featureStatus.webgl2??featureStatus.webgl;
  const compositing=featureStatus.gpu_compositing;
  check([canvas,webgl,compositing].every(status=>/^enabled/.test(status)),'gpu_film_acceleration_unavailable');
  return {browser,device:{gpu,chromium:browser.version(),encoder:'h264_nvenc',canvas,webgl,compositing}};
 }catch(error){await browser.close();throw error;}
}

export async function probeGpuFilmBrowser({verified,chromium,executablePath,hyperFramesDist,
 frames,onFrame,reconstructFromOrdinal}) {
 const resources=new Map(verified.resources);
 const key='/host/'+guardName;
 const guard=gpuRealmGuard(resources.get(key));
 resources.set(key,guard);
 const server=await startFilmResourceServer({...verified,resources},{hyperFramesDist});
 let browser;const errors=[],blocked=[],observations=[];
 try{
  const launched=await launchGpuBrowser(chromium,executablePath);
  browser=launched.browser;
  const device={...launched.device,source_guard_sha256:hash(original),gpu_guard_sha256:hash(guard)};
  const context=await browser.newContext({viewport:{width:verified.config.width,height:verified.config.height},
   deviceScaleFactor:1,acceptDownloads:false,permissions:[]});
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
  const stability=createGpuFilmStability(frames);
  for(const frame of frames){
   const fresh=Number.isInteger(reconstructFromOrdinal)&&ordinal>=reconstructFromOrdinal;
   const observation=reconstructFromOrdinal===undefined
    ?await page.evaluate(frame=>window.__trustedFilmBrowser.seekFrame(frame),frame)
    :await page.evaluate(({frame,fresh})=>window.__trustedFilmBrowser.seekFrame(frame,{fresh}),{frame,fresh});
   check(errors.length===0,'film_browser_page_error:'+JSON.stringify(errors));
   check(blocked.length===0,'film_browser_network_blocked:'+JSON.stringify(blocked));
   const image=await stability.capture(page,frame,observation);
   observations.push({...observation,frame_sha256:hash(image)});if(onFrame)await onFrame(frame,image,observation);
   ordinal++;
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
  return {probe,device,gpu_stability:stability.finish()};
 }finally{try{await browser?.close();}finally{await server.close();}}
}
