import test from 'node:test';
import { gpuFallbackLabel } from '../../video_workbench/web/production-local-previews.mjs';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createProductionRunRequest, createProductionRunsPanel, productionRunErrorLabel, productionRunUnresolved,
  currentProductionRun, productionRunDraftReady, productionRunActualSeconds } from '../../video_workbench/web/production-runs.mjs';

const html = await readFile(new URL('../../video_workbench/web/index.html', import.meta.url), 'utf8');
test('GPU diagnostics show differences and correlation without exposing renderer output', () => {
  const job_id = 'a'.repeat(32);
  const diagnostic = { schema:'video.render-failure.v1', code:'film_capture_repeat_mismatch',
    stage:'capture', comparison:'repeat', frame:0, changed_pixels:23, max_delta:208, stderr:'untrusted' };
  const label = gpuFallbackLabel({job_id, error:'render_failed', diagnostic});
  for (const expected of [job_id, '已转交服务器', '重新绘制', '第 0 帧', '23 像素', '208/255']) {
    assert.ok(label.includes(expected));
  }
  assert.ok(!label.includes('untrusted'));
  assert.equal(gpuFallbackLabel({job_id:'invalid'}), '');
  assert.match(gpuFallbackLabel({job_id, error:'claim_timeout'}), /未及时领取/);
});
class Element {
  constructor(tag = 'div') { this.tagName = tag; this.children = []; this.listeners = new Map(); this.content = ''; this.value = ''; this.hidden = false; this.disabled = false; this.paused = true; this.pauses = 0; }
  set textContent(value) { this.content = String(value); this.children = []; }
  get textContent() { return [this.content, ...this.children.map(node => node.textContent)].join('\n'); }
  set innerHTML(value) { throw new Error(`Executable markup forbidden: ${value}`); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this.content = ''; }
  replaceChild(node, old) { const index = this.children.indexOf(old); assert.ok(index >= 0); this.children[index] = node; }
  setAttribute(name, value) { this[name] = value; }
  removeAttribute(name) { delete this[name]; }
  pause() { this.paused = true; this.pauses++; }
  addEventListener(name, callback) { if (!this.listeners.has(name)) this.listeners.set(name, []); this.listeners.get(name).push(callback); }
  async emit(name) { for (const callback of this.listeners.get(name) ?? []) await callback({ type:name,target:this, preventDefault() {} }); }
}
const project = (id = 'p1') => ({ id, revision:4, script:'保留的原始总文稿。', speech_settings:{voice:'zm_yunjian'},
  joint_plan:{version_id:'approved-plan'}, scenes:[{id:`${id}-scene`,title:'示例段落',narration:'旁白',head_audio_version_id:null,head_version_id:null}] });
const run = (fields = {}) => ({id:'run-1',project_id:'p1',joint_plan_version_id:'approved-plan',request_key:'production-run:test-key',
  status:'queued',phase:'audio',voice:'zm_yunjian',items:[{scene_id:'p1-scene',title:'示例段落',status:'queued'}],
  review_status:'not_reviewed',selection:'draft_only',created_at:1,...fields});
function harness() {
  const nodes = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(match=>[match[1],new Element()]));
  const $ = id => { assert.ok(nodes.has(id),id); return nodes.get(id); };
  const state = {context:{project:project(),epoch:1,enabled:true,unsaved:false,projectBusy:false,settings:{speech_voices:[{id:'zm_yunjian',name:'云健'}]}},
    calls:[],errors:[],successes:[],data:{runs:[]},gitData:{available:false,bases:[],previews:[]},
    selectionData:null,refreshes:0,transport:null,gitTransport:null,selectionTransport:null,refreshAction:null,changes:0,plays:0};
  let gitKey = 0, selectionKey = 0, studyKey = 0;
  const panel = createProductionRunsPanel({document:{getElementById:$,createElement:tag=>new Element(tag)},getContext:()=>state.context,
    makeStudyKey:()=> 'study-key:' + ++studyKey, confirmPublish:message=>{
      state.publishMessage=message;
      return state.confirmPublish === true;
    },
    makeDirectionKey:()=> 'director:'+ ++studyKey,
    confirmAbandon:()=>state.confirmAbandon === true,
    request:async(path,options={})=>{
      state.calls.push({path,options});
      if (path.includes('/production-workspace/git-previews')) {
        return state.gitTransport ? state.gitTransport(path,options) : structuredClone(state.gitData);
      }
      if (path.endsWith('/production-selection')) {
        return state.selectionTransport ? state.selectionTransport(path,options) : structuredClone(state.selectionData);
      }
      return state.transport ? state.transport(path,options) : structuredClone(state.data);
    },
    refresh:async()=>{state.refreshes++;await state.refreshAction?.();},onError:error=>state.errors.push(error),onSuccess:value=>state.successes.push(value),
    onChange:()=>state.changes++,onMediaPlay:()=>state.plays++,makeRequestKey:()=> 'production-run:test-key',
    makeGitRequestKey:()=> 'git-preview:key-' + ++gitKey,makeSelectionRequestKey:()=> 'selection:key-' + ++selectionKey});
  return {state,panel,$,load:()=>panel.load(state.context.project.id,state.context.epoch)};
}
const posts = h => h.state.calls.filter(row=>row.options.method==='POST');

const studiesPath = '/api/v1/projects/p1/character-studies';
const study = (props={}) => ({
  id:'study-a', status:'completed', brief:'短头发，宽外套。',
  candidates:['sun','snow'].map((id, i) => ({id,label:'候选'+i,
    geometry:{passed:true},review:{passed:!i,summary:'看动作',issues:i?['衣袖太长']:[]},
    media_url:studiesPath+'/study-a/'+id+'/video',poster_url:studiesPath+'/study-a/'+id+'/poster'})),
  ...props,
});
const lookup = (parent,tag) => parent.children.find(n=>n.tagName===tag);
const publish = parent => parent.children.find(n=>n.textContent==='发布到视频仓库');
async function openCharacterPanel(h, items=[]) {
  h.state.context.workflowView='shots';
  await h.load();
  h.panel.render();
  assert.equal(h.$('character-studies').hidden,false);
  assert.equal(h.state.calls.some(row=>row.path===studiesPath),false);
  h.state.transport = () => ({items});
  h.$('character-studies').open = true;
  await h.$('character-studies').emit('toggle');
}

test('character study is opt-in in visual planning and does not start production or publish', async () => {
  const h=harness();
  Object.assign(h.state.context,{workflowView:'plan',workflowPlanning:'writing'});
  h.panel.render();
  assert.equal(h.$('character-studies').hidden,true);
  h.state.context.workflowPlanning='visuals';
  h.panel.render();
  assert.equal(h.$('character-studies').hidden,false);
  h.state.transport=()=>({items:[]});
  h.$('character-studies').open=true;
  await h.$('character-studies').emit('toggle');
  assert.equal(h.$('character-create').disabled,true);
  h.$('character-brief').value='  一个新角色  ';
  await h.$('character-brief').emit('input');
  h.state.transport=()=>study();
  await h.$('character-create').emit('click');
  assert.equal(posts(h).length,1);
  assert.deepEqual(posts(h)[0],{path:studiesPath,options:{method:'POST',body:{brief:'一个新角色',count:2},idempotencyKey:'study-key:1'}});
  const [ok,failed]=h.$('character-candidates').children;
  assert.equal(lookup(ok,'video').poster,study().candidates[0].poster_url);
  assert.match(failed.textContent,/衣袖太长/);
  assert.ok(publish(ok));
  assert.equal(publish(failed),undefined);
  assert.equal(h.$('production-character-choice').hidden,true);
  h.state.context.workflowPlanning='recording';
  h.panel.render();
  assert.equal(h.$('character-studies').hidden,true);
  assert.equal(h.$('character-studies').open,false);
});

const drawing = () => study({mode:'artwork', candidates:study().candidates.map(c => ({
  ...c, kind:'artwork', media_url:undefined
}))});
const performanceStudy = () => study({id:'performance-a', mode:'perform', base_candidate_id:'sun',
  candidates:[{...study().candidates[0], id:'perform-1', kind:'performance', artwork_candidate_id:'sun'}]});
const action = (parent,text) => parent.children.find(n=>n.tagName==='button' && n.textContent===text);

const localPath = '/api/v1/production-runs/run-1/local-previews';
const localJob = overrides => ({id:'local-x', run_id:'run-1', index:1, version_id:'b', versions:['a','b'],
  mode:'cut', status:'completed', video_url:localPath+'/local-x/video',
  frame_window:{start_frame:128,end_frame:272}, ...overrides});
async function localPreviewHarness() {
  const h = harness();
  h.state.context.workflowView = 'shots';
  h.production = run({current:true, status:'running', renderer_mode:'hyperframes-film',
    production_timeline:{segments:[{start_frame:0,end_frame:200},{start_frame:200,end_frame:500}],total_frames:500},
    items:[{scene_id:'s1',module_version_id:'a'},{scene_id:'s2',module_version_id:'b'}],
    shot_pipeline:{enabled:true, candidate:{index:1,status:'ready'}, handoffs:[
      {index:1,status:'check',shared_count:0,image_count:2,detail:'<script>check</script>'}]}});
  h.state.data.runs = [h.production];
  h.card = () => h.$('production-run-items').children[1];
  h.preview = () => h.card().children.find(row => row.className === 'local-preview');
  await h.load();
  h.root = h.preview();
  h.bar = lookup(h.root,'div');
  return h;
}

test('local ranges respect scene boundaries, retain playback on refresh and are distinct from formal review', async () => {
  const h = await localPreviewHarness();
  assert.equal(h.state.calls.some(c => c.path.includes('local-previews')),false);
  assert.match(h.card().textContent,/提前创作 · 候选已生成/);
  assert.match(h.card().textContent,/请核对跨场素材 · <script>check<\/script>/);
  assert.match(h.root.textContent,/不计入正式预演/);
  h.state.transport = (path,options) => path !== localPath ? h.state.data : options.method === 'POST'
    ? localJob({mode:'range',frame_window:{start_frame:190,end_frame:225}})
    : {items:[localJob({versions:['prev','b']}),localJob({index:0}),localJob({run_id:'old'})]};
  h.root.open = true;
  await h.root.emit('toggle');
  const video = lookup(h.root,'video'), [a,b] = h.bar.children.map(label => lookup(label,'input'));
  assert.equal(video.hidden,true);
  assert.deepEqual([a.value,b.value],['200','344']);
  const button = action(h.bar,'预览所选区间');
  for (const [start,end] of [[80,200],[201,501],[1,290],[220,220],[222.5,250],['',211]]) {
    a.value = String(start); b.value = String(end); await button.emit('click');
    assert.match(h.root.textContent,/区间须覆盖本段/);
  }
  assert.equal(posts(h).length,0);
  a.value = '190'; b.value = '225'; await button.emit('click');
  assert.deepEqual(posts(h),[{path:localPath,options:{method:'POST',idempotencyKey:'production-run:test-key',
    body:{index:1,version_id:'b',mode:'range',start_frame:190,end_frame:225}}}]);
  assert.equal(video.src,localPath+'/local-x/video');
  assert.equal(video.hidden,false);
  await video.emit('play');
  assert.equal(h.state.plays,1);
  const before = video.pauses;
  h.production.shot_pipeline.handoffs = [{index:1,status:'shared',shared_count:2}];
  await h.load();
  assert.equal(h.root,h.preview());
  assert.match(h.card().textContent,/跨场复用 2 项素材/);
  assert.equal(a.value,'190');
  assert.equal(before,video.pauses);
  await h.$('production-run-video').emit('play');
  assert.ok(video.pauses > before);
  h.production.items[0].module_version_id = 'new';
  await h.load();
  assert.notEqual(h.root,h.preview());
  assert.equal(video.src,undefined);
  await button.emit('click');
  assert.equal(posts(h).length,1);
});

test('cut preview polls only its own job, supports cancel and stops polling after close', async t => {
  const h = await localPreviewHarness();
  let poll;
  t.mock.method(globalThis,'setTimeout', fn => { poll = fn; return 99; });
  t.mock.method(globalThis,'clearTimeout', id => { if (id === 99) poll = undefined; });
  h.state.transport = (path,options) => path.endsWith('/cancel') ? localJob({status:'cancelling'})
    : path !== localPath ? localJob({status:'cancelled'})
    : options.method === 'POST' ? localJob({status:'queued'}) : {items:[]};
  h.root.open = true;
  await h.root.emit('toggle');
  const cut = action(h.bar,'预览与上段衔接'), cancel = action(h.bar,'取消局部预览');
  await cut.emit('click');
  assert.deepEqual(posts(h)[0].options.body,{index:1,version_id:'b',mode:'cut'});
  assert.equal(cut.disabled,true);
  assert.equal(typeof poll,'function');
  await cancel.emit('click');
  assert.equal(posts(h)[1].path,localPath+'/local-x/cancel');
  assert.equal(cancel.disabled,true);
  assert.match(h.root.textContent,/取消中/);
  await poll();
  assert.equal(h.state.calls.at(-1).path,localPath+'/local-x');
  assert.equal(cut.disabled,false);
  assert.match(h.root.textContent,/已取消/);
  assert.equal(poll,undefined);
  await cut.emit('click');
  h.root.open = false; await h.root.emit('toggle');
  assert.equal(poll,undefined);
});

test('local previews reject late responses, unconfirmed status and actions from history', async () => {
  const h = await localPreviewHarness();
  h.state.transport = () => { throw new Error('offline'); };
  h.root.open = true;
  await h.root.emit('toggle');
  assert.match(h.root.textContent,/刷新状态后重试/);
  const cut = action(h.bar,'预览与上段衔接');
  assert.equal(cut.disabled,true);
  h.state.transport = () => ({items:[]});
  await action(h.bar,'刷新状态').emit('click');
  let resolve;
  h.state.transport = () => new Promise(done => {resolve = done;});
  const pending = cut.emit('click');
  h.state.context.workflowView = 'history';
  h.panel.render();
  resolve(localJob());
  await pending;
  assert.equal(h.preview(),undefined);
  assert.equal(lookup(h.root,'video').src,undefined);
  await cut.emit('click');
  assert.equal(posts(h).length,1);
  h.state.context.workflowView = 'shots';
  h.state.context.readOnly = true;
  h.panel.render();
  assert.equal(h.preview(),undefined);
});

const directionJob = (overrides={}) => ({
  id:'f'.repeat(32), status:'ready', phase:'ready', current:true, version:'approved-plan',
  intent:{brief:'温暖的教室',lead:'短发',publish_cast:false}, ...overrides,
});
const directedPlan = (depth = 'performance') => ({
  depth, reason:'沿用版式', sha256:'d'.repeat(64), lead:depth==='performance'?'短发学生':'',
  plan:{guide:{style:'晨光',continuity:'保持朝右',assets:depth==='direct'?[]:[{id:'pen',kind:'prop',brief:'铅笔'}]},
    scenes:[{actor:depth==='performance',action:'拿起铅笔',blocking:'先走两步',shots:[{at:0,camera:'全景'},{at:.45,camera:'手部特写'}],
      uses:depth==='direct'?[]:['pen'],handoff:'看向窗外'}]},
});

