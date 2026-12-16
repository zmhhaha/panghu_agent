import test from 'node:test';
import assert from 'node:assert/strict';
import {createRefinementRequest,createRefinementsPanel} from '../../video_workbench/web/refinements.mjs';

const source={run_id:'run',version_id:'original',sha256:'a'.repeat(64)};
const project={id:'project',revision:3,scenes:[{id:'one'},{id:'two'}]};
const sequence=()=>({id:'sequence',sources:[source],automatic_finished:true,active:false,
  limits:{automatic:1,user_requested:2},consumed:{automatic:1,user_requested:0},remaining:{automatic:0,user_requested:2}});
const automatic=()=>({id:'default',project_id:'project',sequence_id:'sequence',kind:'automatic',source,
  status:'completed',phase:'finished',review:{summary:'仅核对抽帧',issues:[],limitations:['未连续播放']},
  result:{source,revision_performed:false}});
const finding={
  id:'finding:issue-one',problem:'左下角文字进入画面边缘',change_target:'保持文字在安全区内',
  start_seconds:1.25,end_seconds:2.875,
  requirement_item:{scope:{kind:'time_range',start_seconds:1.25,end_seconds:2.875},
    problem:'左下角文字进入画面边缘',expected:'保持文字在安全区内'},
  evidence:{source,measurement_status:'measured',
    frames:[{frame_id:'frame-004',time_seconds:1.25,image_url:'/api/refinements/default/frames/frame-004'}],
    region:{x:5,y:70,width:30,height:12},viewport:{width:160,height:90}},
};

class Element {
  constructor(tag='div'){this.tagName=tag;this.dataset={};this.children=[];this.listeners=new Map();this.content='';this.value='';this.checked=false;this.hidden=false;this.disabled=false;this.pauses=0;}
  set textContent(value){this.content=String(value);this.children=[];}
  get textContent(){return [this.content,...this.children.map(row=>row.textContent)].join('\n');}
  set innerHTML(value){throw Error('Executable markup forbidden');}
  append(...rows){this.children.push(...rows);}
  replaceChildren(...rows){this.content='';this.children=rows;}
  setAttribute(name,value){this[name]=value;}
  removeAttribute(name){delete this[name];}
  set src(value){this.url=value;this.readyState=0;}
  get src(){return this.url;}
  load(){this.readyState=0;}
  pause(){this.paused=true;this.pauses++;}
  find(predicate){return predicate(this) ? this : this.children.map(row=>row.find(predicate)).find(Boolean);}
  addEventListener(name,fn){this.listeners.set(name,[...(this.listeners.get(name)??[]),fn]);}
  async emit(name){for(const fn of this.listeners.get(name)??[])await fn({target:this,preventDefault(){}});}
}

function harness(){
  const root=new Element(),saved=new Map();
  const state={context:{project,owner:'developer',epoch:1,unsaved:false,projectBusy:false,
    run:{id:'run',current:true,sequence_id:'sequence',sequence_registration:{source}}},
    data:{enabled:true,sequences:[sequence()],operations:[automatic()]},calls:[],errors:[],successes:[],transport:null};
  const storage={getItem:key=>saved.get(key)??null,setItem:(key,value)=>saved.set(key,value),removeItem:key=>saved.delete(key)};
  let panel;
  panel=createRefinementsPanel({document:{createElement:tag=>new Element(tag),getElementById:id=>root},
    getContext:()=>state.context,request:async(path,options={})=>{state.calls.push({path,options});return state.transport?state.transport(path,options):structuredClone(state.data);},
    refresh:()=>panel.load(state.context.project.id,state.context.epoch),onError:error=>state.errors.push(error),onSuccess:text=>state.successes.push(text),
    storage,makeRequestId:()=> 'film-refinement:test'});
  return {state,panel,storage,saved,load:()=>panel.load(state.context.project.id,state.context.epoch)};
}
const posts=h=>h.state.calls.filter(row=>row.options.method==='POST');

test('aesthetic advice stays separate from findings and cites only the reviewed batch',async()=>{
  const h=harness();
  const item={status:'advisory',frame_ids:['view1'],evidence:'冷色轮廓与阴影接近',suggestion:'可以提亮边缘'};
  h.state.data.operations[0].review.aesthetic_batches=[
    {aesthetics:{color_light:item},times:{view1:1.25}},
    {aesthetics:{color_light:item},times:{view1:6.5}}];
  await h.load();
  assert.match(h.panel.nodes.history.textContent,/色彩与光影 · 建议 · 1.25 秒/);
  assert.match(h.panel.nodes.history.textContent,/6.50 秒/);
  assert.match(h.panel.nodes.history.textContent,/可以提亮边缘/);
  assert.equal(posts(h).length,0);
});

