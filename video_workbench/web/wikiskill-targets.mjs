const ENGINE_LABELS = {'html-svg': 'HTML / SVG', canvas: 'Canvas', three: 'Three.js'};
const EVIDENCE_LABELS = {
  automatic_speech_recognition: '自动转写',
  transcript_intervals: '带时间点的转写',
  shot_intervals: '镜头时间区间',
  visual_sample: '原片抽帧',
  storyboard_visual_sample: '原片抽帧',
  sampled_frames_only: '成品抽帧',
  published_skill: '已发布的技法说明',
  undocumented: '可核对材料待补',
};
const SCOPE_LABELS = {
  original_observation: '原片观察',
  approved_transfer: '已有获批的迁移对照',
  sampled_output: '已评审的成品取样帧',
  not_documented: '制作用途的验证范围待补',
};
const RESULT_BATCH_SIZE = 12;
const COMPARISON_FIELDS = [
  ['表达目标', 'goal'],
  ['实现方法', 'technique'],
  ['适用条件', 'applicability'],
  ['制作选用提示', 'production_guidance'],
  ['必须保留的关系', 'core_relationship'],
  ['可调参数', 'adjustable_parameters'],
  ['代价', 'tradeoff'],
  ['限制与反例', 'limitation'],
  ['验证范围', 'verified_scope'],
  ['证据类型', 'evidence_kind'],
  ['验证依据', 'evidence_summary'],
  ['发布方式', 'publication_label'],
  ['已使用的引擎', 'engine'],
];

export function fieldText(match, key) {
  const scope = match.production_scope;
  if (key === 'verified_scope') {
    if (!scope) return '';
    return Object.hasOwn(SCOPE_LABELS, scope.verified_scope) ? SCOPE_LABELS[scope.verified_scope] : '以条目所列证据为准';
  }
  if (key === 'evidence_kind') {
    if (!scope) return '';
    return Object.hasOwn(EVIDENCE_LABELS, scope.evidence_kind) ? EVIDENCE_LABELS[scope.evidence_kind] : '以条目所列来源为准';
  }
  if (key === 'applicability' && scope?.applicability) return scope.applicability.trim();
  if (key === 'limitation' && scope?.limitations) return scope.limitations.trim();
  const value = match[key];
  if (key === 'engine' && Object.hasOwn(ENGINE_LABELS, value)) return ENGINE_LABELS[value];
  return typeof value === 'string' ? value.trim() : '';
}

export function targetQuery({query = '', target = '', engine = '', releaseId = ''} = {}) {
  return new URLSearchParams(Object.entries({q: query.trim(), target, engine, release_id: releaseId})
    .filter(([, value]) => value)).toString();
}

export function comparisonFields(matches) {
  return COMPARISON_FIELDS.filter(([, key]) => matches.some(match => fieldText(match, key)));
}

