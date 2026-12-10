const POSITIONS = {
  script: { narration_sentence: '旁白句', information_unit: '信息单元', paragraph: '段落',
    setup: '铺垫句', reveal: '揭晓句', analogy: '类比句' },
  storyboard: { shot: '镜头', cut: '切点', narration_cue: '旁白入点', hold: '停留时长', comparison_layout: '对照布局' },
};
const MODES = { as_is: '原样采用', parameter_adaptation: '参数改编', technique_switch: '换用技法' };
const STAGES = { script: '剧本', storyboard: '分镜与剪辑' };
const CREATIVE_STEPS = { script: '剧本', narration: '旁白稿', storyboard: '创意分镜' };
const STAGED_LIBRARIES = { script: '剧本技法', storyboard: '分镜与剪辑技法', whole_script: '整剧本案例',
  sound_narration: '旁白技法', sound_music: '音乐技法', sound_effects: '音效技法' };
const VERDICTS = { supported: '成立', partial: '部分成立', unsupported: '不成立', insufficient: '证据不足' };
const ERRORS = {
  wikiskill_usage_excerpt_not_in_version: '请核对改前和改后的摘录能在对应版本中逐字找到。',
  wikiskill_usage_excerpt_ambiguous: '摘录出现多次，请注明是第几次。',
  wikiskill_usage_time_outside_shot: '时间必须在所选镜头的时长内。',
  wikiskill_usage_time_required: '请填写切点、旁白入点或停留时长。',
  wikiskill_usage_position_detail_required: '请说明对照布局中的具体位置。',
  wikiskill_usage_replaced_technique_required: '请选择原先考虑的另一条技法。',
  wikiskill_usage_baseline_invalid: '请核对改前对应的方案和段落。',
};

