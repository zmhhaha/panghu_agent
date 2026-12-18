export function layerControls({document,run,item,request,refresh,makeRequestKey}) {
  const el=(tag,label='')=>{const n=document.createElement(tag); n.textContent=label; return n;};
  const root=el('details'), title=el('summary','镜头图层与返修预算');
  const notice=el('p'), controls=el('div'), list=el('div'), player=el('video');
  player.controls=true;
  player.hidden=true;
  root.className='layer-editor';
  root.append(title,controls,list,player,notice);
  const prefix='/api/v1/projects/'+encodeURIComponent(run.project_id);
  const post=(path,body,output='json')=>request(path,{method:'POST',body,output,idempotencyKey:makeRequestKey()});
  const layer=(path,body,format)=>post(prefix+'/production-layers'+path,body,format);
  function field(label, value, type='text') {
    const line=el('label',label), input=el('input');
    input.type=type; input.value=value;
    line.append(input);controls.append(line);return input;
  }
  function button(parent,label,action) {
    const b=el('button',label);
    b.type='button';b.className='button secondary';
    b.addEventListener('click',async()=>{
      if(root.dataset.busy)return;
      root.dataset.busy='yes'; notice.textContent='处理中…';
      try {await action();if(notice.textContent==='处理中…')notice.textContent='已完成';}
      catch(e){notice.textContent='操作未完成，请核对当前版本和输入。'+(e.code||e.message||'');}
      finally{delete root.dataset.busy;}
    });
    parent.append(b);
  }
  const rounds=field('最多轮次',2,'number'), max=field('总预算（微单位）',0,'number'),
        reserve=field('每轮预留（微单位）',0,'number');
  const budgetURL=prefix+'/production-revision-budgets/'+encodeURIComponent(item.scene_id);
  button(controls,'读取预算',async()=>{
    const {limits,remaining}=await request(budgetURL);
    rounds.value=limits.max_rounds;max.value=limits.max_cost_micros;
    reserve.value=limits.reservation_micros??0;
    notice.textContent='剩余 '+remaining.rounds+' 轮，'+remaining.cost_micros+' 微单位';
  });
  button(controls,'保存预算',async()=>{
    await post(budgetURL,{max_rounds:+rounds.value,max_cost_micros:+max.value,reservation_micros:+reserve.value});
  });
  const count=item.shot_preview?.shot_frames;
  if(!count||!item.module_sha256||!run.production_scope?.awaiting_decision)return root;
  const shot={run_id:run.id,scene_id:item.scene_id,shot_id:item.scene_id,
    version_id:item.module_version_id,input_sha256:item.module_sha256};
  const begin=field('起始帧',0,'number'), end=field('结束帧（不含）',count,'number');
  const name=field('图层名','effect'),asset=field('素材摘要或引用','');
  const engine=el('select');
  for(const code of ['canvas','svg','three']){const opt=el('option',code);opt.value=code;engine.append(opt);}
  controls.append(engine);
  const color=field('颜色','#1379db','color');
  const source=el('textarea');
  source.placeholder='可选绘制代码 · Canvas 使用 ctx，SVG 返回完整标记，Three.js 使用 THREE、scene、camera';
  source.setAttribute('aria-label','图层绘制代码');
  controls.append(source);
  button(controls,'预制当前镜头图层',async()=>{
    const result=await layer('/prefabricate',{engine:engine.value,width:1280,height:720,frame_count:count,color:color.value,shape:'box',...(source.value.trim()?{code:source.value}: {})});
    asset.value='prefab:'+result.cache_key;
    notice.textContent=result.hit?'已复用缓存':'已预制 '+count+' 帧';
  });
  let manifest, videoURL;
  function body(){return {shot,revision_id:manifest?.revision_id??null,start_frame:+begin.value,end_frame:+end.value};}
  async function preview(solo){
    const blob=await layer('/preview-clip',{...body(),...(solo?{solo}:{})},'blob');
    if(videoURL) URL.revokeObjectURL(videoURL);
    player.src=videoURL=URL.createObjectURL(blob);player.hidden=false;
  }
  root.addEventListener('toggle',()=>{if(!root.open&&videoURL){player.pause();URL.revokeObjectURL(videoURL);videoURL=null;player.hidden=true;}});
  async function reload(){
    manifest=await layer('/composition',{shot});
    list.replaceChildren();
    for(const row of manifest.layers){
      const line=el('div',row.layer_id+(row.visible?'':'（已隐藏）'));
      if(row.visible){
        button(line,'单独播放',()=>preview(row.layer_id));
        button(line,'隐藏',()=>revise({kind:'hide',target_layer_id:row.layer_id}));
        button(line,'替换',()=>revise({kind:'replace',target_layer_id:row.layer_id,replacement_layer_record_id:asset.value.trim()}));
      }
      list.append(line);
    }
  }
  async function revise(change){
    await post(prefix+'/production-layer-revisions',{shot,...change});await reload();
  }
  button(controls,'添加图层',async()=>{
    const id=asset.value.trim();
    if(!id)throw Error('请填写素材标识');
    const order=1+Math.max(0,...(manifest?.layers||[]).map(l=>l.occlusion_order));
    const result=await layer('',{shot,shot_frame_count:count,layer:{layer_id:name.value.trim(),
      frame_range:{clock:'shot',start_frame:+begin.value,end_frame:+end.value},
      coordinate_system:{name:'screen',viewport:{width:1280,height:720}},anchors:[],masks:[],
      occlusion_order:order,dependencies:[{kind:'resource',id}]}});
    await reload();notice.textContent='图层记录 '+result.id;
  });
  if(item.has_layer_program) button(controls,'按技术策划分层预制',async()=>{
    const result=await post('/api/v1/production-runs/'+encodeURIComponent(run.id)+'/layers/prepare',{shot});
    await reload();
    notice.textContent=result.map(r=>r.role+' · '+r.engine+(r.hit?'（复用）':'')).join(' / ');
  });
  button(controls,'读取图层',reload);
  button(controls,'还原初始图层',()=>revise({kind:'rollback',rollback_revision_id:null}));
  button(controls,'播放组合',()=>preview());
  const oldRef=field('要更新的引用 ID',''),newRef=field('新引用 ID','');
  async function apply(clear){
    if(!globalThis.confirm('将重新预演当前镜头，采用后用于草稿。是否继续？'))return;
    await post('/api/v1/production-runs/'+encodeURIComponent(run.id)+'/layers/apply',
      {...body(),expected_sha256:run.production_scope.sha256,clear,
       reference_upgrades:oldRef.value.trim()?{[oldRef.value.trim()]:newRef.value.trim()}:item.overlay?.references??{}});
    await refresh();
  }
  button(controls,'合成并重审',()=>apply(false));
  if(item.overlay)button(controls,'移除叠加并重审',()=>apply(true));
  return root;
}
