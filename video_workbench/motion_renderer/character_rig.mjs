// The workbench replaces this literal with validated, bounded design data.
const design = /*design*/null;
let characterDraws = 0;
let reachErrors = 0;
export function characterReachErrorCount(){ return reachErrors; }
export function characterDrawCount(){ return characterDraws; }
const P = design.proportions, C = design.palette, F = design.features;
const mix = (a,b,t)=>a+(b-a)*t, clamp = (x,a=0,b=1)=>Math.min(b,Math.max(a,x));
const point = (a,x,y)=>[a[0]+x,a[1]+y], blend = (a,b,t)=>a.map((v,i)=>mix(v,b[i],t));
const arm=P.upperArm+P.forearm, leg=P.thigh+P.shin, half=.44*P.shoulders;

// Cut-out parts are rigid in the image plane. Depth changes paint order,
// never scale. Choose a hinge at shot setup, not from the wrist angle.
function solve(root,goal,a,b,side){
  const dx=goal[0]-root[0], dy=goal[1]-root[1], dist=Math.hypot(dx,dy);
  const u=dist?dx/dist:0, v=dist?dy/dist:1;
  const d=clamp(dist,Math.abs(a-b)+1e-6,a+b);
  const along=(a*a-b*b+d*d)/(2*d), radius=Math.sqrt(Math.max(0,a*a-along*along));
  const normal=radius*side;
  return {root, joint:point(root,u*along-v*normal,v*along+u*normal),
          tip:point(root,u*d,v*d), miss:Math.abs(d-dist)};
}

function skeleton(o){
  const a=o.action, t=clamp(o.progress??0), angle=t*Math.PI*2;
  const run=a==='run'?clamp(o.stride??1):0;
  const press=a==='press'?t:(a==='reach'||a==='lift'?1:0);
  const reach=a==='reach'?t:a==='lift'?1:0, lift=a==='lift'?t:0;
  const lean=clamp(o.lean??(.6*press+.4*reach-.55*lift+.43*run));
  const drop=clamp(o.drop??(.7*press-.55*lift));
  const level=-.987*leg-4;
  const hip=level+4*drop+run*(.08*leg+1-2*Math.abs(Math.cos(angle)));
  const chest=[lean*.36*P.torso,hip-P.torso+lean*3];
  const head=point(chest,2*lean,-.45*P.headHeight);
  const local=([x,y])=>[(x-o.x)*o.facing/o.scale,(y-o.y)/o.scale];
  const arms=[], legs=[];
  for (const s of [-1,1]){
    const front=s===1, i=+front, step=s*Math.sin(angle)*run;
    // Three-quarter view in actor space. Mirror the whole pose, including depth.
    const shoulder=front?point(chest,.39*P.shoulders,3-.04*P.shoulders):point(chest,-half,3);
    const pelvis=[s*half*.5,hip];
    const kick=run*Math.max(0,s*Math.cos(angle));
    const foot=point([pelvis[0],-4],(s*.09+.24*step-.36*kick)*leg,-.235*leg*kick);
    const heel=o.feet?.[i];
    legs.push(solve(pelvis,heel?local(heel):foot,P.thigh,P.shin,-1));
    const rest=point(shoulder,(front?.34:-.13)*arm,(front?.83:.93)*arm);
    const u=.02-1.04*s*Math.sin(angle),v=1.36-.98*s*Math.sin(angle);
    const swing=point(shoulder,P.upperArm*Math.sin(u)+P.forearm*Math.sin(v),
                      P.upperArm*Math.cos(u)+P.forearm*Math.cos(v));
    let target=blend(rest,swing,run);
    const table=[.216*P.torso+s*half+arm*(front?.61:.44),level-P.torso+7.6+.62*arm-1.6*s];
    target=blend(target,table,press);
    if(front){
      const grasp=[.36*P.torso+half+.90*arm,level-P.torso+8.8+.14*arm];
      target=blend(target,grasp,reach);
      target[1]-=Math.sin(reach*Math.PI)*.12*arm;
      target=blend(target,point(shoulder,.74*arm,-.46*arm),lift);
    }
    const hand=o.hands?.[i];
    const outward=front&&o.farElbow!=='down';
    arms.push(solve(shoulder,hand?local(hand):target,P.upperArm,P.forearm,outward?-1:1));
  }
  return {arms,legs,head,chest,hip,run,press,reach,lift};
}

