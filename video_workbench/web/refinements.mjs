/** Formal-film rounds share one lineage; laboratory experiments stay independent. */
const TERMINAL=new Set(['completed','failed','cancelled']);
const STATUS={admitting:'确认打磨额度',running:'打磨中',completed:'本轮完成',failed:'本轮未完成',cancelled:'已取消'};
const PHASE={allowance:'确认额度',review:'检查整片画面',revision:'定向修改动画',render:'合成新草稿',verification:'复核修改位置',finished:'已结束'};
const LABEL={automatic:'默认打磨',user_requested:'用户追加打磨',requirements:'按问题列表修改'};
const validSource=value=>Boolean(value&&typeof value.run_id==='string'&&value.run_id
  &&typeof value.version_id==='string'&&value.version_id&&typeof value.sha256==='string'&&/^[0-9a-f]{64}$/.test(value.sha256));
const sameSource=(a,b)=>validSource(a)&&validSource(b)&&a.run_id===b.run_id&&a.version_id===b.version_id&&a.sha256===b.sha256;
const pathFor=id=>`/api/v1/projects/${encodeURIComponent(id)}/refinements`;
const timeLabel = value => `${Number(value.toFixed(3))} 秒`;
const validTime = value => Number.isFinite(value) && value >= 0 && value <= 86400;
const CHECK_LABEL = { subtitle_clipping: '字幕裁切', subtitle_safe_area: '画面安全区' };
const CHECK_STATUS = { findings: '发现问题', unavailable: '抽帧证据不足' };
const VERIFICATION_STATUS = { pending:'正在复核', resolved_in_sample:'复核抽帧中已解决', still_visible:'复核抽帧中仍可见',
  inconclusive:'复核结果未确定', unavailable:'尚未验证' };
export function refinementErrorLabel(code) {
  return ({production_refinement_disabled:'整片打磨尚未开放，已有草稿仍可查看。',
    film_review_unavailable:'画面检查服务暂未就绪，没有开始本轮打磨。',
    production_sequence_allowance_consumed:'追加打磨次数已用完，请填写明确的问题与期望。',
    production_sequence_initial_round_required:'请先等待默认的一轮审阅与打磨结束。',
    production_sequence_work_in_progress:'已有一轮修改正在进行，请等待结束或申请取消。',
    production_refinement_source_not_registered:'当前草稿尚未登记完成，请重新读取制作状态。',
    production_refinement_findings_invalid:'请选择同一次评审中已有证据的问题，再提交修改。',
    production_refinement_findings_source_changed:'评审证据对应的草稿已变化，请重新读取评审结果。',
    production_refinement_configuration_changed:'制作服务已更新，请先重新读取项目与草稿。',
    production_refinement_user_input_too_large:'单个片段的修改要求过长，请精简或拆分具体需求后再提交；本次未消耗打磨额度。',
    production_refinement_budget_exhausted:'本轮预算已用完，已有结果保留；请核对尚未解决的问题。'})[code]??null;
}

export function createRefinementRequest(project,source,kind,fields,sequence,{requestId,unsaved=false,busy=false}={}) {
  if(!project?.id||!validSource(source)||!sequence?.sources?.some(row=>sameSource(row,source))) throw Error('请先选择已登记的整片草稿。');
  if(unsaved)throw Error('请先保存或重新载入项目修改，再打磨草稿。');
  if(busy||sequence.active)throw Error('项目还有任务正在执行或确认状态，请等待完成。');
  if(typeof requestId!=='string'||!requestId||requestId.length>128)throw Error('本次修改请求未能保存，请重新读取状态。');
  const body={source:{...source},kind,request_id:requestId};
  if(kind==='user_requested') {
    if(sequence.automatic_finished!==true)throw Error('请先等待默认的一轮审阅与打磨结束。');
    if(!(sequence.remaining?.user_requested>0))throw Error('两轮追加打磨已用完，请填写具体问题与期望。');
    const instruction=fields?.instruction?.trim();
    if(!instruction||instruction.length>16000)throw Error('请填写这轮希望改善的方向。');
    body.instruction=instruction;
  }else if(kind==='requirements') {
    if (fields?.findings) {
      const {review_operation_id,issue_ids}=fields.findings;
      if (typeof review_operation_id!=='string'||!review_operation_id
          ||!Array.isArray(issue_ids)||!issue_ids.length||issue_ids.length>64
          ||issue_ids.some(id=>typeof id!=='string'||!id)||new Set(issue_ids).size!==issue_ids.length) {
        throw Error('请选择同一次评审中的具体问题。');
      }
      body.findings={review_operation_id,issue_ids:[...issue_ids]};
      return {path:pathFor(project.id),body};
    }
    if(!Array.isArray(fields?.items)||fields.items.length<1||fields.items.length>64)throw Error('请至少填写一项明确问题。');
    body.items=fields.items.map(row=>{
      const problem=row.problem?.trim(),expected=row.expected?.trim(),scope=row.scope;
      if(!problem||!expected||problem.length>8000||expected.length>8000)throw Error('每项都需要填写现有问题与希望达到的效果。');
      if(scope?.kind!=='whole_film'&&(scope?.kind!=='time_range'
        ||!Number.isFinite(scope.start_seconds)||!Number.isFinite(scope.end_seconds)
        ||scope.start_seconds<0||scope.end_seconds<=scope.start_seconds||scope.end_seconds>86400))throw Error('请检查问题的起止时间。');
      return {scope:scope.kind==='whole_film'?{kind:'whole_film'}:{kind:'time_range',start_seconds:scope.start_seconds,end_seconds:scope.end_seconds},problem,expected};
    });
    body.budget={max_agent_tasks:Math.min(64,Math.max(1,(project.scenes?.length??0)+1)),max_renders:1};
  }else throw Error('请选择用户追加打磨或按问题列表修改。');
  return {path:pathFor(project.id),body};
}

