({engine,width,height,frame_count,color,shape}) => {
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
  window.draw=async i=>{
    const t=i/Math.max(frame_count-1,1);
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
