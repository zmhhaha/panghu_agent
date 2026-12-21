/** Independent draft selection is an explicit, evidence-bound action. */
export function createCanvasCandidateControls({document,getSession,getJob,current,url,request,node,error,update,makeKey,onChange=()=>{}}) {
  const $=id=>document.getElementById(id);
  let retry=null, pending=false;
  const double = () => $('canvas-candidate-count').value === '2';
  const number = id => Number($(id).value);
  function requirements() {
    const timeout=number('canvas-candidate-review-minutes'), limit=number('canvas-budget-request-limit');
    return {final:{tasks:3,requests:3*limit,renders:4,images:26,minutes:60+2*timeout},
      drafts:{tasks:6,requests:2*Math.min(limit,4)+4*limit,renders:4,images:28,minutes:120+4*timeout}};
  }
  function validationError() {
    if(!double()) return '';
    if(!$('canvas-budget-enable').checked) return '两份小稿需要另行勾选共用预算授权。';
    if(!$('canvas-candidate-approve').checked) return '请明确同意两名作者和四次独立小稿评审。';
    if(!Number.isFinite(number('canvas-candidate-review-minutes'))||number('canvas-candidate-review-minutes')<=0) return '请填写有效的评审时限。';
    if(!Number.isInteger(number('canvas-budget-request-limit'))||number('canvas-budget-request-limit')<1) return '请填写有效的每任务请求上限。';
    const {final,drafts}=requirements(), deficits=[];
    const names={tasks:'任务',requests:'请求',renders:'渲染',images:'图片',minutes:'分钟'};
    for(const key of Object.keys(final)) {
      const reserved=number('canvas-budget-final-'+key), recovery=number('canvas-budget-recovery-'+key);
      if(!Number.isFinite(reserved)||reserved<final[key]) deficits.push(`终审预留${names[key]}至少 ${final[key]}（当前 ${reserved}）`);
      const total=number('canvas-budget-total-'+key), minimum=drafts[key]+Math.max(reserved,final[key])+recovery;
      if(!Number.isFinite(total)||total<minimum) deficits.push(`总额${names[key]}至少 ${minimum}（当前 ${total}）`);
    }
    return deficits.length ? '额度缺口：'+deficits.join('；') : '';
  }
  function creationOptions() {
    const message=validationError();
    if(message) throw Object.assign(new Error(message),{status:422});
    return double() ? {canvas_candidates:2} : {};
  }
  $('canvas-candidate-budget-suggest').addEventListener('click',()=>{
    if(!current(getSession()) || $('canvas-candidate-budget-suggest').disabled) return;
    const {final,drafts}=requirements();
    for(const [key,value] of Object.entries(final)) {
      $('canvas-budget-final-'+key).value=String(value);
      const recovery=number('canvas-budget-recovery-'+key);
      $('canvas-budget-total-'+key).value=String(drafts[key]+value+(Number.isFinite(recovery)?recovery:0));
    }
    onChange();
  });
  for(const id of ['canvas-candidate-count','canvas-candidate-approve','canvas-candidate-review-minutes','canvas-budget-enable',
    'canvas-budget-request-limit',...['total','final','recovery'].flatMap(g=>['tasks','requests','renders','images','minutes'].map(k=>'canvas-budget-'+g+'-'+k))]) {
    $(id).addEventListener('change',onChange);
    if(id.includes('budget-')||id==='canvas-candidate-review-minutes') $(id).addEventListener('input',onChange);
  }
  function render() {
    const s=getSession(), job=getJob(), batch=job?.canvas_candidates, out=$('canvas-candidate-list');
    out.replaceChildren();
    out.hidden=!batch?.items?.length;
    const locked=!!(!current(s)||pending||s.loading||s.sending||s.locked||s.automatic);
    $('canvas-candidate-count').disabled=locked;
    $('canvas-double-budget').hidden=!double();
    for(const id of ['canvas-candidate-budget-suggest','canvas-candidate-approve','canvas-candidate-review-minutes']) $(id).disabled=locked;
    $('canvas-candidate-budget-note').textContent=validationError()||'按所填评审时限已覆盖双稿、终审与恢复；仍须服务端核验实际时限。';
    if(out.hidden) return;
    out.append(node('p','独立小稿；模型判断、人工否决、晋级授权与发布许可分别记录。仅选中的稿件进入完整动作制作。'));
    for(const [index,item] of batch.items.entries()) {
      const title='候选 '+String.fromCharCode(65+index);
      const card=node('article','');
      card.append(node('h4',title));
      const image=node('img','');
      image.src=url(s)+'/'+encodeURIComponent(job.id)+'/canvas/candidates/'+encodeURIComponent(item.id)+'/blind.png';
      image.alt=title+' · 独立小稿';
      image.style='max-width:100%;height:auto';
      if(item.review) card.append(image);
      const stateLabel={active:'制作中',working:'制作中',failed:'未完成',awaiting_review:'小稿审阅完成'};
      const decisionLabel={keep:'保留',revise:'修订',observe:'补看',blocked:'技术阻断'};
      card.append(node('p',`状态 ${stateLabel[item.status]||'处理中'} · 模型 ${decisionLabel[item.review?.decision]||'待评'} · 人工 ${item.rejected?'已否决':'未否决'}`));
      for(const [stage,label] of [['blind','独立盲读'],['style','画风与身份适配']]) {
        const review=item.review?.[stage];
        if(review?.summary) card.append(node('p',label+'：'+review.summary));
      }
      for(const issue of item.review?.issues||[]) card.append(node('p',issue));
      if(item.error) card.append(node('p','此稿尚未完成：'+item.error));
      const select=node('button','授权此稿晋级完整动作'), reject=node('button','否决此稿并保留记录');
      select.type=reject.type='button';
      const busy=!!(pending||s.loading||s.sending||s.locked||s.automatic||!current(s)||job.current!==true||job.is_head===false||job.status!=='awaiting_review'||job.phase!=='canvas_candidate_selection'||!batch.selection_sha256||batch.selected_id);
      select.disabled=busy||item.rejected||item.review?.passed!==true;
      reject.disabled=busy||item.rejected;
      select.addEventListener('click',()=>!select.disabled&&submit(s,job,item.id,[],true));
      reject.addEventListener('click',()=>!reject.disabled&&submit(s,job,null,[item.id],false));
      card.append(select,reject); out.append(card);
    }
    if(batch.selected_id) out.append(node('p','已晋级：候选 '+String.fromCharCode(65+batch.items.findIndex(i=>i.id===batch.selected_id))+'；发布仍需单独许可。'));
  }
  async function submit(s,job,candidate,rejected,approve) {
    if(!current(s)||pending||s.loading||s.sending||s.locked||s.automatic||getJob()?.id!==job.id||
      job.current!==true||job.is_head===false||job.status!=='awaiting_review'||job.phase!=='canvas_candidate_selection'||job.canvas_candidates.selected_id||
      getJob()?.canvas_candidates?.selection_sha256!==job.canvas_candidates.selection_sha256) return;
    const path=url(s)+'/'+encodeURIComponent(job.id)+'/canvas/candidates/selection';
    const body={candidate_id:candidate,rejected_ids:rejected,selection_sha256:job.canvas_candidates.selection_sha256,approve};
    const signature=JSON.stringify([path,body]);
    if(retry?.signature!==signature) retry={signature,key:makeKey()};
    pending=true; s.sending='candidate-selection'; error(''); onChange(); render();
    try {
      const result=await request(path,{method:'POST',body,idempotencyKey:retry.key});
      if(!current(s)) return;
      if(result?.id !== job.id) throw new Error('选择结果待确认，请刷新记录。');
      retry=null; await update(result);
    } catch(failure) {
      if(current(s)) error(failure.message||'选择结果待确认，请刷新记录。');
      if(failure.status<500) retry=null;
    } finally { pending=false; if(current(s)) s.sending=false; onChange(); render(); }
  }
  function reset(){retry=null;$('canvas-candidate-count').value='1';$('canvas-candidate-approve').checked=false;}
  return {render,creationOptions,validationError,reset};
}
