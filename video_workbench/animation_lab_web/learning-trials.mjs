// Read-only until a viewer explicitly records a blind preference.
const API = 'api/method-lab/learning/';
const list = x => Array.isArray(x) ? x : [];
export function pairing(rows) {
  if (!rows.length || rows.length > 12 || rows.some(r => !r[0])) throw Error('请选择 1 至 12 部样片。');
  const chosen = rows.map(r => r[0]), base = rows.map(r => r[1]);
  if (base.some(Boolean) && !base.every(Boolean)) throw Error('对照组需要逐行配齐，或全部留空。');
  const ids = chosen.concat(base.filter(Boolean));
  if (new Set(ids).size !== ids.length) throw Error('每次对照请使用不同的作品记录。');
  return {commission_ids: chosen, ...(base.every(Boolean) ? {baseline_ids: base} : {})};
}

export function mountLearningTrials(doc, request, catalogue, safeUrl) {
  const box = doc.getElementById('learning-trials'), host = doc.getElementById('learning-trials-content');
  if (!box || !host) return;
  const el = (tag, value = '', cls = '') => {
    const node = doc.createElement(tag);
    if (value) node.textContent = value;
    if (cls) node.className = cls;
    return node;
  };
  const button = (title, fn) => {
    const b = el('button', title, 'button secondary');
    b.type = 'button'; b.addEventListener('click', fn);
    return b;
  };
  const post = (action, data) => request(API + action, {method: 'POST', body: JSON.stringify(data)});
  const message = (s) => el('p', s, 'muted');
  const drawer = (target, name, open = false) => {
    const d = el('details'); d.append(el('summary', name)); d.open = open; target.append(d); return d;
  };
  const addRows = (area, title, entries) => {
    const items = list(entries), section = drawer(area, title + ' · ' + items.length);
    if (!items.length) section.append(message('暂时没有满足条件的样本。'));
    for (const r of items) {
      const line = el('div', '', 'trial-row');
      const label = [r.title || title, r.status].filter(x => x && !/^[a-z_]+$/.test(x)).join(' · ');
      line.append(el('strong', label), message([r.summary, r.comment, r.reason, r.issue, r.advice].filter(Boolean).join('　')));
      section.append(line);
    }
  };
  const paintPreview = (area, info) => {
    area.replaceChildren(el('strong', info.summary), message('预览编号 ' + info.candidate_sha256.slice(0, 16)));
    const regression = info.regression;
    area.append(el('p', regression.summary));
    if (regression.baseline_sha256) area.append(message('对照集摘要　' + regression.baseline_sha256));
    addRows(area, '逐项回归', regression.cases);
    if (info.knowledge_regression) {
      area.append(message(info.knowledge_regression.summary));
      addRows(area, '技巧与证据保留检查', info.knowledge_regression.cases);
    }
    for (const tip of list(info.techniques)) {
      const item = drawer(area, tip.title + ' · ' + tip.maturity);
      item.append(el('p', tip.guidance));
      for (const [name, values] of [['适用', tip.applicable], ['避免', tip.avoid], ['组合与限制', tip.relations]]) {
        if (list(values).length) item.append(message(name + '　' + values.join('、')));
      }
      for (const id of list(tip.evidence)) {
        const ref = list(info.examples).find(x => x.commission_id === id);
        if (!ref) continue;
        const link = el('a', '查看《' + ref.title + '》');
        link.href = '?commission=' + encodeURIComponent(id);
        item.append(link, message([ref.summary, list(ref.frames).map(f => Number(f.seconds).toFixed(2) + 's').join(' · ')].filter(Boolean).join('　')));
      }
    }
    addRows(area, '技术能力与边界', info.capabilities);
    addRows(area, '创作与渲染成本', info.costs);
    area.append(button('导出候选与证据', () => {
      const url = URL.createObjectURL(new Blob([JSON.stringify(info, null, 2)], {type:'application/json'}));
      const link = el('a'); link.href = url; link.download = 'candidate-' + info.candidate_sha256.slice(0, 16) + '.json';
      link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    }));
  };
  function previewPicker(area) {
    const group = drawer(area, '从已有作品生成候选知识');
    const choices = el('div'), result = el('section'), pairs = [];
    const lock = el('input');
    lock.placeholder = '固定对照集摘要（选填，来自上次导出）';
    lock.setAttribute('aria-label', '固定对照集摘要');
    lock.maxLength = 64;
    result.setAttribute('aria-live', 'polite');
    const pick = name => {
      const select = el('select');
      select.setAttribute('aria-label', name);
      const option = (id, text) => {
        const row = el('option', text); row.value = id; select.append(row);
      };
      option('', name);
      for (const r of catalogue()) if (r.state === 'completed')
        option(r.id, (r.title || r.goal || '样片').slice(0, 66) + ' · ' + r.id.slice(0, 7));
      return select;
    };
    let revision = 0;
    function clear() { revision++; result.replaceChildren(); }
    const add = button('添加样片', () => {
      if (pairs.length >= 12) return;
      clear();
      const line = el('div', '', 'trial-pair');
      const a = pick('候选样片'), b = pick('对照样片（可选）');
      line.append(a, b, button('移除', () => {
        clear(); pairs.splice(pairs.indexOf(line), 1); line.remove(); add.disabled = false;
      }));
      choices.append(line); pairs.push(line); add.disabled = pairs.length >= 12;
    });
    choices.addEventListener('change', clear);
    lock.addEventListener('input', clear);
    const generate = button('生成只读预览', async () => {
      const version = ++revision;
      generate.disabled = true; result.replaceChildren(message('正在核对原片与判据…'));
      try {
        const selections = pairs.map(p => [...p.querySelectorAll('select')].map(s => s.value));
        const body = pairing(selections);
        if (lock.value.trim()) {
          if (!body.baseline_ids || !/^[a-f0-9]{64}$/.test(lock.value.trim())) throw Error('请配齐对照样片，并填写 64 位对照集摘要。');
          body.baseline_sha256 = lock.value.trim();
        }
        const info = await post('candidate', body);
        if (version === revision) paintPreview(result, info);
      } catch (e) {
        if (version === revision) result.replaceChildren(message(e.code === 'learning_candidate_baseline_changed'
          ? '所选对照集与上次的顺序、画面或判据不一致。'
          : e.status ? '无法生成，请确认样片有可核实的成品和审阅记录。' : e.message));
      } finally { generate.disabled = false; }
    });
    group.append(message('每行选择一部候选片。可为每部搭配同题对照，检查学习前后的表现。此处不会发布或切换 WikiSkill。'), choices, add, lock, generate, result);
    let initialized = false;
    group.addEventListener('toggle', () => { if (group.open && !initialized) {initialized = true; add.click();} });
  }
  function blindReview(area, pair) {
    const urls = [pair.left_url, pair.right_url].map(safeUrl);
    if (!urls.every(Boolean)) return;
    const section = drawer(area, '同题盲评 · ' + pair.goal.slice(0, 100));
    section.addEventListener('toggle', function open() {
      if (!section.open) return;
      section.removeEventListener('toggle', open);
      const players = el('div', '', 'trial-players'), actions = el('div'), comment = el('textarea');
      const videos = urls.map((url, i) => {
        const v = el('video'); v.controls = true; v.preload = 'none'; v.src = url; v.playsInline = true;
        v.setAttribute('aria-label', i ? '样片 B' : '样片 A');
        players.append(v); return v;
      });
      comment.setAttribute('aria-label', '选择理由'); comment.placeholder = '选择理由（可选）'; comment.maxLength = 300;
      const status = message('记录个人偏好，不会采用作品。');
      for (const [id, name] of [['left','偏好 A'],['right','偏好 B'],['equal','相近'],['neither','都不理想']]) {
        actions.append(button(name, async () => {
          const buttons = actions.querySelectorAll('button');
          buttons.forEach(b => b.disabled = true);
          videos.forEach(v => v.pause());
          try {
            const receipt = await post('vote', {id: pair.id, preference: id, comment: comment.value.trim()});
            status.textContent = [receipt.summary, 'A · ' + receipt.left_title, 'B · ' + receipt.right_title].join('　');
            comment.disabled = true;
          } catch { status.textContent = '提交状态需要核对，请刷新验证结果。'; }
        }));
      }
      section.append(message(pair.goal), players, comment, actions, status);
    });
  }
  function modelCheck(area, pair) {
    const group = drawer(area, '补充创作模型依据 · ' + pair.left_title + ' / ' + pair.right_title);
    group.append(message('仅在已核对双方上游创作回执时填写。只填回执编号或 SHA-256 摘要。请勿粘贴令牌、密码或回执全文。'));
    const fields = {};
    for (const side of ['left','right']) {
      const title = pair[side + '_title'];
      group.append(el('strong', title + ' · ' + pair[side + '_job_id']));
      for (const [k, name] of [['model','实际模型版本'],['evidence','回执编号或摘要']]) {
        const field = fields[side + '_' + k] = el('input');
        field.placeholder = name; field.setAttribute('aria-label', title + ' ' + name);
        field.autocomplete = 'off'; field.maxLength = 96;
        group.append(field);
      }
    }
    const label = el('label'), checked = el('input'), info = message('');
    checked.type = 'checkbox'; label.append(checked, '我已核对两份回执与创作任务的对应关系');
    const send = button('保存人工核验', async () => {
      if (!checked.checked) return;
      send.disabled = true;
      const values = Object.fromEntries(Object.entries(fields).map(([key,node]) => [key,node.value.trim()]));
      try {
        const result = await post('verify-models', {id:pair.id, confirmed:true, ...values});
        group.replaceChildren(el('summary','已记录模型核验'), message(result.summary));
      } catch {
        info.textContent = '请检查具体型号、回执编号及对应关系。已核验的记录请刷新查看。';
        send.disabled = false;
      }
    });
    send.disabled = true;
    checked.addEventListener('change', () => send.disabled = !checked.checked);
    group.append(label, send, info);
  }
  let opened = false, busy = false;
  async function refresh() {
    if (busy) return;
    opened = busy = true;
    host.querySelectorAll('video').forEach(v => v.pause());
    host.replaceChildren(message('正在核对学习记录…'));
    try {
      const d = await request(API + 'trials');
      host.replaceChildren(el('strong', d.summary), button('刷新验证结果', refresh));
      previewPicker(host);
      for (const pair of list(d.blind)) blindReview(host, pair);
      if (!list(d.blind).length) host.append(message('暂无未投票的同题盲评组合。'));
      addRows(host, '跨主题迁移', d.transfers);
      addRows(host, '学习前后对照', d.comparisons);
      for (const pair of list(d.model_checks)) modelCheck(host, pair);
      addRows(host, '失败原因与规避建议', d.failures);
      host.append(message(d.calibration.summary));
      addRows(host, '人工偏好与自动评价', d.calibration.examples);
    } catch { host.replaceChildren(message('验证记录暂不可用。'), button('重新加载', refresh)); }
    finally { busy = false; }
  }
  box.addEventListener('toggle', () => {
    if (!box.open) host.querySelectorAll('video').forEach(v => v.pause());
    else if (!opened) refresh();
  });
}