test('staged review shows its current run only after a prior draft was selected',async()=>{
  const h=harness();
  h.state.context.project={...project,workflow_mode:'manual'};
  await h.load();
  assert.equal(h.panel.nodes.chooser.value,'original');
  const nextSource={run_id:'next-run',version_id:'next-draft',sha256:'b'.repeat(64)};
  h.state.context.run={id:'next-run',current:true,sequence_id:'next-sequence',sequence_registration:{source:nextSource}};
  h.state.data.sequences.push({...sequence(),id:'next-sequence',sources:[nextSource],automatic_finished:false});
  await h.load();
  assert.equal(h.panel.nodes.chooser.value,'next-draft');
  assert.deepEqual(h.panel.nodes.chooser.children.map(option=>option.value),['next-draft']);
  assert.equal(h.panel.nodes.player.src,'/api/v1/renders/next-draft/video');
  assert.doesNotMatch(h.panel.nodes.history.textContent,/仅核对抽帧/);
});

test('whole-film requests preserve source identity and enforce default plus two explicit user rounds',()=>{
  const request=createRefinementRequest(project,source,'user_requested',{instruction:'  改善对象主次  '},sequence(),{requestId:'request'});
  assert.deepEqual(request.body,{source,kind:'user_requested',request_id:'request',instruction:'改善对象主次'});
  for(const data of [{...sequence(),automatic_finished:false},{...sequence(),remaining:{user_requested:0}}])
    assert.throws(()=>createRefinementRequest(project,source,'user_requested',{instruction:'改进'},data,{requestId:'request'}));
  assert.throws(()=>createRefinementRequest(project,source,'automatic',{},sequence(),{requestId:'request'}));
  assert.throws(()=>createRefinementRequest(project,source,'user_requested',{instruction:'改进'},sequence(),{requestId:'request',unsaved:true}));
});

test('requirements remain exact scoped problems with one finite render budget and no acceptance fields',()=>{
  const items=[{scope:{kind:'time_range',start_seconds:2,end_seconds:4.5},problem:'遮挡主体',expected:'主体清楚可见'}];
  const request=createRefinementRequest(project,source,'requirements',{items},{...sequence(),remaining:{user_requested:0}},{requestId:'requirements'});
  assert.deepEqual(request.body.items,items);
  assert.deepEqual(request.body.budget,{max_agent_tasks:3,max_renders:1});
  assert.doesNotMatch(JSON.stringify(request.body),/accepted|adopt|audio_reviewed/);
  for(const bad of [[],[{...items[0],expected:''}],[{...items[0],scope:{kind:'time_range',start_seconds:4,end_seconds:3}}]])
    assert.throws(()=>createRefinementRequest(project,source,'requirements',{items:bad},sequence(),{requestId:'requirements'}));
});

test('opening and playing original or revised drafts never spends work or asserts human review',async()=>{
  const h=harness(),revised={...source,version_id:'revised',sha256:'b'.repeat(64)};
  h.state.data.operations.unshift({...automatic(),id:'revision',kind:'user_requested',result:{source:revised,revision_performed:true}});
  h.state.data.sequences[0].sources.push(revised);
  await h.load();
  assert.equal(h.panel.nodes.player.src,'/api/v1/renders/original/video');
  h.panel.nodes.chooser.value='revised';await h.panel.nodes.chooser.emit('change');
  assert.equal(h.panel.nodes.player.src,'/api/v1/renders/revised/video');
  assert.match(h.panel.nodes.note.textContent,/未经人工认可/);
  assert.match(h.panel.nodes.history.textContent,/尚未再次完整审阅或试听/);
  await h.panel.nodes.player.emit('play');assert.equal(posts(h).length,0);
});

test('explicit viewing acknowledgement and one click issue only one user request',async()=>{
  const h=harness();await h.load();h.panel.nodes.instruction.value='降低视觉拥挤';await h.panel.nodes.instruction.emit('input');
  await h.panel.start('user_requested');assert.equal(posts(h).length,0);
  h.panel.nodes.acknowledged.checked=true;await h.panel.nodes.acknowledged.emit('change');
  h.state.transport=(path,options)=>{
    if(options.method==='POST'){
      const row={...automatic(),id:'requested',status:'running',phase:'review',kind:'user_requested',request_id:options.body.request_id,result:null};
      h.state.data.operations.unshift(row);h.state.data.sequences[0].active=true;return row;
    }return structuredClone(h.state.data);
  };
  await h.panel.start('user_requested');await h.panel.start('user_requested');
  assert.equal(posts(h).length,1);assert.equal(posts(h)[0].options.body.instruction,'降低视觉拥挤');
  assert.equal(h.panel.hasUnresolvedOperation(),true);assert.equal(h.saved.size,0);
});

