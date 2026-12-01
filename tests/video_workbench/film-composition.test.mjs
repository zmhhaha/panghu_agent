import test from 'node:test';
import assert from 'node:assert/strict';
import {projectWorldPoint,resolveAnnotation,createComposition}
 from '../../video_workbench/motion_renderer/film_composition.mjs';
const identity=[1,0,0,0,0,1,0,0,0,0,1,0,0,0,0,1],viewport={width:640,height:360};

test('ordinary world-to-clip data projects center, bounds, depth and behind-camera points',()=>{
 assert.deepEqual(projectWorldPoint({point:[0,0,.5],world_to_clip:identity,viewport}),
  {x:320,y:180,depth:.5,clip:[0,0,.5,1],inside:true,behind_camera:false});
 assert.equal(projectWorldPoint({point:[2,0,0],world_to_clip:identity,viewport}).inside,false);
 const translated=[...identity];translated[12]=.5;
 assert.equal(projectWorldPoint({point:[0,0,0],world_to_clip:translated,viewport:{...viewport,x:10}}).x,490);
 const behind=[...identity];behind[15]=-1;
 assert.equal(projectWorldPoint({point:[0,0,0],world_to_clip:behind,viewport}).behind_camera,true);
 for(const matrix of [[...identity.slice(0,15)],identity.map(()=>Infinity)])
  assert.throws(()=>projectWorldPoint({point:[0,0,0],world_to_clip:matrix,viewport}),/projection_invalid/);
});
test('overlay and geometry-owner visibility are explicit and screen coordinates are viewport-local',()=>{
 const world={anchor:{space:'world',point:[0,0,0]},world_to_clip:identity,viewport};
 assert.equal(resolveAnnotation({...world,visibility:{policy:'overlay'}}).visible,true);
 assert.equal(resolveAnnotation({...world,visibility:{policy:'geometry-owner',visible:false}}).visible,false);
 assert.throws(()=>resolveAnnotation({...world,visibility:{policy:'geometry-owner'}}),/visibility_invalid/);
 assert.equal(resolveAnnotation({...world,anchor:{space:'world',point:[0,0,2]},visibility:{policy:'overlay'}}).visible,false);
 assert.equal(resolveAnnotation({anchor:{space:'screen',point:[20,30]},viewport:{...viewport,x:10,y:5},
  visibility:{policy:'overlay'}}).y,35);
});
function node(document){return {ownerDocument:document,style:{},children:[],attributes:{},
 appendChild(child){child.parent=this;this.children.push(child);},
 setAttribute(key,value){this.attributes[key]=value;},
 remove(){if(this.parent)this.parent.children=this.parent.children.filter(child=>child!==this);}};}
test('composition owns a fixed layer order and awaits reverse cleanup exactly once, including failures',async()=>{
 const document={createElement(){return node(document);}},root=node(document),events=[];
 const scope=createComposition(root,{layers:[{id:'labels',order:20},{id:'geometry',order:10}]});
 assert.deepEqual(root.children[0].children.map(child=>child.attributes['data-film-layer']),['geometry','labels']);
 assert.equal(scope.layer('geometry'),root.children[0].children[0]);
 scope.own(async()=>{await Promise.resolve();events.push('geometry');});
 scope.own(()=>{events.push('labels');throw Error('cleanup fixture');});
 const first=scope.dispose();assert.equal(scope.dispose(),first);
 await assert.rejects(first,/cleanup_failed/);
 assert.deepEqual(events,['labels','geometry']);assert.equal(root.children.length,0);
 assert.throws(()=>scope.layer('labels'),/disposed/);
});