export function appendAesthetics(node, parent, review, label = '视觉美学评价') {
  const batches = review.aesthetic_batches ?? (review.aesthetics ? [review] : []);
  if (!batches.length) return;
  const details = node('details');
  details.append(node('summary',label));
  const dimensions = {composition:'构图',color_light:'色彩与光影',depth:'空间层次',material_detail:'材质与细节',style:'风格统一性'};
  const labels = {positive:'表现良好',advisory:'建议',visible_harm:'可见问题',insufficient_evidence:'证据不足'};
  for (const [index,batch] of batches.entries()) {
    if (batches.length > 1) details.append(node('strong','第 ' + (index + 1) + ' 组画面'));
    for (const [key,title] of Object.entries(dimensions)) {
      const finding = batch.aesthetics?.[key];
      if (!finding) continue;
      const frames = (finding.frame_ids ?? []).map(id => {
        const t = batch.times?.[id];
        return Number.isFinite(t) ? t.toFixed(2) + ' 秒' : id;
      });
      details.append(node('p',title + ' · ' + (labels[finding.status] ?? '待核实') +
        (frames.length ? ' · ' + frames.join('、') : ''), 'field-note'));
      details.append(node('p', finding.evidence));
      if (finding.suggestion) details.append(node('p', finding.suggestion));
    }
  }
  parent.append(details);
}

