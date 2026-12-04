const POSITIONS = {
  script: { narration_sentence: '旁白句', information_unit: '信息单元', paragraph: '段落',
    setup: '铺垫句', reveal: '揭晓句', analogy: '类比句' },
  storyboard: { shot: '镜头', cut: '切点', narration_cue: '旁白入点', hold: '停留时长', comparison_layout: '对照布局' },
};
const MODES = { as_is: '原样采用', parameter_adaptation: '参数改编', technique_switch: '换用技法' };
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

  function mount(context) {
    mounted = context;
    const form = node('form');
    const note = node('p');
    note.setAttribute('role', 'status');
    const records = node('ul');
    const fields = {};
    const field = (key, title, type, required = false) => {
      const label = node('label', title);
      const control = node(type);
      control.name = key;
      control.required = required;
      control.maxLength = 1200;
      fields[key] = control;
      label.append(control);
      form.append(label);
      return label;
    };
    const select = (key, title, entries) => {
      const label = field(key, title, 'select');
      options(fields[key], entries);
      return label;
    };
    select('stage', '阶段', [['script', '剧本'], ['storyboard', '分镜与剪辑']]);
    select('technique', '实际采用的技法', []);
    select('mode', '采用方式', Object.entries(MODES));
    const replaced = select('replaced', '原先考虑的技法', []);
    field('target', '表达目标', 'input', true);
    select('segment', '作用段落或镜头', sceneOptions(context.version));
    select('kind', '作用位置', []);
    const time = field('seconds', '方案中的镜内秒数或停留时长', 'input');
    fields.seconds.type = 'number';
    fields.seconds.min = '0';
    fields.seconds.step = 'any';
    const beforeTime = field('beforeSeconds', '改前的镜内秒数或停留时长', 'input');
    fields.beforeSeconds.type = 'number';
    fields.beforeSeconds.min = '0';
    fields.beforeSeconds.step = 'any';
    field('detail', '位置说明', 'input');
    select('baseline', '改前依据', [['', '提交时的输入'], ...context.versions
      .filter(version => version.id !== context.version.id)
      .map(version => [version.id, new Date(version.created_at * 1000).toLocaleString()])]);
    const baselineSegment = select('baselineSegment', '改前段落或镜头', []);
    const before = field('before', '改前', 'textarea', true);
    field('after', '改后', 'textarea', true);
    const added = field('added', '新增旁白，原版本无对应句', 'input');
    fields.added.type = 'checkbox';
    const occurrences = ['beforeOccurrence', 'afterOccurrence'].map((key, index) => {
      const label = field(key, index ? '改后摘录出现次序（重复时填写）' : '改前摘录出现次序（重复时填写）', 'input');
      fields[key].type = 'number';
      fields[key].min = '1';
      fields[key].max = '100';
      return label;
    });
    field('decision', '阶段决定及理由', 'textarea', true);
    field('relationship', '必须保留的关系', 'input', true);
    field('parameters', '可调参数', 'input');
    const usageFields = [...form.children];
    const evidence = node('details');
    evidence.append(node('summary', '验证摘要与条件修正'));
    select('evidenceKind', '证据类型', [['', '待验证'], ['source_observation', '原片观察'],
      ['original_reproduction', '原题复现'], ['transfer', '异题材验证'], ['production_comparison', '制作对照']]);
    field('scope', '验证范围', 'input');
    field('reference', '证据位置或片段', 'input');
    field('finding', '观察结果', 'textarea');
    select('verdict', '验证结论', Object.entries(VERDICTS));
    field('revision', '适用条件修正建议', 'textarea');
    for (const key of ['evidenceKind', 'scope', 'reference', 'finding', 'verdict', 'revision']) {
      evidence.append(fields[key].parentElement);
    }
    form.append(evidence);
    const submit = node('button', '保存采用记录');
    submit.type = 'submit';
    submit.className = 'button secondary';
    const cancelEvidence = node('button', '返回登记采用');
    cancelEvidence.type = 'button';
    cancelEvidence.hidden = true;
    form.append(submit, cancelEvidence);
    content.replaceChildren(note, records, form);

    const offered = context.version.offered_narrative_wikiskills ?? [];
    let addingEvidence;
    function updateStage() {
      const stage = fields.stage.value;
      const techniques = offered.filter(technique => technique.library === stage);
      options(fields.technique, techniques.map(technique => [technique.id, technique.title]));
      options(fields.replaced, techniques.map(technique => [technique.id, technique.title]));
      options(fields.kind, Object.entries(POSITIONS[stage]));
      fields.before.placeholder = stage === 'script' ? '从原稿或基准方案复制原句' : '填写原镜头、切点或布局';
      fields.after.placeholder = stage === 'script' ? '从当前方案复制采用后的原句' : '填写调整后的镜头、切点或布局';
      submit.disabled = techniques.length === 0;
      updatePosition();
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
    function updateBaseline() {
      const baseline = context.versions.find(version => version.id === fields.baseline.value);
      baselineSegment.hidden = !baseline || fields.baseline.disabled;
      options(fields.baselineSegment, sceneOptions(baseline));
    }
    function showRows(rows) {
      records.replaceChildren(...rows.map(row => {
        const item = node('li');
        const shot = scenes(context.version).findIndex(scene => scene.segment_id === row.position.segment_id) + 1;
        const seconds = row.position.seconds === undefined ? '' : ` · 方案镜内 ${row.position.seconds} 秒`;
        const timecode = row.position.project_seconds === undefined ? '' : ` · 方案全片 ${row.position.project_seconds} 秒`;
        const observations = [row, ...(row.evidence_updates ?? [])].flatMap(update => {
          const proof = update.evidence;
          return [proof && `${VERDICTS[proof.verdict]} · ${proof.scope} · ${proof.finding} · ${proof.reference}`,
            update.condition_revision].filter(Boolean);
        });
        const lines = [
          `第 ${shot} 段 · ${positionLabel(row.position)}${seconds}${timecode} · ${MODES[row.mode]} · ${row.technique.title}`,
          `改前  ${row.before ?? '新增旁白'}`, `改后  ${row.after}`, row.decision,
          row.before_seconds === undefined ? '' : `改前位置  ${row.before_seconds} 秒`,
          `表达目标  ${row.target}`, `保留关系  ${row.core_relationship}`,
          row.position.detail, row.adjustable_parameters && `可调参数  ${row.adjustable_parameters}`,
          row.replaced_technique && `原先考虑  ${row.replaced_technique.title}`,
          ...(observations.length ? observations : ['待验证']),
        ];
        for (const line of lines.filter(Boolean)) item.append(node('p', line));
        const addEvidence = node('button', '补记验证');
        addEvidence.type = 'button';
        addEvidence.className = 'text-button';
        addEvidence.addEventListener('click', () => {
          setEvidenceMode(row);
          evidence.scrollIntoView?.({ block: 'nearest' });
          fields.evidenceKind.focus?.();
        });
        item.append(addEvidence);
        return item;
      }));
    }

    const value = key => fields[key].value.trim();
    function setEvidenceMode(row) {
      addingEvidence = row;
      for (const label of usageFields) label.hidden = !!row;
      for (const key of ['target', 'before', 'after', 'decision', 'relationship']) fields[key].required = !row;
      if (row) fields.seconds.required = false;
      else updatePosition();
      fields.evidenceKind.required = !!row;
      cancelEvidence.hidden = !row;
      submit.textContent = row ? '保存验证摘要' : '保存采用记录';
      submit.disabled = row ? false : !offered.some(skill => skill.library === value('stage'));
      if (row) {
        evidence.open = true;
        for (const key of ['evidenceKind', 'scope', 'reference', 'finding', 'revision']) fields[key].value = '';
      }
    }
    cancelEvidence.addEventListener('click', () => setEvidenceMode(undefined));
    fields.stage.addEventListener('change', updateStage);
    fields.kind.addEventListener('change', updatePosition);
    fields.mode.addEventListener('change', updatePosition);
    fields.baseline.addEventListener('change', updateBaseline);
    fields.added.addEventListener('change', updatePosition);
    updateStage();
    updateBaseline();
    let rows = [];
    form.hidden = true;
    note.textContent = '正在读取采用记录。';
    request(context.url).then(result => {
      if (mounted !== context) return;
      rows = result.records ?? [];
      showRows(rows);
      form.hidden = !offered.length;
      note.textContent = rows.length ? '' : offered.length ? '已推荐的技法可在下方登记实际采用。' : '这个方案没有待登记的剧本或分镜技法。';
    }).catch(() => {
      if (mounted === context) note.textContent = '采用记录读取失败。请重新打开此栏。';
    });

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
      if (addingEvidence && !evidenceData) return;
      submit.disabled = true;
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
      if (evidenceData) payload.evidence = evidenceData;
      if (value('revision')) payload.condition_revision = value('revision');
      try {
        const evidenceOnly = !!addingEvidence;
        const url = evidenceOnly ? `${context.url}/${encodeURIComponent(addingEvidence.id)}/evidence` : context.url;
        const body = evidenceOnly ? { evidence: evidenceData, condition_revision: payload.condition_revision } : payload;
        const row = await request(url, { method: 'POST', body });
        if (mounted !== context) return;
        rows = [row, ...rows.filter(previous => previous.id !== row.id)];
        showRows(rows);
        if (evidenceOnly) setEvidenceMode(undefined);
        note.textContent = evidenceOnly ? '已补记验证。' : '已保存这处采用和改动。';
      } catch (error) {
        if (mounted === context) note.textContent = ERRORS[error?.code] || '采用记录保存失败。请核对填写内容后重试。';
      } finally {
        if (mounted === context) submit.disabled = false;
      }
    });
  }

  panel.addEventListener('toggle', () => {
    if (panel.open && selection && !mounted) mount(selection);
    if (!panel.open) mounted = undefined;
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
