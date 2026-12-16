import test from 'node:test';
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import {captureMethodFrames,collectDrawingExecution,validateDrawingLibraries}
  from '../../video_workbench/animation_method_host.mjs';
import * as engineRuntime from '../../video_workbench/motion_renderer/engine_runtime.mjs';

const vendor=new URL('../../video_workbench/vendor/ink-landscape/',import.meta.url);
const {version,source_revision,license,assets}=JSON.parse(readFileSync(new URL('manifest.json',vendor)));
const library={schema:'video.learning-drawing-library.v1',library_id:'ink-landscape',version,source_revision,
  license,role:'drawing',engines:['canvas'],entrypoint:'./assets/ink-landscape.mjs',assets};
const libraries={'ink-landscape':library};
const request={schema:'video.animation-method-render-request.v3',engine:'canvas',
  assets_sha256:assets,drawing_libraries:libraries};
const resources=new Map(Object.keys(assets).map(name=>['/assets/'+name,readFileSync(new URL(name,vendor))]));
const moduleSha=assets['ink-landscape.mjs'];
const sha=raw=>createHash('sha256').update(raw).digest('hex');

test('method host admits only declared Canvas drawing assets bound to an authenticated v3-v5 request',()=>{
  assert.equal(validateDrawingLibraries({},new Map()),null);
  assert.throws(()=>validateDrawingLibraries({},resources),/not_declared/);
  for(const v of [3,4,5])assert.deepEqual(validateDrawingLibraries({...request,
    schema:'video.animation-method-render-request.v'+v},resources),libraries);
  for(const change of [{engine:'three'},{engine:'html-svg'},{schema:'video.animation-method-render-request.v2'},
    {drawing_libraries:{}},{drawing_libraries:{...libraries,extra:library}},
    {drawing_libraries:{'ink-landscape':{...library,entrypoint:'./untrusted.mjs'}}},
    {assets_sha256:{...assets,'ink-landscape.mjs':'0'.repeat(64)}}]){
    assert.throws(()=>validateDrawingLibraries({...request,...change},resources),/library_invalid/);
  }
  for(const name of resources.keys()){
    const changed=new Map(resources);
    changed.delete(name);
    assert.throws(()=>validateDrawingLibraries(request,changed),/asset_changed/);
    changed.set(name,Buffer.from('changed'));
    assert.throws(()=>validateDrawingLibraries(request,changed),/asset_changed/);
  }
});

test('method V8 coverage verifies source bytes and combines function ranges across reloads',async()=>{
  const origin='http://localhost';
  const session={async send(command){
    if(command==='Debugger.getScriptSource')return {scriptSource:resources.get('/assets/ink-landscape.mjs').toString()};
    assert.equal(command,'Profiler.takePreciseCoverage');
    const functions=[{functionName:'renderCanvas',ranges:[{startOffset:23,endOffset:48,count:2}]},
      {functionName:'unreached',ranges:[{startOffset:50,endOffset:58,count:0}]}];
    return {result:[{url:origin+'/scene.js',functions},{url:origin+'/assets/ink-landscape.mjs',functions}]};
  }};
  const first=await collectDrawingExecution(session,origin,moduleSha);
  assert.deepEqual(first,[{function_name:'renderCanvas',start_offset:23,end_offset:48,call_count:2}]);
  assert.equal((await collectDrawingExecution(session,origin,moduleSha,first))[0].call_count,4);
  await assert.rejects(collectDrawingExecution(session,origin,'0'.repeat(64)),/coverage_source_changed/);
});

const {PANGHU_ANIME_PLAYWRIGHT:playwright,PANGHU_ANIME_BROWSER:executablePath,
  PANGHU_ANIME_HYPERFRAMES_DIST:hyperFramesDist,PANGHU_TEST_TEMP:temp}=process.env;
const enabled=playwright&&executablePath&&hyperFramesDist&&temp;
for(const mode of ['draw','import','native'])test('real method Canvas rendering: '+mode,{skip:!enabled},async()=>{
  const {chromium}=await import(pathToFileURL(playwright).href);
  const html=`<!doctype html><style>body{margin:0}canvas{display:block}</style>
    <canvas width="320" height="180"></canvas><script type="module">
    ${mode==='native'?'':"import * as ink from './assets/ink-landscape.mjs';"}
    const ctx=document.querySelector('canvas').getContext('2d');
    window.__animationExperiment={seek(seconds){
      const x=95+seconds*190;
      ${mode==='draw'?`
        const {result}=ink.createStrokeGroupDocument([{id:'ridge',strokes:[{id:'line',
          points:[{x:20,y:140},{x,y:50},{x:300,y:140}],options:{width:14}}]}],
          {width:320,height:180,seed:23});
        ink.renderCanvas(ctx,result,{paperTexture:0,clear:true});
      `:`
        ctx.fillStyle='white';ctx.fillRect(0,0,320,180);
        ctx.fillStyle='black';ctx.fillRect(x,40,30,90);
      `}
    }};</script>`;
  const constraints={width:320,height:180,fps:24,duration_seconds:1};
  const project={schema:'video.hyperframes-project.v1',project_id:'ink-method',...constraints,
    entry:'scene.html',scenes:[{id:'scene',start_seconds:0,duration_seconds:1,
      entry:'scene.html',source_sha256:sha(html),engine:'canvas'}]};
  const root=mkdtempSync(join(temp,'ink-method-host-'));
  try{
    const result=await captureMethodFrames({chromium,root,engineRuntime,executablePath,hyperFramesDist,
      request:{...request,constraints,project,project_sha256:sha(JSON.stringify(project)),
        legacy_bridge:true,max_evidence_bytes:16*1024*1024},
      resources:new Map(resources).set('/scene.html',Buffer.from(html))});
    assert.equal(result.frame_count,24);
    assert.notEqual(result.frames[0].sha256,result.frames[12].sha256);
    assert.equal(result.reverse_seek_verified,true);
    for(const key of ['non_monotonic_seek_verified','repeated_seek_verified','idle_frame_verified','fresh_load_verified']){
      assert.equal(result.seek_checks[key],true);
    }
    const evidence=result.drawing_library_observation;
    assert.equal(evidence.schema,'video.learning-drawing-library-observation.v1');
    assert.equal(evidence.scope,'loaded_scripts_not_api_calls_or_visual_application');
    assert.deepEqual(evidence.drawing_libraries,libraries);
    assert.deepEqual(evidence.loaded_libraries,mode==='native'?[]:['ink-landscape']);
    assert.equal(evidence.api_execution.schema,'video.learning-drawing-api-execution.v1');
    assert.equal(evidence.api_execution.scope,'v8_executed_functions_not_visual_application');
    assert.equal(evidence.api_execution.module_sha256,moduleSha);
    if(mode==='draw'){
      const draw=evidence.api_execution.functions.find(row=>row.function_name==='renderCanvas');
      const seeks=result.seek_checks.probes.filter(probe=>probe.kind!=='idle').length;
      assert.ok(draw?.call_count>=result.frame_count+1+seeks);
    }else assert.deepEqual(evidence.api_execution.functions,[]);
  }finally{rmSync(root,{recursive:true,force:true});}
});