async function openDirectionPanel(h, items=[], depth='performance', mode='manual') {
  h.state.context.workflowView='assets';
  h.state.context.project.workflow_mode=mode;
  h.state.context.project.joint_plan.direction=directedPlan(depth);
  h.state.context.project.scenes[0].joint_plan={rendering_choices:{options:[{engine:'canvas'}]}};
  h.state.transport=path=>path.endsWith('/directions')?{items}:h.state.data;
  await h.load();
  h.panel.render();
  assert.equal(h.$('film-direction').hidden,false);
  assert.equal(h.$('character-independent').hidden,true);
  h.$('film-direction').open=true;
  await h.$('film-direction').emit('toggle');
}
async function closeDirectionPanel(h){
  h.$('film-direction').open=false;
  await h.$('film-direction').emit('toggle');
}

test('Canvas sheets and two reviews never release a character without a separate decision', async () => {
  const h=harness(), waiting=directionJob({status:'awaiting_review',phase:'canvas_review',
    intent:{creation_method:'canvas-author',publish_cast:false},canvas_images:{blind:'b',context:'c'},
    review_sha256:'b'.repeat(64),character_sha256:'c'.repeat(64),
    canvas_review:{passed:true,blind:{summary:'第一眼印象',issues:[]},context:{summary:'实景成立',issues:[]}}});
  await openDirectionPanel(h,[waiting]);
  assert.equal(h.$('canvas-sheets').hidden,false);
  assert.doesNotMatch(h.$('canvas-sheets').textContent,/补帧|补看/);
  assert.equal(h.$('canvas-sheets').children.filter(n=>n.tagName==='a').length,2);
  assert.equal(h.$('canvas-release').hidden,false);
  assert.equal(posts(h).length,0);
  assert.equal(h.$('start-production-run').disabled,true);
  h.state.transport=()=>({...waiting,phase:'canvas_publication',status:'active'});
  await h.$('canvas-release').emit('click');
  assert.equal(posts(h).length,0);
  h.state.confirmAbandon=true;
  await h.$('canvas-release').emit('click');
  assert.deepEqual(posts(h).map(r=>r.options.body),[{approve:true,
    review_sha256:waiting.review_sha256,character_sha256:waiting.character_sha256}]);
  assert.equal(h.$('canvas-release').hidden,true);
  await closeDirectionPanel(h);
});

test('Canvas supplement preview, frames and recheck arrive independently without authorizing release', async () => {
  const h=harness(), job=directionJob({status:'active',phase:'canvas_supplement',
    intent:{creation_method:'canvas-author',publish_cast:false},canvas_images:{blind:'b',context:'c'},
    review_sha256:'b'.repeat(64),character_sha256:'c'.repeat(64),
    canvas_review:{passed:false,context:{summary:'需补看开场和结尾',issues:[]}}});
  await openDirectionPanel(h,[job]);
  const sheets=h.$('canvas-sheets'), refresh=()=>h.$('direction-refresh').emit('click');
  const links=()=>sheets.children.filter(n=>n.tagName==='a');
  assert.match(h.$('direction-status').textContent,/正在生成补看图/);
  assert.equal(links().length,2);
  assert.equal(h.$('direction-canvas').hidden,true);
  assert.equal(h.$('canvas-release').hidden,true);
  // Each poll supplies a new snapshot, even before the review digest changes.
  h.state.transport=()=>({items:[structuredClone(job)]});
  job.canvas_review.supplement_frames=[0,29,187];
  await refresh();
  assert.match(sheets.textContent,/补看帧号 · 0、29、187/);
  assert.equal(links().length,2);
  job.phase='canvas_recheck';
  job.canvas_images.supplement='s';
  await refresh();
  assert.match(h.$('direction-status').textContent,/补帧复核中/);
  assert.equal(links().length,3);
  const link=links()[2];
  assert.equal(link.href,'/api/v1/projects/p1/directions/'+job.id+'/canvas/supplement.png');
  assert.equal(lookup(link,'img').src,link.href);
  assert.equal(lookup(link,'img').alt,'补帧复核');
  assert.equal(link.rel,'noopener');
  await refresh();
  assert.equal(links()[2],link);
  job.status='awaiting_review';
  job.phase='canvas_review';
  job.canvas_review.supplement={summary:'开场能够辨认',issues:['尾帧需确认']};
  await refresh();
  assert.match(sheets.textContent,/需补看开场和结尾[\s\S]*开场能够辨认[\s\S]*尾帧需确认/);
  assert.equal(h.$('canvas-release').hidden,true);
  assert.equal(h.$('start-production-run').disabled,true);
  job.canvas_review.passed=true;
  job.canvas_review.supplement={summary:'首尾动作完整',issues:[]};
  job.review_sha256='a'.repeat(64);
  await refresh();
  assert.equal(h.$('canvas-release').hidden,false);
  assert.match(h.$('direction-status').textContent,/补帧复核通过，待你确认定型/);
  assert.doesNotMatch(sheets.textContent,/尾帧需确认/);
  assert.equal(posts(h).length,0);
  assert.equal(h.$('start-production-run').disabled,true);
  await closeDirectionPanel(h);
});

test('a failed Canvas supplement preserves the original review and shows no missing image or empty frames', async () => {
  const h=harness(), job=directionJob({status:'awaiting_review',phase:'canvas_review',
    review_sha256:'b'.repeat(64),canvas_images:{blind:'b',context:'c'},
    canvas_review:{passed:false,context:{summary:'需要查看结尾',issues:[]},
      supplement_frames:[],supplement_error:'direction_canvas_timeout'}});
  await openDirectionPanel(h,[job]);
  const sheets=h.$('canvas-sheets');
  assert.match(sheets.textContent,/需要查看结尾[\s\S]*补看未完成.*direction_canvas_timeout/);
  assert.doesNotMatch(sheets.textContent,/补看帧号/);
  assert.equal(sheets.children.filter(n=>n.tagName==='a').length,2);
  assert.equal(h.$('canvas-release').hidden,true);
  assert.equal(h.$('direction-abandon').hidden,false);
  assert.equal(posts(h).length,0);
  await closeDirectionPanel(h);
});

test('adopted direction is displayed without a new brief or opt-in, only a lead needs a cast job', async () => {
  assert.doesNotMatch(html,/id="(?:direction-brief|direction-lead|new-direction-[^"]+)"/);
  for (const depth of ['assets','direct']) {
    const h=harness();
    h.state.data.runs=[run({id:'old',staged_plan:true,renderer_mode:'hyperframes-film',
      joint_plan_version_id:'old',status:'completed'})];
    await openDirectionPanel(h,[],depth);
    assert.equal(h.state.calls.some(row=>row.path.endsWith('/directions')),false);
    assert.equal(h.$('direction-performance').hidden,true);
    assert.match(h.$('direction-detail').textContent,/沿用版式[\s\S]*晨光[\s\S]*先走两步[\s\S]*45% · 手部特写/);
    assert.match(h.$('start-production-run').textContent,/导演方案试制第一段/);
    assert.equal(h.$('production-team-budget').disabled,false);
    if(depth==='assets') h.$('production-team-budget').value='5';
    h.state.transport=()=>run();
    await h.panel.start();
    assert.deepEqual(posts(h).map(row=>row.options.body),[{expected_revision:4,joint_plan_version_id:'approved-plan',
      production_scope:{mode:'trial'},...(depth==='assets'?{layer_team_budget:5}:{})}]);
  }
});

test('cross-segment references require explicit production opt-in', async () => {
  for (const enabled of [false, true]) {
    const h = harness();
    await openDirectionPanel(h, [], 'direct');
    h.$('production-creative-inheritance').checked = enabled;
    h.state.transport = () => run();
    await h.panel.start();
    assert.deepEqual(posts(h)[0].options.body, {
      expected_revision: 4, joint_plan_version_id: 'approved-plan', production_scope: { mode: 'trial' },
      ...(enabled ? { creative_inheritance: true } : {}),
    });
  }
});

test('a lead blocks trial until a rehearsal is published, with separate consent for automatic Git publication', async () => {
  for(const allowed of [false,true]) {
    const h=harness();
    await openDirectionPanel(h);
    assert.equal(h.$('direction-create').disabled,false);
    assert.equal(h.$('direction-publish').checked,false);
    assert.equal(h.$('start-production-run').disabled,true);
    await h.panel.start();
    assert.equal(posts(h).length,0);
    h.$('direction-publish').checked=allowed;
    h.state.transport=()=>directionJob({status:'active',phase:'artwork'});
    await h.$('direction-create').emit('click');
    await closeDirectionPanel(h);
    assert.deepEqual(posts(h),[{path:'/api/v1/projects/p1/directions',options:{method:'POST',
      body:{publish_cast:allowed,expected_revision:4},idempotencyKey:'director:1'}}]);
    assert.equal(h.$('direction-create').disabled,true);
    assert.equal(h.$('direction-publish').checked,false);
    assert.equal(h.$('start-production-run').disabled,true);
  }
});

test('manual Canvas studies require separate consent, cannot publish, and stop at review', async () => {
  assert.match(html,/id="direction-canvas-approve"[^>]*>[^<]*一次自绘及预览、两次独立评价。若实景复核仅要求补看，最多追加一次局部预览和抽帧、一次评价/);
  const h=harness(), drawing=directionJob({status:'active',phase:'canvas_author',
    intent:{creation_method:'canvas-author',publish_cast:false}});
  await openDirectionPanel(h);
  const approve=h.$('direction-canvas-approve'), draw=h.$('direction-canvas-create');
  assert.equal(h.$('direction-canvas').hidden,false);
  assert.equal(approve.checked,false);
  await draw.emit('click');
  assert.equal(posts(h).length,0);
  h.$('direction-publish').checked=true;
  approve.checked=true;
  await approve.emit('change');
  assert.equal(h.$('direction-publish').checked,false);
  assert.equal(h.$('direction-create').disabled,true);
  assert.equal(draw.disabled,false);
  assert.equal(posts(h).length,0);
  h.state.transport=()=>drawing;
  await draw.emit('click');
  assert.match(h.$('direction-status').textContent,/自绘试画中/);
  assert.equal(approve.checked,false);
  assert.deepEqual(posts(h).map(row=>row.options.body),
    [{expected_revision:4,creation_method:'canvas-author',approve_canvas:true,approve_review:true,
      approve_supplement:true,publish_cast:false}]);
  const waiting={...drawing,status:'awaiting_review',phase:'canvas_review'};
  h.state.transport=()=>({items:[waiting]});
  await h.$('direction-refresh').emit('click');
  assert.match(h.$('direction-status').textContent,/待审阅.*不能发布/);
  assert.equal(h.$('direction-abandon').hidden,false);
  assert.equal(h.$('direction-cast').hidden,true);
  assert.equal(h.$('direction-create-fields').hidden,true);
  assert.equal(h.$('start-production-run').disabled,true);
  await h.panel.start();
  await h.$('direction-abandon').emit('click');
  assert.equal(posts(h).length,1);
  h.state.confirmAbandon=true;
  h.state.transport=()=>({...waiting,status:'abandoned'});
  await h.$('direction-abandon').emit('click');
  assert.equal(posts(h)[1].path,'/api/v1/projects/p1/directions/'+waiting.id+'/abandon');
  assert.equal(h.$('direction-create').disabled,false);
  assert.equal(draw.disabled,true);
  await closeDirectionPanel(h);
});

test('Canvas retry is manual and keeps the same idempotency key', async () => {
  const h=harness();
  await openDirectionPanel(h);
  const approve=h.$('direction-canvas-approve'), draw=h.$('direction-canvas-create');
  approve.checked=true;
  await approve.emit('change');
  h.state.transport=()=>{throw Error('lost');};
  await draw.emit('click');
  assert.match(h.$('direction-error').textContent,/刷新试演记录/);
  h.state.transport=()=>({items:[]});
  await h.$('direction-refresh').emit('click');
  assert.equal(posts(h).length,1);
  h.state.transport=()=>directionJob({status:'active',phase:'canvas_author'});
  await draw.emit('click');
  assert.deepEqual(posts(h).map(row=>row.options.idempotencyKey),['director:1','director:1']);
  await closeDirectionPanel(h);
});

test('automatic, late-appearing, non-Canvas or already cast roles cannot submit a Canvas study', async () => {
  for (const reason of ['automatic','late','ready','svg']) {
    const h=harness();
    await openDirectionPanel(h,reason==='ready'?[directionJob()]:[],'performance',
      reason==='automatic'?'automatic':'manual');
    if (reason==='late') {
      h.state.context.project.joint_plan.direction.plan.scenes[0].actor=false;
      h.panel.render();
    }
    if (reason==='svg') {
      h.state.context.project.scenes[0].joint_plan.rendering_choices.options=[{engine:'html-svg'}];
      h.panel.render();
    }
    assert.equal(h.$('direction-canvas').hidden,true);
    h.$('direction-canvas-approve').checked=true;
    await h.$('direction-canvas-create').emit('click');
    assert.equal(posts(h).length,0);
    await closeDirectionPanel(h);
  }
});

test('the newest current ready cast starts a trial by default and excludes actors, teams and old footage', async () => {
  const h=harness(), job=directionJob();
  h.state.context.project.joint_plan.scene_adaptation={status:'ready'};
  h.state.data.runs=[run({id:'old',staged_plan:true,renderer_mode:'hyperframes-film',
    joint_plan_version_id:'old',status:'completed'})];
  await openDirectionPanel(h,[directionJob({id:'invalid',current:false}),job,directionJob({id:'older'})]);
  const choice=h.$('production-direction');
  assert.deepEqual(choice.children.map(n=>n.value),[job.id,'older']);
  assert.equal(choice.value,job.id);
  assert.equal(h.$('production-team-budget').disabled,true);
  assert.equal(h.$('production-character').disabled,true);
  assert.equal(h.$('start-production-run').disabled,false);
  h.state.transport=()=>run();
  await h.panel.start();
  assert.deepEqual(posts(h).map(row=>row.options.body),[{expected_revision:4,joint_plan_version_id:'approved-plan',
    direction_id:job.id,production_scope:{mode:'trial'}}]);
});

test('the director explains a missing review release and uncertain paid outcomes', async () => {
  for (const [error,message] of [['evaluation_skill_release_missing',/十一项技能目录/],
                                ['art_studio_submission_pending',/避免重复计费/]]) {
    const h=harness();
    await openDirectionPanel(h,[directionJob({status:'failed',phase:'artwork',error})]);
    assert.match(h.$('direction-status').textContent,message);
    assert.equal(h.$('start-production-run').disabled,true);
    assert.equal(posts(h).length,0);
  }
});

