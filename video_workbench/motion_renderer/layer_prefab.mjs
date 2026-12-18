({engine,width,height,frame_count,color,shape,actors}) => {
  const canvas = document.createElement('canvas');
  canvas.width=width;
  canvas.height=height;
  const radius=Math.min(width,height)/4;
  let ctx, renderer, scene, camera, mesh;
  if (engine==='three') {
    renderer=new THREE.WebGLRenderer({canvas,alpha:true,preserveDrawingBuffer:true});
    scene=new THREE.Scene();
    camera=new THREE.PerspectiveCamera(50,width/height,.1,50);
    camera.position.z=4;
    mesh=new THREE.Mesh(shape==='box'?new THREE.BoxGeometry(1.4,1.4,1.4):new THREE.SphereGeometry(1),
                       new THREE.MeshNormalMaterial());
    scene.add(mesh);
  } else ctx=canvas.getContext('2d');
  function pose(keys,t){
    const i=keys.findIndex(k=>k[0]>=t);
    if(i<=0)return keys[i<0?keys.length-1:0].slice(1);
    const a=keys[i-1], b=keys[i];
    return a.slice(1).map((v,j)=>v+(b[j+1]-v)*(t-a[0])/(b[0]-a[0]));
  }
  if(actors && scene){
    scene.remove(mesh);
    for(const actor of actors){
      actor.mesh=new THREE.Mesh(actor.shape==='cube'?new THREE.BoxGeometry():new THREE.SphereGeometry(.5),
          new THREE.MeshStandardMaterial({color:actor.color,transparent:true}));
      scene.add(actor.mesh);
    }
    scene.add(new THREE.AmbientLight(0xffffff,1));
    const light=new THREE.DirectionalLight(0xffffff,3);
    light.position.set(1,2,3);
    scene.add(light);
  }
  async function animate(t){
    if(ctx)ctx.clearRect(0,0,width,height);
    for(const a of actors){
      const [u,v,d,r,opacity]=pose(a.keys,t);
      const size=d*Math.min(width,height);
      if(a.mesh){
        const h=8*Math.tan(camera.fov*Math.PI/360);
        a.mesh.scale.setScalar(h*size/height);
        a.mesh.position.set((u-.5)*h*width/height,(.5-v)*h,0);
        a.mesh.rotation.set(.35,r*Math.PI/180,0);
        a.mesh.material.opacity=opacity;
        continue;
      }
      ctx.save();ctx.globalAlpha=opacity;
      ctx.translate(u*width,v*height);ctx.rotate(r*Math.PI/180);
      ctx.fillStyle=a.color;
      if(engine==='svg'){
        const glyph=a.shape==='ring'?'<circle cx="50" cy="50" r="42" fill="none" stroke-width="12" stroke="'+a.color+'"/>':'<path d="M50 0 L100 100 H0 Z"/>';
        const img=new Image();
        img.src='data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 100 100" fill="'+a.color+'">'+glyph+'</svg>');
        await img.decode();ctx.drawImage(img,-size/2,-size/2,size,size);
      }else if(a.shape==='sphere'){
        ctx.beginPath();ctx.arc(0,0,size/2,0,Math.PI*2);ctx.fill();
      }else ctx.fillRect(-size/2,-size/2,size,size);
      ctx.restore();
    }
    if(renderer)renderer.render(scene,camera);
    return canvas.toDataURL().split(',')[1];
  }
  window.draw=async i=>{
    const t=i/Math.max(frame_count-1,1);
    if(actors)return animate(t);
    const x=width*(.3+.4*t), y=height/2;
    if (renderer) {
      mesh.rotation.set(.4,t*Math.PI,0);
      mesh.position.x=t-.5;
      renderer.render(scene,camera);
    } else {
      ctx.clearRect(0,0,width,height);
      if(engine==='svg') {
        const obj=shape==='box'?'<rect x="-1" y="-1" width="2" height="2"/>':'<circle r="1"/>';
        const svg=`<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}"><g fill="${color}" transform="translate(${x} ${y}) scale(${radius})">${obj}</g></svg>`;
        const img=new Image();
        img.src='data:image/svg+xml,'+encodeURIComponent(svg);
        await img.decode();
        ctx.drawImage(img,0,0);
      } else {
        ctx.fillStyle=color;
        ctx.beginPath();
        if(shape==='box') ctx.rect(x-radius,y-radius,2*radius,2*radius);
        else ctx.arc(x,y,radius,0,Math.PI*2);
        ctx.fill();
      }
    }
    return canvas.toDataURL().split(',')[1];
  };
}
