import { createCanvasCandidateControls } from './canvas-candidate-controls.mjs';
import { hasNoVisualCast } from './visual-cast.mjs';
/** Direction belongs to the adopted plan. Only a required cast has a separate task queue. */
import { studioError } from './character-studies.mjs';
import { createCanvasRevisionControls } from './canvas-revision-controls.mjs';
const active = job => job && ['active','working'].includes(job.status);
const canvasJob = job => job?.intent?.creation_method === 'canvas-author' ||
  job?.commission?.method === 'canvas-author' ||
  ['canvas_author','canvas_review','canvas_supplement','canvas_recheck'].includes(job?.phase);
const awaitingCandidates = job => job?.status==='awaiting_review' && job.phase==='canvas_candidate_selection' && job.current && job.is_head!==false;
const awaitingCanvas = job => job?.status === 'awaiting_review' && job.phase === 'canvas_review' && job.current && job.is_head !== false;
const ready = job => job?.status === 'ready' && job.current === true && job.is_head !== false &&
  (!canvasJob(job) || !!job.candidate_id && job.canvas_review?.passed === true);
const releaseAllowed = j => j?.current && j.is_head !== false && j.canvas_review?.passed && !!j.review_sha256 &&
  (awaitingCanvas(j) || j.status==='failed' && j.phase==='canvas_publication');
const needsRelease = job => active(job) && job.phase === 'publication' && !job.intent?.publish_cast;
const canAbandon = job => awaitingCandidates(job) || awaitingCanvas(job) || job?.status === 'active' && needsRelease(job) && job.current;
const status = job => job.status === 'abandoned' ? '已放弃' : !job.current ? '原方案已变更' : job.status === 'failed' ? '未完成'
  : needsRelease(job) ? '等待手动发布'
  : awaitingCandidates(job) ? '独立小稿待选择' : awaitingCanvas(job) ? '自绘完成，待审阅'
  : canvasJob(job) ? ({canvas_candidates:'独立小稿绘制与盲评中',canvas_candidate_selection:'独立小稿待选择',canvas_prepare:'核对评价规则',canvas_blind:'无标盲评中',canvas_context:'实景复核中',
      canvas_supplement:'正在生成补看图',canvas_recheck:'补帧复核中',
      canvas_evidence:'核对试画帧',canvas_publication:'发布中',ready:'已发布'})[job.phase] || '自绘试画中'
  : ({artwork:'绘制原画中', perform:'试演中', publication:'发布中', ready:'已发布'})[job.phase] || '处理中';
const label = job => (canvasJob(job) ? '自绘 ' : '试演 ') + job.id.slice(0,8) + ' · ' + status(job);
const depthLabel = {direct:'直接制作镜头', assets:'先预制美术组件', performance:'先绘制角色并试演'};
const canvasErrors = {
  canvas_candidates_final_budget_required:'最终复看预留不足：至少需 3 项任务、每任务请求上限的 3 倍、4 次渲染、26 张图片，以及 60 分钟加服务端两次评审时限。请提高预算后重新确认。',
  canvas_candidates_disabled:'双稿新建入口已关闭，已冻结任务仍可继续与重放。',
  canvas_budget_required:'本次未授权共用修订预算，无法新增改稿。',
  canvas_budget_exhausted:'剩余额度不足，最终复看和失败恢复的预留已保留。',
  canvas_budget_usage_unknown:'已有用量尚未核实，新增付费任务已暂停。',
  canvas_budget_cost_unknown:'真实费用尚未核实，金额授权已暂停。',
  canvas_budget_cost_limit_unavailable:'服务尚未提供可核验的费用硬上限，金额授权已暂停。',
  canvas_revision_range_violation:'实际改动超出授权片段，父稿已保留。',
  canvas_revision_scope_violation:'实际改动超出角色授权范围，父稿已保留。',
  canvas_revision_conditions_changed:'前后观察条件不一致，当前稿暂不能采用。',
  canvas_revision_evidence_mismatch:'观察证据与当前稿不匹配，当前稿暂不能采用。',
  canvas_revision_kind_mismatch:'实际改动与格式修复或重画的声明不符。',
  canvas_revision_no_change:'角色源码没有实际变化，保留原稿即可。',
  canvas_revision_comparison_too_large:'多个片段之间的改动跨度过大，请缩小片段范围或明确授权整份重构。',
  canvas_revision_snippet_ambiguous:'授权原文片段不唯一，请重新选择完整片段。',
  canvas_director_stale_parent:'当前角色版本已变更，请刷新后从当前稿操作。',
  canvas_model_limits_mismatch:'服务回执中的请求上限不一致，任务已暂停核对。',
  joint_plan_model_request_limits_unavailable:'服务未提供可核验的模型请求硬上限，本次未提交。',
  missing_or_ambiguous_recommendation:'实景评价没有给出唯一、完整的导演建议。请根据保留的图证手动选择。',
  recommendation_verdict_conflict:'导演建议与独立评价结论不一致，请手动核对图证。',
  direction_canvas_recording_required:'请先确认配音与时间轴，再提交自绘。',
  direction_canvas_clock_conflict:'配音与无旁白设置冲突，请核对项目时间轴。',
  direction_canvas_not_planned:'第一段的画面策划中缺少 Canvas 方案。',
  direction_canvas_unavailable:'自绘试点需要启用 Canvas 预览服务。',
  direction_canvas_budget_unavailable:'角色自绘服务未提供完整时限，本次未提交绘制。',
  direction_canvas_timeout:'角色自绘已超出本次委托的时限，任务已停止。请重新确认后再试。',
  direction_canvas_cancelled:'角色自绘已取消。',
  skill_production_profile_unavailable:'本次自绘需要的 Agent 服务暂不可用，请核对服务版本。',
  direction_canvas_changed:'自绘任务的输入已变化，请刷新导演方案。',
  direction_cast_already_assigned:'当前方案已有角色或待审阅的试画，请刷新记录。',
};

