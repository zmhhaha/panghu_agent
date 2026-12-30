// GPU lane for trusted local HyperFrames packages. No browser options are supplied by authored content.
import {readFileSync} from 'node:fs';
import {createHash} from 'node:crypto';
import {probeStableBrowser} from './film_stability.mjs';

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

export async function probeGpuFilmBrowser(options) {
 const resources=new Map(options.verified.resources);
 const key='/host/'+guardName;
 const guard=gpuRealmGuard(resources.get(key));
 resources.set(key,guard);
 const out=await probeStableBrowser({...options,verified:{...options.verified,resources},launch:launchGpuBrowser});
 Object.assign(out.device,{source_guard_sha256:hash(original),gpu_guard_sha256:hash(guard)});
 return out;
}