export function createRefinementsPanel({document,getContext,request,refresh,onError,onSuccess,onChange=()=>{},onMediaPlay=()=>{},
  storage=globalThis.localStorage,makeRequestId=()=>`film-refinement:${globalThis.crypto.randomUUID()}`}) {
  const cache=new Map(),selected=new Map(),drafts=new Map(),unresolved=new Map(),busy=new Set(),readErrors=new Map(),tickets=new Map();
  let sequence=0,mediaKey=null,pendingSeek=null,comparison=null;
  const context=()=>getContext();
  const same=value=>value.project?.id===context().project?.id&&value.epoch===context().epoch;
  const node=(tag,text,className)=>{const el=document.createElement(tag);if(text!=null)el.textContent=text;if(className)el.className=className;return el;};
  const section=node('section',null,'production-runs-panel');section.id='formal-refinements-panel';
  const heading=node('h3','整片审阅与打磨'),note=node('p',null,'field-note'),error=node('p',null,'message error-message');
  const chooser=node('select');chooser.id='refinement-source';
  const sourceLabel=node('label','当前审阅的草稿');sourceLabel.append(chooser);
  const history=node('div'),player=node('video'),download=node('a','下载所选草稿 MP4','button secondary');
  const compareBar=node('div',null,'refinement-actions');
  const compareBefore=node('button','修改前','button secondary'),compareAfter=node('button','修改后','button secondary');
  compareBefore.type=compareAfter.type='button';
  compareBar.setAttribute('role','group');compareBar.setAttribute('aria-label','在同一时间点比较草稿');
  compareBar.append(compareBefore,compareAfter);
  const playerFrame=node('div',null,'refinement-player-frame');
  const highlight=node('div',null,'refinement-evidence-region');
  highlight.setAttribute('aria-hidden','true');highlight.hidden=true;
  playerFrame.append(player,highlight);
  player.id='refinement-video';
  player.controls=true;player.preload='none';player.setAttribute('aria-label','打磨草稿对比预览');
  const form=node('form'),instruction=node('textarea');instruction.rows=3;instruction.maxLength=16000;
  const instructionLabel=node('label','这轮希望改善什么');instructionLabel.append(instruction);
  const acknowledged=node('input');acknowledged.type='checkbox';
  const acknowledgeLabel=node('label',null,'checkbox-label');acknowledgeLabel.append(acknowledged,node('span','我已查看所选草稿，希望继续修改'));
  const broad=node('button','再打磨一轮','button secondary');broad.type='button';
  const requirements=node('details'),requirementsTitle=node('summary','按明确问题修改'),rows=node('div');
  const add=node('button','增加问题','text-button');add.type='button';
  const manual=node('button','填写其他修改要求','text-button');manual.type='button';manual.hidden=true;
  const targeted=node('button','按问题列表修改一轮','button secondary');targeted.type='button';
  const budgetNote=node('p','按明确问题定向修改一轮，最多重新合成一次；已有录音和未受影响的资源继续复用。','field-note');
  requirements.append(requirementsTitle,rows,add,manual,budgetNote,targeted);
  form.append(instructionLabel,acknowledgeLabel,broad,requirements);
  section.append(heading,note,error,sourceLabel,compareBar,playerFrame,download,history,form);
  document.getElementById('production-runs-panel').append(section);
  const storageKey=value=>`video.formal-refinement.pending.v1:${encodeURIComponent(value.owner??'')}:${encodeURIComponent(value.project.id)}`;
  const emptyItem=()=>({scope:{kind:'whole_film'},problem:'',expected:''});
  const draft=(id,version=selected.get(id))=>{
    if(!drafts.has(id))drafts.set(id,new Map());
    const projectDrafts=drafts.get(id);
    if(!projectDrafts.has(version))projectDrafts.set(version,{instruction:'',items:[emptyItem()],findingDrafts:new Map(),activeReview:null});
    return projectDrafts.get(version);
  };
  function clearSubmittedFindings(projectId,source,findings) {
    if (!findings) return;
    const submitted=draft(projectId,source.version_id);
    submitted.findingDrafts.delete(findings.review_operation_id);
    if (submitted.activeReview===findings.review_operation_id) submitted.activeReview=null;
  }
  const hasUnresolvedOperation=(id=context().project?.id)=>Boolean(id&&(busy.has(id)||unresolved.has(id)
    ||cache.get(id)?.operations?.some(row=>!TERMINAL.has(row.status))));
  const pause=()=>player.pause();
  let activeRegion=null;

  function drawRegion() {
    highlight.hidden=true;
    if (!activeRegion || Math.abs(player.currentTime-activeRegion.time) >= 1/24
        || !player.paused || !player.videoWidth || !player.videoHeight) return;
    const {x,y,width,height}=activeRegion.region;
    const scale=Math.min(player.clientWidth/player.videoWidth,player.clientHeight/player.videoHeight);
    const videoWidth=player.videoWidth*scale,videoHeight=player.videoHeight*scale;
    highlight.style.left=`${(player.clientWidth-videoWidth)/2+x*videoWidth}px`;
    highlight.style.top=`${(player.clientHeight-videoHeight)/2+y*videoHeight}px`;
    highlight.style.width=`${width*videoWidth}px`;
    highlight.style.height=`${height*videoHeight}px`;
    highlight.hidden=false;
  }

  function finishSeek() {
    if (!pendingSeek || pendingSeek.key!==mediaKey || !(player.readyState>=1)) return;
    const time=pendingSeek.time;
    player.currentTime=Number.isFinite(player.duration) ? Math.min(time,player.duration) : time;
    activeRegion=pendingSeek.region ? {region:pendingSeek.region,time} : null;
    pendingSeek=null;
    drawRegion();
  }

  function showSource(value, source, time, region=null) {
    const id=value.project.id;
    if (!same(value) || !sourceOptions(value,cache.get(id)).some(row=>sameSource(row.source,source))) return;
    selected.set(id,source.version_id);
    pause();
    activeRegion=null;
    pendingSeek=validTime(time) ? {key:`${id}:${source.version_id}`,time,region} : null;
    render();
    if (pendingSeek && player.preload==='none') {
      player.preload='metadata';
      if (!(player.readyState>=1)) player.load();
    }
    finishSeek();
    playerFrame.scrollIntoView?.({block:'nearest'});
  }

  function refinementState(value,data,source) {
    const id=value.project.id;
    const line=data?.sequences?.find(row=>row.sources.some(item=>sameSource(item,source)));
    const blocked=!data?.enabled||!line||line.id!==value.run?.sequence_id||value.run?.current!==true
      ||value.unsaved||value.projectBusy||hasUnresolvedOperation(id)||readErrors.has(id);
    return {line,blocked};
  }

  function sourceOptions(value,data) {
    const refs=new Map(),run=value.run;
    if(validSource(run?.sequence_registration?.source))refs.set(run.sequence_registration.source.version_id,
      {source:run.sequence_registration.source,label:'原始草稿 · 未经人工认可'});
    for(const row of [...reviewOperations(value,data)].reverse()) {
      const source=row.result?.source;
      if(row.status==='completed'&&validSource(source)&&!refs.has(source.version_id))refs.set(source.version_id,
        {source,label:(LABEL[row.kind]??'修改')+'草稿 · 未经人工认可'});
    }
    for (const line of data?.sequences??[]) {
      if (value.project?.workflow_mode && line.id !== run?.sequence_id) continue;
      for (const source of line.sources??[]) {
        if (validSource(source) && !refs.has(source.version_id)) {
          refs.set(source.version_id,{source,label:'历史草稿 · 未经人工认可'});
        }
      }
    }
    return [...refs.values()];
  }

  function reviewOperations(value,data) {
    const operations=data?.operations??[];
    return value.project?.workflow_mode
      ? operations.filter(row=>value.run?.sequence_id && row.sequence_id===value.run.sequence_id)
      : operations;
  }

  function renderRows(value) {
    const current=draft(value.project.id),elements=[];
    const verified=current.findingDrafts.get(current.activeReview);
    manual.hidden=!verified;
    add.hidden=Boolean(verified);
    budgetNote.textContent=verified
      ? '本轮将根据所选问题修改画面，合成一次新草稿，并复核修改位置的抽帧。已有录音继续复用。'
      : '按明确问题定向修改一轮，最多重新合成一次；已有录音和未受影响的资源继续复用。';
    if (verified) {
      for (const [id,item] of verified) {
        const group=node('fieldset');
        const scope=item.scope;
        const remove=node('button','移除此项','text-button');remove.type='button';
        remove.addEventListener('click',()=>{
          verified.delete(id);
          if (!verified.size) {
            current.findingDrafts.delete(current.activeReview);
            current.activeReview=null;
          }
          renderRows(value);render();
        });
        group.append(node('legend',`${timeLabel(scope.start_seconds)}–${timeLabel(scope.end_seconds)}`),
          node('p',item.problem),node('p',`修改目标　${item.expected}`,'field-note'),remove);
        elements.push(group);
      }
      rows.replaceChildren(...elements);
      return;
    }
    current.items.forEach((item,index)=>{
      const group=node('fieldset'),legend=node('legend',`问题 ${index+1}`),scope=node('select');
      for(const [id,label]of [['whole_film','整片'],['time_range','时间范围']]){const option=node('option',label);option.value=id;scope.append(option);}
      scope.value=item.scope.kind;
      const start=node('input'),end=node('input');
      for(const input of [start,end]){input.type='number';input.min='0';input.step='any';}
      start.setAttribute('aria-label','开始秒数');end.setAttribute('aria-label','结束秒数');
      start.value=item.scope.start_seconds??'';end.value=item.scope.end_seconds??'';
      start.hidden=end.hidden=item.scope.kind!=='time_range';
      scope.addEventListener('change',()=>{item.scope=scope.value==='whole_film'?{kind:'whole_film'}:{kind:'time_range',start_seconds:0,end_seconds:1};renderRows(value);});
      start.addEventListener('input',()=>{item.scope.start_seconds=Number(start.value);});
      end.addEventListener('input',()=>{item.scope.end_seconds=Number(end.value);});
      const problem=node('textarea'),expected=node('textarea');problem.rows=2;expected.rows=2;problem.maxLength=expected.maxLength=8000;
      problem.value=item.problem;expected.value=item.expected;
      const pLabel=node('label','现有问题'),eLabel=node('label','希望达到的效果');pLabel.append(problem);eLabel.append(expected);
      problem.addEventListener('input',()=>{item.problem=problem.value;});expected.addEventListener('input',()=>{item.expected=expected.value;});
      const remove=node('button','移除此项','text-button');remove.type='button';remove.disabled=current.items.length<2;
      remove.addEventListener('click',()=>{current.items.splice(index,1);renderRows(value);});
      group.append(legend,scope,start,end,pLabel,eLabel,remove);elements.push(group);
    });
    rows.replaceChildren(...elements);
  }

  function evidenceButtons(operation, evidence, seek, labelPrefix='证据帧') {
    const frames=Array.isArray(evidence?.frames) ? evidence.frames.filter(frame=>validTime(frame.time_seconds)) : [];
    return frames.map(frame=>{
      const region=evidence.region,viewport=evidence.viewport;
      const validRegion=evidence.measurement_status==='measured' && region && viewport
        && (region.frame_id===frame.frame_id || (frames.length===1 && region.frame_id==null))
        && [region.x,region.y,region.width,region.height,viewport.width,viewport.height].every(Number.isFinite)
        && region.width>0 && region.height>0 && viewport.width>0 && viewport.height>0;
      let normalized=null;
      if (validRegion) {
        const x=Math.max(0,region.x), y=Math.max(0,region.y);
        const right=Math.min(viewport.width,region.x+region.width), bottom=Math.min(viewport.height,region.y+region.height);
        if (right>x && bottom>y) normalized={x:x/viewport.width,y:y/viewport.height,
          width:(right-x)/viewport.width,height:(bottom-y)/viewport.height};
      }
      const relative=`/refinements/${encodeURIComponent(operation.id)}/frames/${encodeURIComponent(frame.frame_id)}`;
      const url=`/api/v1${relative}`;
      const label=`${labelPrefix} ${timeLabel(frame.time_seconds)}`;
      const hasImage=frame.image_url===url || frame.image_url===`/api${relative}`;
      const button=node('button',hasImage ? null : label,hasImage ? 'refinement-frame-button' : 'text-button');
      button.type='button';
      if (hasImage) {
        const image=node('img');image.src=url;image.loading='lazy';image.alt='';
        image.addEventListener('error',()=>{image.hidden=true;});
        button.append(image,node('span',label));
      }
      button.addEventListener('click',()=>seek(frame.time_seconds,normalized));
      return button;
    });
  }

  function renderFinding(operation, issue, value, data, options) {
    const finding=node('article',null,'refinement-finding');
    const actions=node('div',null,'refinement-actions');
    const id=value.project.id,source=operation.source;
    const playable=options.some(row=>sameSource(row.source,source));
    const sameEvidenceSource=sameSource(source,issue.evidence?.source);
    const start=issue.start_seconds,end=issue.end_seconds;
    const evidence=issue.evidence;
    const requirement=issue.requirement_item ?? {
      scope:{kind:'time_range',start_seconds:start,end_seconds:end},
      problem:issue.problem,expected:issue.change_target,
    };
    const target=requirement.expected;
    const scope=requirement.scope;
    const hasRequirement=typeof requirement.problem==='string' && requirement.problem.trim()
      && typeof target==='string' && target.trim()
      && scope?.kind==='time_range' && validTime(scope.start_seconds) && validTime(scope.end_seconds)
      && scope.end_seconds>scope.start_seconds;
    const title=typeof issue.title==='string' && issue.title ? issue.title
      : validTime(start) && validTime(end) && end!==start ? `${timeLabel(start)}–${timeLabel(end)}`
      : validTime(start) ? timeLabel(start) : '画面问题';
    finding.append(node('strong',title),node('p',issue.problem));
    if (target) finding.append(node('p',`修改目标　${target}`,'field-note'));

    if (playable) {
      const frameButtons=sameEvidenceSource
        ? evidenceButtons(operation,evidence,(time,region)=>showSource(value,source,time,region)) : [];
      if (frameButtons.length) actions.append(...frameButtons);
      else if (validTime(start)) {
        const seek=node('button',`跳到 ${timeLabel(start)}`,'text-button');
        seek.type='button';
        seek.addEventListener('click',()=>showSource(value,source,start));
        actions.append(seek);
      }
    }
    if (playable && hasRequirement && (!evidence || sameEvidenceSource)) {
      const verified=typeof issue.id==='string' && issue.id && sameEvidenceSource && issue.requirement_item;
      const existing=verified && draft(id,source.version_id).findingDrafts.get(operation.id)?.has(issue.id);
      const button=node('button',existing ? '查看修改要求' : '加入修改要求','button secondary');
      button.type='button';
      button.disabled=refinementState(value,data,source).blocked;
      button.addEventListener('click',()=>{
        if (!same(value) || refinementState(value,cache.get(id),source).blocked) return;
        const current=draft(id,source.version_id);
        if (verified) {
          if (!current.findingDrafts.has(operation.id)) current.findingDrafts.set(operation.id,new Map());
          current.findingDrafts.get(operation.id).set(issue.id,requirement);
          current.activeReview=operation.id;
        } else {
          current.activeReview=null;
          const key=`${operation.id}:${issue.issue_id}`;
          const blank=current.items.findIndex(item=>!item.problem.trim()&&!item.expected.trim());
          if (blank<0 && current.items.length>=64) {
            onError(Error('修改要求已达 64 项，请先精简列表。'));
            return;
          }
          if (!current.items.some(item=>item.findingKey===key)) {
            current.items.splice(blank<0 ? current.items.length : blank,blank<0 ? 0 : 1,{
              scope:{...scope},problem:requirement.problem,expected:target,findingKey:key,
            });
          }
        }
        selected.set(id,source.version_id);
        pendingSeek=null;
        acknowledged.checked=false;
        requirements.open=true;
        render();
        renderRows(value);
        requirements.scrollIntoView?.({block:'nearest'});
      });
      actions.append(button);
    }
    if (actions.children.length) finding.append(actions);
    return finding;
  }

  function render() {
    const value=context(),id=value.project?.id,data=cache.get(id),options=sourceOptions(value,data);
    const operations=reviewOperations(value,data);
    section.hidden=!id||(!options.length&&!operations.length&&!data?.enabled);
    if(!id){pause();activeRegion=null;pendingSeek=null;highlight.hidden=true;return;}
    const wanted=selected.get(id),chosen=options.find(row=>row.source.version_id===wanted)??options[0];
    chooser.replaceChildren(...options.map(row=>{const option=node('option',row.label);option.value=row.source.version_id;return option;}));
    if(chosen){selected.set(id,chosen.source.version_id);chooser.value=chosen.source.version_id;}
    sourceLabel.hidden=!chosen;player.hidden=playerFrame.hidden=download.hidden=!chosen;
    const next=chosen?`${id}:${chosen.source.version_id}`:null;
    if (form.dataset.draftKey!==(next??id)) {
      form.dataset.draftKey=next??id;
      instruction.value=draft(id).instruction;
      acknowledged.checked=false;
      renderRows(value);
    }
    if (next!==mediaKey) {
      pause();
      mediaKey=next;
      activeRegion=null;
      highlight.hidden=true;
      if (chosen) {
        player.preload=pendingSeek?.key===next ? 'metadata' : 'none';
        player.src=`/api/v1/renders/${encodeURIComponent(chosen.source.version_id)}/video`;
        download.href=player.src;
        download.setAttribute('download',`draft-${chosen.source.version_id}.mp4`);
      } else {
        player.removeAttribute('src');
        download.removeAttribute('href');
      }
    }
    const inComparison=comparison?.projectId===id && (sameSource(comparison.before,chosen?.source)||sameSource(comparison.after,chosen?.source));
    compareBar.hidden=!inComparison;
    compareBefore.setAttribute('aria-pressed',String(inComparison&&sameSource(comparison.before,chosen?.source)));
    compareAfter.setAttribute('aria-pressed',String(inComparison&&sameSource(comparison.after,chosen?.source)));
    const {line,blocked}=refinementState(value,data,chosen?.source);
    const remaining=line?.remaining?.user_requested??0;
    broad.disabled=blocked||remaining<1||line?.automatic_finished!==true||!acknowledged.checked;
    targeted.disabled=blocked||!acknowledged.checked;
    instruction.disabled=blocked;
    broad.textContent=`再打磨一轮（剩余 ${remaining} 轮）`;
    note.textContent=!data?.enabled?'自动审阅与打磨暂未开放，已有草稿仍可查看。'
      :unresolved.has(id)?'正在查询刚才请求的真实结果，不会重复提交。'
      :hasUnresolvedOperation(id)?'本轮正在执行或确认停止；可查看进度或申请取消。'
      :line?.automatic_finished!==true?'默认的一轮审阅与打磨尚未结束。已有原始草稿可先查看。'
      :remaining>0?'整片默认打磨一轮；你可以主动追加最多两轮，也可直接填写具体问题。'
      :'追加两轮已用完；继续优化需要填写具体问题与希望达到的效果。';
    note.textContent+=' 抽帧检查不能替代完整播放和试听；所有结果仍是未经人工认可的草稿。';
    error.hidden=!readErrors.has(id);error.textContent=readErrors.get(id)??'';
    const entries=operations.map(row=>{
      const entry=node('div',null,'production-run-item');
      entry.append(node('strong',`${LABEL[row.kind]??'打磨'} · ${STATUS[row.status]??'状态待确认'} · ${PHASE[row.phase]??''}`));
      if(row.usage&&row.budget)entry.append(node('p',`本轮任务 ${row.usage.agent_tasks}/${row.budget.max_agent_tasks}，合成 ${row.usage.renders}/${row.budget.max_renders}。`,'field-note'));
      if (row.impact?.direct_scene_ids?.length) {
        const direct=row.impact.direct_scene_ids.length,continuity=row.impact.continuity_scene_ids?.length??0;
        entry.append(node('p',`定向修改 ${direct} 个镜头${continuity ? `，同时衔接后续 ${continuity} 个镜头` : ''}。`,'field-note'));
      }
      if (row.review) {
        entry.append(node('p',row.review.summary??'已保存画面检查结果。'));
        appendAesthetics(node, entry, row.review);
        for (const check of row.review.checks??[]) {
          if (CHECK_LABEL[check.check] && CHECK_STATUS[check.status]) {
            entry.append(node('p',`${CHECK_LABEL[check.check]} · ${CHECK_STATUS[check.status]}`,'field-note'));
          }
        }
        for (const issue of row.review.issues??[]) entry.append(renderFinding(row,issue,value,data,options));
      }
      const beatSource = row.result?.source ?? row.source;
      const beatReview = row.result?.revision_performed
        ? row.result?.staged_draft_review : row.review?.staged_draft_review;
      if (sameSource(beatReview?.source, beatSource)) {
        const infeasible = (beatReview.evidence ?? []).filter(observation =>
          observation.beat?.beat_status === 'technique_infeasible');
        if (infeasible.length) {
          entry.append(node('p', '实际画面显示选型无法表达以下镜头节拍，请从联合策划发起方案微调。', 'field-note'));
          for (const observation of infeasible) {
            const beat = observation.beat;
            entry.append(node('p', `${beat.shot_id} · ${beat.reason}`, 'field-note'));
          }
        } else if (beatReview.outstanding?.length) {
          entry.append(node('p', `还有 ${beatReview.outstanding.length} 个镜头节拍待补验。`, 'field-note'));
        }
      }
      if(row.result?.revision_performed===false)entry.append(node('p','本轮未发现足以据此修改的画面问题，保留原草稿。','field-note'));
      if (row.result?.revision_performed===true) {
        entry.append(node('p','新草稿已生成，尚未再次完整审阅或试听。','field-note'));
        const hasComparison=options.some(item=>sameSource(item.source,row.source))
          && options.some(item=>sameSource(item.source,row.result.source));
        const coverage=row.result.verification_coverage;
        if (sameSource(coverage?.source,row.result.source) && Array.isArray(coverage.scenes)
            && Array.isArray(coverage.transitions)) {
          const sampled=coverage.scenes.filter(scene=>scene.frames?.length).length;
          const cuts=coverage.transitions.filter(cut=>cut.before_frame_id&&cut.after_frame_id).length;
          entry.append(node('p',`复核抽帧覆盖 ${sampled}/${coverage.scenes.length} 个相关镜头，`
            +`${cuts}/${coverage.transitions.length} 处切点有两侧样帧。`,'field-note'));
        }
        for (const record of row.result.verification??[]) {
          if (!sameSource(record.source,row.result.source)||!VERIFICATION_STATUS[record.status]) continue;
          const issue=row.review?.issues?.find(issue=>issue.id===record.issue_id);
          if (!issue) continue;
          const verification=node('div',null,'refinement-finding');
          verification.append(node('strong',`${issue.title??issue.problem} · ${VERIFICATION_STATUS[record.status]}`));
          if (record.detail) verification.append(node('p',record.detail,'field-note'));
          const buttons=evidenceButtons(row,record,(time,region)=>{
            if (hasComparison) comparison={projectId:id,before:row.source,after:row.result.source};
            showSource(value,record.source,time,region);
          },'复核证据帧');
          if (buttons.length) {
            const frameActions=node('div',null,'refinement-actions');
            frameActions.append(...buttons);
            verification.append(frameActions);
          }
          entry.append(verification);
        }
        if (hasComparison) {
          const compare=node('button','对比修改前后','button secondary');
          compare.type='button';
          compare.addEventListener('click',()=>{
            comparison={projectId:id,before:row.source,after:row.result.source};
            const chosenSide=sameSource(row.result.source,chosen?.source) ? row.result.source : row.source;
            const time= sameSource(chosenSide,chosen?.source) ? pendingSeek?.time??player.currentTime
              : row.review?.issues?.find(issue=>validTime(issue.start_seconds))?.start_seconds??0;
            showSource(value,chosenSide,time);
          });
          entry.append(compare);
        }
      }
      if(row.error)entry.append(node('p','本轮有未解决的问题，已有结果保留；请重新读取状态或补充具体意见。','batch-item-error'));
      if(!TERMINAL.has(row.status)){const cancel=node('button','申请取消本轮','text-button');cancel.type='button';cancel.disabled=busy.has(id);cancel.addEventListener('click',()=>cancelRound(row));entry.append(cancel);}
      return entry;
    });history.replaceChildren(...entries);
  }

  async function load(projectId,epoch) {
    const value=context();if(value.project?.id!==projectId||value.epoch!==epoch)return;
    const ticket=++sequence;tickets.set(projectId,ticket);
    try {
      const data=await request(pathFor(projectId));if(!same(value)||tickets.get(projectId)!==ticket)return;
      cache.set(projectId,data);readErrors.delete(projectId);
      if(!unresolved.has(projectId)){const raw=storage?.getItem(storageKey(value));if(raw){const pending=JSON.parse(raw);if(pending.project_id===projectId&&typeof pending.request_id==='string')unresolved.set(projectId,pending);}}
      const pending=unresolved.get(projectId);
      if (pending && data.operations?.some(row=>row.request_id===pending.request_id&&sameSource(row.source,pending.source))) {
        clearSubmittedFindings(projectId,pending.source,pending.findings);
        unresolved.delete(projectId);
        storage?.removeItem(storageKey(value));
        if (selected.get(projectId)===pending.source.version_id) renderRows(value);
      }
      render();onChange();
    }catch(error){if(same(value)&&tickets.get(projectId)===ticket){readErrors.set(projectId,'打磨记录暂时无法读取。已有草稿保留，请重新读取状态。');render();if(error?.status===401)onError(error);}}
  }

  async function start(kind) {
    const value=context(),id=value.project?.id,data=cache.get(id);if(!id||!data?.enabled||hasUnresolvedOperation(id)||!acknowledged.checked)return;
    const chosen=sourceOptions(value,data).find(row=>row.source.version_id===selected.get(id));
    const {line,blocked}=refinementState(value,data,chosen?.source);
    if (blocked) return;
    let intent;
    try {
      const current=draft(id);
      const verified=current.findingDrafts.get(current.activeReview);
      const fields=verified ? {...current,findings:{review_operation_id:current.activeReview,issue_ids:[...verified.keys()]}} : current;
      intent=createRefinementRequest(value.project,chosen?.source,kind,fields,line,{requestId:makeRequestId(),unsaved:value.unsaved,busy:value.projectBusy});
      if(line.id!==value.run?.sequence_id||value.run?.current!==true)throw Error('这份草稿不对应当前项目内容，请重新读取。');
      const pending={project_id:id,source:intent.body.source,request_id:intent.body.request_id,findings:intent.body.findings};
      const raw=JSON.stringify(pending);
      if(!storage)throw Error('无法保存本次请求，请检查浏览器存储后再试。');
      storage.setItem(storageKey(value),raw);if(storage.getItem(storageKey(value))!==raw)throw Error('本次请求未能可靠保存。');
      unresolved.set(id,pending);
    }catch(error){onError(error);return;}
    busy.add(id);tickets.set(id,++sequence);render();onChange();
    try {
      const result=await request(intent.path,{method:'POST',body:intent.body});
      if(result?.project_id!==id||result.request_id!==intent.body.request_id||!sameSource(result.source,intent.body.source))throw Error('修改请求结果尚未确认。');
      const old=cache.get(id)??{sequences:[]};cache.set(id,{...old,operations:[result,...(old.operations??[]).filter(row=>row.id!==result.id)]});
      unresolved.delete(id);storage.removeItem(storageKey(value));
      clearSubmittedFindings(id,intent.body.source,intent.body.findings);
      if (same(value)) {
        acknowledged.checked=false;
        renderRows(value);
        onSuccess('本轮修改已开始，完成后可比较整片草稿。');
      }
    }catch(error){if(Number.isInteger(error?.status)&&(error.status<500
      ||['production_refinement_disabled','film_review_unavailable'].includes(error.code))){unresolved.delete(id);storage.removeItem(storageKey(value));}if(same(value))onError(error);}
    finally{busy.delete(id);if(same(value)){try{await refresh();}catch(error){onError(error);}render();onChange();}}
  }

  async function cancelRound(row) {
    const value=context(),id=value.project?.id;if(!id||busy.has(id)||TERMINAL.has(row.status))return;
    busy.add(id);render();onChange();
    try{await request(`/api/v1/refinements/${encodeURIComponent(row.id)}/cancel`,{method:'POST',body:{}});if(same(value))onSuccess('已申请取消，将继续等待本轮真实停止。');}
    catch(error){if(same(value))onError(error);}
    finally{busy.delete(id);if(same(value)){try{await refresh();}catch(error){onError(error);}render();onChange();}}
  }

  chooser.addEventListener('change',()=>{
    const id=context().project?.id;
    if (!id) return;
    selected.set(id,chooser.value);
    pendingSeek=null;activeRegion=null;comparison=null;acknowledged.checked=false;
    drawRegion();render();
  });
  instruction.addEventListener('input',()=>{const id=context().project?.id;if(id)draft(id).instruction=instruction.value;});
  acknowledged.addEventListener('change',render);
  broad.addEventListener('click',()=>start('user_requested'));targeted.addEventListener('click',()=>start('requirements'));
  form.addEventListener('submit',event=>event.preventDefault());
  add.addEventListener('click',()=>{const value=context();if(!value.project)return;const current=draft(value.project.id);if(current.items.length<64){current.items.push({scope:{kind:'whole_film'},problem:'',expected:''});renderRows(value);}});
  manual.addEventListener('click',()=>{
    const value=context();if (!value.project) return;
    draft(value.project.id).activeReview=null;
    acknowledged.checked=false;
    renderRows(value);render();
  });
  for (const [side,button] of [['before',compareBefore],['after',compareAfter]]) {
    button.addEventListener('click',()=>{
      const value=context();
      if (comparison?.projectId===value.project?.id) showSource(value,comparison[side],pendingSeek?.time??player.currentTime);
    });
  }
  player.addEventListener('loadedmetadata',finishSeek);
  for (const event of ['seeked','timeupdate','pause','resize']) player.addEventListener(event,drawRegion);
  if (typeof globalThis.ResizeObserver==='function') new ResizeObserver(drawRegion).observe(player);
  player.addEventListener('play',()=>{drawRegion();onMediaPlay();});
  return {render,load,pause,start,hasUnresolvedOperation,hasActiveOperation:hasUnresolvedOperation,
    pendingWorkflowReview(project, run) {
      if (run?.workflow_checkpoint !== 'review') return false;
      const data = cache.get(project.id);
      if (run.sequence_registration?.status !== 'registered' || !data || hasUnresolvedOperation(project.id)) return true;
      const resumed = run.narration_resumes?.length || run.export_retries?.length || run.module_completion_recoveries?.length;
      const sequence = data.sequences?.find(item => item.id === run.sequence_id);
      return Boolean(data.enabled && run.renderer_mode === 'hyperframes-film' && !resumed && !sequence?.automatic_finished);
    },
    hasRefreshableOperation:hasUnresolvedOperation,hasProjectDrafts:id=>[...(drafts.get(id)?.values()??[])].some(value=>
      value.instruction.trim()||value.findingDrafts.size||value.items.some(row=>row.problem.trim()||row.expected.trim())),
    nodes:{section,note,error,chooser,player,download,instruction,acknowledged,broad,targeted,history,requirements,rows,add,
      compareBar,compareBefore,compareAfter,highlight}};
}