test('an invalidated manual cast choice never silently switches characters or starts full production', async () => {
  const h=harness(), job=directionJob(), other=directionJob({id:'other'});
  await openDirectionPanel(h,[job,other]);
  const pick=h.$('production-direction');
  pick.value=other.id;
  await pick.emit('change');
  h.state.transport=()=>({items:[job,{...other,current:false}]});
  await h.$('direction-refresh').emit('click');
  assert.equal(h.$('production-direction-choice').hidden,false);
  assert.equal(h.$('start-production-run').disabled,true);
  await h.panel.start();
  assert.equal(posts(h).length,0);
  pick.value=job.id;
  await pick.emit('change');
  assert.equal(h.$('start-production-run').disabled,false);
});

test('automatic projects can inspect and manually publish the exact rehearsal without creating, abandoning or starting a run', async () => {
  const h=harness();
  await openDirectionPanel(h,[directionJob({phase:'publication',status:'active',perform_id:'performance-a'})],'performance','automatic');
  assert.equal(h.$('production-direction-choice').hidden,true);
  assert.equal(h.$('direction-cast').hidden,false);
  assert.equal(h.$('direction-abandon').hidden,true);
  assert.equal(h.$('direction-create-fields').hidden,true);
  assert.match(h.$('direction-status').textContent,/发布后自动继续/);
  h.state.transport=()=>({items:[drawing(),performanceStudy()]});
  await h.$('direction-cast').emit('click');
  await closeDirectionPanel(h);
  assert.equal(h.$('character-history').value,'performance-a');
  await h.panel.start();
  assert.equal(posts(h).length,0);
  const release=publish(h.$('character-candidates').children[0]);
  assert.ok(release);
  h.state.confirmPublish=true;
  h.state.transport=()=>({...performanceStudy(),selected_candidate_id:'perform-1'});
  await release.emit('click');
  assert.match(h.state.publishMessage,/自动继续制作/);
  assert.deepEqual(posts(h).map(({path,options})=>[path,options.body]),[
    [studiesPath+'/performance-a/publish',{candidate_id:'perform-1'}]]);
});

test('only a pending manual release can be abandoned after explicit confirmation', async () => {
  const h=harness(), waiting=directionJob({phase:'publication',status:'active',perform_id:'performance-a'});
  await openDirectionPanel(h,[waiting]);
  const abandon=h.$('direction-abandon');
  assert.equal(abandon.hidden,false);
  await abandon.emit('click');
  assert.equal(posts(h).length,0);
  h.state.confirmAbandon=true;
  h.state.transport=()=>({...waiting,status:'abandoned'});
  await abandon.emit('click');
  assert.deepEqual(posts(h),[{path:'/api/v1/projects/p1/directions/'+waiting.id+'/abandon',
    options:{method:'POST',body:{},idempotencyKey:'director:1'}}]);
  assert.equal(abandon.hidden,true);
  assert.equal(h.$('direction-cast').hidden,true);
  assert.match(h.$('direction-status').textContent,/已保留/);
  assert.equal(h.$('direction-create').disabled,false);
  await abandon.emit('click');
  assert.equal(posts(h).length,1);
  for(const job of [{...waiting,status:'working'},{...waiting,intent:{...waiting.intent,publish_cast:true}}]){
    h.state.transport=()=>({items:[job]});
    await h.$('direction-refresh').emit('click');
    assert.equal(abandon.hidden,true);
  }
  await closeDirectionPanel(h);
});

test('pixel artwork stops at the candidates until an approved design is explicitly chosen', async () => {
  const h=harness();
  await openCharacterPanel(h);
  assert.match(html,/分别消耗额度/);
  assert.equal(h.$('character-draw').disabled,true);
  h.$('character-brief').value='  '+study().brief+' ';
  await h.$('character-brief').emit('input');
  h.state.transport=()=>drawing();
  await h.$('character-draw').emit('click');
  assert.deepEqual(posts(h).map(row=>row.options.body),[{brief:study().brief,count:2,mode:'artwork'}]);
  assert.match(h.$('character-history').textContent,/像素原画/);
  const [first,second]=h.$('character-candidates').children;
  assert.equal(lookup(first,'video'),undefined);
  assert.doesNotMatch(first.textContent,/视频暂不可用|姿态拼图|发布到视频仓库/);
  assert.match(first.textContent,/审美评价 通过/);
  assert.match(second.textContent,/审美评价 需修改/);
  const img=lookup(lookup(first,'a'),'img');
  assert.equal(img.src,drawing().candidates[0].poster_url);
  assert.equal(action(first,'选定此款并开始试演').disabled,true);
  await img.emit('load');
  assert.equal(action(second,'选定此款并开始试演'),undefined);
  assert.ok(action(second,'只修订原画'));
  assert.equal(h.$('production-character-choice').hidden,true);
  h.$('character-brief').value='随后的另一个角色';
  h.state.transport=()=>performanceStudy();
  await action(first,'选定此款并开始试演').emit('click');
  assert.deepEqual(posts(h)[1],{path:studiesPath,options:{method:'POST',idempotencyKey:'study-key:2',
    body:{mode:'perform',brief:study().brief,count:1,base_candidate_id:'sun'}}});
  const [movie]=h.$('character-candidates').children;
  assert.match(movie.textContent,/沿用第 1 次.*候选0/);
  assert.match(movie.textContent,/表演评价 通过/);
  assert.ok(lookup(movie,'video'));
  assert.ok(publish(movie));
  assert.equal(posts(h).length,2);
  assert.equal(h.$('production-character-choice').hidden,true);
});

test('story beat is scoped to the chosen artwork and editable on rehearsal revisions', async () => {
  const h=harness(), source=drawing(), story='先看远处的笔，走近后再拿起';
  await openCharacterPanel(h,[source]);
  const first=h.$('character-candidates').children[0];
  const field=card=>lookup(lookup(lookup(card,'div'),'label'),'textarea');
  const input=field(first);
  assert.equal(input.maxLength,1600);
  input.value='  '+story+'  ';
  await input.emit('input');
  await lookup(lookup(first,'a'),'img').emit('load');
  h.state.transport=()=>({...performanceStudy(),story_action:story});
  await action(first,'选定此款并开始试演').emit('click');
  assert.deepEqual(posts(h)[0].options.body,{brief:source.brief, count:1, mode:'perform',
    base_candidate_id:'sun', story_action:story});
  const movie=h.$('character-candidates').children[0];
  assert.equal(field(movie).value,story);
  assert.match(h.$('character-brief-view').textContent,/先看远处/);
  field(movie).value='把笔再移远一点';
  await field(movie).emit('input');
  const feedback=lookup(lookup(movie,'label'),'textarea');
  feedback.value='走过去';
  await feedback.emit('input');
  await action(movie,'修订表演并重新试演').emit('click');
  assert.deepEqual(posts(h)[1].options.body,{brief:source.brief, count:1, mode:'perform',
    base_candidate_id:'perform-1', story_action:'把笔再移远一点', feedback:'走过去'});
});

test('art revisions create only artwork and performance revisions keep the chosen art', async () => {
  for (const [source,button,id] of [[drawing(),'只修订原画','sun'],[performanceStudy(),'修订表演并重新试演','perform-1']]) {
    const h=harness();
    await openCharacterPanel(h,[source]);
    const [first]=h.$('character-candidates').children;
    const feedback=lookup(lookup(first,'label'),'textarea');
    const revise=action(first,button);
    assert.equal(revise.disabled,true);
    feedback.value='  调下眉毛  ';
    await feedback.emit('input');
    if (source.mode==='artwork') {
      await lookup(lookup(first,'a'),'img').emit('load');
      const perform=action(first,'选定此款并开始试演');
      assert.equal(perform.disabled,true);
      await perform.emit('click');
      assert.equal(posts(h).length,0);
    }
    h.state.transport=()=>({...source,id:'revised'});
    await revise.emit('click');
    assert.deepEqual(posts(h).map(row=>row.options.body),[{brief:source.brief,count:1,mode:source.mode,
      base_candidate_id:id,feedback:'调下眉毛'}]);
  }
});

test('untrusted or unreadable artwork is never offered for rehearsal or production', async () => {
  const h=harness(), item=drawing();
  Object.assign(item.candidates[0],{media_url:study().candidates[0].media_url,poster_url:'https://other.example/avatar'});
  item.candidates[1].review.passed=true;
  await openCharacterPanel(h,[item]);
  const [first,second]=h.$('character-candidates').children;
  assert.equal(lookup(first,'a'),undefined);
  assert.equal(lookup(first,'video'),undefined);
  assert.equal(publish(first),undefined);
  assert.equal(action(first,'选定此款并开始试演'),undefined);
  const img=lookup(lookup(second,'a'),'img');
  await img.emit('error');
  const perform=action(second,'选定此款并开始试演');
  assert.equal(perform.disabled,true);
  await perform.emit('click');
  assert.equal(posts(h).length,0);
  await img.emit('load');
  assert.equal(perform.disabled,false);
  h.state.transport=()=>({items:[{...item,selected_candidate_id:'sun'}]});
  await h.$('character-refresh').emit('click');
  assert.equal(h.$('production-character-choice').hidden,true);
});

test('publishing requires confirmation, separate explicit selection and trial-only production', async () => {
  const h=harness();
  await openCharacterPanel(h,[study()]);
  const button=publish(h.$('character-candidates').children[0]);
  await button.emit('click');
  assert.equal(posts(h).length,0);
  h.state.confirmPublish=true;
  h.state.transport=()=>study({selected_candidate_id:'sun'});
  await button.emit('click');
  assert.deepEqual(posts(h),[{path:studiesPath+'/study-a/publish',options:{method:'POST',body:{candidate_id:'sun'},idempotencyKey:'study-key:1'}}]);
  const select=h.$('production-character');
  assert.equal(h.$('production-character-choice').hidden,false);
  assert.equal(select.value,'');
  select.value='sun';
  await select.emit('change');
  assert.equal(h.$('production-team-budget').disabled,true);
  assert.match(h.$('start-production-run').textContent,/第一段/);
  assert.equal(posts(h).length,1);
  h.state.transport=()=>run();
  await h.panel.start();
  assert.deepEqual(posts(h)[1].options.body,{expected_revision:4,joint_plan_version_id:'approved-plan',
    character_candidate_id:'sun',production_scope:{mode:'trial'}});
});

test('character revision uses the original study brief and keeps the retry key on lost response', async () => {
  const h=harness();
  await openCharacterPanel(h,[study()]);
  const second=h.$('character-candidates').children[1];
  const feedback=lookup(lookup(second,'label'),'textarea'), revise=lookup(second,'button');
  assert.equal(revise.disabled,true);
  h.$('character-brief').value='另一个简报';
  feedback.value='修改袖口';
  await feedback.emit('input');
  h.state.transport=()=>{throw new Error('response lost')};
  await revise.emit('click');
  assert.equal(h.$('character-error').hidden,false);
  h.state.transport=()=>study({id:'second'});
  await revise.emit('click');
  assert.deepEqual(posts(h)[0].options.body,{brief:study().brief,count:1,base_candidate_id:'snow',feedback:'修改袖口'});
  assert.deepEqual(posts(h)[0],posts(h)[1]);
  assert.equal(h.$('character-history').value,'second');
});

test('an interrupted two-direction study still offers its retained candidate and reports partial delivery', async () => {
  const h=harness();
  await openCharacterPanel(h,[study({error:'character_author_interrupted',candidates:[study().candidates[0]]})]);
  assert.match(h.$('character-history').textContent,/部分完成/);
  assert.match(h.$('character-status').textContent,/已保留 1 款/);
  assert.ok(publish(h.$('character-candidates').children[0]));
  assert.match(html,/已发布角色仅适用于 Canvas 整片工作流/);
  assert.match(productionRunErrorLabel('character_trial_required'),/Canvas/);
  assert.match(productionRunErrorLabel('character_canvas_required'),/首段没有 Canvas/);
  assert.match(productionRunErrorLabel('character_preview_prefab_conflict'),/Manim 或 Python2D/);
});

test('unconfirmed publication refreshes the reservation and permits only explicit same-candidate retry', async () => {
  const h=harness(), pair=study();
  pair.candidates[1].review={passed:true,issues:[]};
  await openCharacterPanel(h,[pair]);
  h.state.confirmPublish=true;
  h.state.transport=(_,options)=>{
    if (options.method === 'POST') throw new Error('lost');
    return {items:[{...pair,pending_candidate_id:'sun'}]};
  };
  await publish(h.$('character-candidates').children[0]).emit('click');
  assert.equal(posts(h).length,1);
  assert.match(h.$('character-status').textContent,/候选0.*重试/);
  const [reserved,other] = h.$('character-candidates').children;
  assert.doesNotMatch(other.textContent,/发布/);
  const retry=reserved.children.find(el=>el.textContent==='重试发布此款');
  assert.ok(retry);
  h.state.transport=()=>({...pair,selected_candidate_id:'sun'});
  await retry.emit('click');
  assert.deepEqual(posts(h)[0],posts(h)[1]);
  assert.equal(h.$('production-character-choice').hidden,false);
  assert.equal(h.$('production-character').value,'');
});

test('a lost publish response already committed by the service only needs a GET', async () => {
  const h=harness();
  await openCharacterPanel(h,[study()]);
  h.state.confirmPublish=true;
  h.state.transport=(_,options)=>{
    if (options.method === 'POST') throw new Error('lost');
    return {items:[study({selected_candidate_id:'sun'})]};
  };
  await publish(h.$('character-candidates').children[0]).emit('click');
  assert.equal(posts(h).length,1);
  assert.match(h.$('character-status').textContent,/已确认发布/);
  assert.equal(h.$('production-character-choice').hidden,false);
  assert.equal(h.$('production-character').value,'');
});

test('project switch ignores late results and does not carry candidate or untrusted media to another project', async () => {
  const h=harness(), bad=study();
  bad.candidates[0].media_url='https://other.example/video';
  bad.candidates[1].poster_url=studiesPath+'/../private/poster';
  await openCharacterPanel(h,[bad]);
  const [first,second]=h.$('character-candidates').children;
  assert.equal(lookup(first,'video'),undefined);
  assert.equal(lookup(second,'details'),undefined);
  let release;
  h.state.transport=()=>new Promise(resolve=>{release=resolve});
  const read=h.$('character-refresh').emit('click');
  h.state.context.project=project('p2');
  h.panel.render();
  release({items:[study({selected_candidate_id:'sun'})]});
  await read;
  assert.equal(h.$('character-candidates').children.length,0);
  assert.equal(h.$('production-character-choice').hidden,true);
  assert.equal(h.$('production-character').value,'');
});

test('an open study polls via GET, preserves the queue and refuses a failed structure preflight', async t => {
  const h=harness(), timers=new Map();
  const original={setTimeout:globalThis.setTimeout, clearTimeout:globalThis.clearTimeout};
  t.after(()=>Object.assign(globalThis,original));
  globalThis.setTimeout=fn=>{timers.set(1,fn); return 1;};
  globalThis.clearTimeout=key=>timers.delete(key);
  await openCharacterPanel(h,[study({status:'queued',candidates:[]})]);
  assert.equal(timers.size,1);
  const result=study();
  result.candidates[0].geometry={passed:false,scope:'kinematic_preflight',trials:[{frames:96},{frames:96}],
    max_length_error:5,max_target_miss:2};
  h.state.transport=()=>({items:[result]});
  await timers.get(1)();
  const candidate=h.$('character-candidates').children[0];
  assert.match(candidate.textContent,/192 帧/);
  assert.equal(publish(candidate),undefined);
  assert.equal(timers.size,0);
  assert.equal(posts(h).length,0);
});