export function createWikiSkillUsage({ document, request }) {
  const panel = document.getElementById('joint-plan-wikiskill-usage');
  if (!panel) return { render() {} };
  const content = document.getElementById('joint-plan-wikiskill-usage-content');
  let selection;
  let mounted;
  const node = (tag, text) => {
    const element = document.createElement(tag);
    if (text) element.textContent = text;
    return element;
  };
  const options = (element, entries) => element.replaceChildren(...entries.map(([value, label]) => {
    const option = node('option', label);
    option.value = value;
    return option;
  }));
  const scenes = version => version?.result?.scenes ?? [];
  const sceneOptions = version => scenes(version).map((scene, index) =>
    [scene.segment_id, `${index + 1} · ${scene.title}`]);
  const positionLabel = position => POSITIONS.script[position.kind] || POSITIONS.storyboard[position.kind];

  function animationDecisions(version) {
    const binding = version.library_binding;
    if (!binding?.release_id || binding.use_wikiskill === false) return [];
    const names = new Map();
    const read = new Map();
    for (const event of version.skill_tool_evidence?.events ?? []) {
      if (event.tool_name === 'skill_search') {
        for (const skill of event.receipt.skills) names.set(skill.package_sha256, skill.name);
      } else if (event.tool_name === 'skill_read' && event.receipt.path === 'SKILL.md') {
        read.set(event.receipt.package_sha256, event.receipt);
      }
    }
    const shots = new Map(sceneOptions(version));
    return (version.result?.skill_decisions ?? []).flatMap(decision => {
      const receipt = read.get(decision.package_sha256);
      if (!receipt || !['apply', 'adapt'].includes(decision.action)) return [];
      const title = names.get(decision.package_sha256) || receipt.skill_id;
      const item = node('li');
      item.append(node('strong', `动效 · ${title} · V${binding.release_sequence} · ${decision.action === 'apply' ? '采用' : '调整后采用'}`),
        node('p', `镜头 ${decision.segment_ids.map(id => shots.get(id) ?? id).join('、')}`),
        node('p', decision.reason));
      return [item];
    });
  }

  function narrativeDecisions(version, offered) {
    const shotNames = new Map(sceneOptions(version));
    return (version.result?.narrative_wikiskill_uses ?? []).flatMap(use => {
      const isWholeScript = use.library === 'whole_script';
      const source = isWholeScript
        ? version.whole_script_references?.cases?.find(entry => entry.analysis_id === use.id)
        : offered.find(entry => entry.library === use.library && entry.id === use.id);
      if (!source) return [];
      const caption = isWholeScript ? `整剧本 · ${source.source_title}` : `${STAGES[use.library]} · ${source.title}`;
      const item = node('li');
      const linkable = isWholeScript && /^[a-f0-9]{32}$/.test(source.source_id);
      const title = node(linkable ? 'a' : 'strong', caption);
      if (linkable) title.href = `/dev/scripts/?view=sources&id=${source.source_id}`;
      item.append(title, node('p', `镜头 ${shotNames.get(use.segment_id) ?? use.segment_id}`),
        node('blockquote', use.excerpt), node('p', use.reason));
      return [item];
    });
  }

  function soundEvidenceLabel(source) {
    const state = source?.evidence?.state;
    if (state === 'approved_pause_study') return '已通过对照';
    if (state === 'source_observation') return '试验参考 · 原片观察';
    return '';
  }

  function stagedDecisions(version) {
    const shotNames = new Map(sceneOptions(version));
    return (version.staged_wikiskill_uses ?? []).map(use => {
      const item = node('li');
      const caption = `${CREATIVE_STEPS[use.step]} · ${STAGED_LIBRARIES[use.library]} · ${use.title}`;
      const location = use.step === 'storyboard' ? '镜头' : '段落';
      item.append(node('strong', caption), node('p', `${location} ${shotNames.get(use.segment_id) ?? use.segment_id}`),
        node('blockquote', use.excerpt), node('p', use.reason));
      const evidence = soundEvidenceLabel(use.source);
      if (evidence) item.append(node('p', evidence));
      return item;
    });
  }

  function providedReferences(version, offered) {
    const cases = version.whole_script_references?.cases ?? [];
    const soundReferences = version.offered_staged_sound_references ?? [];
    if (!offered.length && !cases.length && !soundReferences.length) return null;
    const details = node('details');
    details.append(node('summary', '本次策划收到的 WikiSkill 参考'));
    const items = node('ul');
    for (const technique of offered) {
      const item = node('li');
      item.append(node('strong', `${STAGES[technique.library]} · ${technique.title}`));
      if (technique.technique) item.append(node('p', technique.technique));
      items.append(item);
    }
    for (const reference of soundReferences) {
      const item = node('li');
      item.append(node('strong', `${STAGED_LIBRARIES[reference.library]} · ${reference.title}`),
        node('p', reference.technique), node('p', soundEvidenceLabel(reference)));
      items.append(item);
    }
    for (const example of cases) {
      const item = node('li');
      const linked = /^[a-f0-9]{32}$/.test(example.source_id);
      const title = node(linked ? 'a' : 'strong', `整剧本 · ${example.source_title}`);
      if (linked) title.href = `/dev/scripts/?view=sources&id=${example.source_id}`;
      item.append(title);
      if (example.matched_goals?.length) item.append(node('p', example.matched_goals.join('、')));
      items.append(item);
    }
    details.append(items);
    return details;
  }

  function usageEditor(context, { record, save, discard }) {
    const form = node('form');
    form.className = 'wikiskill-usage-editor';
    form.setAttribute('aria-label', record ? '补记采用验证' : '采用记录草稿');
    const basic = node('div');
    basic.className = 'wikiskill-usage-row';
    const details = node('details');
    details.append(node('summary', '填写采用细节'));
    const detailFields = node('div');
    detailFields.className = 'wikiskill-usage-fields';
    details.append(detailFields);
    const evidence = node('details');
    evidence.append(node('summary', '验证摘要与条件修正'));
    evidence.open = Boolean(record);
    const evidenceFields = node('div');
    evidenceFields.className = 'wikiskill-usage-fields';
    evidence.append(evidenceFields);
    const fields = {};

    const field = (container, key, title, type, required = false) => {
      const label = node('label', title);
      const control = node(type);
      control.name = key;
      control.required = required;
      control.maxLength = 1200;
      const disclosure = container === detailFields ? details : container === evidenceFields ? evidence : null;
      if (disclosure) control.addEventListener('invalid', () => { disclosure.open = true; });
      fields[key] = control;
      label.append(control);
      container.append(label);
      return label;
    };
    const select = (container, key, title, entries) => {
      const label = field(container, key, title, 'select');
      options(fields[key], entries);
      return label;
    };
    const value = key => fields[key].value.trim();
    let usagePayload;
    if (!record) {
      const offered = context.version.offered_narrative_wikiskills ?? [];
      select(basic, 'stage', '阶段', Object.entries(STAGES).filter(([stage]) => offered.some(skill => skill.library === stage)));
      select(basic, 'technique', '采用的技法', []);
      select(basic, 'segment', '作用段落或镜头', sceneOptions(context.version));
      field(detailFields, 'target', '表达目标', 'input', true);
      select(detailFields, 'mode', '采用方式', Object.entries(MODES));
      const replaced = select(detailFields, 'replaced', '原先考虑的技法', []);
      select(detailFields, 'kind', '作用位置', []);
      const time = field(detailFields, 'seconds', '方案中的镜内秒数或停留时长', 'input');
      fields.seconds.type = 'number';
      fields.seconds.min = '0';
      fields.seconds.step = 'any';
      const beforeTime = field(detailFields, 'beforeSeconds', '改前的镜内秒数或停留时长', 'input');
      fields.beforeSeconds.type = 'number';
      fields.beforeSeconds.min = '0';
      fields.beforeSeconds.step = 'any';
      field(detailFields, 'detail', '位置说明', 'input');
      select(detailFields, 'baseline', '改前依据', [['', '提交时的输入'], ...context.versions
        .filter(version => version.id !== context.version.id)
        .map(version => [version.id, new Date(version.created_at * 1000).toLocaleString()])]);
      const baselineSegment = select(detailFields, 'baselineSegment', '改前段落或镜头', []);
      const added = field(detailFields, 'added', '新增旁白，原版本无对应句', 'input');
      fields.added.type = 'checkbox';
      added.className = 'checkbox-label';
      const before = field(detailFields, 'before', '改前', 'textarea', true);
      field(detailFields, 'after', '改后', 'textarea', true);
      const occurrences = ['beforeOccurrence', 'afterOccurrence'].map((key, index) => {
        const label = field(detailFields, key, index ? '改后摘录出现次序（重复时填写）' : '改前摘录出现次序（重复时填写）', 'input');
        fields[key].type = 'number';
        fields[key].min = '1';
        fields[key].max = '100';
        return label;
      });
      field(detailFields, 'decision', '采用理由', 'textarea', true);
      field(detailFields, 'relationship', '必须保留的关系', 'input', true);
      field(detailFields, 'parameters', '可调参数', 'input');
      form.append(basic, details);

      function updateBaseline() {
        const baseline = context.versions.find(version => version.id === fields.baseline.value);
        baselineSegment.hidden = !baseline || fields.baseline.disabled;
        options(fields.baselineSegment, sceneOptions(baseline));
      }
      function updatePosition() {
        const script = fields.stage.value === 'script';
        const isNew = script && fields.added.checked;
        time.hidden = script || !['cut', 'narration_cue', 'hold'].includes(fields.kind.value);
        beforeTime.hidden = time.hidden;
        fields.seconds.required = !time.hidden;
        added.hidden = !script;
        before.hidden = isNew;
        fields.before.required = !isNew;
        occurrences[0].hidden = !script || isNew;
        occurrences[1].hidden = !script;
        fields.baseline.disabled = isNew;
        replaced.hidden = fields.mode.value !== 'technique_switch';
        updateBaseline();
      }
      function updateStage() {
        const stage = fields.stage.value;
        const techniques = offered.filter(technique => technique.library === stage);
        options(fields.technique, techniques.map(technique => [technique.id, technique.title]));
        options(fields.replaced, techniques.map(technique => [technique.id, technique.title]));
        options(fields.kind, Object.entries(POSITIONS[stage] ?? {}));
        fields.before.placeholder = stage === 'script' ? '从原稿或基准方案复制原句' : '填写原镜头、切点或布局';
        fields.after.placeholder = stage === 'script' ? '从当前方案复制采用后的原句' : '填写调整后的镜头、切点或布局';
        updatePosition();
      }
      fields.stage.addEventListener('change', updateStage);
      fields.kind.addEventListener('change', updatePosition);
      fields.mode.addEventListener('change', updatePosition);
      fields.baseline.addEventListener('change', updateBaseline);
      fields.added.addEventListener('change', updatePosition);
      updateStage();
      usagePayload = () => {
        const payload = { stage: value('stage'), technique_id: value('technique'), mode: value('mode'),
          target: value('target'), position: { segment_id: value('segment'), kind: value('kind') },
          after: value('after'), decision: value('decision'), core_relationship: value('relationship') };
        if (!before.hidden) payload.before = value('before');
        if (!occurrences[0].hidden && value('beforeOccurrence')) payload.before_occurrence = Number(value('beforeOccurrence'));
        if (!occurrences[1].hidden && value('afterOccurrence')) payload.position.occurrence = Number(value('afterOccurrence'));
        if (value('detail')) payload.position.detail = value('detail');
        if (!time.hidden && value('seconds')) payload.position.seconds = Number(value('seconds'));
        if (!beforeTime.hidden && value('beforeSeconds')) payload.before_seconds = Number(value('beforeSeconds'));
        if (!replaced.hidden) payload.replaced_technique_id = value('replaced');
        if (value('parameters')) payload.adjustable_parameters = value('parameters');
        if (!fields.baseline.disabled && value('baseline')) {
          payload.baseline_plan_version_id = value('baseline');
          payload.baseline_segment_id = value('baselineSegment');
        }
        return payload;
      };
    }
    select(evidenceFields, 'evidenceKind', '证据类型', [['', record ? '请选择' : '待验证'], ['source_observation', '原片观察'],
      ['original_reproduction', '原题复现'], ['transfer', '异题材验证'], ['production_comparison', '制作对照']]);
    fields.evidenceKind.required = Boolean(record);
    field(evidenceFields, 'scope', '验证范围', 'input');
    field(evidenceFields, 'reference', '证据位置或片段', 'input');
    field(evidenceFields, 'finding', '观察结果', 'textarea');
    select(evidenceFields, 'verdict', '验证结论', Object.entries(VERDICTS));
    field(evidenceFields, 'revision', '适用条件修正建议', 'textarea');
    const actions = node('div');
    actions.className = 'explanation-actions';
    const submitLabel = record ? '保存验证摘要' : '保存这条';
    const submit = node('button', submitLabel);
    submit.type = 'submit';
    submit.className = 'button secondary';
    const remove = node('button', record ? '取消' : '移除草稿');
    remove.type = 'button';
    remove.className = 'text-button';
    remove.addEventListener('click', () => {
      if (!remove.disabled) discard();
    });
    actions.append(submit, remove);
    const note = node('p');
    note.className = 'field-note';
    note.setAttribute('role', 'status');
    form.append(evidence, actions, note);

    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (submit.disabled || mounted !== context) return;
      const evidenceData = value('evidenceKind') ? { kind: value('evidenceKind'), scope: value('scope'),
        reference: value('reference'), finding: value('finding'), verdict: value('verdict') } : undefined;
      if (evidenceData && !(evidenceData.scope && evidenceData.finding && evidenceData.reference)) {
        evidence.open = true;
        note.textContent = '请填写验证范围、证据位置和观察结果。';
        return;
      }
      if (record && !evidenceData) return;
      const body = record ? {} : usagePayload();
      if (evidenceData) body.evidence = evidenceData;
      if (value('revision')) body.condition_revision = value('revision');
      const url = record ? `${context.url}/${encodeURIComponent(record.id)}/evidence` : context.url;
      submit.disabled = remove.disabled = true;
      form.inert = true;
      submit.textContent = '正在保存…';
      try {
        const updated = await request(url, { method: 'POST', body });
        if (mounted === context) save(updated);
      } catch (error) {
        if (mounted !== context) return;
        if (!record && ERRORS[error?.code]) details.open = true;
        note.textContent = ERRORS[error?.code] || '采用记录保存失败。请核对填写内容后重试。';
      } finally {
        form.inert = false;
        submit.disabled = remove.disabled = false;
        submit.textContent = submitLabel;
      }
    });
    return { form, firstField: record ? fields.evidenceKind : fields.stage };
  }

  function mount(context) {
    mounted = context;
    const offered = context.version.offered_narrative_wikiskills ?? [];
    const decisions = [...narrativeDecisions(context.version, offered), ...stagedDecisions(context.version),
      ...animationDecisions(context.version)];
    const references = providedReferences(context.version, offered);
    const registration = node('details');
    registration.append(node('summary', '手动登记采用'));
    registration.hidden = true;
    const records = node('ul');
    records.className = 'wikiskill-usage-records';
    records.hidden = true;
    const drafts = node('div');
    const add = node('button', '+ 添加一条采用记录');
    add.type = 'button';
    add.className = 'button secondary';
    add.hidden = !offered.length;
    const loadNote = node('p', '正在读取采用记录。');
    loadNote.className = 'field-note';
    loadNote.setAttribute('role', 'status');
    const saveNote = node('p');
    saveNote.className = 'field-note';
    saveNote.setAttribute('role', 'status');
    registration.append(drafts, add, saveNote, records);

    content.replaceChildren();
    if (decisions.length) {
      const planned = node('ul');
      planned.append(...decisions);
      content.append(node('h4', '策划选用'), planned);
    } else {
      content.append(node('p', '本方案暂无策划选用记录。', 'field-note'));
    }
    content.append(loadNote);
    if (references) content.append(references);
    content.append(registration);

    const entries = new Map();
    function renderRecord(row, open = false) {
      const item = node('li');
      const view = node('details');
      view.open = open;
      item.append(view);
      const shot = scenes(context.version).findIndex(scene => scene.segment_id === row.position.segment_id) + 1;
      const seconds = row.position.seconds === undefined ? '' : ` · 方案镜内 ${row.position.seconds} 秒`;
      const timecode = row.position.project_seconds === undefined ? '' : ` · 方案全片 ${row.position.project_seconds} 秒`;
      const observations = [row, ...(row.evidence_updates ?? [])].flatMap(update => {
        const proof = update.evidence;
        return [proof && `${VERDICTS[proof.verdict]} · ${proof.scope} · ${proof.finding} · ${proof.reference}`, update.condition_revision].filter(Boolean);
      });
      view.append(node('summary',
        `第 ${shot} 段 · ${positionLabel(row.position)}${seconds}${timecode} · ${MODES[row.mode]} · ${row.technique.title}`));
      const lines = [
        `改前  ${row.before ?? '新增旁白'}`, `改后  ${row.after}`, row.decision,
        row.before_seconds === undefined ? '' : `改前位置  ${row.before_seconds} 秒`,
        `表达目标  ${row.target}`, `保留关系  ${row.core_relationship}`,
        row.position.detail, row.adjustable_parameters && `可调参数  ${row.adjustable_parameters}`,
        row.replaced_technique && `原先考虑  ${row.replaced_technique.title}`,
        ...(observations.length ? observations : ['待验证']),
      ];
      for (const line of lines.filter(Boolean)) view.append(node('p', line));
      const addEvidence = node('button', '补记验证');
      addEvidence.type = 'button';
      addEvidence.className = 'text-button';
      addEvidence.addEventListener('click', () => {
        if (addEvidence.hidden) return;
        addEvidence.hidden = true;
        const { form, firstField } = usageEditor(context, {
          record: row,
          save(updated) {
            const refreshed = renderRecord(updated, true);
            entries.set(updated.id, refreshed);
            item.replaceWith(refreshed);
            saveNote.textContent = '已补记验证。';
            refreshed.querySelector('summary')?.focus();
          },
          discard() {
            form.remove();
            addEvidence.hidden = false;
            addEvidence.focus();
          },
        });
        view.append(form);
        firstField.focus();
      });
      view.append(addEvidence);
      return item;
    }

    add.addEventListener('click', () => {
      const { form, firstField } = usageEditor(context, {
        save(row) {
          const item = renderRecord(row);
          const previous = entries.get(row.id);
          if (previous) previous.replaceWith(item);
          else records.prepend(item);
          entries.set(row.id, item);
          records.hidden = false;
          form.remove();
          saveNote.textContent = '已保存一条采用记录。';
          add.focus();
        },
        discard() {
          form.remove();
          add.focus();
        },
      });
      drafts.append(form);
      firstField.focus();
    });

    request(context.url).then(result => {
      if (mounted !== context) return;
      const rows = result.records ?? [];
      for (const row of rows) {
        const item = renderRecord(row);
        entries.set(row.id, item);
        records.append(item);
      }
      records.hidden = !rows.length;
      registration.hidden = !offered.length && !rows.length;
      loadNote.textContent = '';
    }).catch(() => {
      if (mounted !== context) return;
      loadNote.textContent = '采用记录读取失败。请重新打开此栏。';
      mounted = undefined;
    });
  }

  panel.addEventListener('toggle', () => {
    if (panel.open && selection && !mounted) mount(selection);
  });
  return {
    render(project, version, versions) {
      panel.hidden = !version;
      if (!version) {
        selection = undefined;
        mounted = undefined;
        return;
      }
      const url = `/api/v1/projects/${encodeURIComponent(project.id)}/joint-plan-versions/${encodeURIComponent(version.id)}/wikiskill-usage`;
      if (selection?.url === url) return;
      selection = { url, version, versions };
      mounted = undefined;
      content.replaceChildren();
      if (panel.open) mount(selection);
    },
  };
}
