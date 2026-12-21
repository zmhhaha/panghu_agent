import test from 'node:test';
import assert from 'node:assert/strict';
import { createCanvasRevisionControls } from '../../video_workbench/web/canvas-revision-controls.mjs';

class Element {
  constructor() { this.value=''; this.checked=false; this.disabled=false; this.hidden=false; this.children=[]; this.listeners={}; this.textContent=''; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children=items; this.textContent=''; }
  addEventListener(name,fn) { (this.listeners[name] ??= []).push(fn); }
  async emit(name) { for (const fn of this.listeners[name] ?? []) await fn({target:this}); }
}

function harness() {
  const elements=new Map(), $=id=>{ if (!elements.has(id)) elements.set(id,new Element()); return elements.get(id); };
  const document={getElementById:$,createElement:()=>new Element()};
  const job={id:'child',current:true,is_head:true,status:'awaiting_review',phase:'canvas_review',
    character_sha256:'a'.repeat(64),review_sha256:'b'.repeat(64),
    canvas_review:{passed:false,decision:'revise',context:{summary:'needs work'}},
    canvas_budget:{usage_complete:true,authorization:{limits:{tasks:10,renders:10,images:100,seconds:3600},
      final_review:{tasks:1,requests:2},recovery:{tasks:1,requests:2}},used:{},remaining:{requests:6},calls:[],cost_status:'unknown'}};
  const session={id:'project',jobs:[job]}, state={calls:[],errors:[],updates:[],key:0, fail:false};
  const controls=createCanvasRevisionControls({document,getSession:()=>session,getJob:()=>job,current:()=>true,
    url:()=>'/api/v1/projects/project/directions',node:(tag,text)=>Object.assign(new Element(),{tagName:tag,textContent:text}),
    error:message=>state.errors.push(message),errorLabel:()=>'',onChange:()=>{},makeKey:()=>`key-${++state.key}`,
    update:async value=>state.updates.push(value),request:async(path,options)=>{
      state.calls.push({path,options});
      if (!options) return {source:state.source ?? 'export function face(){return "calm"}',character_sha256:job.character_sha256};
      if (state.fail) throw Object.assign(Error('lost response'),{status:503});
      return {id:'next'};
    }});
  controls.reset(); controls.render();
  return {controls,session,state,job,$};
}

test('budget is opt-in and reserves must fit the authorized total',()=>{
  const h=harness();
  assert.deepEqual(h.controls.creationOptions(),{});
  h.$('canvas-budget-enable').checked=true;
  const options=h.controls.creationOptions();
  assert.equal(options.director_policy,'manual');
  assert.equal(options.canvas_budget.limits.seconds,240*60);
  h.$('canvas-budget-total-tasks').value='1';
  assert.throws(()=>h.controls.creationOptions(),/预留/);
  h.$('canvas-budget-total-tasks').value='10';
  h.$('canvas-director-policy').value='derive';
  assert.throws(()=>h.controls.creationOptions(),/明确同意/);
  h.$('canvas-director-whole').checked=true;
  assert.deepEqual(h.controls.creationOptions().director_scope,['whole']);
});

test('a selected source snippet and review identity survive a lost response with the same key',async()=>{
  const h=harness();
  h.$('canvas-revision-motivation').value='clarify gaze';
  await h.$('canvas-revision-motivation').emit('input');
  assert.equal(h.$('canvas-director-derive').disabled,true);
  await h.$('canvas-source-load').emit('click');
  const source=h.$('canvas-revision-source');
  source.selectionStart=source.value.indexOf('calm'); source.selectionEnd=source.selectionStart+4;
  await h.$('canvas-source-select').emit('click');
  assert.equal(h.$('canvas-director-derive').disabled,false);
  h.state.fail=true;
  await h.$('canvas-director-derive').emit('click');
  h.state.fail=false;
  await h.$('canvas-director-derive').emit('click');
  const posts=h.state.calls.filter(c=>c.options?.method==='POST');
  assert.equal(posts.length,2);
  assert.equal(posts[0].options.idempotencyKey,posts[1].options.idempotencyKey);
  assert.deepEqual(posts[0].options.body.source_snippets,['calm']);
  assert.equal(posts[0].options.body.review_sha256,h.job.review_sha256);
  assert.match(h.$('canvas-budget-status').children.map(n=>n.textContent).join(' '),/费用未知/);
});

test('unknown usage stops new derivation but leaves an evidenced parent available for rollback',()=>{
  const h=harness();
  h.job.canvas_budget.usage_complete=false;
  h.job.parent_direction_id='parent';
  h.session.jobs.push({id:'parent',canvas_review:{passed:true,context:{summary:'valid'}}});
  h.$('canvas-revision-motivation').value='restore';
  h.controls.render();
  assert.equal(h.$('canvas-director-derive').disabled,true);
  assert.equal(h.$('canvas-director-rollback').disabled,false);
  assert.match(h.$('canvas-director-note').textContent,/用量待核实/);
});

test('textarea selection maps Unicode and normalized newlines back to the exact parent source',async()=>{
  const h=harness();
  h.state.source='const emoji="🐈";\r\nconst 神情="安静";\r\nconst body=1;';
  h.$('canvas-revision-motivation').value='refine';
  await h.$('canvas-revision-motivation').emit('input');
  await h.$('canvas-source-load').emit('click');
  const source=h.$('canvas-revision-source');
  source.selectionStart=source.value.indexOf('🐈');
  source.selectionEnd=source.value.indexOf('const body');
  await h.$('canvas-source-select').emit('click');
  await h.$('canvas-director-derive').emit('click');
  const post=h.state.calls.find(c=>c.options?.method==='POST');
  assert.deepEqual(post.options.body.source_snippets,['🐈";\r\nconst 神情="安静";\r\n']);
});