test('lost acknowledgement is recovered by exact request ID through GET without another submission',async()=>{
  const h=harness();await h.load();h.panel.nodes.acknowledged.checked=true;
  h.panel.nodes.instruction.value='改善节奏';await h.panel.nodes.instruction.emit('input');
  h.state.transport=(path,options)=>{
    if(options.method==='POST'){
      h.state.data.operations.unshift({...automatic(),id:'lost',kind:'user_requested',request_id:options.body.request_id,status:'running',result:null});
      throw new TypeError('response lost');
    }return structuredClone(h.state.data);
  };
  await h.panel.start('user_requested');await h.panel.start('user_requested');
  assert.equal(posts(h).length,1);assert.equal(h.saved.size,0);assert.equal(h.panel.hasUnresolvedOperation(),true);
});

test('unknown submissions survive refresh and unavailable storage blocks paid work',async()=>{
  const h=harness();await h.load();h.panel.nodes.acknowledged.checked=true;h.panel.nodes.instruction.value='改善';await h.panel.nodes.instruction.emit('input');
  h.state.transport=(path,options)=>{if(options.method==='POST')throw new TypeError('lost');return structuredClone(h.state.data);};
  await h.panel.start('user_requested');await h.load();await h.panel.start('user_requested');
  assert.equal(posts(h).length,1);assert.equal(h.saved.size,1);assert.match(h.panel.nodes.note.textContent,/不会重复提交/);
  const reopened=harness();for(const [key,value]of h.saved)reopened.saved.set(key,value);
  reopened.state.data.operations.unshift({...automatic(),id:'recovered',request_id:'film-refinement:test',status:'running',result:null});
  await reopened.load();assert.equal(reopened.saved.size,0);assert.equal(posts(reopened).length,0);
  assert.equal(reopened.panel.hasUnresolvedOperation(),true);
  const broken=harness();await broken.load();broken.panel.nodes.acknowledged.checked=true;broken.panel.nodes.instruction.value='改善';await broken.panel.nodes.instruction.emit('input');
  broken.storage.setItem=()=>{throw Error('unwritable');};await broken.panel.start('user_requested');assert.equal(posts(broken).length,0);
});

test('a definitive pre-admission unavailability leaves no unknown paid request',async()=>{
  const h=harness();await h.load();h.panel.nodes.acknowledged.checked=true;
  h.panel.nodes.instruction.value='改善节奏';await h.panel.nodes.instruction.emit('input');
  h.state.transport=(path,options)=>{if(options.method==='POST')throw Object.assign(Error('not admitted'),{status:503,code:'film_review_unavailable'});return structuredClone(h.state.data);};
  await h.panel.start('user_requested');
  assert.equal(posts(h).length,1);assert.equal(h.saved.size,0);assert.equal(h.panel.hasUnresolvedOperation(),false);
});

test('disabled or stale projects retain previews while blocking refinement requests',async()=>{
  const h=harness();h.state.data.enabled=false;await h.load();
  assert.equal(h.panel.nodes.player.hidden,false);assert.equal(h.panel.nodes.broad.disabled,true);
  h.state.data.enabled=true;h.state.context.run.current=false;await h.load();
  h.panel.nodes.acknowledged.checked=true;await h.panel.nodes.acknowledged.emit('change');
  h.panel.nodes.instruction.value='改进';await h.panel.nodes.instruction.emit('input');await h.panel.start('user_requested');
  assert.equal(posts(h).length,0);
});