test('starting a revised staged plan requests verified artifacts from the last finished matching batch', async () => {
  const h = harness();
  h.state.context.project.joint_plan.scene_adaptation = { status: 'ready' };
  h.state.context.project.scenes.push({ ...h.state.context.project.scenes[0], id: 'p1-last-scene' });
  const previous = run({ id: 'older-batch', joint_plan_version_id: 'prior-plan', status: 'completed',
    staged_plan: true, renderer_mode: 'hyperframes-film' });
  const finished = { ...previous, id: 'source-batch', created_at: 2 };
  h.state.data.runs = [previous, finished, { ...finished, id: 'legacy', staged_plan: false, created_at: 3 }];
  h.state.transport = (_, options) => options.method === 'POST' ? run() : h.state.data;
  await h.load();
  await h.panel.start();
  const [{ options }] = posts(h);
  assert.equal(options.body.reuse_staged_recordings_from_run_id, finished.id);
  assert.equal(options.body.reuse_staged_final_cut_from_run_id, finished.id);
  assert.equal(createProductionRunRequest(h.state.context.project,
    { audioMode:'silent', runs:[finished] }).body.reuse_staged_final_cut_from_run_id, undefined);
});

test('recording adoption uses the bound audio without legacy reuse or new speech', async () => {
  const h = harness();
  const { project } = h.state.context;
  Object.assign(project.joint_plan, { scene_adaptation: { status: 'ready' }, recording_adoption: { sha256: 'pinned' } });
  project.scenes.push({ ...project.scenes[0], id: 'second' });
  const previous = run({ id: 'older', joint_plan_version_id: 'prior-plan', status: 'completed',
    staged_plan: true, renderer_mode: 'hyperframes-film' });
  const body = createProductionRunRequest(project, { runs: [previous] }).body;
  assert.equal('reuse_staged_recordings_from_run_id' in body, false);
  assert.equal('reuse_staged_final_cut_from_run_id' in body, false);
  assert.throws(() => createProductionRunRequest(project, { audioMode: 'silent' }), /已绑定正式录音/);
  h.state.context.renderingAdmission = { compatible: true, audio_modes: ['narration', 'silent'] };
  h.state.context.settings = { speech_configured: false };
  h.state.transport = (_, options) => options.method === 'POST' ? run() : h.state.data;
  await h.load();
  assert.equal(h.$('production-run-audio-choice').hidden, true);
  assert.equal(h.$('start-production-run').disabled, false);
  await h.panel.start();
  assert.equal(posts(h).length, 1);
  assert.deepEqual(posts(h)[0].options.body, body);
});

test('revoked or expired recording reuse blocks new production requests only', async () => {
  const h = harness();
  h.state.context.project.joint_plan.recording_adoption = {};
  h.state.context.grantBlocked = true;
  await h.load();
  assert.equal(h.$('start-production-run').disabled, true);
  assert.match(h.$('production-run-note').textContent, /录音复用授权已撤销或过期/);
  await h.panel.start();
  assert.equal(posts(h).length, 0);
});

test('production displays beat evidence for the current module and keeps unsampled beats outstanding', async () => {
  const h = harness();
  const assessment = { candidate_version_id: 'approved-plan', scene_id: 'p1-scene',
    module_version_id: 'selected-module', status: 'insufficient_evidence', beats: [
    { shot_id: 'drop', beat_status: 'passed', sampled: true },
    { shot_id: 'spread', beat_status: 'insufficient_evidence', sampled: false },
  ] };
  const production = run({ status: 'running', phase: 'shot_preview', current: true, renderer_mode: 'hyperframes-film',
    staged_preview_review: { candidate_version_id: 'approved-plan',
      outstanding: [{ scene_id: 'p1-scene', beat_id: 'spread-cue', shot_id: 'spread' }] },
    items: [{ scene_id: 'p1-scene', title: '示例段落', module_version_id: 'selected-module',
      shot_preview: { staged_review: assessment, preview_id:'first',
        initial_aesthetics:{preview_id:'first',times:{a:1.2},aesthetics:{composition:{
          status:'advisory',evidence:'边缘过暗',frame_ids:['a'],suggestion:'可提高对比度'}}} } }],
  });
  h.state.data.runs = [production];
  await h.load();
  const items = h.$('production-run-items');
  assert.match(items.textContent, /分镜节拍 · 待补验/);
  assert.match(items.textContent, /drop · 已核对/);
  assert.match(items.textContent, /spread · 未取样/);
  assert.match(items.textContent, /初版镜头美学评价/);
  assert.match(items.textContent, /构图 · 建议 · 1.20 秒/);
  production.items[0].shot_preview.preview_id = 'another';
  production.items[0].module_version_id = 'new-module';
  await h.load();
  assert.doesNotMatch(items.textContent, /边缘过暗/);
  assert.match(items.textContent, /分镜节拍 · 1 项待补验/);
  assert.doesNotMatch(items.textContent, /drop · 已核对/);
  production.items[0].module_version_id = 'selected-module';
  production.joint_plan_version_id = 'new-plan';
  await h.load();
  assert.doesNotMatch(items.textContent, /分镜节拍/);
});

test('live compatibility blocks an adopted mismatch and permits the available silent draft path',async()=>{
  const h=harness();
  h.state.context.renderingAdmission={compatible:false,audio_modes:[]};
  await h.load();
  assert.equal(h.$('start-production-run').disabled,true);
  assert.match(h.$('production-run-note').textContent,/无法执行已采用方案/);
  await h.panel.start();
  assert.equal(posts(h).length,0);
  h.state.context.renderingAdmission={compatible:true,audio_modes:['silent']};
  h.state.context.settings.speech_configured=false;
  h.panel.render();
  assert.equal(h.$('start-production-run').disabled,false);
  assert.equal(h.$('production-run-audio-mode').value,'silent');
  h.state.transport=(path,options)=>options.method==='POST' ? run({audio_mode:'silent'}) : h.state.data;
  await h.panel.start();
  assert.equal(posts(h)[0].options.body.audio_mode,'silent');
});

test('audio defaults to narration when another project only allowed silence', async () => {
  const h = harness();
  h.state.context.renderingAdmission = { compatible:true, audio_modes:['silent'] };
  await h.load();
  assert.equal(h.$('production-run-audio-mode').value, 'silent');
  h.state.context.project = project('p2');
  h.state.context.epoch++;
  h.state.context.renderingAdmission = { compatible:true, audio_modes:['narration', 'silent'] };
  await h.load();
  assert.equal(h.$('production-run-audio-mode').value, 'narration');
  h.state.transport = (path, options) => options.method === 'POST' ? run({ project_id:'p2' }) : h.state.data;
  await h.panel.start();
  assert.equal(posts(h)[0].options.body.audio_mode, undefined);
});

test('an adopted silent handoff stays silent even when the renderer also supports narration', async () => {
  const h = harness();
  h.state.context.project.joint_plan.silent_handoff = { frame_count: 96 };
  h.state.context.renderingAdmission = { compatible: true, audio_modes: ['narration', 'silent'] };
  h.state.context.settings.speech_configured = false;
  await h.load();
  assert.equal(h.$('production-run-audio-choice').hidden, true);
  assert.equal(h.$('production-run-audio-mode').value, 'silent');
  assert.equal(h.$('start-production-run').disabled, false);
  h.state.transport = (_, options) => options.method === 'POST' ? run({ audio_mode: 'silent' }) : h.state.data;
  await h.panel.start();
  assert.equal(posts(h)[0].options.body.audio_mode, 'silent');
});

test('a manual silent retry preserves sound mode and explains the stage confirmations', async () => {
  const h = harness();
  h.state.context.project.workflow_mode = 'manual';
  h.state.context.workflowView = 'shots';
  h.state.context.renderingAdmission = { compatible:true, audio_modes:['narration', 'silent'] };
  h.state.data.runs = [run({ current:true, status:'failed', phase:'module', audio_mode:'silent' })];
  h.state.transport = (path, options) => options.method === 'POST'
    ? run({ id:'retry-run', current:true, audio_mode:'silent' }) : h.state.data;
  await h.load();
  assert.equal(h.$('production-run-audio-mode').value, 'silent');
  assert.equal(h.$('start-production-run').disabled, false);
  await h.panel.start();
  assert.equal(posts(h)[0].options.body.audio_mode, 'silent');
  assert.match(h.state.successes.at(-1), /暂停，等你确认/);
});

test('an adopted intent waits for its own rendering admission before enabling production', async () => {
  const h = harness();
  h.state.context.project.joint_plan.rendering_intent = { engine:'canvas' };
  h.state.context.renderingAdmission = null;
  h.state.context.settings.scene_space_production = true;
  await h.load();
  assert.equal(h.$('start-production-run').disabled, true);
  assert.match(h.$('production-run-note').textContent, /待确认已采用方案的渲染能力/);
  await h.panel.start();
  assert.equal(posts(h).length, 0);
  h.state.context.renderingAdmission = { compatible:true, audio_modes:['silent'] };
  h.panel.render();
  assert.equal(h.$('start-production-run').disabled, false);
  assert.equal(h.$('production-run-audio-mode').value, 'silent');
});

test('whole-film modules enable draft review without pretending to be old scene versions', async () => {
  const item = { scene_id:'p1-scene', audio_version_id:'recording', module_version_id:'module',
    module_operation_id:'module-task', candidate_current:true };
  const value = run({ renderer_mode:'hyperframes-film', current:true, status:'completed',
    phase:'completed', draft_render_id:'one-project-render', items:[item] });
  assert.equal(productionRunDraftReady(value), true);
  assert.equal(productionRunDraftReady({ ...value, renderer_mode:undefined }), false);
  assert.equal(productionRunDraftReady({ ...value, items:[{ ...item, module_version_id:null, motion_version_id:'old-scene' }] }), false);
  assert.equal(productionRunActualSeconds(value, [{ id:'one-project-render', status:'completed',
    selection:'draft_only', content_state:'current', actual_duration_seconds:3.125 }]), 3.125);
  const h=harness(); h.state.data={runs:[value]}; await h.load();
  assert.match(h.$('production-run-items').textContent,/动画候选已生成/);
  assert.equal(h.$('production-run-video').src,'/api/v1/renders/one-project-render/video');
  assert.equal(posts(h).length,0);
  h.state.data={runs:[{ ...value, status:'running', phase:'module' }]}; await h.load();
  assert.match(h.$('production-run-status').textContent,/编排完整视频画面/);
});

test('scene-space silent production preserves one explicit audio choice and offers static previews without shot editing',async()=>{
  const h=harness();h.state.context.settings.scene_space_production=true;await h.load();
  h.$('production-run-audio-mode').value='silent';await h.$('production-run-audio-mode').emit('change');
  assert.equal(h.$('production-run-audio-choice').hidden,false);
  assert.match(h.$('start-production-run').textContent,/无旁白/);
  h.state.transport=(path,options)=>options.method==='POST'?run({audio_mode:'silent'}):h.state.data;
  await h.panel.start();
  assert.equal(posts(h)[0].options.body.audio_mode,'silent');
  assert.doesNotMatch(JSON.stringify(posts(h)[0].options.body),/shot|camera|layer|object/);
  const value=run({renderer_mode:'scene-space',audio_mode:'silent',current:true,status:'completed',
    phase:'completed',draft_render_id:'scene-film',scene_space:{plan_sha256:'plan',previews:[
      {frame:0,status:'completed',url:'/api/v1/production-runs/run-1/scene-previews/preview-one'},
      {frame:24,status:'completed',url:'javascript:alert(1)'}]},
    items:[{scene_id:'p1-scene',title:'山水',audio_status:'not_requested',audio_version_id:null,
      world_source_sha256:'world-source',scene_space_plan_sha256:'plan',candidate_current:true}]});
  assert.equal(productionRunDraftReady(value),true);
  h.state.data={runs:[value]};h.state.transport=null;await h.load();
  assert.equal(h.$('production-run-previews').hidden,false);
  assert.equal(h.$('production-run-preview-images').children.length,1);
  assert.equal(h.$('production-run-video').src,'/api/v1/renders/scene-film/video');
  assert.match(h.$('production-run-voice').textContent,/无旁白/);
  assert.match(h.$('production-run-items').textContent,/共用场景已准备/);
  assert.doesNotMatch(h.$('production-run-items').textContent,/配音尚未完成/);
});

test('resource phase reports stopped ready resources and excludes adopted recordings from animation progress', async () => {
  const h=harness();
  h.state.data={runs:[run({status:'running',phase:'resources',resources:{nodes:[
    {id:'audio',producer:'verified-recording',status:'completed',stop_proven:true},
    {id:'geometry',producer:'manim',status:'completed',stop_proven:true},
    {id:'second',producer:'manim',status:'completed',stop_proven:false}
  ]}})]};
  await h.load();
  assert.match(h.$('production-run-status').textContent,/预制资源 1\/2/);
  assert.equal(posts(h).length,0);
  assert.equal(h.$('production-run-player').hidden,true);
});

test('scene-space images, clips and retained previews use public media routes without rewriting stored internal URLs',async()=>{
  const h=harness();
  const prefix='/api/production-runs/run-1/scene-previews/';
  const value=run({status:'failed',scene_space:{
    previews:[{frame:0,status:'completed',url:prefix+'ss-image'},
      {frame:24,status:'running',url:prefix+'ss-pending'}],
    preview_clips:[{start_frame:0,end_frame:48,status:'completed',url:prefix+'ss-clip'},
      {start_frame:48,end_frame:72,status:'failed',url:prefix+'ss-failed'}],
    retained_attempts:[{attempt:0,previews:[{frame:24,url:prefix+'ss-history'}]}]}});
  const before=structuredClone(value);h.state.data={runs:[value]};await h.load();
  const [imageFigure,clipFigure,historyLink]=h.$('production-run-preview-images').children;
  assert.equal(h.$('production-run-previews').hidden,false);
  assert.equal(h.$('production-run-preview-images').children.length,3);
  assert.equal(imageFigure.children[0].href,'/api/v1/production-runs/run-1/scene-previews/ss-image');
  assert.equal(imageFigure.children[0].children[0].src,imageFigure.children[0].href);
  assert.equal(clipFigure.children[0].src,'/api/v1/production-runs/run-1/scene-previews/ss-clip');
  assert.equal(historyLink.href,'/api/v1/production-runs/run-1/scene-previews/ss-history');
  assert.deepEqual(value,before,'Media presentation preserves the internal API and retained history contract');
  assert.equal(posts(h).length,0);
});

