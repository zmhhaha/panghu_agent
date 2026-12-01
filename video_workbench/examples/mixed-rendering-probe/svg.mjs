import {createComposition} from '/project/assets/film_composition.mjs';
let scope,subject;
export function mount(root){
 scope=createComposition(root,{layers:[{id:'vector',order:0}]});
 scope.layer('vector').innerHTML='<svg width="640" height="360"><text x="20" y="95" font-family="sans-serif" font-size="20" fill="#985b00">SVG</text><rect id="subject" x="270" y="140" width="100" height="80" fill="#f4aa24"/></svg>';
 subject=scope.layer('vector').querySelector('#subject');
}
export function renderAt(context){subject.setAttribute('x',270+(context.global_frame-48));}
export async function dispose(){await scope.dispose();scope=null;subject=null;}
