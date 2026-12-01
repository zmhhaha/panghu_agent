// Deliberately simple technical pixels, not an artistic sample.
import {createComposition} from '/project/assets/film_composition.mjs';
let scope,canvas,draw;
export function mount(root){
 scope=createComposition(root,{layers:[{id:'paint',order:0},{id:'caption',order:1}]});
 canvas=document.createElement('canvas');canvas.width=640;canvas.height=360;
 scope.layer('paint').append(canvas);draw=canvas.getContext('2d');
 scope.layer('caption').innerHTML='<svg width="640" height="360"><text x="20" y="35" font-family="sans-serif" font-size="20" fill="#b32025">Canvas + SVG</text></svg>';
 scope.own(()=>{canvas.width=0;canvas.height=0;});
}
export function renderAt(context){
 draw.clearRect(0,0,640,360);draw.fillStyle='#cf2429';draw.fillRect(240,120,160,120);
 draw.fillStyle='#b32025';draw.fillRect(30+context.global_frame,280,60,24);
}
export async function dispose(){await scope.dispose();scope=null;draw=null;canvas=null;}