test('scene-space media rejects cross-run, cross-path and noncanonical URLs in every preview collection',async()=>{
  const prefix='/api/production-runs/run-1/scene-previews/';
  const invalid=[undefined,'',prefix,prefix+'../other',prefix+'%2e%2e%2fother',prefix+'ss-image/extra',
    prefix+'ss-image?download=1',prefix+'ss-image#fragment',prefix+'ss-image\\other',prefix+'ss-image\n',
    prefix+'ss-image%2fother','/api/production-runs/run-2/scene-previews/ss-image',
    '/api/production-runs/run-1/cancel','/api/v1/production-runs/run-2/scene-previews/ss-image',
    'https://example.test'+prefix+'ss-image','//example.test'+prefix+'ss-image','javascript:alert(1)'];
  for(const url of invalid){
    const h=harness();h.state.data={runs:[run({status:'failed',scene_space:{
      previews:[{frame:0,status:'completed',url}],
      preview_clips:[{start_frame:0,end_frame:48,status:'completed',url}],
      retained_attempts:[{attempt:0,previews:[{frame:0,url}]}]}})]};
    await h.load();
    assert.equal(h.$('production-run-previews').hidden,true,`Rejected media URL: ${JSON.stringify(url)}`);
    assert.equal(h.$('production-run-preview-images').children.length,0);
    assert.equal(posts(h).length,0);
  }
  const h=harness();h.state.data={runs:[run({project_id:'p2',scene_space:{
    previews:[{frame:0,status:'completed',url:prefix+'ss-image'}]}})]};await h.load();
  assert.equal(h.$('production-run-result').hidden,true,'A different project never exposes its media');
  assert.equal(h.$('production-run-preview-images').children.length,0);
});

test('whole-video request requires adopted plan and saved inputs, sends no per-scene approvals',()=>{
  const p=project(), before=structuredClone(p);
  assert.deepEqual(createProductionRunRequest(p),{path:'/api/v1/projects/p1/production-runs',body:{expected_revision:4,joint_plan_version_id:'approved-plan'}});
  assert.deepEqual(p,before);
  assert.throws(()=>createProductionRunRequest({...p,joint_plan:null}),/采用/);
  assert.throws(()=>createProductionRunRequest(p,{unsaved:true}),/保存/);
  assert.throws(()=>createProductionRunRequest(p,{busy:true}),/任务/);
});

test('initial reads never produce media and missing adoption has a clear prerequisite',async()=>{
  const h=harness();h.state.context.project.joint_plan=null;await h.load();
  assert.equal(h.$('start-production-run').disabled,true);assert.match(h.$('production-run-note').textContent,/先.*采用/);
  assert.equal(posts(h).length,0);
  h.state.context.project.joint_plan={version_id:'approved-plan'};h.panel.render();
  assert.equal(h.$('start-production-run').disabled,false);
});

test('peer tasks and unsaved edits block programmatic start as well as the main button',async()=>{
  const h=harness();await h.load();h.state.context.projectBusy=true;h.panel.render();
  assert.equal(h.$('start-production-run').disabled,true);await h.panel.start();
  assert.equal(posts(h).length,0);assert.match(h.state.errors.at(-1).message,/任务/);
  h.state.context.projectBusy=false;h.state.context.unsaved=true;h.panel.render();
  assert.equal(h.$('start-production-run').disabled,true);await h.panel.start();
  assert.equal(posts(h).length,0);assert.match(h.state.errors.at(-1).message,/保存/);
});

test('one click submits one bounded request with dedicated idempotency key then GET refreshes',async()=>{
  const h=harness();await h.load();h.state.refreshAction=h.load;
  h.state.transport=(path,options)=>{if(options.method==='POST'){h.state.data={runs:[run()]};return run();}return h.state.data;};
  await h.panel.start();await h.panel.start();
  assert.equal(posts(h).length,1);assert.deepEqual(posts(h)[0],{path:'/api/v1/projects/p1/production-runs',options:{method:'POST',body:{expected_revision:4,joint_plan_version_id:'approved-plan'},idempotencyKey:'production-run:test-key'}});
  assert.equal(h.panel.hasUnresolvedOperation(),true);assert.match(h.$('production-run-voice').textContent,/云健/);
  assert.doesNotMatch(h.state.calls.map(row=>row.path).join('\n'),/adopt|audio\/generate|motion-renders|timing/);
});

test('lost start response recovers exact request key using GET without repeating POST, including a fresh page',async()=>{
  const h=harness();await h.load();h.state.refreshAction=h.load;
  h.state.transport=(path,options)=>{if(options.method==='POST'){h.state.data={runs:[run()]};throw new TypeError('lost response');}return h.state.data;};
  await h.panel.start();await h.$('reload-production-runs').emit('click');await h.panel.start();
  assert.equal(posts(h).length,1);assert.equal(h.panel.hasUnresolvedOperation(),true);
  assert.match(h.$('production-run-status').textContent,/等待制作/);
  const reloaded=harness();reloaded.state.data=h.state.data;await reloaded.load();
  assert.equal(reloaded.$('start-production-run').disabled,true);assert.equal(posts(reloaded).length,0);
});

test('an unknown request absent from GET remains blocked and does not borrow an older result',async()=>{
  const h=harness();h.state.data={runs:[run({id:'old',status:'completed',request_key:'old-key',draft_render_id:'old-render'})]};await h.load();
  h.state.refreshAction=h.load;h.state.transport=(path,options)=>{if(options.method==='POST')throw new TypeError('lost');return h.state.data;};
  await h.panel.start();await h.panel.start();await h.$('reload-production-runs').emit('click');
  assert.equal(posts(h).length,1);assert.match(h.$('production-run-note').textContent,/不会自动重复提交/);
  assert.equal(h.$('start-production-run').disabled,true);
});

test('a late list read cannot erase the newly acknowledged run',async()=>{
  const h=harness();await h.load();let resolve;
  h.state.transport=(path,options)=>options.method==='POST'?run():new Promise(done=>{resolve=done;});
  const old=h.load();await h.panel.start();resolve({runs:[]});await old;
  assert.equal(h.panel.hasUnresolvedOperation(),true);assert.match(h.$('production-run-status').textContent,/等待制作/);
});

test('switching project during a submit never renders the original result in the new project',async()=>{
  const h=harness();await h.load();let resolve;
  h.state.transport=(path,options)=>options.method==='POST'?new Promise(done=>{resolve=done;}):{runs:[]};
  const starting=h.panel.start();h.state.context={...h.state.context,project:project('p2'),epoch:2};await h.load();
  resolve(run());await starting;
  assert.equal(h.$('production-run-result').hidden,true);assert.equal(h.panel.hasUnresolvedOperation('p2'),false);
  assert.equal(h.panel.hasUnresolvedOperation('p1'),true);
});

test('completed result is one draft player with the real media route; playback never approves or posts',async()=>{
  const h=harness();h.state.data={runs:[run({status:'completed',phase:'completed',draft_render_id:'render/a?b',
    items:[{scene_id:'p1-scene',title:'<script>inert</script>',audio_seconds:8.125,audio_version_id:'a',motion_version_id:'m'}]})]};
  await h.load();assert.equal(h.$('production-run-player').hidden,false);
  assert.equal(h.$('production-run-video').src,'/api/v1/renders/render%2Fa%3Fb/video');
  assert.equal(h.$('download-production-run').href,h.$('production-run-video').src);
  assert.match(h.$('production-run-review-note').textContent,/不代表.*试听、采用或核准/);
  assert.match(h.$('production-run-items').textContent,/实测录音 8.13 秒/);assert.match(h.$('production-run-items').textContent,/<script>inert<\/script>/);
  const pauses=h.$('production-run-video').pauses;h.$('production-run-video').paused=false;h.panel.render();
  assert.equal(h.$('production-run-video').pauses,pauses,'polling must not reset active playback');
  await h.$('production-run-video').emit('play');assert.equal(h.state.plays,1);assert.equal(posts(h).length,0);
  assert.equal(h.state.context.project.scenes[0].head_audio_version_id,null);
});

test('cancel is explicit, sent once, and refresh cannot restart cancelled or failed work',async()=>{
  const h=harness();h.state.data={runs:[run({status:'running',phase:'motion'})]};await h.load();h.state.refreshAction=h.load;
  h.state.transport=(path,options)=>{if(options.method==='POST'){h.state.data={runs:[run({status:'cancelled'})]};return h.state.data.runs[0];}return h.state.data;};
  await h.panel.cancel();await h.panel.cancel();await h.$('reload-production-runs').emit('click');
  assert.equal(posts(h).length,1);assert.equal(posts(h)[0].path,'/api/v1/production-runs/run-1/cancel');
  assert.equal(h.panel.hasUnresolvedOperation(),false);
});

test('unknown upstream stop remains fenced even with a failed status and read errors disable new requests',async()=>{
  const h=harness();h.state.data={runs:[run({status:'failed',error:'speech_submission_uncertain'})]};await h.load();
  assert.equal(productionRunUnresolved(h.state.data.runs[0]),true);assert.equal(h.$('start-production-run').disabled,true);
  assert.match(h.$('production-run-problem').textContent,/不要重复生成/);
  h.state.data={runs:[]};await h.load();h.state.transport=()=>{throw new TypeError('offline');};await h.load();
  assert.equal(h.$('start-production-run').disabled,true);await h.panel.start();assert.equal(posts(h).length,0);
});

test('staged narration failure shows the cause and phase while an upstream block fences the original run', async () => {
  const h = harness();
  h.state.context.project.workflow_mode = 'manual';
  h.state.context.workflowView = 'audio';
  h.state.context.workflowLabel = '全片配音';
  const failure = run({ current: true, status: 'failed', phase: 'audio', progress: { done: 0, total: 15 },
    error: 'speech_upstream_unavailable', blocked_reason: 'speech_upstream_unavailable' });
  h.state.data = { runs: [failure] };
  await h.load();
  assert.match(h.$('production-run-status').textContent, /制作未完成 · 制作全片配音 · 0\/15 步/);
  assert.match(h.$('production-run-problem').textContent, /配音服务暂时不可用.*等待上游停止或结果确认/);
  assert.equal(h.$('start-production-run').textContent, '等待原任务状态确认');
  assert.equal(h.$('start-production-run').disabled, true);
  await h.panel.start();
  assert.equal(posts(h).length, 0);

  h.state.data = { runs: [{ ...failure, blocked_reason: null }] };
  await h.load();
  assert.match(h.$('production-run-problem').textContent, /配音服务暂时不可用/);
  assert.doesNotMatch(h.$('production-run-problem').textContent, /等待上游停止或结果确认/);
  assert.equal(h.$('start-production-run').disabled, false);
});

test('new reads use project revision and the feature gate allows historical review only',async()=>{
  const h=harness();await h.load();h.state.context.project.revision++;h.panel.render();
  assert.equal(h.$('start-production-run').disabled,true);
  h.state.data={runs:[run({status:'completed',phase:'completed',draft_render_id:'render'})]};h.state.context.enabled=false;await h.load();
  assert.equal(h.$('production-runs-panel').hidden,false);assert.equal(h.$('start-production-run').disabled,true);
  assert.equal(h.$('production-run-player').hidden,false);assert.equal(posts(h).length,0);
});

test('step progress uses its own denominator and terminal draining or blocked runs still fence new work',async()=>{
  const h=harness();h.state.data={runs:[run({status:'cancelled',phase:'audio',progress:{done:2,total:7},
    blocked_reason:'production_run_cancellation_pending',draining:true})]};await h.load();
  assert.match(h.$('production-run-status').textContent,/已取消 · 制作全片配音/);
  assert.match(h.$('production-run-status').textContent,/2\/7 步/);
  assert.doesNotMatch(h.$('production-run-status').textContent,/2\/1 段/);
  assert.equal(h.$('start-production-run').disabled,true);assert.equal(h.panel.hasUnresolvedOperation(),true);
  assert.match(h.$('production-run-problem').textContent,/等待上游停止/);
  assert.equal(productionRunUnresolved(run({status:'cancelled',draining:true})),true);
  h.state.data={runs:[run({status:'cancelled',progress:{done:2,total:7},blocked_reason:null,draining:false})]};await h.load();
  assert.equal(h.panel.hasUnresolvedOperation(),false);assert.equal(h.$('start-production-run').disabled,false);
});

const readyRun = (fields = {}) => run({status:'completed',phase:'completed',current:true,draft_render_id:'draft-render',duration_seconds:9,
  items:[{scene_id:'p1-scene',title:'示例段落',audio_seconds:8.25,duration_seconds:9,
    audio_version_id:'exact-audio',motion_version_id:'exact-motion',candidate_current:true}],...fields});

test('current projection requires server currentness, exact plan and ordered scenes, and never falls back past a failed latest run',()=>{
  const p=project(), completed=readyRun(), before=structuredClone([p,completed]);
  assert.equal(currentProductionRun(p,[completed]).id,completed.id);
  for(const invalid of [readyRun({current:false}),readyRun({current:undefined}),readyRun({project_id:'other'}),
    readyRun({joint_plan_version_id:'old-plan'}),readyRun({items:[]}),readyRun({items:[{scene_id:'other'}]}),
    readyRun({draining:true}),readyRun({error:'uncertain'})]) assert.equal(currentProductionRun(p,[invalid]),null);
  for(const status of ['failed','cancelled','stale']) assert.equal(currentProductionRun(p,[completed,
    readyRun({id:'newer',created_at:2,status})]),null);
  const two={...p,scenes:[...p.scenes,{id:'second'}]};
  assert.equal(currentProductionRun(two,[readyRun({items:[{scene_id:'second'},{scene_id:'p1-scene'}]})]),null);
  assert.deepEqual([p,completed],before,'Reading presentation state never adopts or rewrites project/run state');
});

test('draft readiness requires exact candidate validation and encoded actual duration never comes from the audio schedule',()=>{
  const r=readyRun();
  assert.equal(productionRunDraftReady(r),true);
  assert.equal(productionRunActualSeconds(r,[]),null);
  assert.equal(productionRunActualSeconds(r,[{id:'draft-render',status:'completed',selection:'draft_only',content_state:'current',actual_duration_seconds:9.5}]),9.5);
  for(const render of [{id:'other',status:'completed',selection:'draft_only',content_state:'current',actual_duration_seconds:9.5},
    {id:'draft-render',status:'completed',selection:'draft_only',content_state:'changed',actual_duration_seconds:9.5},
    {id:'draft-render',status:'running',selection:'draft_only',content_state:'current',actual_duration_seconds:9.5}])
    assert.equal(productionRunActualSeconds(r,[render]),null);
  assert.equal(productionRunDraftReady(readyRun({items:[{...r.items[0],candidate_current:false}]})),false);
  assert.equal(productionRunDraftReady(readyRun({current:false})),false);
});