function showPlan(out, direction, node) {
  out.replaceChildren();
  if (!direction) return;
  const {guide, scenes} = direction.plan;
  const line = text => out.append(node('p', text));
  line('制作安排 · ' + depthLabel[direction.depth] + '。' + direction.reason);
  if (direction.lead) line('主角 · ' + direction.lead);
  line('画风 · ' + guide.style);
  line('连续性 · ' + guide.continuity);
  const assets = new Map(guide.assets.map(a => [a.id, a.brief]));
  for (const asset of guide.assets) line((asset.kind === 'prop' ? '道具' : '场景') + ' · ' + asset.brief);
  scenes.forEach((scene, index) => {
    const group = node('details',''), cuts = node('ol','');
    group.open = index === 0;
    group.append(node('summary', '第 ' + (index+1) + ' 段 · ' + scene.action),
      node('p', '走位 · ' + scene.blocking));
    if (scene.uses.length) group.append(node('p','使用 · ' + scene.uses.map(id=>assets.get(id)).join('、')));
    for (const shot of scene.shots) cuts.append(node('li', Math.round(shot.at*1000)/10 + '% · ' + shot.camera));
    group.append(cuts, node('p','衔接 · ' + scene.handoff));
    out.append(group);
  });
}

export function createDirectionPanel({document, getContext, request, onChange, showStudy,
  confirmAbandon = message => globalThis.confirm(message),
  makeKey = () => 'direction:' + globalThis.crypto.randomUUID()}) {
  const $ = id => document.getElementById(id);
  const panel = $('film-direction'), pick = $('production-direction'), history = $('direction-history');
  const publish = $('direction-publish'), create = $('direction-create'), refresh = $('direction-refresh');
  const trial = $('direction-canvas'), approve = $('direction-canvas-approve'), draw = $('direction-canvas-create');
  const cast = $('direction-cast'), abandon = $('direction-abandon');
  const sheets = $('canvas-sheets'), release = $('canvas-release');
  const node = (tag, text) => Object.assign(document.createElement(tag), {textContent:text});
  const option = (value, text) => Object.assign(node('option', text), {value});
  let session, timer;
  const current = s => s && s === session && s.id === getContext().project?.id &&
    s.version === getContext().project?.joint_plan?.version_id &&
    s.hash === getContext().project?.joint_plan?.direction?.sha256 &&
    s.noCast === hasNoVisualCast(getContext().project);
  const url = s => '/api/v1/projects/' + encodeURIComponent(s.id) + '/directions';
  const viewed = () => session.jobs.find(j => j.id === history.value);
  const selected = () => current(session) && session.performance && !session.automatic &&
    session.jobs.some(j => j.id === pick.value && ready(j)) ? pick.value : '';
  const invalid = () => !hasNoVisualCast(getContext().project) && getContext().project?.joint_plan?.direction?.depth === 'performance' && !selected();
  const currentCast = s => current(s) && !hasNoVisualCast(getContext().project) && s.performance;
  const revisionControls = createCanvasRevisionControls({document,getSession:() => session,
    getJob:viewed,current:currentCast,url,request,node,error,onChange,makeKey,
    errorLabel:code => canvasErrors[code] || studioError(code),
    update:async job => {
      if (job) { sync([job,...session.jobs.filter(j => j.id !== job.id)],job.id); onChange(); }
      else await submit();
    }});
  const candidateControls = createCanvasCandidateControls({document,getSession:() => session, getJob:viewed,current:currentCast,url,request,node,error,makeKey,onChange,
    update:async job => { if(job) { sync([job,...session.jobs.filter(j => j.id !== job.id)],job.id); onChange(); } }});
  function error(text) {
    $('direction-error').hidden = !text;
    $('direction-error').textContent = text;
  }
  function showCanvasSheets(s, job) {
    const images = job?.canvas_images, review = job?.canvas_review;
    // A sheet or frame list can arrive before its review is complete.
    const stamp = images || review ? JSON.stringify([s.id, job.id, job.review_sha256, images, review]) : '';
    if (stamp === sheets.viewKey) return;
    sheets.viewKey = stamp;
    sheets.replaceChildren();
    sheets.hidden = true;
    const stages = [['blind','无标神态盲评'], ['context','实际镜头复核'], ['supplement','补帧复核']];
    for (const [stage,title] of stages) {
      const result = review?.[stage];
      const frames = stage === 'supplement' && review?.supplement_frames;
      const failure = stage === 'supplement' && review?.supplement_error;
      if (!images?.[stage] && !result && !frames?.length && !failure) continue;
      sheets.hidden = false;
      sheets.append(node('h4', title));
      if (frames?.length) sheets.append(node('p', '补看帧号 · ' + frames.join('、')));
      if (images?.[stage]) {
        const image = node('img','');
        image.alt = title;
        image.src = url(s) + '/' + encodeURIComponent(job.id) + '/canvas/' + stage + '.png';
        const link = node('a','');
        link.href = image.src;
        link.target = '_blank';
        link.rel = 'noopener';
        link.append(image);
        sheets.append(link);
      }
      if (result?.summary) sheets.append(node('p', result.summary));
      for (const item of result?.issues || []) sheets.append(node('p', item));
      if (failure) sheets.append(node('p', '补看未完成（错误码 ' + failure + '）'));
    }
  }
  function controls() {
    const s = session;
    const pending = s.jobs.find(j => active(j) && j.current || awaitingCanvas(j) || awaitingCandidates(j)), job = viewed();
    const pendingRead = s.loading || s.sending;
    const blocked = !!(pendingRead || s.locked);
    release.hidden = !releaseAllowed(job) || s.automatic;
    release.disabled = blocked;
    release.textContent = job?.status==='failed' ? '核对并重试原发布任务' : '确认定型并发布到视频仓库';
    showCanvasSheets(s, job);
    revisionControls.render();
    candidateControls.render();
    $('direction-create-fields').hidden = s.automatic || !!pending;
    const available = s.jobs.some(ready);
    const project = getContext().project;
    const choices = project?.scenes?.[0]?.joint_plan?.rendering_choices?.options;
    trial.hidden = panel.hidden || $('direction-performance').hidden || project?.workflow_mode !== 'manual' ||
      !s.performance || !project.joint_plan.direction.plan.scenes[0]?.actor || !!pending || available ||
      choices?.filter(item => item.engine === 'canvas').length !== 1;
    approve.disabled = trial.hidden || blocked || !s.loaded;
    if (trial.hidden) approve.checked = false;
    draw.disabled = approve.disabled || !approve.checked || !!candidateControls.validationError();
    create.disabled = publish.disabled = blocked || s.automatic || !s.loaded || !!pending || !!approve.checked;
    refresh.disabled = abandon.disabled = cast.disabled = !!pendingRead;
    history.disabled = !!s.sending;
    pick.disabled = blocked || !available;
    $('production-direction-choice').hidden = panel.hidden || s.automatic || !s.performance || !available;
    cast.hidden = canvasJob(job) || !job?.perform_id || !job.current || job.status === 'abandoned';
    cast.textContent = needsRelease(job) ? '查看试演并确认发布' : '查看试演';
    abandon.hidden = s.automatic || !canAbandon(job);
    abandon.textContent = awaitingCandidates(job) ? '放弃本次独立小稿' : awaitingCanvas(job) ? '放弃本次自绘' : '放弃待发布试演';
    $('direction-status').textContent = s.sending === 'abandon' ? '正在放弃本次任务…'
      : typeof s.sending === 'string' && s.sending.startsWith('director:') ? '正在核对父稿、实景证据和修订授权…'
      : s.sending === 'release' ? '正在核对审阅结果并提交定型…'
      : s.sending === 'canvas' ? '正在提交一次自绘试画…'
      : s.sending ? '正在提交原画与试演任务…'
      : s.loading && !s.loaded ? '正在读取试演记录…'
      : awaitingCandidates(job) ? '独立小稿已保留，请比较盲读和画风适配，明确选择晋级者或放弃本次委托。'
      : awaitingCanvas(job) ? (releaseAllowed(job) ? (job.canvas_review.supplement ? '补帧' : '实景') + '复核通过，待你确认定型。'
        : '自绘完成，待审阅。当前版本不能发布。' + (job.canvas_review?.issues || []).join(' '))
      : canvasJob(job) && job.status === 'abandoned' ? '已放弃本次自绘，试画记录已保留。'
      : needsRelease(job) ? '请确认试演效果并发布到视频仓库。' + (s.automatic ? '发布后自动继续制作。' : '')
      : job?.status === 'abandoned' ? '已放弃本次试演，原画和试演记录已保留。'
      : job ? label(job) + (job.error ? ' · ' + (canvasErrors[job.error] || studioError(job.error) || job.error) : '')
      : s.automatic ? '等待自动流程生成角色。' : '发布通过评价的试演角色后，即可试制第一段。';
    $('direction-summary').textContent = depthLabel[s.depth] + (pending ? ' · ' + status(pending)
      : available ? ' · 可用角色 ' + s.jobs.filter(ready).length + ' 款' : '');
  }
  function sync(jobs, focus) {
    session.jobs = jobs;
    session.loaded = true;
    const available = jobs.filter(ready);
    const target = focus || history.value;
    $('direction-history-label').hidden = !jobs.length;
    history.replaceChildren(...jobs.map(j => option(j.id,label(j))));
    history.value = jobs.some(j=>j.id===target) ? target : jobs.find(j=>j.current)?.id ?? jobs[0]?.id ?? '';
    pick.replaceChildren(...available.map(j=>option(j.id,label(j))));
    // Retain an explicit choice only while it still belongs to this adopted plan.
    if (session.choice && !available.some(j=>j.id===session.choice)) {
      pick.append(option(session.choice,'所选试演已失效，请重新选择'));
      error('所选试演已失效，请重新选择已发布的角色。');
    }
    pick.value = session.choice || available[0]?.id || '';
  }
  async function submit(action = 'read') {
    const s = session;
    const post = action !== 'read', dropping = action === 'abandon', publishing = action === 'release';
    if (!current(s) || panel.hidden || $('direction-performance').hidden || !s.performance || s.sending || s.loading
        || (post && (s.automatic || !panel.open)) || (action === 'create' && create.disabled)) return;
    const target = viewed();
    if (publishing && (release.disabled || !releaseAllowed(target) ||
        !confirmAbandon('确认将这版角色发布到项目视频仓库，供正式镜头使用？'))) return;
    if (action === 'canvas' && (draw.disabled || !approve.checked || trial.hidden ||
        getContext().project.workflow_mode !== 'manual')) return;
    if (dropping && (!canAbandon(target) || !confirmAbandon(awaitingCanvas(target)
      ? '放弃本次自绘并允许重新委托？试画记录会保留。'
      : '放弃试演 ' + target.id.slice(0,8) + ' 并允许重新绘制？原画和试演记录会保留。'))) return;
    clearTimeout(timer);
    error('');
    try {
      if (post) {
        const path = dropping || publishing ? url(s) + '/' + encodeURIComponent(target.id) +
          (publishing ? '/canvas/publish' : '/abandon') : url(s);
        const body = publishing ? {approve:true,character_sha256:target.character_sha256,
          review_sha256:target.review_sha256} : dropping ? {} : {expected_revision:getContext().project.revision,
          ...(action === 'canvas' ? {creation_method:'canvas-author', approve_canvas:true, approve_review:true,
            approve_supplement:true, publish_cast:false,...revisionControls.creationOptions(),...candidateControls.creationOptions()}
            : {publish_cast:publish.checked === true})};
        const signature = JSON.stringify([path, body]);
        if (s.retry?.signature!==signature) s.retry = {signature, key:makeKey()};
        s.sending = action;
        controls();
        const job = await request(path, {method:'POST', body, idempotencyKey:s.retry.key});
        if (!current(s)) return;
        if (!job?.id || (dropping && (job.id !== target.id || job.status !== 'abandoned'))) throw Error('unconfirmed');
        s.retry = null;
        publish.checked = approve.checked = false;
        sync([job,...s.jobs.filter(j=>j.id!==job.id)], job.id);
      } else {
        s.loading = true;
        controls();
        const {items} = await request(url(s));
        if (current(s)) sync(items);
      }
    } catch (err) {
      if (current(s)) {
        if (post && err.status < 500) s.retry = null;
        error(post ? (err.status < 500 ? canvasErrors[err.code] || err.message : '提交结果待确认，请先刷新试演记录。')
          : '暂时无法读取试演记录，请刷新重试。');
      }
    } finally {
      if (current(s)) {
        s.loading = s.sending = false;
        onChange();
        if (panel.open && !panel.hidden && (s.jobs.some(active) || s.automatic && !s.jobs.length)) {
          timer = setTimeout(() => submit(), 5000);
        }
      }
    }
  }
  function render(locked) {
    const {project, enabled, workflowView, workflowPlanning, unsaved} = getContext();
    const direction = project?.joint_plan?.direction;
    const noCast = hasNoVisualCast(project);
    const performance = !noCast && direction?.depth === 'performance';
    if (!current(session)) {
      clearTimeout(timer);
      session = {id:project?.id, version:project?.joint_plan?.version_id, hash:direction?.sha256,
        depth:direction?.depth, jobs:[], performance, noCast};
      revisionControls.reset();
      candidateControls.reset();
      panel.open = false;
      pick.value = history.value = '';
      publish.checked = approve.checked = false;
      history.replaceChildren(); pick.replaceChildren();
      $('direction-history-label').hidden = true;
      $('direction-summary').textContent = direction ? depthLabel[direction.depth] : '';
      error('');
      showPlan($('direction-detail'), direction, node);
    }
    session.locked = locked || unsaved;
    session.automatic = project?.workflow_mode === 'automatic';
    const planning = workflowView === 'plan' && workflowPlanning === 'visuals';
    panel.hidden = !direction || !enabled || !project?.joint_plan?.version_id || !project.scenes?.length ||
      project.workflow_needs_plan === true || !(planning || ['audio','assets','shots'].includes(workflowView));
    if (panel.hidden) { clearTimeout(timer); panel.open = false; }
    $('direction-performance').hidden = !performance || planning;
    $('production-team-choice').hidden = !!direction && (performance || session.automatic);
    $('character-independent').hidden = !!direction || noCast;
    if (direction) {
      $('production-character-choice').hidden = true;
      $('production-character').disabled = true;
      $('production-team-budget').disabled = performance;
      if (performance) $('production-team-budget').value = '0';
      if (!$('character-history').value) $('character-studies-summary').textContent = '查看项目角色和试演记录';
    }
    controls();
    if (!panel.hidden && !planning && performance && !session.requested) {
      session.requested = true;
      submit();
    }
  }
  panel.addEventListener('toggle', () => panel.open ? submit() : clearTimeout(timer));
  refresh.addEventListener('click', () => submit());
  create.addEventListener('click', () => submit('create'));
  approve.addEventListener('change', () => {
    if (approve.checked) publish.checked = false;
    controls();
  });
  draw.addEventListener('click', () => submit('canvas'));
  release.addEventListener('click', () => submit('release'));
  abandon.addEventListener('click', () => submit('abandon'));
  history.addEventListener('change', controls);
  pick.addEventListener('change', () => { session.choice = pick.value; error(''); onChange(); });
  cast.addEventListener('click', () => {
    const job = viewed();
    if (!cast.hidden && job?.current && job.perform_id) return showStudy(job.perform_id);
  });
  return {render, selected, invalid};
}
