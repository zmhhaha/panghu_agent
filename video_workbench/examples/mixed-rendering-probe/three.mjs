import * as THREE from '/project/assets/three.module.min.js';
import {createComposition,resolveAnnotation} from '/project/assets/film_composition.mjs';
const variant='__VARIANT__',viewport={width:640,height:360};
let scope,renderer,scene,camera,mesh,blocker,geometry,material,blockGeometry,blockMaterial,texture,paint,svg;
const released={geometry:0,material:0,blockGeometry:0,blockMaterial:0,texture:0};
function releaseEvent(value,key){value.addEventListener('dispose',()=>released[key]++);}
export function mount(root){
 scope=createComposition(root,{layers:[{id:'annotations',order:20},{id:'geometry',order:10}]});
 paint=document.createElement('canvas');paint.width=32;paint.height=32;
 const ctx=paint.getContext('2d');ctx.fillStyle='#147ddd';ctx.fillRect(0,0,32,32);
 ctx.fillStyle='#ffcb32';ctx.fillRect(0,0,12,32);texture=new THREE.CanvasTexture(paint);
 texture.colorSpace=THREE.SRGBColorSpace;texture.magFilter=THREE.NearestFilter;
 renderer=new THREE.WebGLRenderer({alpha:true,antialias:false});renderer.setSize(640,360);renderer.setPixelRatio(1);
 renderer.setClearColor(0,0);scope.layer('geometry').append(renderer.domElement);
 scene=new THREE.Scene();camera=new THREE.PerspectiveCamera(45,640/360,.1,100);camera.position.z=5;
 geometry=new THREE.PlaneGeometry(2.8,2);material=new THREE.MeshBasicMaterial({map:variant==='no-texture'?null:texture,color:variant==='no-texture'?'#999999':'#ffffff'});
 mesh=new THREE.Mesh(geometry,material);scene.add(mesh);mesh.visible=variant!=='no-geometry';
 blockGeometry=new THREE.PlaneGeometry(.5,.8);blockMaterial=new THREE.MeshBasicMaterial({color:'#172333'});
 blocker=new THREE.Mesh(blockGeometry,blockMaterial);blocker.position.set(.45,0,.4);scene.add(blocker);
 svg=document.createElementNS('http://www.w3.org/2000/svg','svg');svg.setAttribute('width','640');svg.setAttribute('height','360');
 svg.innerHTML='<text x="20" y="65" font-family="sans-serif" font-size="20" fill="#123b70">Three + CanvasTexture + SVG</text><circle id="world" r="8" fill="#2de472"/><circle id="occluded" r="10" fill="#ef28d8"/><circle id="overlay" r="3" fill="#ffffff"/><rect x="540" y="25" width="70" height="16" fill="#ef8b22"/>';
 scope.layer('annotations').append(svg);if(variant==='no-svg')svg.style.display='none';
 for(const [value,key] of [[geometry,'geometry'],[material,'material'],[blockGeometry,'blockGeometry'],[blockMaterial,'blockMaterial'],[texture,'texture']])releaseEvent(value,key);
 scope.own(()=>{renderer.dispose();renderer.forceContextLoss();});
 scope.own(()=>{geometry.dispose();material.dispose();blockGeometry.dispose();blockMaterial.dispose();texture.dispose();paint.width=0;paint.height=0;});
}
export function renderAt(context){
 mesh.rotation.y=(context.global_frame-24)*.012;
 camera.updateMatrixWorld();mesh.updateMatrixWorld();blocker.updateMatrixWorld();
 const matrix=new THREE.Matrix4().multiplyMatrices(camera.projectionMatrix,camera.matrixWorldInverse).toArray();
 const anchor=new THREE.Vector3(.45,0,0),ray=new THREE.Raycaster(camera.position,anchor.clone().sub(camera.position).normalize());
 const hits=ray.intersectObject(blocker),ownerVisible=!hits.some(hit=>hit.distance<camera.position.distanceTo(anchor)-1e-5);
 const marks=[['world',[-.7,.55,0],{policy:'geometry-owner',visible:true}],
  ['occluded',anchor.toArray(),{policy:'geometry-owner',visible:variant==='owner-overlay'||ownerVisible}],
  ['overlay',anchor.toArray(),{policy:'overlay'}]];
 for(const [id,point,visibility] of marks){
  const projected=resolveAnnotation({anchor:{space:'world',point},viewport,world_to_clip:matrix,visibility});
  const node=svg.querySelector('#'+id);node.setAttribute('cx',projected.x??0);node.setAttribute('cy',projected.y??0);
  node.style.display=projected.visible?'':'none';
 }
 if(ownerVisible)throw Error('mixed_probe_expected_geometry_occlusion');
 renderer.render(scene,camera);
}
export async function dispose(){
 await scope.dispose();
 if(Object.values(released).some(value=>value!==1))throw Error('mixed_probe_resource_disposal_incomplete');
 scope=null;renderer=null;scene=null;camera=null;mesh=null;blocker=null;svg=null;paint=null;
}