test('completed status is not duplicated, schedule and encoded duration stay distinct, and history selection does not project old candidates',async()=>{
  const h=harness();
  h.state.data={runs:[readyRun({id:'latest',created_at:2}),readyRun({id:'old',current:false,draft_render_id:'old-render',created_at:1})]};
  await h.load();
  assert.equal(h.$('production-run-status').textContent.match(/草稿待审阅/g)?.length,1);
  assert.match(h.$('production-run-review-note').textContent,/按录音与留白排程 9 秒.*视频实测时长待读取/);
  h.state.context.renders=[{id:'draft-render',status:'completed',actual_duration_seconds:9.5,
    gpu_failure:{job_id:'a'.repeat(32),error:'render_timeout'}}]; h.panel.render();
  assert.match(h.$('production-run-review-note').textContent,/视频实际 9.5 秒/);
  assert.match(h.$('production-run-review-note').textContent,/GPU 渲染超时，已转交服务器/);
  h.$('production-run-select').value='old';await h.$('production-run-select').emit('change');
  assert.equal(h.panel.currentRun(h.state.context.project).id,'latest');
  assert.equal(h.$('production-run-video').src,'/api/v1/renders/old-render/video');
  assert.equal(h.$('production-run-player-heading').textContent,'历史整片预览');
  assert.match(h.$('production-run-review-note').textContent,/项目内容已变化/);
  assert.doesNotMatch(h.$('production-run-review-note').textContent,/GPU/);
  assert.deepEqual([...h.panel.managedRenderIds('p1')].sort(),['draft-render','old-render']);
  assert.equal(posts(h).length,0);
});

test('history keeps archived recordings and completed drafts playable during a new production cycle', async () => {
  const h = harness();
  h.state.context.project.workflow_mode = 'manual';
  h.state.context.workflowView = 'history';
  h.state.context.renders = [{ id: 'old-render', status: 'completed' }];
  h.state.data = { runs: [readyRun({
    id: 'old', joint_plan_version_id: 'old-plan', status: 'stale', current: false, draft_render_id: 'old-render',
  })] };
  await h.load();
  assert.equal(h.panel.hasHistory('p1'), true);
  assert.equal(h.panel.hasHistory('other'), false);
  assert.equal(h.$('production-run-history').hidden, false);
  assert.equal(h.$('production-run-select').value, 'old');
  assert.equal(h.$('production-run-video').src, '/api/v1/renders/old-render/video');
  assert.equal(h.$('download-production-run').href, '/api/v1/renders/old-render/video');
  const recording = h.$('production-run-items').children[0].children.find(node => node.tagName === 'audio');
  assert.equal(recording.src, '/api/v1/audio-versions/exact-audio/audio');
  assert.equal(recording.controls, true);
  await recording.emit('play');
  assert.equal(h.state.plays, 1);
  h.panel.render();
  assert.equal(h.$('production-run-items').children[0].children.includes(recording), true);

  h.state.data.runs.push(run({ id: 'latest', current: true, created_at: 2 }));
  await h.load();
  h.$('production-run-select').value = 'latest';
  await h.$('production-run-select').emit('change');
  assert.equal(h.$('cancel-production-run').hidden, true);
  await h.panel.start();
  await h.panel.cancel();
  assert.equal(posts(h).length, 0);
  assert.equal(h.panel.workflowRun(h.state.context.project).id, 'latest');
});

test('revision changes, failed reads and late project reads cannot keep a current-candidate projection',async()=>{
  const h=harness();h.state.data={runs:[readyRun()]};await h.load();
  assert.ok(h.panel.currentRun(h.state.context.project));
  h.state.context.project.revision++;h.panel.render();
  assert.equal(h.panel.currentRun(h.state.context.project),null);
  assert.match(h.$('production-run-status').textContent,/内容匹配状态待读取/);
  h.state.transport=()=>{throw new TypeError('offline');};await h.load();
  assert.equal(h.panel.currentRun(h.state.context.project),null);
  assert.match(h.$('production-run-review-note').textContent,/匹配状态尚未确认/);
  let resolve;h.state.transport=()=>new Promise(done=>{resolve=done;});const old=h.load();
  h.state.context={...h.state.context,project:project('p2'),epoch:2};h.panel.render();
  resolve({runs:[readyRun()]});await old;
  assert.equal(h.panel.currentRun(h.state.context.project),null);
  assert.equal(h.$('production-run-player').hidden,true);
  assert.equal(h.$('production-run-video').src,undefined);
  assert.equal(h.$('download-production-run').href,undefined);
  assert.equal(posts(h).length,0);
});

test('terminal partial runs describe unfinished work without claiming operations are still running',async()=>{
  const h=harness();h.state.data={runs:[run({status:'failed',phase:'motion',error:'child_failed',items:[{
    scene_id:'p1-scene',audio_operation_id:'audio-op',motion_operation_id:'motion-op'}]})]};await h.load();
  assert.match(h.$('production-run-items').textContent,/配音尚未完成.*动画尚未完成/);
  assert.doesNotMatch(h.$('production-run-items').textContent,/正在制作/);
  assert.equal(h.panel.currentRun(h.state.context.project),null);
});

const gitPath = '/api/v1/projects/p1/production-workspace/git-previews';
const gitCommit = 'a'.repeat(40);
const gitBase = {version_id:'production-v1',commit_sha:'b'.repeat(40),scenes:[
  {scene_id:'p1-scene',title:'示例镜头',source_path:'scenes/example.js'},
]};
const gitRow = (fields = {}) => ({id:'preview-1',project_id:'p1',request_key:'git-preview:key-1',
  status:'queued',base_version_id:gitBase.version_id,scene_id:'p1-scene',commit_sha:gitCommit,
  expected_revision:4,start_seconds:3,end_seconds:7,...fields});
const gitMedia = gitPath + '/preview-1/video';
const gitShot = gitMedia + '#t=3,7';
const gitField = (h, name) => h.$('production-git-preview-' + name);
const gitRegister = h => h.$('register-production-git-preview');
async function fillGitPreview(h, commit = gitCommit) {
  gitField(h,'base').value = gitBase.version_id;
  await gitField(h,'base').emit('change');
  gitField(h,'scene').value = 'p1-scene';
  await gitField(h,'scene').emit('change');
  gitField(h,'commit').value = commit;
  await gitField(h,'commit').emit('input');
}

test('Git preview checks the full SHA and renders with an exact base, scene and revision before explicit registration', async () => {
  const h = harness();
  h.state.context.enabled = false;
  h.state.gitData = {available:true,bases:[gitBase],previews:[]};
  h.state.refreshAction = h.load;
  h.state.gitTransport = (path, options) => {
    if (options.method !== 'POST') return h.state.gitData;
    const row = path.endsWith('/register')
      ? gitRow({status:'registered',preview_url:gitMedia,registered_version_id:'production-v2'})
      : gitRow();
    h.state.gitData.previews = [row];
    return row;
  };
  await h.load();
  assert.equal(h.$('production-runs-panel').hidden,false);
  assert.equal(h.$('production-run-controls').hidden,true);
  assert.equal(h.$('production-git-previews').hidden,false);
  assert.equal(posts(h).length,0);
  await fillGitPreview(h,gitCommit.slice(0,7));
  assert.equal(h.$('start-production-git-preview').disabled,true);
  await gitField(h,'form').emit('submit');
  assert.equal(posts(h).length,0);
  await fillGitPreview(h,gitCommit.toUpperCase());
  await gitField(h,'form').emit('submit');
  assert.deepEqual(posts(h),[{path:gitPath,options:{method:'POST',
    body:{base_version_id:gitBase.version_id,scene_id:'p1-scene',commit_sha:gitCommit,expected_revision:4},
    idempotencyKey:'git-preview:key-1'}}]);
  assert.equal(h.panel.hasRefreshableOperation(),true);
  assert.equal(h.panel.hasUnresolvedOperation(),false);
  assert.equal(h.$('production-run-player').hidden,true);
  assert.equal(gitRegister(h).disabled,true);
  assert.match(gitField(h,'status').textContent,/等待渲染/);
  h.state.gitData.previews = [gitRow({status:'completed',preview_url:gitMedia})];
  await h.load();
  assert.equal(h.$('production-run-video').src,gitShot);
  assert.equal(h.$('download-production-run').hidden,true);
  assert.equal(h.panel.hasRefreshableOperation(),false);
  await h.$('production-run-video').emit('play');
  assert.equal(posts(h).length,1);
  assert.equal(gitRegister(h).disabled,false);
  await gitRegister(h).emit('click');
  assert.deepEqual(posts(h)[1],{path:gitPath + '/preview-1/register',options:{method:'POST',
    body:{expected_revision:4},idempotencyKey:'git-preview:key-2'}});
  assert.match(gitField(h,'detail').textContent,/已登记版本 production-v2/);
  assert.equal(gitRegister(h).hidden,true);
  assert.equal(h.$('production-run-video').src,gitShot);
});

test('Git preview selection and whole-draft history share one player and reject unrelated media', async () => {
  const h = harness();
  h.state.data = {runs:[readyRun({id:'latest',created_at:2}),
    readyRun({id:'older',current:false,created_at:1,draft_render_id:'older-render'})]};
  h.state.gitData = {available:true,bases:[gitBase],previews:[
    gitRow({status:'completed',preview_url:gitMedia}),
    gitRow({id:'unrelated',status:'completed',preview_url:gitMedia}),
    gitRow({id:'failure',status:'failed',error:'production_workspace_commit_missing'}),
    gitRow({id:'..',status:'completed',preview_url:gitPath + '/../video'}),
    gitRow({id:'other-project',project_id:'p2',status:'completed',preview_url:gitMedia}),
  ]};
  await h.load();
  const select = gitField(h,'select');
  assert.equal(h.$('production-run-video').src,'/api/v1/renders/draft-render/video');
  assert.equal(select.children.some(option => option.value === 'other-project'),false);
  assert.equal(select.children.some(option => option.value === '..'),false);
  select.value = 'preview-1';
  await select.emit('change');
  const video = h.$('production-run-video');
  assert.equal(video.src,gitShot);
  video.currentTime = 0;
  await video.emit('loadedmetadata');
  assert.equal(video.currentTime,3);
  video.currentTime = 8;
  video.paused = false;
  await video.emit('seeking');
  assert.equal(video.currentTime,3);
  assert.equal(video.paused,true);
  video.currentTime = 7;
  video.paused = false;
  await video.emit('timeupdate');
  assert.equal(video.currentTime,3);
  assert.equal(video.paused,true);
  const pauses=video.pauses;
  h.panel.render();
  assert.equal(h.$('production-run-video').pauses,pauses);
  h.$('production-run-select').value = 'older';
  await h.$('production-run-select').emit('change');
  assert.equal(h.$('production-run-video').src,'/api/v1/renders/older-render/video');
  assert.equal(h.$('download-production-run').hidden,false);
  video.currentTime = 8;
  await video.emit('seeking');
  assert.equal(video.currentTime,8);
  select.value = 'unrelated';
  await select.emit('change');
  assert.equal(h.$('production-run-player').hidden,true);
  assert.equal(gitRegister(h).hidden,true);
  select.value = 'failure';
  await select.emit('change');
  assert.match(gitField(h,'error').textContent,/找不到该提交/);
  assert.equal(gitRegister(h).hidden,true);
  assert.equal(posts(h).length,0);
});

test('a local Git clip plays from zero and full export only starts after an explicit action', async () => {
  const h = harness();
  const pending = gitRow({status:'completed',preview_url:gitMedia,media_start_seconds:0});
  h.state.gitData = {available:true,bases:[gitBase],previews:[pending]};
  h.state.selectionData = {project_id:'p1',revision:0,adopted:null,versions:[],history:[]};
  h.state.refreshAction = h.load;
  h.state.gitTransport = (path, options) => {
    if (options.method !== 'POST') return h.state.gitData;
    const exporting = {...pending,status:'registering',registration_request_key:options.idempotencyKey};
    h.state.gitData.previews = [exporting];
    return exporting;
  };
  await h.load();
  gitField(h,'select').value = pending.id;
  await gitField(h,'select').emit('change');
  const video = h.$('production-run-video');
  assert.equal(video.src,gitMedia,'full film time does not become a media fragment on a local MP4');
  video.currentTime = 0;
  await video.emit('loadedmetadata');
  await video.emit('play');
  assert.equal(video.currentTime,0);
  video.currentTime = 1.5;
  await video.emit('seeking');
  assert.equal(video.currentTime,1.5);
  assert.equal(posts(h).length,0);
  assert.match(gitRegister(h).textContent,/导出整片并登记/);
  await gitRegister(h).emit('click');
  assert.deepEqual(posts(h),[{path:gitPath + '/preview-1/register',options:{method:'POST',
    body:{expected_revision:4},idempotencyKey:'git-preview:key-1'}}]);
  assert.equal(h.panel.hasRefreshableOperation(),true);
  assert.equal(gitRegister(h).hidden,true);
  assert.equal(video.src,gitMedia);
  assert.match(gitField(h,'status').textContent,/正在导出整片并登记/);
  const formalVersion = {version_id:'production-v2',run_id:'run-1',sequence_id:'sequence-1',
    sha256:'a'.repeat(64),video_url:'/api/v1/renders/production-v2/video'};
  let formalReads = 0;
  h.state.selectionTransport = () => {
    formalReads++;
    return {...h.state.selectionData,versions:formalReads === 1 ? [] : [formalVersion]};
  };
  h.state.gitData.previews = [{...h.state.gitData.previews[0],status:'registered',registered_version_id:'production-v2'}];
  await h.load();
  assert.equal(formalReads,2,'confirmed registration refreshes the formal catalogue even if its first read preceded completion');
  assert.equal(h.panel.hasRefreshableOperation(),false);
  assert.match(gitField(h,'detail').textContent,/已登记版本 production-v2/);
  assert.match(h.$('production-selection-current').textContent,/尚未采用/);
  assert.equal(h.$('production-selection-version').children.some(option => option.value === 'production-v2'),true);
  assert.equal(video.src,gitMedia);
  assert.equal(posts(h).length,1);
});

test('failure in full export preserves the local clip and reconciles a lost response by the registration key', async () => {
  const h = harness();
  const pending = gitRow({status:'completed',preview_url:gitMedia,media_start_seconds:0});
  h.state.gitData = {available:true,bases:[gitBase],previews:[pending]};
  h.state.refreshAction = h.load;
  h.state.gitTransport = (path, options) => {
    if (options.method !== 'POST') return h.state.gitData;
    h.state.gitData.previews = [{...pending,registration_error_request_key:options.idempotencyKey,
      registration_error:'full_export_failed'}];
    throw new TypeError('lost response');
  };
  await h.load();
  gitField(h,'select').value = pending.id;
  await gitField(h,'select').emit('change');
  await gitRegister(h).emit('click');

  assert.equal(posts(h).length,1);
  assert.equal(h.panel.hasRefreshableOperation(),false);
  assert.equal(h.$('retry-production-git-request').hidden,true);
  assert.match(gitField(h,'status').textContent,/整片导出或版本登记未完成/);
  assert.match(gitField(h,'error').textContent,/单镜头预览仍可播放/);
  assert.equal(h.$('production-run-video').src,gitMedia);
  assert.equal(gitRegister(h).disabled,false);
});