test('a measured finding opens the exact frame, persists separately from manual text and requires explicit submit',async()=>{
  const h=harness(),{player,highlight,history,rows,requirements,acknowledged}=h.panel.nodes;
  h.state.data.operations[0].review.issues=[finding];
  h.state.data.operations[0].review.checks=[{check:'subtitle_clipping',status:'unavailable'}];
  highlight.style={};
  Object.assign(player,{currentTime:0,duration:4,videoWidth:160,videoHeight:90,clientWidth:320,clientHeight:240});
  await h.load();
  assert.match(history.textContent,/字幕裁切 · 抽帧证据不足/);
  const thumbnail=history.find(row=>row.className==='refinement-frame-button');
  assert.equal(thumbnail.children[0].src,'/api/v1/refinements/default/frames/frame-004');
  await thumbnail.emit('click');
  assert.equal(player.preload,'metadata');
  player.readyState=1;
  await player.emit('loadedmetadata');
  assert.equal(player.currentTime,1.25);
  assert.equal(highlight.hidden,false);
  assert.equal(highlight.style.left,'10px');
  assert.equal(highlight.style.top,'170px');
  player.currentTime=2;
  await player.emit('timeupdate');
  assert.equal(highlight.hidden,true);

  const manualProblem=rows.find(row=>row.tagName==='textarea');
  manualProblem.value='已有手填写法';
  await manualProblem.emit('input');
  await history.find(row=>row.content==='加入修改要求').emit('click');
  assert.equal(requirements.open,true);
  assert.match(rows.textContent,/左下角文字/);
  assert.equal(posts(h).length,0);
  await h.panel.start('requirements');
  assert.equal(posts(h).length,0);
  acknowledged.checked=true;
  await acknowledged.emit('change');
  h.state.transport=(path,options)=>{
    if(options.method!=='POST')return structuredClone(h.state.data);
    const row={...automatic(),id:'submitted',kind:'requirements',request_id:options.body.request_id,status:'running',result:null};
    h.state.data.operations.unshift(row);
    return row;
  };
  await h.panel.start('requirements');
  assert.deepEqual(posts(h)[0].options.body,{source,kind:'requirements',request_id:'film-refinement:test',
    findings:{review_operation_id:'default',issue_ids:[finding.id]}});
  assert.equal(rows.find(row=>row.tagName==='textarea').value,'已有手填写法');
});

test('unbound evidence stays inert and the A/B toggle preserves the reviewed time across media metadata',async()=>{
  const h=harness(),{history,player,compareBefore,compareAfter,compareBar}=h.panel.nodes;
  const revised={...source,version_id:'revised',sha256:'b'.repeat(64)};
  h.state.data.operations.unshift({...automatic(),id:'revision',kind:'requirements',result:{source:revised,revision_performed:true}});
  h.state.data.operations[0].review.issues=[{...finding,evidence:{...finding.evidence,source:revised}}];
  h.state.data.sequences[0].sources.push(revised);
  await h.load();
  assert.equal(history.find(row=>row.tagName==='img'),undefined);
  assert.equal(history.find(row=>row.content==='加入修改要求'),undefined);
  Object.assign(player,{currentTime:1.875,readyState:1,duration:4});
  await history.find(row=>row.content==='对比修改前后').emit('click');
  assert.equal(compareBar.hidden,false);
  assert.equal(compareBefore['aria-pressed'],'true');
  await compareAfter.emit('click');
  assert.equal(player.src,'/api/v1/renders/revised/video');
  player.currentTime=0;player.readyState=1;
  await player.emit('loadedmetadata');
  assert.equal(player.currentTime,1.875);
  assert.equal(compareAfter['aria-pressed'],'true');
  assert.equal(posts(h).length,0);
});

test('post-render evidence seeks only into its exact revised version and opens same-time comparison',async()=>{
  const h=harness(),{history,player,compareBefore,compareAfter}=h.panel.nodes;
  const revised={...source,version_id:'revised',sha256:'b'.repeat(64)};
  h.state.data.sequences[0].sources.push(revised);
  const revision={...automatic(),id:'revision',kind:'requirements'};
  revision.review.issues=[finding];
  revision.result={source:revised,revision_performed:true,verification:[
    {issue_id:finding.id,status:'resolved_in_sample',source:revised,detail:'复核样本中位于安全区',
      frames:[{frame_id:'post-frame-003',time_seconds:1.75,image_url:'/api/v1/refinements/revision/frames/post-frame-003'}]},
  ]};
  h.state.data.operations.unshift(revision);
  await h.load();
  assert.match(history.textContent,/复核抽帧中已解决/);
  const thumbnail=history.find(row=>row.className==='refinement-frame-button'&&row.textContent.includes('复核证据帧'));
  await thumbnail.emit('click');
  assert.equal(compareAfter['aria-pressed'],'true');
  assert.equal(player.src,'/api/v1/renders/revised/video');
  player.readyState=1;
  await player.emit('loadedmetadata');
  assert.equal(player.currentTime,1.75);
  await compareBefore.emit('click');
  player.currentTime=0;player.readyState=1;
  await player.emit('loadedmetadata');
  assert.equal(player.currentTime,1.75);
  assert.equal(posts(h).length,0);
});
