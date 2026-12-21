/** Project-owned published actor upgrades and explicit per-shot continuity reviews. */
import { hasNoVisualCast } from './visual-cast.mjs';
const checkLabels={appearance:'造型与身份',lighting:'受光',gaze:'视线',action_direction:'动作方向',prop_holding:'道具持有',story_state:'故事状态'};
export function createCanvasContinuityControls({document,getContext,request,onResult,onBusy=()=>{},onError=()=>{},makeKey,
  confirmAction=message=>globalThis.confirm(message)}) {
  const root=document.getElementById('production-character-continuity');
  const node=(tag,text='')=>Object.assign(document.createElement(tag),{textContent:text});
  let active=null, stamp='', pending=false, retry=null;
  const same=state=>!hasNoVisualCast(getContext().project)&&active===state&&getContext().project?.id===state.projectId&&getContext().epoch===state.epoch&&
    getContext().project?.revision===state.revision;
  const current=state=>same(state)&&state.run.current===true&&!state.history&&!state.blocked;
  function button(label,fn){const b=node('button',label);b.type='button';b.className='button secondary';b.addEventListener('click',fn);return b;}
  function render(run,{history=false,blocked=false}={}) {
    const context=getContext(), project=context.project;
    const relevant=!!(!hasNoVisualCast(project)&&run?.current===true&&run.project_id===project?.id&&run.art_lock?.modules?.character?.interface?.online_character==='canvas-author.v1'&&run.character_candidate_id&&
      (run.status==='completed'||run.character_upgrade));
    root.hidden=!relevant||history;
    if(root.hidden){active=null;stamp='';root.replaceChildren();return;}
    const nextStamp=JSON.stringify([project.id,project.revision,context.epoch,run.id,run.status,run.character_upgrade_sha256]);
    if(active&&stamp===nextStamp){active.blocked=blocked;active.update?.();return;}
    stamp=nextStamp;
    const state=active={run,projectId:project.id,revision:project.revision,epoch:context.epoch,history,blocked};
    root.replaceChildren(node('h3','已发布角色升级与跨镜头复核'));
    const notice=node('p');notice.setAttribute('role','status');root.append(notice);
    if(run.character_upgrade){reviewForm(state,notice);return;}
    root.append(node('p','仅升级本次制作中实际引用的镜头与相关衔接，保留原录音和制作时钟。引用证据不足时暂停；需要额外模型用量。'));
    root.append(node('p','当前角色：'+run.character_candidate_id+' · 源码锁 '+(run.art_lock_sha256||'待核实')));
    const select=node('select');select.setAttribute('aria-label','本项目已发布的新角色');
    select.append(Object.assign(node('option','请先读取本项目已发布角色'),{value:''}));
    const identity=node('input'), approve=node('input');identity.type=approve.type='checkbox';
    const identityLabel=node('label','我确认所选新旧版本是同一角色，允许在本次制作中建立身份映射');identityLabel.append(identity);
    const approveLabel=node('label','授权重做实际引用的镜头与相关衔接，并重新渲染草稿（消耗模型与渲染额度）');approveLabel.append(approve);
    let choices=[];
    const load=button('读取本项目已发布新角色',async()=>{
      if(!current(state)||pending)return;
      pending=true;state.update();notice.textContent='正在读取已发布角色…';
      try {
        const result=await request('/api/v1/projects/'+encodeURIComponent(state.projectId)+'/directions');
        if(!same(state))return;
        choices=(result.items||[]).filter(j=>j.status==='ready'&&j.is_head!==false&&j.candidate_id&&j.candidate_id!==run.character_candidate_id&&
          j.canvas_review?.passed===true&&j.character_sha256&&j.canvas_version_id);
        select.replaceChildren(Object.assign(node('option','请选择已发布的新角色'),{value:''}),...choices.map((j,i)=>
          Object.assign(node('option',`已发布角色 ${i+1} · 版本 ${j.canvas_version_id} · 源码 ${j.character_sha256}`),{value:j.candidate_id})));
        select.value='';notice.textContent=choices.length?'请核对版本并明确授权升级。':'本项目暂无其他已发布的新角色。';
      }catch(error){if(same(state))notice.textContent='角色读取未完成，请重试。';}
      finally{pending=false;active?.update?.();}
    });
    const send=button('确认角色升级并重做受影响镜头',async()=>{
      if(send.disabled||!current(state)||pending||!choices.some(j=>j.candidate_id===select.value))return;
      if(!confirmAction('确认这是同一角色的新版本，并授权消耗额度重做受影响镜头？原录音和制作时钟保留，之后须逐项复核。'))return;
      const body={expected_revision:state.revision,old_candidate_id:run.character_candidate_id,new_candidate_id:select.value,
        confirm_same_character:identity.checked===true,approve_reproduction:approve.checked===true};
      await mutate(state,'character-upgrade',body,notice);
    });
    state.update=()=>{load.disabled=select.disabled=identity.disabled=approve.disabled=pending||!current(state);
      send.disabled=pending||!current(state)||!select.value||!identity.checked||!approve.checked;};
    for(const input of [select,identity,approve])input.addEventListener('change',state.update);
    root.append(load,select,identityLabel,approveLabel,send);state.update();
  }
  function reviewForm(state,notice){
    const {run}=state, upgrade=run.character_upgrade;
    const status={rebuilding:'正在重做相关镜头',awaiting_review:'等待逐项人工复核',reviewed:'人工复核已记录'};
    root.append(node('p','升级状态：'+(status[upgrade.status]||'待核实')+' · 制作时钟 '+(upgrade.timeline_sha256||'待核实')));
    if(upgrade.status!=='awaiting_review'){notice.textContent=upgrade.status==='reviewed'?'已记录人工复核，后续草稿仍需原交付审阅。':'受影响镜头仍在重做，完成后逐镜头及衔接填写六项观察。';return;}
    root.append(node('p','结合下方镜头预览核对每项。每个镜头与衔接都需明确选择“通过”并写出实际观察；未核实或失败请保留待审。'));
    const forms=[];
    const add=(label,binding)=>{
      const section=node('fieldset');section.append(node('legend',label));
      const fields={};
      for(const [key,label] of Object.entries(checkLabels)){
        const line=node('label',label), status=node('select'), observation=node('textarea');
        status.setAttribute('aria-label',label+'结论');observation.setAttribute('aria-label',label+'观察');
        observation.maxLength=1000;observation.rows=2;
        status.append(...[['','未核实'],['pass','通过'],['fail','未通过']].map(([value,text])=>Object.assign(node('option',text),{value})));
        status.value='';observation.value='';line.append(status,observation);section.append(line);
        fields[key]={status,observation};
      }
      forms.push({binding,fields});root.append(section);
    };
    for(const index of upgrade.affected_indices||[]){
      const item=run.items[index], evidence=run.character_call_evidence?.find(e=>e.scene_id===item.scene_id);
      const receipt=evidence?.character_calls?.status==='verified'&&evidence.module_version_id===item.module_version_id
        ? evidence.character_calls.sha256 : null;
      add(`第 ${index+1} 段 · 版本 ${item.module_version_id||'缺失'} · 调用证据 ${receipt||'缺失，不能通过'}`,
        {scene_id:item.scene_id,receipt_sha256:receipt});
    }
    const sceneCount=forms.length;
    for(const pair of upgrade.seams||[])add(`第 ${pair.map(i=>i+1).join(' → ')} 段衔接 · 版本 ${pair.map(i=>run.items[i].module_version_id||'缺失').join(' → ')}`,
      {indices:pair,module_version_ids:pair.map(i=>run.items[i].module_version_id)});
    const complete=()=>forms.length>0&&forms.every((f,i)=>(i>=sceneCount||f.binding.receipt_sha256)&&
      (i<sceneCount||f.binding.module_version_ids.every(Boolean))&&Object.values(f.fields).every(v=>v.status.value==='pass'&&v.observation.value.trim().length>0&&v.observation.value.trim().length<=1000));
    const send=button('提交六项人工复核并继续制作',async()=>{
      if(send.disabled||!current(state)||pending||!complete())return;
      const rows=forms.map(({binding,fields})=>({...binding,checks:Object.fromEntries(Object.entries(fields).map(([k,v])=>
        [k,{passed:v.status.value==='pass',observation:v.observation.value.trim()}]))}));
      await mutate(state,'character-continuity-review',{expected_revision:state.revision,upgrade_sha256:run.character_upgrade_sha256,
        scenes:rows.slice(0,sceneCount),seams:rows.slice(sceneCount)},notice);
    });
    state.update=()=>{send.disabled=pending||!current(state)||!run.character_upgrade_sha256||!complete();
      for(const form of forms)for(const field of Object.values(form.fields))field.status.disabled=field.observation.disabled=pending||!current(state);};
    for(const form of forms)for(const field of Object.values(form.fields))for(const input of [field.status,field.observation]){
      input.addEventListener('input',state.update);input.addEventListener('change',state.update);
    }
    root.append(send);state.update();
  }
  async function mutate(state,action,body,notice){
    const path='/api/v1/production-runs/'+encodeURIComponent(state.run.id)+'/'+action,signature=JSON.stringify([path,body]);
    if(retry?.signature!==signature)retry={signature,key:makeKey()};
    pending=true;state.update?.();onBusy(state.projectId,true);notice.textContent='正在核对版本、引用证据和授权…';
    try {
      const result=await request(path,{method:'POST',body,idempotencyKey:retry.key});
      if(!same(state))return;
      if(result?.id!==state.run.id||result.project_id!==state.projectId)throw Error('unconfirmed');
      retry=null;await onResult(result);notice.textContent='已记录。';
    }catch(error){if(same(state)){notice.textContent='未确认完成，已保留原记录。'+(error.message||'请刷新状态。');onError(error);}
      if(error.status<500)retry=null;
    }finally{pending=false;onBusy(state.projectId,false);if(same(state))state.update?.();}
  }
  return {render};
}
