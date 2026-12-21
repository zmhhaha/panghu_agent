/** Asset publication can unblock an authorized automatic production. */
import { appendAesthetics } from './refinements.mjs';
import { hasNoVisualCast } from './visual-cast.mjs';

export function studioError(code) {
  if (code?.startsWith('evaluation_skill_') || code?.startsWith('art_studio_skill')) {
    return '缺少可用的原画、表演或视觉美学评价技能。请检查十一项技能目录及版本。';
  }
  if (['art_studio_unavailable','art_studio_pi_required','animation_profile_unavailable',
    'animation_model_capability_unavailable','animation_preflight_unavailable'].includes(code)) {
    return '美术创作服务尚未就绪，请检查 Pi 角色和看图能力。';
  }
  if (['art_studio_submission_pending','art_studio_result_pending','character_author_interrupted',
    'service_unavailable'].includes(code)) return '上次调用结果待核实，请先核对原作业，避免重复计费。';
  if (code === 'character_review_evidence_missing' || code?.startsWith('animation_frame_')) {
    return '无法核实模型收到的图片，已停止本次评价。';
  }
  return '';
}
const pathFor = id => '/api/v1/projects/' + encodeURIComponent(id) + '/character-studies';
const labels = {queued:'排队中', running:'生成中', completed:'已完成', failed:'未完成'};
const modeLabel = study => study?.mode === 'artwork' ? '像素原画'
  : study?.story_action ? '剧情试演' : study?.mode === 'perform' ? '选款试演' : '直接试演';
const artwork = (study, candidate) => study.mode === 'artwork' || candidate.kind === 'artwork';
const active = study => ['queued', 'running'].includes(study.status);
const partial = study => study?.status === 'completed' && Boolean(study.error);
const statusLabel = study => [
  study.selected_candidate_id ? '已发布' : study.pending_candidate_id ? '发布待确认' : '',
  partial(study) ? '部分完成' : '',
].filter(Boolean).join(' · ') || (study.status === 'running' && study.mode === 'artwork'
  ? '绘制与评价中' : labels[study.status] || '未知');
const approved = candidate => candidate.geometry?.passed === true && candidate.review?.passed === true;
const playable = (prefix, path) => typeof path === 'string' && path.startsWith(prefix + '/')
  && path.slice(prefix.length + 1).split('/').every(part => /^[\w-]+(?:\.[\w-]+)?$/.test(part));

