import test from 'node:test';
import assert from 'node:assert/strict';
import {createCanvasCandidateControls} from '../../video_workbench/web/canvas-candidate-controls.mjs';
class Element {
 constructor(){this.value='';this.children=[];this.listeners={};}
 append(...items){this.children.push(...items);}
 replaceChildren(...items){this.children=items;}
 addEventListener(name,fn){this.listeners[name]=fn;}
 async click(){await this.listeners.click?.();}
}
function harness(){
 const elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
 const job={id:'job',current:true,status:'awaiting_review',phase:'canvas_candidate_selection',canvas_candidates:{selection_sha256:'frozen',items:[
  {id:'second',status:'ready',review:{passed:true,decision:'keep'},revisions:5},
  {id:'first',status:'ready',review:{passed:true,decision:'keep'},revisions:0}]}};
 const session={},calls=[];let fail=true;
 const controls=createCanvasCandidateControls({document:{getElementById:$},getSession:()=>session,getJob:()=>job,
 current:()=>true,url:()=>'/directions',node:(tag,text)=>Object.assign(new Element(),{tag,textContent:text}),
 error:()=>{},update:()=>{},makeKey:()=>String(calls.length),request:async(path,options)=>{
 calls.push({path,options});if(fail)throw Error('lost');return job;}});
 return {controls,$,job,calls,setSuccess:()=>{fail=false;}};
}
test('single draft remains legacy; selecting two is explicit',()=>{
 const h=harness();assert.deepEqual(h.controls.creationOptions(),{});
 h.$('canvas-candidate-count').value='2';
 assert.throws(()=>h.controls.creationOptions(),/共用预算/);
 h.$('canvas-budget-enable').checked=true;h.$('canvas-candidate-approve').checked=true;
 h.$('canvas-candidate-review-minutes').value='60';h.$('canvas-budget-request-limit').value='16';
 for(const key of ['tasks','requests','renders','images','minutes'])h.$('canvas-budget-recovery-'+key).value=String({tasks:1,requests:16,renders:4,images:24,minutes:60}[key]);
 h.$('canvas-candidate-budget-suggest').listeners.click();
 assert.deepEqual(h.controls.creationOptions(),{canvas_candidates:2});
 h.controls.reset();assert.deepEqual(h.controls.creationOptions(),{});
});
test('ordering and revision count do not select winner; retries retain key and evidence',async()=>{
 const h=harness();h.controls.render();assert.equal(h.calls.length,0);
 let card=h.$('canvas-candidate-list').children[1];await card.children.find(x=>x.tag==='button').click();
 h.setSuccess();card=h.$('canvas-candidate-list').children[1];await card.children.find(x=>x.tag==='button').click();
 assert.equal(h.calls[0].options.idempotencyKey,h.calls[1].options.idempotencyKey);
 assert.deepEqual(h.calls[0].options.body,{candidate_id:'second',rejected_ids:[],selection_sha256:'frozen',approve:true});
});
test('human veto prevents promotion; rejection does not grant paid continuation',async()=>{
 const h=harness();h.job.canvas_candidates.items[0].rejected=true;h.controls.render();
 assert.equal(h.$('canvas-candidate-list').children[1].children.find(x=>x.tag==='button').disabled,true);
 const card=h.$('canvas-candidate-list').children[2];await card.children.filter(x=>x.tag==='button')[1].click();
 assert.equal(h.calls[0].options.body.approve,false);assert.equal(h.calls[0].options.body.candidate_id,null);
});

test('suggested budget is an explicit fill without consent and covers draft, final and recovery',async()=>{
 const h=harness();h.$('canvas-candidate-count').value='2';
 h.$('canvas-candidate-review-minutes').value='60';h.$('canvas-budget-request-limit').value='16';
 for(const [k,v] of Object.entries({tasks:1,requests:16,renders:4,images:24,minutes:60}))h.$('canvas-budget-recovery-'+k).value=String(v);
 await h.$('canvas-candidate-budget-suggest').click();
 assert.equal(h.$('canvas-budget-final-tasks').value,'3');
 assert.equal(h.$('canvas-budget-final-requests').value,'48');
 assert.equal(h.$('canvas-budget-final-minutes').value,'180');
 assert.equal(h.$('canvas-budget-total-minutes').value,'600');
 assert.equal(h.$('canvas-budget-total-tasks').value,'10');
 assert.equal(h.$('canvas-budget-total-requests').value,'136');
 assert.notEqual(h.$('canvas-budget-enable').checked,true);
 assert.notEqual(h.$('canvas-candidate-approve').checked,true);
 h.$('canvas-budget-enable').checked=h.$('canvas-candidate-approve').checked=true;
 h.$('canvas-budget-final-images').value='24';
 assert.match(h.controls.validationError(),/终审预留图片至少 26/);
});
test('historic, unreviewed and stale cards cannot submit even when programmatically clicked',async()=>{
 for(const patch of [{current:false},{phase:'canvas_candidates'},{status:'abandoned'},{is_head:false}]){
 const h=harness();Object.assign(h.job,patch);h.controls.render();
 const card=h.$('canvas-candidate-list').children[1];await card.children.find(x=>x.tag==='button').click();assert.equal(h.calls.length,0);
 }
});
