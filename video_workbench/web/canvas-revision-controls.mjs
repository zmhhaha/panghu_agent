/** Explicit shared authorization and evidence-bound private character revisions. */
const defaults = {
  total:{tasks:10,requests:160,renders:16,images:144,minutes:240},
  final:{tasks:2,requests:32,renders:4,images:24,minutes:20},
  recovery:{tasks:1,requests:16,renders:4,images:24,minutes:60},
};
const quotaKeys = ['tasks','requests','renders','images','minutes'];
const invalid = message => { throw Object.assign(new Error(message), {status:422}); };
const checkedNumber = (input, fallback, integer = true) => {
  const value = input.value === '' ? fallback : Number(input.value);
  if (!Number.isFinite(value) || value < 0 || integer && !Number.isInteger(value)) invalid('请填写有效的非负额度。');
  return value;
};
const minutes = seconds => Math.round((seconds || 0) / 6) / 10;
const emptyReview = '44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a';

export function createCanvasRevisionControls({document, getSession, getJob, current, url,
  request, node, error, update, onChange, makeKey, errorLabel}) {
  const $ = id => document.getElementById(id);
  const enable = $('canvas-budget-enable'), fields = $('canvas-budget-fields');
  const policy = $('canvas-director-policy'), whole = $('canvas-director-whole');
  const actions = $('canvas-director-actions'), source = $('canvas-revision-source');
  const scope = $('canvas-revision-scope'), kind = $('canvas-revision-kind');
  const motivation = $('canvas-revision-motivation'), rollback = $('canvas-rollback-target');
  const buttons = Object.fromEntries(['keep','return','derive','rollback'].map(a => [a,$('canvas-director-'+a)]));
  let selection = null, reading = false, viewedKey = '';

  function creationOptions() {
    if (!enable.checked) return {};
    const quota = group => Object.fromEntries(quotaKeys.map(key => [key === 'minutes' ? 'seconds' : key,
      checkedNumber($(`canvas-budget-${group}-${key}`), defaults[group][key], key !== 'minutes') * (key === 'minutes' ? 60 : 1)]));
    const grant = {limits:quota('total'), final_review:quota('final'), recovery:quota('recovery'),
      max_requests_per_task:checkedNumber($('canvas-budget-request-limit'),16),
      max_output_tokens_per_request:checkedNumber($('canvas-budget-output-limit'),8192)};
    if (!grant.max_requests_per_task || !grant.max_output_tokens_per_request) invalid('每项任务至少需要一次模型请求和一个输出 token。');
    for (const key of ['tasks','requests','renders','images','seconds']) {
      if (grant.final_review[key] + grant.recovery[key] > grant.limits[key]) invalid('最终复看与恢复的预留之和不能超过共用总额。');
    }
    if ($('canvas-budget-cost').value !== '') grant.cost_usd = checkedNumber($('canvas-budget-cost'),0,false);
    const value = policy.value || 'manual';
    if (['return','derive','evidence'].includes(value) && !whole.checked) invalid('自动修改前，请明确同意最多一次整份角色修改，或选择手动决定。');
    return {canvas_budget:grant, director_policy:value,
      ...(['return','derive','evidence'].includes(value) ? {director_scope:['whole']} : {})};
  }

  function ancestors(s, job) {
    const result = [], seen = new Set();
    let parent = job?.parent_direction_id;
    while (parent && !seen.has(parent)) {
      seen.add(parent);
      const item = s.jobs.find(j => j.id === parent);
      if (!item) break;
      if (item.canvas_review?.context && !item.human_rejection) result.push(item);
      parent = item.parent_direction_id;
    }
    return result;
  }

  function budget(job) {
    const out = $('canvas-budget-status'), account = job?.canvas_budget;
    out.replaceChildren();
    out.hidden = !account;
    if (!account) return;
    const calls = account.calls || [];
    const verified = calls.filter(c => c.state === 'settled').reduce((n,c) => n + (c.actual?.requests || 0),0);
    const held = calls.filter(c => c.state !== 'settled').reduce((n,c) => n + (c.reserved?.requests || 0),0);
    const grant = account.authorization, used = account.used || {}, remaining = account.remaining || {};
    out.append(node('p', `已核实模型请求 ${verified} 次；待核实占用 ${held} 次；账面剩余 ${remaining.requests ?? '未知'} 次，最终复看与恢复的预留另列。`));
    out.append(node('p', `任务 ${used.tasks ?? 0}/${grant.limits.tasks}，渲染 ${used.renders ?? 0}/${grant.limits.renders}，图片 ${used.images ?? 0}/${grant.limits.images}，已记录或预留 ${minutes(used.seconds)}/${minutes(grant.limits.seconds)} 分钟。`));
    out.append(node('p', `最终复看预留 ${grant.final_review.tasks} 项任务、${grant.final_review.requests} 次请求；失败恢复预留 ${grant.recovery.tasks} 项任务、${grant.recovery.requests} 次请求。`));
    out.append(node('p', account.cost_status === 'known' ? `服务报告费用 $${account.actual_cost_usd}。` : '费用未知；次数与费用分别记录。'));
    if (!account.usage_complete) out.append(node('p','尚有用量待核实，新增付费任务暂停；已完成的版本和观察记录保留。'));
  }

  function comparison(s, job) {
    const out = $('canvas-version-comparison');
    const parent = s.jobs.find(j => j.id === job?.parent_direction_id);
    const stamp = JSON.stringify([job?.id,job?.canvas_revision_diff,parent?.id,parent?.canvas_images,job?.canvas_images]);
    if (out.viewKey === stamp) return;
    out.viewKey = stamp;
    out.replaceChildren();
    out.hidden = !parent;
    if (!parent) return;
    out.append(node('h4','父稿与当前稿的同条件对照'));
    out.append(node('p','实景图上方保留原顺序的同脸神态，下方为相同帧号。各稿的盲评单独乱序，只在各自记录中查看。'));
    const diff = job.canvas_revision_diff;
    out.append(node('p',diff ? `${diff.actor === 'director' ? '导演稿' : '作者交稿'} · ${diff.kind === 'format' ? '保存格式修复' : '重画'} · 实际修改 ${diff.changes.length} 个文件。${diff.motivation}` : '新稿仍在制作或核对中。父稿的观察证据保留。'));
    if (job.canvas_images?.comparison && job.canvas_comparison?.parent_direction_id === parent.id) {
      const image = node('img',''), link = node('a','');
      image.alt = '送交独立实景评价的父稿（左）与当前稿（右）同条件对照';
      image.src = url(s) + '/' + encodeURIComponent(job.id) + '/canvas/comparison.png';
      image.style = 'max-width:100%;height:auto';
      link.href = image.src;
      link.target = '_blank';
      link.rel = 'noopener';
      link.append(image);
      out.append(node('p','同条件父子对照图，左侧父稿、右侧当前稿。点击查看原尺寸。'),link);
      return;
    }
    const group = node('div','');
    group.className = 'canvas-revision-pair';
    for (const [item,title] of [[parent,'父稿'],[job,'当前稿']]) {
      const figure = node('figure','');
      figure.append(node('figcaption',`${title} · ${item.id.slice(0,8)}`));
      for (const stage of ['context']) {
        if (!item.canvas_images?.[stage]) continue;
        const image = node('img','');
        image.alt = title + (stage === 'blind' ? '神态试画' : '实景');
        image.src = url(s) + '/' + encodeURIComponent(item.id) + '/canvas/' + stage + '.png';
        image.style = 'max-width:100%;height:auto';
        const link = node('a','');
        link.href = image.src;
        link.target = '_blank';
        link.rel = 'noopener';
        link.append(image);
        figure.append(link);
      }
      group.append(figure);
    }
    out.append(group);
  }

  function render() {
    const s = getSession(), job = getJob();
    const key = job?.id + ':' + job?.character_sha256;
    if (key !== viewedKey) { viewedKey = key; motivation.value = ''; }
    const busy = !!(s.loading || s.sending || s.locked || s.automatic);
    enable.disabled = busy;
    fields.hidden = !enable.checked;
    policy.disabled = busy || !enable.checked;
    whole.disabled = busy || !enable.checked;
    $('canvas-director-whole-label').hidden = !enable.checked || !['return','derive','evidence'].includes(policy.value);
    budget(job);
    comparison(s,job);
    const eligible = job?.current && job.is_head !== false &&
      (job.status === 'awaiting_review' && job.phase === 'canvas_review' || job.status === 'failed' && job.parent_direction_id);
    actions.hidden = !eligible || s.automatic;
    if (selection && (selection.id !== job?.id || selection.sha !== job?.character_sha256)) selection = null;
    if (!selection) {
      $('canvas-source-editor').hidden = true;
      source.value = '';
      $('canvas-parent-source').value = '';
    }
    $('canvas-source-load').disabled = busy || reading || !job?.canvas_review?.context;
    scope.disabled = kind.disabled = motivation.disabled = busy;
    const complete = !!job?.canvas_budget?.usage_complete;
    const reviewed = !!job?.canvas_review?.context;
    const canRevise = reviewed && complete && (job.canvas_review.decision === 'revise' || job.canvas_review.passed === true);
    const hasScope = (scope.value || 'expression') === 'whole' || !!selection?.snippets.length;
    const reason = !!motivation.value?.trim();
    buttons.keep.disabled = busy || !reason || !job?.canvas_review?.passed || job?.canvas_review?.decision !== 'keep';
    buttons.return.disabled = buttons.derive.disabled = busy || !reason || !canRevise || !hasScope;
    $('canvas-source-select').disabled = $('canvas-source-clear').disabled = busy || !selection;
    $('canvas-source-snippets').textContent = selection?.snippets.length
      ? '已授权片段：\n' + selection.snippets.map((text,i) => `${i+1}. ${text}`).join('\n\n') : '尚未授权修改片段。';
    const previous = rollback.value, candidates = ancestors(s,job);
    rollback.replaceChildren(...candidates.map(item => Object.assign(node('option',
      `${item.id.slice(0,8)} · ${item.canvas_review.passed ? '已有通过的实景评价' : '保留观察，仍待修订'}`), {value:item.id})));
    rollback.value = candidates.some(item => item.id === previous) ? previous
      : candidates.find(item => item.id === job?.last_valid_direction_id)?.id || candidates[0]?.id || '';
    $('canvas-rollback-label').hidden = buttons.rollback.hidden = !candidates.length;
    buttons.rollback.disabled = busy || !reason || !rollback.value;
    const stopped = job?.director_error || job?.error;
    const recommendation = job?.canvas_review?.director_recommendation;
    const waiting = job?.canvas_review?.director_wait_reason || job?.director_wait_reason;
    const advice = recommendation ? `导演建议：${({keep:'保留',return:'退回作者',derive:'导演派生'})[recommendation.action] || '等待人工'}。${recommendation.reason || ''} ` : '';
    $('canvas-director-note').textContent = advice + (stopped ? '停止原因：' + (errorLabel(stopped) || stopped)
      : waiting ? '等待人工：' + (errorLabel(waiting) || waiting)
      : !job?.canvas_budget ? '本次未授权修订预算。可以保留、查看证据；新增改稿需要共用预算授权。'
      : !complete ? '用量待核实，新增改稿暂停。仍可查看版本和恢复有证据的父稿。'
      : '先选择允许修改的原文片段和动机。改稿会保留父版，按相同条件复看，并重新独立评价；发布仍需另行确认。');
  }

  async function readSource() {
    const s = getSession(), job = getJob();
    if (!current(s) || !job || $('canvas-source-load').disabled) return;
    const id = job.id, sha = job.character_sha256;
    reading = true;
    error('');
    render();
    try {
      const value = await request(url(s) + '/' + encodeURIComponent(id) + '/canvas/source');
      if (!current(s) || getJob()?.id !== id || getJob()?.character_sha256 !== sha) return;
      if (value.character_sha256 !== sha || typeof value.source !== 'string') invalid('源码与当前角色不一致，请刷新记录。');
      // Textareas normalize line endings; map their selection back to exact parent bytes.
      const positions = [], raw = value.source;
      for (let index = 0; index < raw.length; index++) {
        positions.push(index);
        if (raw[index] === '\r' && raw[index+1] === '\n') index++;
      }
      positions.push(raw.length);
      selection = {id,sha,source:raw,snippets:[],positions};
      source.value = raw.replace(/\r\n?/g,'\n');
      $('canvas-source-editor').hidden = false;
      const parent = s.jobs.find(item => item.id === job.parent_direction_id);
      $('canvas-parent-source-label').hidden = !parent;
      if (parent) {
        const old = await request(url(s) + '/' + encodeURIComponent(parent.id) + '/canvas/source');
        if (current(s) && getJob()?.id === id && old.character_sha256 === parent.character_sha256) $('canvas-parent-source').value = old.source;
      }
    } catch (err) { if (current(s)) error(errorLabel(err.code) || err.message || '暂时无法读取源码。'); }
    finally { if (current(s)) { reading = false; render(); } }
  }

  function selectSource() {
    if (!selection || $('canvas-source-select').disabled) return;
    const text = selection.source.slice(selection.positions[source.selectionStart],selection.positions[source.selectionEnd]);
    if (!text || selection.source.split(text).length !== 2) return error('请选择在当前源码中唯一出现的完整片段。');
    if (text === selection.source && (scope.value || 'expression') !== 'whole') return error('整份源码修改请选择“整份角色重构”；局部修改请只选择相关片段。');
    const start = selection.source.indexOf(text), end = start + text.length;
    if (selection.snippets.some(old => {
      const a = selection.source.indexOf(old); return start < a + old.length && a < end;
    })) return error('所选片段与已有授权重叠，请先清空片段再重新选择。');
    if (selection.snippets.length >= 20) return error('每次最多授权 20 个修改片段。');
    selection.snippets.push(text);
    error('');
    render();
  }

  async function decide(action) {
    const s = getSession(), job = getJob();
    if (!current(s) || actions.hidden || buttons[action].disabled || !job) return;
    const body = {action,character_sha256:job.character_sha256 || job.parent_character_sha256,
      review_sha256:job.review_sha256 || emptyReview,
      motivation:motivation.value.trim(),scope:[scope.value || 'expression'],kind:kind.value || 'redraw'};
    if (['return','derive'].includes(action) && body.scope[0] !== 'whole') body.source_snippets = [...selection.snippets];
    if (action === 'rollback') body.target_direction_id = rollback.value;
    const path = url(s) + '/' + encodeURIComponent(job.id) + '/canvas/decision';
    const signature = JSON.stringify([path,body]);
    if (s.directorRetry?.signature !== signature) s.directorRetry = {signature,key:makeKey()};
    s.sending = 'director:' + action;
    let succeeded = false;
    error('');
    onChange();
    render();
    try {
      const result = await request(path,{method:'POST',body,idempotencyKey:s.directorRetry.key});
      if (!current(s)) return;
      if (!result?.id) throw Error('处理结果待确认，请刷新记录。');
      s.directorRetry = null;
      succeeded = true;
      selection = null;
      motivation.value = '';
      await update(result);
    } catch (err) {
      if (current(s)) {
        if (err.status < 500) s.directorRetry = null;
        error(errorLabel(err.code) || err.message || '处理结果待确认，请刷新记录。');
      }
    } finally {
      if (current(s)) { s.sending = false; onChange(); render(); if (succeeded) await update(); }
    }
  }

  enable.addEventListener('change',render);
  policy.addEventListener('change',render);
  whole.addEventListener('change',render);
  scope.addEventListener('change',render);
  motivation.addEventListener('input',render);
  $('canvas-source-load').addEventListener('click',readSource);
  $('canvas-source-select').addEventListener('click',selectSource);
  $('canvas-source-clear').addEventListener('click',() => { if (selection) selection.snippets = []; render(); });
  for (const [action,button] of Object.entries(buttons)) button.addEventListener('click',() => decide(action));
  function reset() {
    selection = null;
    reading = false;
    viewedKey = '';
    enable.checked = whole.checked = false;
    policy.value = 'manual';
    scope.value = 'expression';
    kind.value = 'redraw';
    motivation.value = '';
  }
  return {render,creationOptions,reset};
}