// GETs are lazy. Poll only the open project, and never repeat a mutation on a timer.
export function createCharacterStudiesPanel({document, getContext, request, onChange, onMediaPlay,
  confirmPublish = message => globalThis.confirm(message),
  makeKey = () => 'character-study:' + globalThis.crypto.randomUUID()}) {
  const $ = id => document.getElementById(id);
  const panel = $('character-studies'), brief = $('character-brief'), create = $('character-create');
  const selection = $('production-character'), history = $('character-history'), draw = $('character-draw');
  const node = (tag, content, css) => {
    const element = document.createElement(tag);
    if (content) element.textContent = content;
    if (css) element.className = css;
    return element;
  };
  const option = (label, value) => Object.assign(node('option', label), {value});
  let session, timer, videos = [], updates = [];
  const current = item => !!item && session === item && getContext().project?.id === item.id
    && !hasNoVisualCast(getContext().project);
  const open = () => !hasNoVisualCast(getContext().project) && !panel.hidden && panel.open;
  function publicationHint() {
    const project = getContext().project;
    if (!project?.joint_plan?.direction) return '发布后可在制作区选用，不会启动视频制作。';
    if (project.workflow_mode === 'automatic') return '若这是当前方案等待发布的角色，发布后将自动继续制作。';
    return '当前方案的试演角色发布后，可在制作区确认首段试制。';
  }
  const pause = except => videos.forEach(video => { if (video !== except) video.pause(); });
  const error = message => {
    $('character-error').textContent = message;
    $('character-error').hidden = !message;
  };
  function setControls() {
    const inProgress = session.items.find(active);
    const blocked = !!(!current(session) || session.pending || inProgress || session.loading || session.locked || !session.loaded);
    draw.disabled = create.disabled = blocked || !brief.value.trim();
    $('character-refresh').disabled = session.loading || !!session.pending;
    history.disabled = !!session.pending;
    for (const update of updates) update(blocked);
    const study = session.items.find(item => item.id === history.value);
    const reserved = study?.candidates?.find(candidate => candidate.id === study.pending_candidate_id);
    const warning = [
      partial(study) ? '本次' + modeLabel(study) + '部分完成，已保留 ' + study.candidates.length + ' 款候选。' : '',
      reserved ? '「' + reserved.label + '」发布结果待确认。本次试演仅可重试发布该款。' : '',
    ].join('');
    $('character-status').textContent = session.pending || (session.loading && !session.loaded ? '正在读取角色记录…'
      : inProgress ? modeLabel(inProgress) + ' · ' + statusLabel(inProgress) + '，完成后可在记录中查看。'
      : study?.status === 'failed' ? studioError(study.error) || '本次' + modeLabel(study) + '未完成，可返回原记录。'
      : warning + session.message || (session.loaded && !session.items.length ? '还没有原画或试演记录。' : ''));
  }
  function card(study, candidate, index) {
    const snapshot = session;
    const div = node('article'), title = candidate.label || '造型 ' + (index + 1);
    const art = artwork(study, candidate);
    const performance = study.mode === 'perform' || candidate.kind === 'performance';
    const published = candidate.id === study.selected_candidate_id;
    const reserved = study.pending_candidate_id === candidate.id;
    div.append(node('h3', title + (published ? ' · 已发布' : reserved ? ' · 发布待确认' : '')));
    if (performance) {
      const base = candidate.artwork_candidate_id ?? study.base_candidate_id;
      const source = snapshot.items.find(item => item.mode === 'artwork' && item.candidates?.some(c => c.id === base));
      const original = source?.candidates.find(c => c.id === base);
      if (original) div.append(node('p', '沿用第 ' + (snapshot.items.length - snapshot.items.indexOf(source))
        + ' 次原画 · ' + (original.label || original.id.slice(0,8)), 'field-note character-origin'));
    }
    const url = pathFor(snapshot.id);
    const poster = playable(url, candidate.poster_url);
    let posterStatus = 'loading';
    if (art) {
      div.className = 'character-artwork';
      if (poster) {
        const full = node('a'), img = node('img');
        Object.assign(full, {href:candidate.poster_url, target:'_blank', rel:'noopener noreferrer', title:'查看原图'});
        img.addEventListener('error', () => {
          posterStatus = 'failed';
          if (current(snapshot) && history.value === study.id) {
            snapshot.failedPoster = true;
            setControls();
          }
        });
        img.addEventListener('load', () => {
          posterStatus = 'loaded';
          if (current(snapshot)) setControls();
        });
        Object.assign(img, {src:candidate.poster_url, alt:title + ' · 像素原画'});
        full.append(img);
        div.append(full);
      } else div.append(node('p', '原画暂不可用，请刷新记录。'));
    } else if (playable(url, candidate.media_url)) {
      const video = node('video');
      Object.assign(video, {src:candidate.media_url, controls:true, playsInline:true, preload:'none'});
      video.setAttribute('aria-label', title + (study.story_action ? ' · 正向与镜像' : ' · 两侧取物试演'));
      video.addEventListener('play', () => { pause(video); onMediaPlay(); });
      videos.push(video);
      if (poster) video.poster = candidate.poster_url;
      div.append(video);
    } else div.append(node('p', '试演视频暂不可用。'));
    if (!art && poster) {
      const poses = node('details'), img = node('img');
      Object.assign(img, {src:candidate.poster_url, loading:'lazy', alt:title + ' · 姿态拼图'});
      poses.append(node('summary', '查看姿态拼图'), img);
      div.append(poses);
    }
    const verdict = result => result?.passed === true ? '通过' : result?.passed === false ? '需修改' : '待评';
    const checks = art ? ['原画预检','审美评价'] : ['结构预检', performance ? '表演评价' : '画面评价'];
    div.append(node('p', checks[0] + ' ' + verdict(candidate.geometry) + ' · ' + checks[1] + ' ' + verdict(candidate.review)
      + (candidate.revisions ? ' · 已自动修订' : ''), 'character-verdict'));
    if (candidate.repair_failed) div.append(node('p', '自动修订未完成，已保留初稿和问题。'));
    const geometry = candidate.geometry;
    if (!art && geometry?.scope === 'kinematic_preflight' && Array.isArray(geometry.trials)
        && Number.isFinite(geometry.max_length_error) && Number.isFinite(geometry.max_target_miss)) {
      const metrics = node('details');
      const frames = geometry.trials.reduce((sum, item) => sum + item.frames, 0);
      metrics.append(node('summary', '关节与动作测试 · ' + frames + ' 帧'), node('p',
        '按设计坐标计算，肢体长度最大误差 ' + geometry.max_length_error + ' 像素，手脚到目标最大偏差 '
        + geometry.max_target_miss + ' 像素。实际遮挡请结合试演画面检查。'));
      if (Array.isArray(geometry.contact_frames) && Number.isFinite(geometry.max_contact_miss)) {
        metrics.append(node('p', '每侧第 ' + geometry.contact_frames.join(' 至 ') + ' 帧接触道具，最大偏差 '
          + geometry.max_contact_miss + ' 像素。帧号从 0 开始。'));
      }
      if (geometry.worst_target) metrics.append(node('p', '偏差最大处在第 '
        + geometry.worst_target.frame + ' 帧，请调整站位或道具距离。'));
      div.append(metrics);
    }
    if (candidate.style_plan) {
      const details = node('details');
      details.append(node('summary', '美术方向 · ' + (candidate.style_plan.limbs === 'block' ? '方块体' : '常规造型')));
      for (const [key,name] of Object.entries({silhouette:'轮廓',light:'光影',material:'材质',pixel:'像素组织',acting:'表演'})) {
        details.append(node('p', name + ' · ' + candidate.style_plan[key]));
      }
      div.append(details);
    }
    if (candidate.review?.style_scores) {
      div.append(node('p', Object.entries(candidate.review.style_scores)
        .map(([key,v]) => key + ' ' + (v == null ? '不适用' : v + '/3')).join(' · ') + '（单项至少 2 分）'));
    }
    if (candidate.review?.summary) div.append(node('p', candidate.review.summary.replace(/^【风格评分[^】]*】/, '')));
    if (candidate.review?.previous_review) {
      const prior = node('details');
      prior.append(node('summary','查看原自动评价'), node('p',candidate.review.previous_review.summary));
      div.append(prior);
    }
    if (candidate.review?.aesthetics) appendAesthetics(node, div, candidate.review,
      art ? '原画样张 · 视觉美学评价' : '试演抽帧 · 视觉美学评价');
    if (candidate.review?.issues?.length) {
      const list = node('ul');
      for (const issue of candidate.review.issues) list.append(node('li', issue));
      div.append(list);
    }
    if (study.status !== 'completed' || !candidate.id) return div;
    const feedback = node('textarea'), label = node('label', art ? '原画修改意见'
      : performance ? '表演修改意见 · 保留原画' : '局部修改意见');
    Object.assign(feedback, {maxLength:1200, rows:2, placeholder:art ? '例如放大头部比例，给外套加上连帽和口袋。'
      : performance ? '例如先抬眼，再露出惊喜的笑容。' : '例如保留穿搭，调整人物俯身时的姿态。',
      value:snapshot.drafts.get(candidate.id) ?? ''});
    const base = {brief:study.brief, count:1, base_candidate_id:candidate.id};
    const story = node('textarea'), actionKey = 'action:' + candidate.id;
    const actionData = () => story.value.trim() ? {story_action:story.value.trim()} : {};
    if (performance || (art && approved(candidate) && poster)) {
      const field = node('div'), actionLabel = node('label', '剧情动作 · 可选，每侧 4 秒');
      Object.assign(story, {maxLength:1600, rows:2, value:snapshot.drafts.get(actionKey) ?? study.story_action ?? '',
        placeholder:'例如先看一眼远处的铅笔，走近后伸手拿起，惊讶地挑眉。'});
      story.addEventListener('input', () => {
        snapshot.drafts.set(actionKey, story.value);
        if (current(snapshot)) setControls();
      });
      updates.push(() => { story.disabled = !!snapshot.pending; });
      actionLabel.append(story);
      field.append(actionLabel, node('p', study.story_action
        ? '可改写场景和动作。留空沿用上次剧情。' : '可指定表情、走位和一件手持道具。留空使用标准取物试演。', 'field-note'));
      div.append(field);
    }
    if (art && approved(candidate) && poster) {
      const perform = node('button', '选定此款并开始试演', 'button primary character-select');
      perform.type = 'button';
      perform.setAttribute('aria-label', '选定「' + title + '」并开始试演');
      const note = node('p', '', 'character-cost');
      updates.push(blocked => {
        const revising = !!feedback.value.trim();
        perform.disabled = blocked || revising || posterStatus !== 'loaded';
        note.textContent = posterStatus === 'failed' ? '原画加载失败，请刷新记录。'
          : posterStatus === 'loading' ? '正在加载原画…'
          : revising ? '请先提交原画修订，或清空意见后试演当前造型。'
          : '将消耗模型额度，生成一条试演视频。不会发布或启动正式制作。';
      });
      perform.addEventListener('click', () => !perform.disabled && submit(snapshot, {...base, mode:'perform', ...actionData()}));
      div.append(perform, note);
    }
    const revise = node('button', art ? '只修订原画' : performance ? '修订表演并重新试演' : '基于此款修订并试演', 'button secondary');
    revise.type = 'button';
    revise.setAttribute('aria-describedby', 'character-cost');
    feedback.addEventListener('input', () => {
      snapshot.drafts.set(candidate.id, feedback.value);
      if (current(snapshot)) setControls();
    });
    updates.push(blocked => {
      revise.disabled = blocked || !feedback.value.trim();
      feedback.disabled = !!snapshot.pending;
    });
    revise.addEventListener('click', () => !revise.disabled && submit(snapshot, {
      ...base, ...(art ? {mode:'artwork'} : performance ? {mode:'perform', ...actionData()} : {}), feedback:feedback.value.trim()
    }));
    label.append(feedback);
    div.append(label, revise);
    if (art && approved(candidate)) {
      const reject = node('button','标记原画未通过','button secondary');
      reject.type = 'button';
      updates.push(blocked => { reject.disabled = blocked || !feedback.value.trim() || feedback.value.trim().length > 400; });
      reject.addEventListener('click', () => {
        if (!reject.disabled && current(snapshot) && confirmPublish('标记此款未通过并保留原评价？')) {
          return submit(snapshot, {candidate_id:candidate.id, reason:feedback.value.trim()}, study.id, true);
        }
      });
      div.append(reject);
    }
    if (!art && !study.selected_candidate_id && (!study.pending_candidate_id || reserved)
        && approved(candidate) && playable(url, candidate.media_url)) {
      const publish = node('button', reserved ? '重试发布此款' : '发布到视频仓库', 'button primary');
      publish.type = 'button';
      updates.push(blocked => { publish.disabled = blocked; });
      publish.addEventListener('click', () => {
        if (publish.disabled || !current(snapshot)) return;
        if (confirmPublish('发布「' + title + '」到视频仓库？' + publicationHint())) {
          return submit(snapshot, {candidate_id:candidate.id}, study.id);
        }
      });
      div.append(publish);
    }
    return div;
  }
  function showStudy() {
    const study = session.items.find(item => item.id === history.value);
    session.failedPoster = false;
    pause(); videos = []; updates = [];
    $('character-brief-view').hidden = !study;
    $('character-brief-view').textContent = (study?.brief ?? '') + (study?.story_action ? '\n剧情动作 · ' + study.story_action : '');
    $('character-candidates').replaceChildren(...(study?.candidates || []).map((item,i) => card(study,item,i)));
    setControls();
  }
  function sync(items, focus) {
    const selected = selection.value, previous = history.value;
    const id = items.some(item => item.id === focus) ? focus
      : items.some(item => item.id === previous) ? previous : items[0]?.id;
    const oldStudy = session.items.find(item => item.id === previous);
    session.items = items;
    session.loaded = true;
    $('character-history-label').hidden = items.length === 0;
    history.replaceChildren(...items.map((item,i) => option(
      '第 ' + (items.length-i) + ' 次 · ' + modeLabel(item) + ' · ' + statusLabel(item)
      + ' · ' + item.brief.slice(0,42), item.id)));
    history.value = id ?? '';
    const available = items.flatMap(item => (item.candidates || []).filter(c =>
      !artwork(item, c) && item.status === 'completed' && c.id && c.id === item.selected_candidate_id && approved(c)));
    selection.replaceChildren(option('不指定已发布角色', ''), ...available.map(c =>
      option((c.label || '已发布角色') + ' · ' + c.id.slice(0,8), c.id)));
    selection.value = available.some(c => c.id === selected) ? selected : '';
    session.published = new Set(available.map(c => c.id));
    $('character-studies-summary').textContent = getContext().project?.joint_plan?.direction
      ? '查看项目角色和试演记录' : available.length
      ? '已发布 ' + available.length + ' 款 · 在制作区选择试制角色' : '可选 · 从文字开始设计 Canvas 角色';
    if (session.failedPoster || JSON.stringify(items.find(item => item.id === id)) !== JSON.stringify(oldStudy)) showStudy();
    onChange();
  }
  function schedule() {
    clearTimeout(timer);
    if (open() && session.items.some(active)) timer = setTimeout(load, 4500);
  }
  async function load() {
    const state = session;
    if (!current(state) || state.loading || state.pending || !open()) return;
    state.loading = true;
    error(''); setControls();
    try {
      const {items} = await request(pathFor(state.id));
      if (!current(state)) return;
      sync(items, state.focus);
      state.focus = null;
      schedule();
    } catch {
      if (current(state)) error('暂时无法读取角色记录，请刷新记录。');
    } finally {
      if (current(state)) { state.loading = false; setControls(); }
    }
  }
  async function submit(state, body, publishId, reject = false) {
    if (!current(state) || !open() || state.locked || state.loading || state.pending || state.items.some(active)) return;
    const path = pathFor(state.id) + (publishId ? '/' + encodeURIComponent(publishId) + (reject ? '/reject-artwork' : '/publish') : '');
    const signature = JSON.stringify([path, body]);
    if (state.retry?.signature !== signature) state.retry = {signature, key:makeKey()};
    state.pending = reject ? '正在保存复核…' : publishId ? '正在发布角色…' : '正在提交' + modeLabel(body) + '…';
    state.message = '';
    error(''); setControls();
    try {
      const study = await request(path, {method:'POST', body, idempotencyKey:state.retry.key});
      if (!current(state)) return;
      if (!study?.id || (publishId && (study.id !== publishId || (reject
          ? !study.candidates?.some(c => c.id === body.candidate_id && c.review?.previous_review)
          : study.selected_candidate_id !== body.candidate_id)))) {
        throw new Error('unconfirmed');
      }
      state.retry = null;
      if (reject) state.message = '已标记未通过，原评价已保留。';
      else if (publishId) state.message = '已发布。' + publicationHint();
      else if (body.base_candidate_id) {
        state.drafts.delete(body.base_candidate_id);
        if (body.mode === 'perform') state.drafts.delete('action:' + body.base_candidate_id);
      }
      sync(publishId ? state.items.map(item => item.id === publishId ? study : item)
        : [study, ...state.items.filter(item => item.id !== study.id)], study.id);
      schedule();
    } catch (failure) {
      if (current(state)) {
        if (failure.status < 500) state.retry = null;
        // A lost publish response can hide an existing reservation or completed commit.
        // Reconcile with one GET. Retrying publication still needs an explicit click.
        if (publishId && !reject) {
          try {
            const {items} = await request(pathFor(state.id));
            if (!current(state)) return;
            sync(items, publishId);
            const existing = items.find(item => item.id === publishId);
            if (existing?.selected_candidate_id === body.candidate_id) {
              state.retry = null;
              state.message = '已确认发布。' + publicationHint();
              return;
            }
            if (existing?.pending_candidate_id) return;
          } catch {
            if (!current(state)) return;
            error('发布结果暂时无法确认，请刷新角色记录后重试。');
            state.loaded = false;
            return;
          }
        }
        error(failure.status ? failure.message : '提交结果未确认，请先刷新角色记录。');
      }
    } finally {
      if (current(state)) { state.pending = ''; setControls(); }
    }
  }
  function render(locked) {
    const value = getContext(), id = value.project?.id;
    const noCast = hasNoVisualCast(value.project);
    if (!session || session.id !== id || session.noCast !== noCast) {
      clearTimeout(timer); pause(); videos = []; updates = [];
      session = {id, noCast, items:[], drafts:new Map(), published:new Set(), message:''};
      panel.open = false;
      brief.value = ''; selection.value = ''; history.value = '';
      selection.replaceChildren(); history.replaceChildren();
      $('character-candidates').replaceChildren();
      $('character-brief-view').textContent = '';
      $('character-studies-summary').textContent = '可选 · 从文字开始设计 Canvas 角色';
      $('character-history-label').hidden = true;
      error('');
    }
    session.locked = locked;
    const stage = value.workflowView;
    panel.hidden = noCast || !id || !value.enabled || !(stage === 'plan' && value.workflowPlanning === 'visuals'
      || stage === 'assets' || stage === 'shots' || stage === 'audio' && value.project?.joint_plan?.version_id);
    if (panel.hidden) { clearTimeout(timer); pause(); panel.open = false; }
    $('production-character-choice').hidden = panel.hidden || stage === 'plan' || !session.published.size;
    selection.disabled = locked || Number($('production-team-budget').value) > 0;
    $('production-team-budget').disabled = Boolean(selection.value);
    setControls();
  }
  function selected() {
    return current(session) && !panel.hidden && !$('production-character-choice').hidden && session.published.has(selection.value) ? selection.value : '';
  }
  panel.addEventListener('toggle', () => {
    if (!open()) { clearTimeout(timer); pause(); return; }
    return load();
  });
  const start = options => submit(session, {
    brief:brief.value.trim(), count:$('character-count').value === '1' ? 1 : 2, ...options
  });
  draw.addEventListener('click', () => !draw.disabled && start({mode:'artwork'}));
  create.addEventListener('click', () => !create.disabled && start({}));
  brief.addEventListener('input', setControls);
  $('character-refresh').addEventListener('click', load);
    history.addEventListener('change', () => { if (!current(session) || !open()) return; session.message = ''; showStudy(); });
  selection.addEventListener('change', onChange);
  $('production-team-budget').addEventListener('change', onChange);
  function reveal(id) {
    if (!current(session) || panel.hidden || !id) return;
    panel.open = true;
    session.focus = id;
    panel.scrollIntoView?.({block:'start'});
    return load();
  }
  return {render, selected, pause, reveal};
}
