// This painter is linked inside drawCharacter. Only the validated rectangle
// programs and optional performance keys vary between projects.
const art=design.art,pal=art.colors,ink=pal.i,R=Math.round;
function acting(frame){
  const keys=design.acting?.keys;
  if(!keys||frame==null)return {};
  const f=clamp(frame,0,95);
  let i=0;
  while(i+1<keys.length&&keys[i+1][0]<=f)i++;
  const a=keys[i],b=keys[i+1]??a,u=(f-a[0])/(b[0]-a[0]||1),k=u*u*(3-2*u);
  const values=a.slice(2).map((v,j)=>mix(v,b[j+2],k));
  const [look,down,blink,headX,headY,brow,mouth]=values;
  return {expression:a[1],look,down,blink,headX,headY,brow,mouth};
}
const face={...acting(o.actingFrame),...o};
head[0]+=clamp(face.headX??0,-3,3);
head[1]+=clamp(face.headY??0,-3,3);
ctx.save();ctx.translate(R(o.x),R(o.y));ctx.scale(o.scale*o.facing,o.scale);
function box(x,y,w,h,c){
  if(w<=0||h<=0)return;
  ctx.fillStyle=o.silhouette?ink:c;
  ctx.fillRect(R(x),R(y),Math.max(1,R(x+w)-R(x)),Math.max(1,R(y+h)-R(y)));
}
// Rasterize each row independently. The torso follows a sheared coordinate
// system so the neck and waistband both stay seated while the actor leans.
function paint(part,x,y,sx,sy,skew=0){
  for(const [color,...ops] of art[part]){
    for(let j=0;j<ops.length;j+=4){
      const a=ops[j],b=ops[j+1],w=ops[j+2],h=ops[j+3];
      if(!skew)box(x+a*sx,y+b*sy,w*sx,h*sy,pal[color]);
      else for(let r=b;r<b+h;r++)box(x+a*sx+r*skew,y+r*sy,w*sx,sy,pal[color]);
    }
  }
}
function portrait(){
  const [left,right,cy,width,height]=art.eyes,[bx,pw,corner]=art.style;
  const x=R(head[0]-P.headWidth/2),y=R(head[1]-P.headHeight/2);
  const sx=P.headWidth/32,sy=P.headHeight/32;
  paint('head',x,y,sx,sy);
  const pixel=(u,v,w,h,c)=>box(x+u*sx,y+v*sy,w*sx,h*sy,c);
  const e=face.expression??(lift>.35?'wow':press>.3?'focus':'neutral');
  const wow=e==='wow',joy=e==='happy',focus=e==='focus',tense=e==='worried',pant=e==='pant';
  const look=clamp(face.look??.45,-1,1),down=clamp(face.down??0,-1,1);
  const blink=clamp(face.blink??0),brow=face.brow??0;
  for(const ex of [left,right]){
    const far=ex===right,w=width-(far?1:0),l=ex-(w>>1);
    const heightOpen=clamp(height+(wow?1:focus||joy||pant?-1:0),3,9);
    const h=R(heightOpen*(1-blink)),v=cy+R(.5*height)-h;
    const by=cy-(height>>1)-2+R(brow)+(wow?-1:0)-bx;
    const tilt=(focus?1:tense||pant?-1:0)*(far?-1:1);
    pixel(l,by,Math.ceil(w/2),bx,ink);pixel(ex,by+tilt,Math.ceil(w/2),bx,ink);
    if(h<2){
      pixel(l,v-1,w,1,ink);pixel(l+1,v,w-2,1,tint(pal.s,-60));
      continue;
    }
    pixel(l,v,w,h,'#fff9e8');pixel(l,v-1,w,1,ink);
    const iw=Math.min(w-1,pw),ih=Math.min(h,Math.max(2,h-(wow?1:2)));
    const u=l+R((w-iw)*(look+1)/2),t=v+R((h-ih)*(1+down)/2);
    pixel(u,t,iw,ih,ink);
    if(ih>=4){
      pixel(u,t+ih-2,iw,2,pal.e);pixel(u+1,t+ih-1,iw-2,1,tint(pal.e,56));
      pixel(u,t,Math.min(2,iw-1),2,'#fffef0');
      if(wow||joy)pixel(u+iw-1,t+ih-2,1,1,'#fff5af');
    }
    if(joy)pixel(l,v+h-1,w,1,pal.s);
  }
  const [mx,anchor,mw]=art.mouth;
  const open=clamp(face.talk??face.mouth??(joy?.8:wow?1:pant?.55:0));
  const w=wow||pant?Math.max(3,R(mw*.55)):mw;
  const l=mx-(w>>1),h=R(open*(wow?4:3)),my=Math.min(anchor,30-h);
  const liftCorner=joy?corner:tense?-1:focus?0:1;
  pixel(l,my-1,w,h+1,ink);
  if(!wow&&!pant&&liftCorner){
    for(const u of [l-1,l+w])pixel(u,my-1-Math.max(liftCorner,0),1,Math.abs(liftCorner)+1,ink);
  }
  if(h>=2){
    pixel(l+1,my+h-2,w-2,1,'#ff8077');
    if(joy)pixel(l+1,my-1,w-2,1,'#fffcdf');
  }
}
function limb(b,w,c){
  for(const [d,fill,offset] of [[w+3,ink,0],[w,tint(c,-28),0],[w-3,c,-1],[2,tint(c,44),-w*.32]]){
    for(const p of [b.root,b.tip]){
      const n=Math.ceil(Math.hypot(p[0]-b.joint[0],p[1]-b.joint[1]));
      for(let j=0;j<=n;j++){
        const [x,y]=blend(p,b.joint,j/(n||1));
        box(R(x)+offset-d/2,R(y)+offset-d/2,d,d,fill);
      }
    }
  }
}
function hand(b,grip=false){
  const [x,y]=b.tip,w=P.sleeve;
  if(!grip)limb(b,w,pal.t);
  const flat=press>.9&&(b===arms[0]||reach<.25);
  const h=flat?8:w+2;
  paint('hand',x-w/2,y-h/2,(w+(flat?5:2))/8,h/8);
  if(grip){
    box(x-4,y-3,7,3,pal.s);box(x-4,y-3,5,1,tint(pal.s,34));
    for(const dy of [-2,1])box(x+2,y+dy,3,1,tint(pal.s,-49));
  }
}
const behind=run>0&&Math.sin(o.progress*2*Math.PI)>.12;
if(o.part!=='arms'&&o.part!=='grip'){
  if(behind)hand(arms[1]);
  const l=P.legWidth;
  box(-half*.5-l/2,hip-4,half+l,10,ink);
  for(const b of [legs[1],legs[0]]){
    limb({...b,tip:blend(b.tip,b.joint,.42)},l,b===legs[1]?tint(pal.p,-22):pal.p);
    paint('shoe',b.tip[0]-.57*l,b.tip[1]-8,l*.13,1.5);
  }
  const w=P.shoulders+4;
  const backX=chest[0]-w/2-10;
  box(backX,chest[1]+4,15,4,ink);
  paint('back',backX-13,chest[1]+1+R(run*Math.sin((o.progress??0)*4*Math.PI)*2),1.5,1.5);
  paint('body',chest[0]-w/2,chest[1]-3,w/24,(hip-chest[1]+7)/24,-chest[0]/24);
}
if(o.part==='grip')hand(arms[1],true);
else if(o.part!=='body'){
  if(!behind)hand(arms[1]);
  hand(arms[0]);
  if(reach>.97&&!o.deferGrip)hand(arms[1],true);
}
// The split pass draws the arms over the desk. Restore the face above the
// shoulder cap, matching the single-pass depth order, then layer props.
if(o.part!=='grip')portrait();
ctx.restore();