// In actor coordinates the chest and hips define a sheared torso box.
// Test the upper-arm capsule against its outer side. The centreline emerges
// through that side continuously, with a radius of overlap at the seam.
function armLayers(o,arms,chest,hip,run){
  const [near,far]=arms, r=P.sleeve/2;
  if(!o.contact&&(o.farArm==='behind'||(!o.farArm&&run>0)))return {back:far,front:[near]};
  const axis=y=>chest[0]*clamp((hip-y)/(hip-chest[1]));
  const side=([x,y])=>x-axis(y)-P.shoulders/2;
  const a=side(far.root), b=side(far.joint);
  const exit=b>0?b/(b-a):0;
  // When the wrist comes across the centre line it travels in front,
  // not through the trunk. Keep the shoulder cap in the rear plane.
  const across=o.farArm==='across'||far.tip[0]<axis(far.tip[1]);
  // A lowered elbow can sit entirely behind the shirt. The complete sleeve
  // is already painted there. Only a split desk pass needs to expose the
  // part emerging from the far edge over the desk.
  if(!across&&!o.contact&&b<=0)
    return {back:far,front:[near],emerging:side(far.tip)>0};
  const visible=Math.min(1-r/P.upperArm,exit);
  const forearm={...far,root:blend(far.joint,far.root,visible)};
  const front=across?[near,forearm]:[forearm,near];
  return {back:far,front};
}

function tint(c,n){
  return '#'+[1,3,5].map(i=>clamp(parseInt(c.slice(i,i+2),16)+n,0,255).toString(16).padStart(2,'0')).join('');
}