export function mountTargetBrowser(container, {read, openEvidence, canOpenEvidence = () => true, engines = false,
  frozenTechniqueUrl = null}) {
  const document = container.ownerDocument;
  const element = (tag, label, className) => {
    const node = document.createElement(tag);
    if (label != null) node.textContent = label;
    if (className) node.className = className;
    return node;
  };
  const option = (label, value) => {
    const node = element('option', label);
    node.value = value;
    return node;
  };
  const button = (label, action) => {
    const node = element('button', label, 'button secondary');
    node.type = 'button';
    node.addEventListener('click', action);
    return node;
  };
  const field = (label, input) => {
    const node = element('label', label);
    node.append(input);
    return node;
  };

  const form = element('form', null, 'wikiskill-target-controls');
  const query = element('input');
  query.type = 'search';
  query.maxLength = 256;
  query.placeholder = engines ? '例如，让观众看清共同起点或感到空间纵深' : '输入这一步要解决的表达问题';
  const target = element('select');
  target.append(option('全部目标', ''));
  const engine = element('select');
  engine.append(option('全部引擎', ''), ...Object.entries(ENGINE_LABELS).map(([value, label]) => option(label, value)));
  const submit = element('button', '检索', 'button secondary');
  submit.type = 'submit';
  form.append(field('表达目标', query), field('目标分类', target));
  if (engines) form.append(field('已使用的引擎', engine));
  form.append(submit);
  const status = element('p', '', 'wikiskill-target-status muted small');
  status.setAttribute('role', 'status');
  const deck = element('div', null, 'wikiskill-target-results');
  const comparison = element('section', null, 'wikiskill-target-comparison');
  const releaseInfo = element('section', null, 'wikiskill-target-release');
  container.replaceChildren(element('h2', '表达目标'),
    element('p', '按想表达的关系或效果检索。选两条做法对照，打开依据核对，再到制作方案登记实际采用。', 'muted small'),
    releaseInfo, form, status, comparison, deck);

  let scope = null;
  let revision = 0;
  let matches = [];
  let visibleCount = RESULT_BATCH_SIZE;
  let activeRelease = null;
  const chosen = new Set();

  function evidence(match) {
    return button('打开证据', () => openEvidence(match, scope));
  }

  function render() {
    const selected = matches.filter(match => chosen.has(match.id));
    comparison.replaceChildren();
    if (selected.length === 2) {
      const table = element('table');
      const head = element('thead');
      const headings = element('tr');
      for (const name of ['比较项目', ...selected.map(match => match.title)]) {
        const cell = element('th', name);
        cell.scope = 'col';
        headings.append(cell);
      }
      head.append(headings);
      const body = element('tbody');
      for (const [name, key] of comparisonFields(selected)) {
        const row = element('tr');
        const label = element('th', name);
        label.scope = 'row';
        row.append(label, ...selected.map(match => element('td', fieldText(match, key) || '资料未记录')));
        body.append(row);
      }
      table.append(element('caption', '技法对照'), head, body);
      comparison.append(table);
    }
    deck.replaceChildren(...matches.slice(0, visibleCount).map(match => {
      const card = element('article', null, 'wikiskill-target-card');
      card.append(element('h3', match.title));
      if (match.kind === 'case') card.append(element('p', '案例', 'muted small'));
      for (const [label, key] of comparisonFields([match])) {
        const line = element('p');
        line.append(element('strong', label), element('span', fieldText(match, key)));
        card.append(line);
      }
      const actions = element('div', null, 'wikiskill-target-actions');
      const pick = button(chosen.has(match.id) ? '移出对照' : '加入对照', () => {
        if (chosen.has(match.id)) chosen.delete(match.id);
        else if (chosen.size < 2) chosen.add(match.id);
        render();
        const updated = Array.from(deck.querySelectorAll('[data-compare]')).find(node => node.dataset.compare === match.id);
        updated?.focus();
      });
      pick.dataset.compare = match.id;
      pick.setAttribute('aria-pressed', String(chosen.has(match.id)));
      pick.disabled = !chosen.has(match.id) && chosen.size === 2;
      actions.append(pick);
      if (canOpenEvidence(match, scope)) actions.append(evidence(match));
      if (frozenTechniqueUrl && activeRelease) {
        const link = element('a', '查看发布稿', 'button secondary');
        link.href = frozenTechniqueUrl(activeRelease.id, match.id);
        actions.append(link);
      }
      card.append(actions);
      return card;
    }));
    if (matches.length > visibleCount) {
      deck.append(button('继续查看结果', () => {
        visibleCount += RESULT_BATCH_SIZE;
        render();
      }));
    }
  }

  async function refresh() {
    if (scope == null) return;
    const ticket = ++revision;
    const filters = {query: query.value, target: target.value, engine: engines ? engine.value : ''};
    status.textContent = '正在检索…';
    matches = [];
    visibleCount = RESULT_BATCH_SIZE;
    chosen.clear();
    render();
    try {
      const result = await read(filters, scope);
      if (ticket !== revision) return;
      if (!Array.isArray(result?.targets) || !Array.isArray(result?.matches)
          || !result.targets.every(item => typeof item?.id === 'string' && typeof item.label === 'string')
          || !result.matches.every(item => typeof item?.id === 'string' && typeof item.title === 'string'
            && COMPARISON_FIELDS.every(([, key]) => item[key] == null || typeof item[key] === 'string'))) {
        throw new Error('表达目标数据格式异常');
      }
      const groups = [];
      for (const [kind, label] of [['understanding', '理解目标'], ['expression', '表现目标']]) {
        const rows = result.targets.filter(item => item.kind === kind);
        if (!rows.length) continue;
        const group = element('optgroup');
        group.label = label;
        group.append(...rows.map(item => option(item.label, item.id)));
        groups.push(group);
      }
      const ungrouped = result.targets.filter(item => !['understanding', 'expression'].includes(item.kind));
      target.replaceChildren(option('全部目标', ''), ...groups, ...ungrouped.map(item => option(item.label, item.id)));
      target.value = result.targets.some(item => item.id === filters.target) ? filters.target : '';
      matches = result.matches;
      activeRelease = result.release ?? null;
      releaseInfo.replaceChildren();
      if (activeRelease && Number.isInteger(activeRelease.sequence)) {
        const parts = [`发布版 ${activeRelease.sequence}`, `${activeRelease.technique_count} 条技法`];
        if (scope === 'script' && Number.isInteger(activeRelease.whole_script_count)) {
          parts.push(`${activeRelease.whole_script_count} 部整剧本案例`);
        }
        releaseInfo.append(element('p', parts.join(' · '), 'muted small'));
        const guide = result.entrypoint;
        if (guide) {
          const details = element('details');
          details.append(element('summary', '使用说明'));
          for (const key of ['when_to_use', 'search', 'choose', 'validate', 'record']) {
            if (guide[key]) details.append(element('p', guide[key]));
          }
          releaseInfo.append(details);
        }
      }
      status.textContent = matches.length ? `找到 ${matches.length} 条匹配` : '当前条件下没有匹配的技法。';
      render();
    } catch (error) {
      if (ticket !== revision) return;
      status.textContent = '表达目标暂时无法读取，请重新检索。';
    }
  }

  form.addEventListener('submit', event => { event.preventDefault(); refresh(); });
  target.addEventListener('change', refresh);
  if (engines) engine.addEventListener('change', refresh);

  return {
    setScope(next) {
      if (next === scope) return;
      scope = next;
      ++revision;
      container.hidden = next == null;
      if (next != null) refresh();
    },
    refresh,
  };
}
