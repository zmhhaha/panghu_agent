// Baked integer targets. The same values drive the server's joint and contact tests.
const storyTrack=/*track*/null;
export function storyPose(frame){
  const f=clamp(Math.round(frame),0,95);
  const [x,lean,drop,lx,ly,rx,ry,ax,ay,bx,by,px,py]=storyTrack[f];
  const path=design.acting.motion.prop?.path;
  return {x,y:166,lean:lean/100,drop:drop/100,actingFrame:f,farElbow:'down',
          hands:[[lx/10,ly/10],[rx/10,ry/10]],feet:[[ax/10,ay/10],[bx/10,by/10]],
          contact:!!path&&f>=path[0][0]&&f<=path[path.length-1][0],
          prop:path?[px/10,py/10]:null};
}
export function drawStoryProp(ctx,frame){
  const {prop}=storyPose(frame);
  if(!prop)return;
  ctx.save();
  ctx.translate(Math.round(prop[0]),Math.round(prop[1]));
  for(const [color,x,y,w,h] of design.acting.motion.prop.pixels){
    ctx.fillStyle=color;ctx.fillRect(x,y,w,h);
  }
  ctx.restore();
}