export function drawCharacter(ctx, pose={}){
  const o={...pose,x:pose.x??0,y:pose.y??0,scale:pose.scale??1,facing:pose.facing===-1?-1:1};
  if(!(o.scale>0)||![o.x,o.y,o.scale].every(Number.isFinite)) throw Error('character_pose_invalid');
  const {arms,legs,head,chest,hip,run,press,reach,lift}=skeleton(o);
  const layers=armLayers(o,arms,chest,hip,run);
  // Both painters use this order, even across separate desk/prop passes.
  function compose(armPaint,bodyPaint,headPaint,gripPaint){
    if(o.part==='grip'){gripPaint();return}
    if(o.part!=='arms'){armPaint(layers.back);bodyPaint()}
    if(o.part!=='body'){
      if(o.part==='arms'&&layers.emerging){
        const edge=P.shoulders/2, top=edge+chest[0];
        ctx.save();ctx.beginPath();
        ctx.moveTo(top,chest[1]-arm);ctx.lineTo(top,chest[1]);
        ctx.lineTo(edge,hip);ctx.lineTo(edge,hip+arm);
        ctx.lineTo(top+2*arm,hip+arm);ctx.lineTo(top+2*arm,chest[1]-arm);
        ctx.clip();armPaint(layers.back);ctx.restore();
      }
      for(const limb of layers.front)armPaint(limb);
      if(reach>.97&&!o.deferGrip)gripPaint();
    }
    headPaint();
  }
  // begin character painter
  const stroke=C.ink, shade=tint(C.top,-34), highlight=tint(C.top,35);
  const expression=o.expression??(lift>.4?'wow':press>.2?'focus':'neutral');
  ctx.save();
  ctx.translate(o.x,o.y);ctx.scale(o.facing*o.scale,o.scale);
  ctx.lineJoin='round';ctx.lineCap='round';
  function fill(color,d=0){
    ctx.fillStyle=color;ctx.fill();
    if(d){ctx.strokeStyle=stroke;ctx.lineWidth=d;ctx.stroke();}
  }
  function box(x,y,w,h,r,color,d=0){
    ctx.beginPath();ctx.roundRect(x,y,w,h,r);fill(color,d);
  }
  function oval(x,y,w,h,color,d=0){
    ctx.beginPath();ctx.ellipse(x,y,w,h,0,0,Math.PI*2);fill(color,d);
  }
  function path(points,color,d=0){
    ctx.beginPath();for(const p of points)ctx.lineTo(...p);
    if(d){ctx.strokeStyle=color;ctx.lineWidth=d;ctx.stroke();}
    else {ctx.closePath();fill(color);}
  }
  function details(part,x,y,w,h){
    for(const q of design.details)if(q.part===part)
      path(q.points.map(([u,v])=>[x+w*u/100,y+h*v/100]),C[q.color]||q.color);
  }
  function limb(bone,w,color){
    const {root,joint,tip}=bone;
    function contour(offset,width,color){
      ctx.save();ctx.translate(-offset,-offset);
      ctx.beginPath();ctx.moveTo(...root);
      ctx.lineTo(...blend(joint,root,.31));
      ctx.quadraticCurveTo(...joint,...blend(joint,tip,.31));
      ctx.lineTo(...tip);ctx.strokeStyle=color;ctx.lineWidth=width;ctx.stroke();
      ctx.restore();
    }
    contour(0,w+2.3,stroke);
    contour(0,w,color);
    contour(w*.095,w*.67,tint(color,25));
    path([point(root,-w*.21,0),point(blend(root,joint,.75),-w*.21,0)],tint(color,48),w*.14);
  }
  function grasp(){
    const [x,y]=arms[1].tip, k=.93+P.sleeve*.018;
    ctx.save();ctx.translate(x,y);ctx.scale(k,k);
    // One connected palm silhouette covers the shaft, with the thumb folding
    // diagonally over the first two knuckles.
    ctx.beginPath();ctx.moveTo(-6,-1);
    ctx.bezierCurveTo(-6,-5,-4,-6,0,-5);
    ctx.bezierCurveTo(5,-6,7,-4,5.9,-1.5);
    ctx.quadraticCurveTo(7,.1,5.3,1.7);
    ctx.quadraticCurveTo(6,4,3,5);
    ctx.bezierCurveTo(-1,6,-7,5,-6,-1);
    ctx.closePath();fill(C.skin,1.15);
    const fold=tint(C.skin,-85);
    path([[5.75,-1.5],[2,-1.5]],fold,.84);
    path([[5.3,1.6],[.8,1.8]],fold,.84);
    ctx.beginPath();ctx.moveTo(-5,1.5);
    ctx.bezierCurveTo(-4.5,-1,-2,-2,1,-.3);
    ctx.bezierCurveTo(4,.7,5,-2.2,2.5,-3.7);
    ctx.quadraticCurveTo(-1,-6,-4,-4);
    ctx.fillStyle=tint(C.skin,18);ctx.fill();
    ctx.strokeStyle=fold;ctx.lineWidth=.88;ctx.stroke();
    oval(.8,-2.4,1.5,.8,tint(C.skin,36));
    ctx.restore();
  }
  function sleeve(bone){
    const w=P.sleeve,[x,y]=bone.tip;
    limb(bone,w,shade);
    const a=Math.atan2(y-bone.joint[1],x-bone.joint[0]);
    ctx.save();ctx.translate(x,y);ctx.rotate(a);
    box(-w*.9,-w*.5,w*.55,w,1.5,tint(C.top,-10),1);
    path([[-w*.69,-w*.4],[-w*.69,w*.24]],highlight,1.2);
    ctx.restore();
    if(press>.92&&(bone===arms[0]||reach<.25)){
      const k=.66+w*.034;
      ctx.save();ctx.translate(x,y);ctx.scale(k,k);
      ctx.beginPath();ctx.moveTo(-6,-2);
      ctx.bezierCurveTo(-5,-6,-1,-5,3,-3);
      ctx.lineTo(7,-1);ctx.quadraticCurveTo(10,1,8,3.4);
      ctx.lineTo(-3,3.4);ctx.quadraticCurveTo(-7,3,-6,-2);
      ctx.closePath();fill(C.skin,1.1);
      ctx.beginPath();ctx.moveTo(-4,-2);
      ctx.bezierCurveTo(-1,-2,1,-3,3,-1.5);
      ctx.bezierCurveTo(5,.7,3,2,1,1.2);
      ctx.strokeStyle=tint(C.skin,-84);ctx.lineWidth=.8;ctx.stroke();
      path([[5.3,1.4],[8,1.4]],tint(C.skin,-70),.74);
      ctx.restore();
    }else{
      box(x-w*.52,y-w*.48,w*1.06,w*.94,w*.4,C.skin,1.2);
      oval(x-w*.21,y-w*.26,w*.26,w*.23,tint(C.skin,24),.8);
      path([[x+w*.17,y],[x+w*.46,y]],tint(C.skin,-35),.8);
    }
  }
  function body(){
    const seam=half*.5+P.sleeve*.55;
    box(-seam,hip-7,seam*2,14,6,stroke,1.25);
    for(const limbSpec of [legs[1],legs[0]]){
      const [x,y]=limbSpec.tip;
      limb(limbSpec,P.sleeve*1.14,limbSpec===legs[0]?C.bottom:tint(C.bottom,-23));
      box(x-6,y-5,16,9,3,C.shoe,1.3);
      box(x-5,y+1,14,2,1,'#fff1d3');
      path([[x+1,y-4],[x+4,y-2]],'#fff8db',1.4);
    }
    oval(0,hip,seam*.98,6.35,C.bottom);
    path([[2,hip],[3,hip+5]],tint(C.bottom,-22),1.2);
    const w=P.shoulders+P.sleeve*.30, h=hip-chest[1]+3;
    ctx.save();ctx.translate(...chest);
    // A single closed, sheared trunk stays filled through the pelvis.
    ctx.transform(1,0,-chest[0]/(h-3),1,0,0);
    details('back',-w*.5,-2,w,h);
    if(F.outfit==='hoodie')box(-w*.65,-6,w*1.25,h*.56,8,shade,1.5);
    const waist=Math.min(w*.49,seam+1.6);
    ctx.beginPath();ctx.moveTo(-w*.3,-2);
    ctx.quadraticCurveTo(-w*.55,-2,-w*.495,h*.24);
    ctx.bezierCurveTo(-w*.48,h*.57,-waist,h*.77,-waist,h-4);
    ctx.bezierCurveTo(-waist,h+3,waist,h-.3,waist,h-4);
    ctx.lineTo(w*.49,h*.25);ctx.quadraticCurveTo(w*.53,-2,w*.28,-2);
    ctx.closePath();fill(C.top,1.5);
    ctx.save();ctx.clip();
    box(-w*.45,2,w*.12,h-8,2,highlight);
    box(w*.28,0,w*.18,h-4,2,shade);
    if(F.outfit==='overalls'){
      box(-w*.35,h*.35,w*.72,h*.58,3,C.bottom,1);
      for(const x of [-.24,.24]){
        box(w*x-2,0,4,h*.48,1,C.bottom);
        oval(w*x,h*.42,1.5,1.5,C.accent);
      }
    } else if(F.outfit==='hoodie'){
      for(const x of [-4,4])path([[x,5],[x,h*.43]],'#fff3cd',1.5);
      box(-w*.27,h*.54,w*.54,h*.27,3,highlight,1);
    } else if(F.outfit==='tunic'){
      box(-w*.49,h*.58,w*.98,4,1,C.accent,1);
    } else {
      if(F.outfit==='vest')path([[-w*.4,0],[0,h*.44],[w*.4,0]],C.accent);
      path([[0,3],[0,h-5]],stroke,1.1);
      for(let y=11;y<h-6;y+=7)oval(3,y,1.4,1.4,C.accent);
    }
    details('chest',-w*.5,-2,w,h);
    ctx.restore();
    if(F.accessory==='scarf'){
      path([[-w*.33,-2],[-w*.23,h*.47],[-w*.05,h*.35],[0,1]],C.accent);
      box(-w*.53,-3,w*1.06,10,4,C.accent,1.5);
    }
    ctx.restore();
  }
  function face(){
    const hair=F.hair, fringe=C.hair, dark=tint(fringe,-25), bright=tint(fringe,38);
    const open=expression==='wow', intent=expression==='focus', low=expression==='worried';
    const look=clamp(o.look??(.28+reach*.7),-1,1), down=clamp(o.down??(press*.7-reach*.6-lift*.55),-1,1);
    ctx.save();ctx.translate(...head);ctx.scale(P.headWidth/40,P.headHeight/40);
    const r=F.face==='square'?6:F.face==='oval'?18:14;
    if(hair==='ponytail')oval(-20,-3+run*5,8,15,fringe,1.6);
    if(hair==='bun')oval(-8,-21,9,7,fringe,1.6);
    if(hair==='bob')box(-21,-18,42,40,10,fringe,1.6);
    box(-18,-17,37,36,r,C.skin,1.6);
    oval(-16,5,4,5,C.skin,1.3);
    oval(-16,5,2,2.5,tint(C.skin,-35));
    if(hair!=='bald'){
      box(-19,-20,39,16,8,fringe,1.5);
      box(-18,-14,7,17,3,fringe);
      path([[-17,-8],[8,-13],[-5,-2],[-7,-6],[-14,-1]],fringe);
      if(hair==='curl'){
        for(let x=-16;x<19;x+=7)oval(x,-13-3*Math.cos(x/10),5,7,fringe);
      }else if(hair==='spike'){
        for(let x=-15;x<16;x+=7)path([[x-4,-15],[x-7,-26+(x%5)],[x+5,-16]],fringe);
      }
      path([[-15,-12],[-10,-16],[0,-17]],bright,2.5);
      path([[3,-16],[8,-16]],bright,1.6);
      box(-17,-8,3,9,1,dark);
    }
    if(F.accessory==='cap'){
      box(-20,-22,37,15,7,C.accent,1.5);
      box(-11,-11,34,5,2,tint(C.accent,-28),1.3);
    }else if(F.accessory==='ribbon'){
      path([[-12,-18],[-22,-23],[-21,-12],[0,-23],[0,-12]],C.accent);
      oval(-11,-18,3,3,tint(C.accent,25),1);
    }
    details('head',-20,-20,40,40);
    for(const s of [-1,1]){
      const x=s*7+3+look, w=(s<0?4.5:3.7), y=2;
      const size=F.eyes==='wide'?4.1:F.eyes==='almond'?2.8:2.6;
      const h=size*(1-clamp(o.blink??0));
      if(h<.75)path([[x-w,y],[x+w,y]],C.eye,1.25);
      else{
        if(F.eyes!=='dot')oval(x,y,w,h,'#fff9e9',.9);
        const u=x+look*(w-2.35), v=y+down*h*.24;
        oval(u,v,2.3,h*.73,C.eye);
        if(h>1.7)oval(u-.7,v-.9,.88,.88,'#fffef5');
      }
      const yb=-3.3+(open?-1.65:intent?1:0);
      path([[x-s*w,yb+(low?-1.5:intent?1.2:0)],[x,yb-(F.brows==='arched'?1.4:.4)],[x+s*w,yb]],stroke,F.brows==='bold'?2.3:1.35);
      oval(x,8,2.7,1.1,tint(C.skin,-23));
      if(F.accessory==='glasses')box(x-w-1,-3,w*2+2,11,4,'#ffffff23',1.3);
    }
    if(F.accessory==='glasses')path([[1+look,2],[5+look,2]],stroke,1.3);
    const m=4+look, talk=clamp(o.talk??0);
    if(open||talk>.1){
      oval(m,12,open?2.65:4,open?2.55:1+talk*3,stroke);
      oval(m,open?13.2:12+talk*2,1.6,.8,'#e46e67');
    }else path([[m-4,11],[m,expression==='happy'?14:low?9:12],[m+3,11]],stroke,1.4);
    ctx.restore();
  }
  compose(sleeve,body,face,grasp);
  ctx.restore();
  // end character painter
  const toWorld=([x,y])=>[o.x+o.scale*o.facing*x,o.y+o.scale*y];
  const grip=toWorld(arms[1].tip);
  if(arms.some((b,i)=>o.hands?.[i]&&b.miss>1)||
     (o.contact&&o.prop&&Math.hypot(grip[0]-o.prop[0],grip[1]-o.prop[1])>o.scale))reachErrors++;
  if(((typeof CanvasRenderingContext2D!=='undefined'&&ctx instanceof CanvasRenderingContext2D)||
      (typeof OffscreenCanvasRenderingContext2D!=='undefined'&&ctx instanceof OffscreenCanvasRenderingContext2D))&&
      ctx.globalAlpha>0&&ctx.canvas.width&&ctx.canvas.height){
    const m=ctx.getTransform();
    const visible=point=>{
      const [x,y]=toWorld(point),u=m.a*x+m.c*y+m.e,v=m.b*x+m.d*y+m.f;
      return u>=0&&u<ctx.canvas.width&&v>=0&&v<ctx.canvas.height;
    };
    const anchors=o.part==='grip'?[arms[1].tip]:
      o.part==='arms'?arms.flatMap(b=>[b.joint,b.tip]):[head,chest,[0,hip]];
    if(Math.abs(m.a*m.d-m.b*m.c)*o.scale*o.scale>1e-4&&anchors.some(visible))characterDraws++;
  }
  const world=b=>({root:toWorld(b.root),joint:toWorld(b.joint),tip:toWorld(b.tip),miss:b.miss*o.scale});
  return {arms:arms.map(world),legs:legs.map(world),head:toWorld(head)};
}
