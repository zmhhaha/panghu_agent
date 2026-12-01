// Pinned, optional composition utilities for one composable film module.
// No engine admission, clock, drawing context, shared depth or remote resources.
export const FILM_COMPOSITION_REVISION='film-composition-1';
const check=(value,code)=>{if(!value)throw Error(code);};
const finite=value=>typeof value==='number'&&Number.isFinite(value);
const vector=(value,length)=>Array.isArray(value)&&value.length===length&&value.every(finite);
function viewportOf(value){
 check(value&&finite(value.width)&&value.width>0&&finite(value.height)&&value.height>0
  &&(value.x===undefined||finite(value.x))&&(value.y===undefined||finite(value.y)),'film_composition_viewport_invalid');
 return {x:value.x??0,y:value.y??0,width:value.width,height:value.height};
}
// Column-major world-to-clip matrix, matching Three Matrix4.toArray(). The
// caller owns camera updates and passes ordinary data after updating matrices.
export function projectWorldPoint({point,world_to_clip,viewport}={}){
 check(vector(point,3)&&vector(world_to_clip,16),'film_composition_projection_invalid');
 const box=viewportOf(viewport),[x,y,z]=point,m=world_to_clip;
 const clip=[m[0]*x+m[4]*y+m[8]*z+m[12],m[1]*x+m[5]*y+m[9]*z+m[13],
  m[2]*x+m[6]*y+m[10]*z+m[14],m[3]*x+m[7]*y+m[11]*z+m[15]];
 check(clip.every(finite),'film_composition_projection_invalid');
 const w=clip[3],ndc=w>0?clip.slice(0,3).map(value=>value/w):null;
 const inside=!!ndc&&ndc.every(value=>value>=-1&&value<=1);
 return Object.freeze({x:ndc?box.x+(ndc[0]+1)*box.width/2:null,
  y:ndc?box.y+(1-ndc[1])*box.height/2:null,depth:ndc?ndc[2]:null,
  clip:Object.freeze(clip),inside,behind_camera:w<=0});
}
// geometry-owner visibility is an explicit result supplied by the owner of the
// geometry (for example a raycast/depth test in that same Three scene). It is
// never inferred from screen Y, a second iframe, or DOM stacking order.
export function resolveAnnotation({anchor,viewport,world_to_clip,visibility}={}){
 const box=viewportOf(viewport);
 check(visibility&&['overlay','geometry-owner'].includes(visibility.policy)
  &&(visibility.policy!=='geometry-owner'||typeof visibility.visible==='boolean'),
 'film_composition_visibility_invalid');
 check(anchor&&['screen','world'].includes(anchor.space),'film_composition_anchor_invalid');
 let result;
 if(anchor.space==='world')result=projectWorldPoint({point:anchor.point,world_to_clip,viewport:box});
 else{
  check(vector(anchor.point,2),'film_composition_anchor_invalid');
  const [x,y]=anchor.point;
  result={x:box.x+x,y:box.y+y,depth:null,clip:null,behind_camera:false,
   inside:x>=0&&x<=box.width&&y>=0&&y<=box.height};
 }
 return Object.freeze({...result,visible:result.inside
  &&(visibility.policy==='overlay'||visibility.visible),visibility_policy:visibility.policy});
}
// A single module owns its layers and resources. Layers are browser surfaces;
// they do not share a WebGL depth buffer. No iframe or context is created here.
export function createComposition(root,{layers}={}){
 check(root&&typeof root.appendChild==='function'&&root.ownerDocument
  &&Array.isArray(layers)&&layers.length>0&&layers.length<=32,'film_composition_layers_invalid');
 const ids=new Set(),orders=new Set();
 for(const layer of layers){
  check(layer&&typeof layer.id==='string'&&/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(layer.id)
   &&Number.isSafeInteger(layer.order)&&!ids.has(layer.id)&&!orders.has(layer.order),'film_composition_layers_invalid');
  ids.add(layer.id);orders.add(layer.order);
 }
 const group=root.ownerDocument.createElement('div'),nodes=new Map(),cleanups=[];
 group.style.cssText='position:absolute;inset:0;isolation:isolate;pointer-events:none';
 group.setAttribute('data-film-composition',FILM_COMPOSITION_REVISION);
 for(const spec of [...layers].sort((a,b)=>a.order-b.order)){
  const node=root.ownerDocument.createElement('div');
  node.style.cssText='position:absolute;inset:0';node.setAttribute('data-film-layer',spec.id);
  group.appendChild(node);nodes.set(spec.id,node);
 }
 root.appendChild(group);let disposed=false,disposing=null;
 const live=()=>check(!disposed,'film_composition_disposed');
 return Object.freeze({
  layer(id){live();check(nodes.has(id),'film_composition_layer_missing');return nodes.get(id);},
  own(cleanup){live();check(typeof cleanup==='function'&&cleanups.length<256,'film_composition_resource_invalid');
   cleanups.push(cleanup);return cleanup;},
  dispose(){
   if(disposing)return disposing;if(disposed)return Promise.resolve();disposed=true;
   disposing=(async()=>{const errors=[];
    for(const cleanup of cleanups.reverse())try{await cleanup();}catch(error){errors.push(error);}
    cleanups.length=0;group.remove();nodes.clear();
    if(errors.length)throw new AggregateError(errors,'film_composition_cleanup_failed');
   })();return disposing;
  }
 });
}