test('Git preview requests recover by original key and catalogue reads do not leak into a switched project', async () => {
  const h = harness();
  h.state.gitData = {available:true,bases:[gitBase],previews:[]};
  h.state.refreshAction = h.load;
  let handled = false;
  h.state.gitTransport = (path, options) => {
    if (options.method !== 'POST') return h.state.gitData;
    if (!handled) { handled = true; throw new TypeError('lost response'); }
    const row = gitRow();
    h.state.gitData.previews = [row];
    return row;
  };
  await h.load();
  await fillGitPreview(h);
  await gitField(h,'form').emit('submit');
  await h.load();
  assert.equal(posts(h).length,1);
  assert.equal(h.$('retry-production-git-request').hidden,false);
  await h.$('retry-production-git-request').emit('click');
  assert.deepEqual(posts(h)[1],posts(h)[0]);
  assert.equal(h.$('retry-production-git-request').hidden,true);
  let release;
  h.state.gitTransport = () => new Promise(done => {release = done;});
  const oldRead = h.load();
  h.state.context.project = project('p2');
  h.state.context.epoch++;
  h.panel.render();
  release({available:true,bases:[gitBase],previews:[gitRow({status:'completed',preview_url:gitMedia})]});
  await oldRead;
  assert.equal(h.$('production-git-previews').hidden,true);
  assert.equal(h.$('production-run-player').hidden,true);
  assert.equal(h.panel.hasRefreshableOperation(),false);
});

test('Git registration requires a fresh catalogue and a preview rendered against the current project revision', async () => {
  const h = harness();
  h.state.gitData = {available:true,bases:[gitBase],previews:[gitRow({status:'completed',preview_url:gitMedia})]};
  await h.load();
  gitField(h,'select').value = 'preview-1';
  await gitField(h,'select').emit('change');
  assert.equal(gitRegister(h).disabled,false);
  h.state.context.project.revision++;
  h.panel.render();
  assert.equal(gitRegister(h).disabled,true);
  await gitRegister(h).emit('click');
  assert.equal(posts(h).length,0);
  await h.load();
  assert.equal(gitRegister(h).disabled,true);
  assert.match(gitField(h,'error').textContent,/项目已更新/);
  h.state.gitData.previews = [gitRow({status:'completed',preview_url:gitMedia,expected_revision:5})];
  await h.load();
  assert.equal(gitRegister(h).disabled,false);
  h.state.context.project = project('p2');
  h.state.context.epoch++;
  h.panel.render();
  assert.equal(gitRegister(h).hidden,true);
});

const selectionPath = '/api/v1/projects/p1/production-selection';
const formalSource = (id, hash) => ({version_id:id,run_id:'run-1',sequence_id:'sequence-1',
  sha256:hash.repeat(64),video_url:'/api/v1/renders/' + id + '/video'});
const newest = formalSource('newest','c'), current = formalSource('current','b'), oldest = formalSource('oldest','a');
const eventFor = (source, revision, key, fields={}) => ({source,revision,request_key:key,
  action:'adopt',created_at:1700000000,...fields});
const selectionView = (fields={}) => ({project_id:'p1',revision:0,adopted:null,
  versions:[newest,current,oldest],history:[],...fields});
const selectionField = (h, name) => h.$('production-selection-' + name);
async function showFormalVersion(h, versionId) {
  const picker = selectionField(h,'version');
  picker.value = versionId;
  await picker.emit('change');
}
async function acknowledgeSelection(h) {
  const acknowledgement = selectionField(h,'acknowledge');
  acknowledgement.checked = true;
  await acknowledgement.emit('change');
}

test('manual delivery is scoped to the current run sequence after viewing an older version', async () => {
  const h = harness();
  h.state.context.project.workflow_mode = 'manual';
  h.state.context.workflowView = 'history';
  const prior = { ...oldest, run_id:'previous-run', sequence_id:'previous-sequence' };
  h.state.data.runs = [run({ current:true, sequence_id:'sequence-1', status:'completed',
    phase:'completed', draft_render_id:'current-draft' })];
  h.state.selectionData = selectionView({ revision:1, adopted:prior,
    versions:[newest, current, prior], history:[eventFor(prior, 1, 'old-adoption')] });
  await h.load();
  await showFormalVersion(h, prior.version_id);
  assert.equal(h.$('production-run-video').src, prior.video_url);

  h.state.context.workflowView = 'delivery';
  h.panel.render();
  assert.equal(h.$('production-run-video').src, '/api/v1/renders/current-draft/video');
  assert.equal(selectionField(h,'version').children.some(option => option.value === prior.version_id), false);
  assert.equal(selectionField(h,'history').hidden, true);
  await showFormalVersion(h, prior.version_id);
  await acknowledgeSelection(h);
  await selectionField(h,'apply').emit('click');
  assert.equal(posts(h).length, 0);

  await showFormalVersion(h, newest.version_id);
  assert.equal(h.$('production-run-video').src, newest.video_url);
  assert.equal(selectionField(h,'compare').hidden, true);
  await acknowledgeSelection(h);
  await selectionField(h,'apply').emit('click');
  assert.equal(posts(h).length, 1);
  assert.equal(posts(h)[0].options.body.version_id, newest.version_id);
});

test('formal catalogue, viewing and playback stay read-only until explicit version confirmation', async () => {
  const h = harness();
  h.state.context.enabled = false;
  h.state.selectionData = selectionView();
  h.state.refreshAction = h.load;
  h.state.selectionTransport = (path, options) => {
    if (options.method === 'POST') {
      h.state.selectionData = selectionView({revision:1,adopted:newest,history:[eventFor(newest,1,options.idempotencyKey)]});
    }
    return h.state.selectionData;
  };
  await h.load();
  assert.equal(h.$('production-runs-panel').hidden,false);
  assert.match(selectionField(h,'current').textContent,/尚未采用/);
  assert.equal(h.$('production-run-player').hidden,true);
  assert.equal(posts(h).length,0);

  await showFormalVersion(h,newest.version_id);
  assert.equal(h.$('production-run-video').src,newest.video_url);
  assert.equal(selectionField(h,'compare').hidden,true);
  assert.equal(selectionField(h,'apply').disabled,true);
  await h.$('production-run-video').emit('play');
  await selectionField(h,'apply').emit('click');
  assert.equal(posts(h).length,0);

  await acknowledgeSelection(h);
  await showFormalVersion(h,oldest.version_id);
  assert.equal(selectionField(h,'apply').disabled,true,'changing versions clears the old confirmation');
  await showFormalVersion(h,newest.version_id);
  await acknowledgeSelection(h);
  await selectionField(h,'apply').emit('click');
  assert.deepEqual(posts(h),[{path:selectionPath,options:{method:'POST',
    body:{version_id:newest.version_id,expected_selection_revision:0},idempotencyKey:'selection:key-1'}}]);
  assert.match(selectionField(h,'current').textContent,/当前采用版本 newest/);
  assert.equal(selectionField(h,'confirmation').hidden,true);
  assert.equal(selectionField(h,'history-items').children.length,1);
  assert.equal(h.$('production-run-video').src,newest.video_url);
});

test('registered history restores earlier versions explicitly and A/B comparison preserves the same time', async () => {
  const h = harness();
  const first = eventFor(oldest,1,'older');
  const second = eventFor(current,2,'current');
  h.state.selectionData = selectionView({revision:2,adopted:current,history:[second,first]});
  h.state.refreshAction = h.load;
  h.state.selectionTransport = (path, options) => {
    if (options.method === 'POST') {
      h.state.selectionData = selectionView({revision:3,adopted:oldest,
        history:[eventFor(oldest,3,options.idempotencyKey,{action:'restore',previous_source:current}),second,first]});
    }
    return h.state.selectionData;
  };
  await h.load();
  const history = selectionField(h,'history-items');
  await history.children[1].children[0].emit('click');
  assert.equal(h.$('production-run-video').src,oldest.video_url);
  assert.equal(selectionField(h,'apply').textContent.trim(),'恢复所选版本');
  assert.equal(selectionField(h,'compare').hidden,false);
  assert.equal(selectionField(h,'compare-candidate')['aria-pressed'],'true');

  const video = h.$('production-run-video');
  video.currentTime = 4.25;
  await selectionField(h,'compare-current').emit('click');
  assert.equal(video.src,current.video_url);
  assert.equal(video.preload,'metadata');
  assert.equal(selectionField(h,'confirmation').hidden,true);
  video.currentTime = 0;
  video.readyState = 1;
  video.duration = 20;
  video.currentSrc = 'https://test.invalid' + oldest.video_url;
  await video.emit('loadedmetadata');
  assert.equal(video.currentTime,0,'stale metadata from the previous source is ignored');
  video.currentSrc = 'https://test.invalid' + current.video_url;
  await video.emit('loadedmetadata');
  assert.equal(video.currentTime,4.25);
  assert.equal(selectionField(h,'compare-current')['aria-pressed'],'true');

  video.currentTime = 16.75;
  await selectionField(h,'compare-candidate').emit('click');
  assert.equal(video.src,oldest.video_url);
  video.currentSrc = 'https://test.invalid' + oldest.video_url;
  video.duration = 10;
  video.currentTime = 0;
  await video.emit('loadedmetadata');
  assert.equal(video.currentTime,0);
  assert.match(selectionField(h,'seek-note').textContent,/16.75 秒前已结束/);
  await selectionField(h,'compare-current').emit('click');
  video.currentSrc = 'https://test.invalid' + current.video_url;
  video.duration = 20;
  await video.emit('loadedmetadata');
  assert.equal(video.currentTime,16.75);
  await selectionField(h,'compare-candidate').emit('click');
  assert.equal(posts(h).length,0);
  await acknowledgeSelection(h);
  await selectionField(h,'apply').emit('click');
  assert.deepEqual(posts(h)[0].options.body,{version_id:oldest.version_id,expected_selection_revision:2});
  assert.match(history.children[0].textContent,/恢复 oldest/);
  assert.match(selectionField(h,'current').textContent,/当前采用版本 oldest/);
});

test('selection conflict requires a fresh acknowledgement and an older registered version is labeled restore', async () => {
  const h = harness();
  const adopted = eventFor(current,1,'first');
  h.state.selectionData = selectionView({revision:1,adopted:current,history:[adopted]});
  h.state.refreshAction = h.load;
  h.state.selectionTransport = (path, options) => {
    if (options.method === 'POST') {
      h.state.selectionData = selectionView({revision:2,adopted:newest,
        history:[eventFor(newest,2,'concurrent'),adopted]});
      throw Object.assign(new Error('conflict'),{status:409});
    }
    return h.state.selectionData;
  };
  await h.load();
  await showFormalVersion(h,oldest.version_id);
  assert.equal(selectionField(h,'apply').textContent.trim(),'恢复所选版本');
  await acknowledgeSelection(h);
  await selectionField(h,'apply').emit('click');
  assert.match(selectionField(h,'current').textContent,/当前采用版本 newest/);
  assert.match(selectionField(h,'error').textContent,/采用状态已变化/);
  assert.equal(selectionField(h,'apply').disabled,true);
  await selectionField(h,'apply').emit('click');
  assert.equal(posts(h).length,1);
});

test('selection reconciles the original lost write against history and never repeats it automatically', async () => {
  const h = harness();
  h.state.selectionData = selectionView();
  h.state.refreshAction = h.load;
  h.state.selectionTransport = (path, options) => {
    if (options.method === 'POST') {
      h.state.selectionData = selectionView({revision:2,adopted:current,history:[
        eventFor(current,2,'another-writer'),eventFor(newest,1,options.idempotencyKey),
      ]});
      throw new TypeError('lost response');
    }
    return h.state.selectionData;
  };
  await h.load();
  await showFormalVersion(h,newest.version_id);
  await acknowledgeSelection(h);
  await selectionField(h,'apply').emit('click');
  assert.equal(posts(h).length,1);
  assert.equal(selectionField(h,'retry').hidden,true);
  assert.equal(selectionField(h,'apply').disabled,true);
  assert.match(selectionField(h,'current').textContent,/当前采用版本 current/);
  assert.equal(selectionField(h,'history-items').children.length,2);
});

test('selection retry reuses the exact intent and delayed views cannot switch the player across projects', async () => {
  const h = harness();
  h.state.selectionData = selectionView();
  h.state.refreshAction = h.load;
  let attempted = false;
  h.state.selectionTransport = (path, options) => {
    if (options.method === 'POST') {
      if (!attempted) {
        attempted = true;
        throw new TypeError('lost response');
      }
      h.state.selectionData = selectionView({revision:1,adopted:newest,history:[eventFor(newest,1,options.idempotencyKey)]});
    }
    return h.state.selectionData;
  };
  await h.load();
  await showFormalVersion(h,newest.version_id);
  await acknowledgeSelection(h);
  await selectionField(h,'apply').emit('click');
  assert.equal(selectionField(h,'retry').hidden,false);
  await selectionField(h,'retry').emit('click');
  assert.deepEqual(posts(h)[0],posts(h)[1]);

  let release;
  h.state.selectionTransport = () => new Promise(resolve => {release = resolve;});
  const oldRead = h.load();
  h.state.context.project = project('p2');
  h.state.context.epoch++;
  h.panel.render();
  release(h.state.selectionData);
  await oldRead;
  assert.equal(h.$('production-formal-versions').hidden,true);
  assert.equal(h.$('production-run-player').hidden,true);
  assert.equal(h.$('production-run-video').src,undefined);
});

test('reload previews and downloads the adopted version while allowing fixed draft, Git and version inspection', async () => {
  const h = harness();
  const first = eventFor(current,1,'initial');
  const next = eventFor(newest,2,'external');
  const last = eventFor(oldest,3,'external-restore',{action:'restore'});
  h.state.data = {runs:[readyRun()]};
  h.state.selectionData = selectionView({revision:1,adopted:current,history:[first]});
  h.state.gitData = {available:true,bases:[gitBase],previews:[gitRow({status:'completed',preview_url:gitMedia})]};
  await h.load();
  const video = h.$('production-run-video'), download = h.$('download-production-run');
  assert.equal(video.src,current.video_url);
  assert.equal(download.href,current.video_url);
  assert.equal(download.download,'version-current.mp4');
  assert.match(download.textContent,/正式版本/);
  assert.match(h.$('production-run-player-heading').textContent,/当前采用版本/);

  h.state.selectionData = selectionView({revision:2,adopted:newest,history:[next,first]});
  await h.load();
  assert.equal(video.src,newest.video_url,'default playback follows external adoption');
  await showFormalVersion(h,current.version_id);
  assert.equal(video.src,current.video_url);
  h.state.selectionData = selectionView({revision:3,adopted:oldest,history:[last,next,first]});
  await h.load();
  assert.equal(video.src,current.video_url,'explicit inspection stays on the chosen version');
  assert.equal(download.href,current.video_url);

  const draft = selectionField(h,'version').children.find(option => option.textContent.trim() === '查看整片草稿');
  await showFormalVersion(h,draft.value);
  assert.equal(video.src,'/api/v1/renders/draft-render/video');
  assert.match(download.textContent,/整片草稿/);
  await h.load();
  assert.equal(video.src,'/api/v1/renders/draft-render/video');
  await showFormalVersion(h,'');
  assert.equal(video.src,oldest.video_url);
  const git = gitField(h,'select');
  git.value = 'preview-1';
  await git.emit('change');
  assert.equal(video.src,gitShot);
  assert.equal(download.hidden,true);
  await h.load();
  assert.equal(video.src,gitShot);
  assert.equal(posts(h).length,0);
});

