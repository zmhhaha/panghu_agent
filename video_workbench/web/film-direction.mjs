/** Direction belongs to the adopted plan. Only a required cast has a separate task queue. */
import { studioError } from './character-studies.mjs';
const active = job => job && ['active','working'].includes(job.status);
const ready = job => job?.status === 'ready' && job.current === true;
const needsRelease = job => active(job) && job.phase === 'publication' && !job.intent?.publish_cast;
const canAbandon = job => job?.status === 'active' && needsRelease(job) && job.current;
const status = job => job.status === 'abandoned' ? '已放弃' : !job.current ? '原方案已变更' : job.status === 'failed' ? '未完成'
  : needsRelease(job) ? '等待手动发布'
  : ({artwork:'绘制原画中', perform:'试演中', publication:'发布中', ready:'已发布'})[job.phase] || '处理中';
const label = job => '试演 ' + job.id.slice(0,8) + ' · ' + status(job);
const depthLabel = {direct:'直接制作镜头', assets:'先预制美术组件', performance:'先绘制角色并试演'};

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
  const cast = $('direction-cast'), abandon = $('direction-abandon');
  const node = (tag, text) => Object.assign(document.createElement(tag), {textContent:text});
  const option = (value, text) => Object.assign(node('option', text), {value});
  let session, timer;
  const current = s => s && s === session && s.id === getContext().project?.id &&
    s.version === getContext().project?.joint_plan?.version_id &&
    s.hash === getContext().project?.joint_plan?.direction?.sha256;
  const url = s => '/api/v1/projects/' + encodeURIComponent(s.id) + '/directions';
  const viewed = () => session.jobs.find(j => j.id === history.value);
  const selected = () => current(session) && session.performance && !session.automatic &&
    session.jobs.some(j => j.id === pick.value && ready(j)) ? pick.value : '';
  const invalid = () => getContext().project?.joint_plan?.direction?.depth === 'performance' && !selected();
  function error(text) {
    $('direction-error').hidden = !text;
    $('direction-error').textContent = text;
  }
  function controls() {
    const s = session;
    const pending = s.jobs.find(j => active(j) && j.current), job = viewed();
    const pendingRead = s.loading || s.sending;
    const blocked = !!(pendingRead || s.locked);
    $('direction-create-fields').hidden = s.automatic || !!pending;
    create.disabled = publish.disabled = blocked || s.automatic || !s.loaded || !!pending;
    refresh.disabled = abandon.disabled = cast.disabled = !!pendingRead;
    history.disabled = !!s.sending;
    const available = s.jobs.some(ready);
    pick.disabled = blocked || !available;
    $('production-direction-choice').hidden = panel.hidden || s.automatic || !s.performance || !available;
    cast.hidden = !job?.perform_id || !job.current || job.status === 'abandoned';
    cast.textContent = needsRelease(job) ? '查看试演并确认发布' : '查看试演';
    abandon.hidden = s.automatic || !canAbandon(job);
    $('direction-status').textContent = s.sending === 'abandon' ? '正在放弃待发布试演…'
      : s.sending ? '正在提交原画与试演任务…'
      : s.loading && !s.loaded ? '正在读取试演记录…'
      : needsRelease(job) ? '请确认试演效果并发布到视频仓库。' + (s.automatic ? '发布后自动继续制作。' : '')
      : job?.status === 'abandoned' ? '已放弃本次试演，原画和试演记录已保留。'
      : job ? label(job) + (job.error ? ' · ' + (studioError(job.error) || job.error) : '')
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
    const post = action !== 'read', dropping = action === 'abandon';
    if (!current(s) || panel.hidden || $('direction-performance').hidden || !s.performance || s.sending || s.loading
        || (post && (s.automatic || !panel.open)) || (action === 'create' && create.disabled)) return;
    const target = viewed();
    if (dropping && (!canAbandon(target) || !confirmAbandon('放弃试演 ' + target.id.slice(0,8)
      + ' 并允许重新绘制？原画和试演记录会保留。'))) return;
    clearTimeout(timer);
    error('');
    try {
      if (post) {
        const path = dropping ? url(s) + '/' + encodeURIComponent(target.id) + '/abandon' : url(s);
        const body = dropping ? {} : {expected_revision:getContext().project.revision,publish_cast:publish.checked === true};
        const signature = JSON.stringify([path, body]);
        if (s.retry?.signature!==signature) s.retry = {signature, key:makeKey()};
        s.sending = action;
        controls();
        const job = await request(path, {method:'POST', body, idempotencyKey:s.retry.key});
        if (!current(s)) return;
        if (!job?.id || (dropping && (job.id !== target.id || job.status !== 'abandoned'))) throw Error('unconfirmed');
        s.retry = null;
        publish.checked = false;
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
        error(post ? (err.status < 500 ? err.message : '提交结果待确认，请先刷新试演记录。')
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
    const performance = direction?.depth === 'performance';
    if (!current(session)) {
      clearTimeout(timer);
      session = {id:project?.id, version:project?.joint_plan?.version_id, hash:direction?.sha256,
        depth:direction?.depth, jobs:[], performance};
      panel.open = false;
      pick.value = history.value = '';
      publish.checked = false;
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
    $('character-independent').hidden = !!direction;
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
  abandon.addEventListener('click', () => submit('abandon'));
  history.addEventListener('change', controls);
  pick.addEventListener('change', () => { session.choice = pick.value; error(''); onChange(); });
  cast.addEventListener('click', () => {
    const job = viewed();
    if (!cast.hidden && job?.current && job.perform_id) return showStudy(job.perform_id);
  });
  return {render, selected, invalid};
}
