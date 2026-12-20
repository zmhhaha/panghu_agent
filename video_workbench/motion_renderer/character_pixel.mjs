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
  const shape=Array.isArray(art.expressions?.[e])?art.expressions[e]:null;
  const [white,glint,tongue]=art.faceColors?.map(k=>pal[k])??['#fff9e8','#fffef0','#ff8077'];
  const look=clamp(face.look??.45,-1,1),down=clamp(face.down??0,-1,1);
  const blink=clamp(face.blink??0),brow=face.brow??0;
  const heightOpen=clamp(height+(shape?.[3]??(wow?1:focus||joy||pant?-1:0)),3,10);
  const bottom=cy+R(.5*height);
  for(const ex of [left,right]){
    const far=ex===right,w=width-(far?1:0),l=ex-(w>>1);
    const h=R(heightOpen*(1-blink)),v=bottom-h;
    const by=cy-(height>>1)-2+R(brow)+(shape?shape[+far]-1:wow?-1:0)-bx;
    const tilt=shape?.[2]??(focus?1:tense||pant?-1:0);
    // Keep the brow off the lid even on a wide-eyed reaction. A blink
    // must not drag the brow down along with the closing eye.
    const base=shape?Math.min(by,bottom-heightOpen-2-bx-Math.max(0,tilt)):by;
    const outer=shape?base:by-(far?tilt:0);
    const inner=outer+tilt, span=Math.ceil(w/2);
    pixel(l,far?inner:outer,span,bx,ink);
    pixel(ex,far?outer:inner,span,bx,ink);
    if(shape&&Math.abs(tilt)>bx)pixel(ex,Math.min(inner,outer)+1,1,1,ink);
    if(h<2){
      pixel(l,v-1,w,1,ink);pixel(l+1,v,w-2,1,tint(pal.s,-60));
      continue;
    }
    pixel(l,v,w,h,white);pixel(l,v-1,w,1,ink);
    const iw=Math.min(w-1,pw),ih=Math.min(h,Math.max(2,h-(wow?1:2)));
    const u=l+R((w-iw)*(look+1)/2),t=v+R((h-ih)*(1+down)/2);
    pixel(u,t,iw,ih,ink);
    if(ih>=4){
      pixel(u,t+ih-2,iw,2,pal.e);pixel(u+1,t+ih-1,iw-2,1,tint(pal.e,56));
      pixel(u,t,Math.min(2,iw-1),2,glint);
      if(wow||joy)pixel(u+iw-1,t+ih-2,1,1,'#fff5af');
    }
    if(joy)pixel(l,v+h-1,w,1,pal.s);
  }
  const [mx,anchor,mw]=art.mouth;
  const open=clamp(face.talk??face.mouth??(joy?.8:wow?1:pant?.55:0));
  const w=shape?Math.max(3,mw+shape[4]):wow||pant?Math.max(3,R(mw*.55)):mw;
  const l=mx-(w>>1),h=R(open*(wow?4:3)),my=Math.min(anchor,30-h);
  let liftCorner=shape?.[5]??(joy?corner:tense?-1:focus?0:1);
  if(shape)liftCorner=Math.min(liftCorner,Math.max(0,my-bottom-1));
  pixel(l,my-1,w,h+1,ink);
  if((shape||!wow&&!pant)&&liftCorner){
    for(const u of [l-1,l+w])pixel(u,my-1-Math.max(liftCorner,0),1,Math.abs(liftCorner)+1,ink);
  }
  if(h>=2){
    pixel(l+1,my+h-2,w-2,1,tongue);
    if(joy)pixel(l+1,my-1,w-2,1,'#fffcdf');
  }
}
// begin soft limbs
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
// Rasterise a tapered sleeve to the wrist. The hand target is the palm,
// not the centre of a square sleeve cap.
function sleeve(b,w,back){
  const [x,y]=b.tip,[ex,ey]=b.joint;
  const d=Math.hypot(x-ex,y-ey)||1;
  const k=Math.min(.65,w*.57/d), wrist=blend(b.tip,b.joint,k);
  const shade=tint(pal.t,back?-18:0);
  function dab(p,r,c){
    const a=R(p[0]),v=R(p[1]),m=Math.max(1,R(r)),e=Math.max(1,R(.48*m));
    box(a-m,v-e,2*m,2*e,c);
    box(a-e,v-m,2*e,2*m,c);
    if(m>2)box(a-m+1,v-m+1,2*m-2,2*m-2,c);
  }
  function span(a,z,r,t,c,offset){
    const n=Math.ceil(Math.hypot(a[0]-z[0],a[1]-z[1]));
    for(let i=0;i<=n;i++){
      const u=i/(n||1);
      dab(point(blend(a,z,u),offset,offset),mix(r,t,u),c);
    }
  }
  for(const [pad,off,c] of [[1.3,0,ink],[0,0,tint(shade,-35)],[-1,-1,shade]]){
    span(b.root,b.joint,w*.52+pad,w*.45+pad,c,off);
    span(b.joint,wrist,w*.45+pad,w*.36+pad,c,off);
  }
  span(blend(b.root,b.joint,.2),blend(b.root,b.joint,.66),1,1,tint(shade,39),-w*.21);
  span(blend(b.joint,wrist,.22),blend(b.joint,wrist,.72),1,1,tint(shade,35),-w*.24);
  const n=[(y-ey)/d,(ex-x)/d],r=w*.28;
  const rim=t=>point(wrist,n[0]*t,n[1]*t);
  span(rim(-r),rim(r),2,2,ink,0);
  span(rim(-r),rim(r),1,1,tint(shade,-31),0);
}
// begin block limbs
// Scan each rigid rectangular face in local pixel space. Outline both pieces
// before filling so a bent joint stays attached without a dark hinge disc.
function blocks(b,w,back,arm){
  const ramp=art.limbStyle[arm?'sleeve':'pants'].map(k=>pal[k]);
  const [base,light,shadow]=back?ramp.map(c=>tint(c,-13)):ramp;
  const r=R(w*.5);
  // Snap shared row edges once in output pixels. With fractional camera zoom,
  // antialiasing adjacent single rows independently leaves horizontal stripes.
  const m=ctx.getTransform?.();
  const snap=m&&ctx.setTransform&&!m.b&&!m.c&&Math.abs(m.a)>=1&&Math.abs(m.d)>=1;
  if(snap){ctx.save();ctx.setTransform(1,0,0,1,0,0)}
  function row(x,y,end,c){
    if(!snap)return box(x,y,end-x,1,c);
    const u=R(m.a*x+m.e),v=R(m.d*y+m.f);
    ctx.fillStyle=o.silhouette?ink:c;
    ctx.fillRect(u,v,R(m.a*end+m.e)-u,R(m.d*(y+1)+m.f)-v);
  }
  function face(a,z,distal,border){
    const dx=z[0]-a[0],dy=z[1]-a[1],len=Math.hypot(dx,dy);
    if(len<.01)return;
    const u=dx/len,v=dy/len,sign=v>u?1:-1;
    const strength=Math.min(1,2*Math.abs(v-u));
    const cut=distal?Math.min(r*.55,len*.55):0;
    const end=len-cut+(distal?0:r*.55);
    const m=r+border,lo=-.55*r-border;
    // Screen-space stair steps with one solid shadow plane and a rim.
    const x0=R(Math.min(a[0],z[0]))-2*m,x1=R(Math.max(a[0],z[0]))+2*m;
    const y0=R(Math.min(a[1],z[1]))-2*m,y1=R(Math.max(a[1],z[1]))+2*m;
    for(let y=y0;y<=y1;y++){
      let last,start=x0;
      for(let x=x0;x<=x1;x++){
        const X=x+.5-a[0],Y=y+.5-a[1],t=u*X+v*Y,s=(v*X-u*Y)*sign;
        let c;
        if(t>=lo&&t<end+border&&s>=-m&&s<m){
          if(border)c=ink;
          else if(distal&&end-t<3)c=end-t<1?ink:shadow;
          else if(s>=r*(1-.6*strength)||distal&&t<0)c=shadow;
          else if(s<r*(.45*strength-1)||!distal&&t<0)c=light;
          else c=base;
        }
        if(last!==c){
          if(last)row(start,y,x,last);
          start=x;last=c;
        }
      }
    }
  }
  for(const edge of [1,0]){
    face(b.root,b.joint,false,edge);
    face(b.joint,b.tip,true,edge);
  }
  if(snap)ctx.restore();
}
function blockLimb(b,w){
  const back=b.root===legs[1].root;
  blocks(legs[+back],w,back,false);
}
function blockSleeve(b,w,back){blocks(b,w,back,true)}
// end limbs
function hand(b,grip=false){
  const [x,y]=b.tip,back=b!==arms[0],w=P.sleeve*.86;
  if(!grip)sleeve(b,w,back);
  const flat=press>.9&&(!back||reach<.25);
  if(flat){
    const side=back?-1:1;
    const px=(a,z,u,h,c)=>box(x+(side>0?a:-a-u),y+z,u,h,c);
    const fold=tint(pal.s,-53);
    px(-6,-3,11,8,ink);px(-4,-5,7,3,ink);
    px(3,-2,5,6,ink);px(7,0,2,3,ink);
    px(-4,-2,8,5,pal.s);px(-3,-3,6,4,pal.s);
    px(3,0,4,2,pal.s);px(-4,2,8,1,fold);
    px(1,1,5,1,fold);px(-3,-2,5,2,tint(pal.s,32));
    return;
  }
  paint('hand',x-w/2,y-w/2,(w+2)/8,(w+2)/8);
  if(grip){
    box(x-4,y-3,7,3,pal.s);box(x-4,y-3,5,1,tint(pal.s,34));
    for(const dy of [-2,1])box(x+2,y+dy,3,1,tint(pal.s,-49));
  }
}
function body(){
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
compose(hand,body,portrait,()=>hand(arms[1],true));
ctx.restore();