test('a first-shot trial offers the exact next batch without adopting it', async () => {
  const h = harness();
  const scope = { schema:'video.production-shot-scope.v1', mode:'trial', authorized_indices:[0],
    batches:[{ id:'batch-1', indices:[0], state:'awaiting_decision' }],
    awaiting_decision:true, paused:false, blockers:[], adopted:{}, sha256:'a'.repeat(64) };
  const first = run({ id:'scoped-run', status:'running', phase:'module', renderer_mode:'hyperframes-film',
    production_scope:scope, items:[run().items[0], { ...run().items[0], scene_id:'p1-scene-2', title:'第二段' }] });
  h.state.data = { runs:[first] };
  h.state.transport = (path, options) => options.method === 'POST'
    ? { ...first, production_scope:{ ...scope, authorized_indices:[0, 1], sha256:'b'.repeat(64) } }
    : h.state.data;
  await h.load();
  assert.equal(h.$('production-scope').hidden, false);
  assert.equal(h.$('production-scope-continue').hidden, false);
  assert.match(h.$('production-scope-status').textContent, /等待确认/);
  assert.match(h.$('production-run-status').textContent, /镜头制作 · 第 1 段待确认/);
  const select = h.$('production-scope-next');
  assert.ok([...select.children].some(option => option.value === 'count:1'));
  select.value = 'count:1';
  await h.$('production-scope-continue').emit('click');
  const [post] = posts(h).filter(row => row.path.endsWith('/production-scope'));
  assert.equal(post.options.body.action, 'continue');
  assert.equal(post.options.body.count, 1);
  assert.equal(post.options.body.expected_sha256, 'a'.repeat(64));
});
const descendants = root => root.children.flatMap(child=>[child,...descendants(child)]);
const actorRun = fields => run({status:'completed',phase:'completed',current:true,renderer_mode:'hyperframes-film',
  character_candidate_id:'old-character',art_lock:{modules:{character:{interface:{online_character:'canvas-author.v1'}}}},
  art_lock_sha256:'a'.repeat(64),items:[{scene_id:'p1-scene',module_version_id:'old-module',status:'completed'}],...fields});

test('production upgrade controls require this project published actor, explicit mapping and paid approval',async()=>{
 const h=harness();h.state.data={runs:[actorRun({})]};await h.load();h.panel.render();
 const root=h.$('production-character-continuity');assert.equal(root.hidden,false);assert.equal(posts(h).length,0);
 h.state.transport=(path,options)=>{
  if(path.endsWith('/directions'))return {items:[
   {status:'ready',candidate_id:'new-character',canvas_version_id:'actor-v2',character_sha256:'b'.repeat(64),canvas_review:{passed:true}},
   {status:'awaiting_review',candidate_id:'unpublished',canvas_version_id:'actor-v3',character_sha256:'c'.repeat(64),canvas_review:{passed:true}}]};
  return actorRun({status:'queued',phase:'module',character_upgrade:{status:'rebuilding',affected_indices:[0],seams:[]},character_upgrade_sha256:'d'.repeat(64)});
 };
 await action(root,'读取本项目已发布新角色').emit('click');
 const select=lookup(root,'select');assert.equal(select.children.length,2);assert.equal(select.value,'');
 assert.match(select.children[1].textContent,/actor-v2/);
 const send=action(root,'确认角色升级并重做受影响镜头');await send.emit('click');assert.equal(posts(h).length,0);
 select.value='new-character';await select.emit('change');
 const checks=descendants(root).filter(n=>n.tagName==='input');
 checks[0].checked=true;await checks[0].emit('change');assert.equal(send.disabled,true);
 checks[1].checked=true;await checks[1].emit('change');assert.equal(send.disabled,false);
 h.state.confirmPublish=true;await send.emit('click');
 assert.equal(posts(h).length,1);assert.equal(posts(h)[0].path,'/api/v1/production-runs/run-1/character-upgrade');
 assert.deepEqual(posts(h)[0].options.body,{expected_revision:4,old_candidate_id:'old-character',new_candidate_id:'new-character',confirm_same_character:true,approve_reproduction:true});
 h.state.context.workflowView='history';h.panel.render();assert.equal(root.hidden,true);
});

test('actual production continuity path has six empty human checks bound to scene version and receipt',async()=>{
 const h=harness(), upgraded=actorRun({status:'needs_input',phase:'character_continuity',blocked_reason:'character_continuity_review_required',
  character_upgrade:{status:'awaiting_review',affected_indices:[0],seams:[],timeline_sha256:'t'.repeat(64)},
  character_upgrade_sha256:'d'.repeat(64),character_call_evidence:[{scene_id:'p1-scene',module_version_id:'old-module',
    character_calls:{status:'verified',sha256:'e'.repeat(64)}}]});
 h.state.data={runs:[upgraded]};await h.load();h.panel.render();
 const root=h.$('production-character-continuity'), fields=descendants(root).filter(n=>n.tagName==='textarea');
 const statuses=descendants(root).filter(n=>n.tagName==='select');
 assert.equal(fields.length,6);assert.equal(statuses.length,6);
 assert.ok(fields.every(n=>n.value===''));assert.ok(statuses.every(n=>n.value===''));
 assert.match(root.textContent,/old-module/);assert.match(root.textContent,/e{64}/);
 const send=action(root,'提交六项人工复核并继续制作');assert.equal(send.disabled,true);
 for(const status of statuses){status.value='pass';await status.emit('change');}
 assert.equal(send.disabled,true);
 for(const field of fields){field.value='已观看当前版本：此项与前后镜头一致';await field.emit('input');}
 assert.equal(send.disabled,false);
 h.panel.render();assert.equal(lookup(root,'fieldset').children[1].children[1].value,'已观看当前版本：此项与前后镜头一致');
 h.state.transport=()=>actorRun({status:'queued'});await send.emit('click');
 const post=posts(h)[0];assert.equal(post.path,'/api/v1/production-runs/run-1/character-continuity-review');
 assert.equal(post.options.body.upgrade_sha256,'d'.repeat(64));
 assert.equal(post.options.body.scenes[0].receipt_sha256,'e'.repeat(64));
 assert.equal(Object.keys(post.options.body.scenes[0].checks).length,6);assert.deepEqual(post.options.body.seams,[]);
});

test('actual direction selection state fences new drafts, shows two readable reviews and allows abandon',async()=>{
 const h=harness(), waiting=directionJob({status:'awaiting_review',phase:'canvas_candidate_selection',
  intent:{creation_method:'canvas-author'},canvas_candidates:{selection_sha256:'d'.repeat(64),selected_id:null,items:[
   {id:'opaque-author-id',status:'awaiting_review',review:{passed:true,decision:'keep',blind:{summary:'第一眼克制'},style:{summary:'画风统一'}}},
   {id:'other-author-id',status:'failed',error:'missing_image',review:null}]}});
 await openDirectionPanel(h,[waiting]);
 assert.equal(h.$('direction-create-fields').hidden,true);assert.equal(h.$('direction-create').disabled,true);
 assert.equal(h.$('direction-canvas-create').disabled,true);assert.equal(h.$('direction-abandon').hidden,false);
 assert.match(h.$('direction-status').textContent,/明确选择晋级者/);
 assert.match(h.$('canvas-candidate-list').textContent,/候选 A/);assert.match(h.$('canvas-candidate-list').textContent,/第一眼克制/);
 assert.match(h.$('canvas-candidate-list').textContent,/画风统一/);assert.doesNotMatch(h.$('canvas-candidate-list').textContent,/opaque-author-id/);
 assert.equal(descendants(h.$('canvas-candidate-list')).filter(n=>n.tagName==='img').length,1);
 h.state.confirmAbandon=true;h.state.transport=()=>({...waiting,status:'abandoned'});
 await h.$('direction-abandon').emit('click');assert.match(posts(h)[0].path,/\/abandon$/);
 await closeDirectionPanel(h);
});
test('actual two-draft creation path keeps budget fill, shared consent and candidate consent separate',async()=>{
 const h=harness();await openDirectionPanel(h,[]);
 h.$('canvas-candidate-count').value='2';await h.$('canvas-candidate-count').emit('change');
 assert.equal(h.$('canvas-double-budget').hidden,false);
 h.$('direction-canvas-approve').checked=true;await h.$('direction-canvas-approve').emit('change');
 assert.equal(h.$('direction-canvas-create').disabled,true);
 h.$('canvas-candidate-review-minutes').value='60';h.$('canvas-budget-request-limit').value='16';
 for(const [k,v] of Object.entries({tasks:1,requests:16,renders:4,images:24,minutes:60}))h.$('canvas-budget-recovery-'+k).value=String(v);
 await h.$('canvas-candidate-budget-suggest').emit('click');
 assert.notEqual(h.$('canvas-budget-enable').checked,true);assert.notEqual(h.$('canvas-candidate-approve').checked,true);
 h.$('canvas-budget-enable').checked=true;await h.$('canvas-budget-enable').emit('change');
 assert.equal(h.$('direction-canvas-create').disabled,true);
 h.$('canvas-candidate-approve').checked=true;await h.$('canvas-candidate-approve').emit('change');
 assert.equal(h.$('direction-canvas-create').disabled,false);
 h.state.transport=()=>directionJob({status:'awaiting_review',phase:'canvas_candidate_selection'});
 await h.$('direction-canvas-create').emit('click');
 const body=posts(h)[0].options.body;assert.equal(body.canvas_candidates,2);
 assert.equal(body.canvas_budget.limits.tasks,10);assert.equal(body.canvas_budget.limits.seconds,600*60);
 assert.equal(body.canvas_budget.final_review.seconds,180*60);assert.equal(body.canvas_budget.final_review.images,26);
 await closeDirectionPanel(h);
});

test('every affected scene and seam requires its own six observations, leaving unrelated scene intact',async()=>{
 const h=harness();h.state.context.project.scenes=[0,1,2].map(i=>({id:'s'+i,title:'段'+i,narration:'旁白'}));
 const current=actorRun({status:'needs_input',phase:'character_continuity',items:[0,1,2].map(i=>({scene_id:'s'+i,module_version_id:'module-'+i})),
  character_upgrade:{status:'awaiting_review',affected_indices:[0,2],seams:[[0,1],[1,2]]},character_upgrade_sha256:'d'.repeat(64),
  character_call_evidence:[0,2].map(i=>({scene_id:'s'+i,module_version_id:'module-'+i,character_calls:{status:'verified',sha256:String(i+1).repeat(64)}}))});
 h.state.data={runs:[current]};await h.load();h.panel.render();
 const root=h.$('production-character-continuity'), selects=descendants(root).filter(n=>n.tagName==='select'), fields=descendants(root).filter(n=>n.tagName==='textarea');
 assert.equal(selects.length,24);assert.equal(fields.length,24);
 const send=action(root,'提交六项人工复核并继续制作');
 for(const input of selects){input.value='pass';await input.emit('change');}
 for(const input of fields.slice(0,-1)){input.value='已核对实际镜头';await input.emit('input');}
 assert.equal(send.disabled,true);fields.at(-1).value='已核对衔接的故事状态';await fields.at(-1).emit('input');
 assert.equal(send.disabled,false);h.state.transport=()=>({...current,status:'queued'});await send.emit('click');
 const body=posts(h)[0].options.body;assert.deepEqual(body.scenes.map(r=>r.scene_id),['s0','s2']);
 assert.deepEqual(body.seams.map(r=>r.module_version_ids),[['module-0','module-1'],['module-1','module-2']]);
});

test('adopted actorless plans suppress cast panels and hidden events in every formal stage', async () => {
  for (const depth of ['direct','assets']) for (const workflow_mode of ['manual','automatic']) {
    const h=harness();
    h.state.context.project.workflow_mode=workflow_mode;
    h.state.context.project.joint_plan.direction=directedPlan(depth);
    for (const stage of ['plan','audio','assets','shots']) {
      h.state.context.workflowView=stage;h.state.context.workflowPlanning='visuals';
      h.panel.render();
      assert.equal(h.$('character-studies').hidden,true);
      assert.equal(h.$('production-character-choice').hidden,true);
      assert.equal(h.$('direction-performance').hidden,true);
      h.$('character-studies').open=true;
      for(const id of ['character-studies','character-refresh','character-create','character-draw','direction-create','direction-canvas-create','direction-refresh','canvas-source-load'])
        await h.$(id).emit(id==='character-studies'?'toggle':'click');
    }
    assert.equal(h.state.calls.length,0);
    assert.equal(h.$('production-character-continuity').hidden,true);
    assert.equal(h.$('film-direction').hidden,false);
    assert.match(h.$('direction-detail').textContent,depth==='assets'?/铅笔/:/直接制作/);
  }
});

test('explicit no visual cast closes independent entry while ordinary projects retain it',async()=>{
  const h=harness();h.state.context.workflowView='assets';h.panel.render();
  assert.equal(h.$('character-studies').hidden,false);
  h.state.context.project.workflow_brief_visual_cast='none';h.panel.render();
  assert.equal(h.$('character-studies').hidden,true);
  h.$('character-studies').open=true;await h.$('character-studies').emit('toggle');
  await h.$('character-refresh').emit('click');assert.equal(h.state.calls.length,0);
  delete h.state.context.project.workflow_brief_visual_cast;h.panel.render();
  assert.equal(h.$('character-studies').hidden,false);
});

test('same-project actorless adoption discards old cast selection and ignores pending history',async()=>{
  const h=harness();h.state.context.workflowView='assets';h.panel.render();
  let finish;h.state.transport=()=>new Promise(resolve=>{finish=resolve;});
  h.$('character-studies').open=true;const loading=h.$('character-studies').emit('toggle');
  h.$('production-character').value='old-actor';
  h.state.context.project.joint_plan.direction=directedPlan('assets');h.panel.render();
  finish({items:[study({selected_candidate_id:'sun'})]});await loading;
  assert.equal(h.$('character-candidates').children.length,0);
  assert.equal(h.$('production-character').value,'');
  assert.equal(h.$('character-studies').hidden,true);
  h.state.context.project=project('p2');h.panel.render();
  assert.equal(h.$('production-character').value,'');
  assert.equal(h.$('character-candidates').children.length,0);
});

test('actorless adoption disables retained upgrade and continuity controls before another render',async()=>{
  const h=harness();h.state.data={runs:[actorRun()]};await h.load();
  const root=h.$('production-character-continuity');
  assert.equal(root.hidden,false);
  const retained=descendants(root).filter(n=>n.tagName==='button');
  h.state.context.project.joint_plan.direction=directedPlan('direct');
  for(const button of retained) await button.emit('click');
  assert.equal(h.state.calls.filter(c=>/character-upgrade|character-studies/.test(c.path)).length,0);
  h.panel.render();assert.equal(root.hidden,true);assert.equal(root.children.length,0);
});
