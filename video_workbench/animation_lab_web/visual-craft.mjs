// Opt-in learning exercises. Persist the brief and checks in the ordinary
// request, so retries and reviews use the same evidence as the first attempt.
const SKILLS = {
  reveal: ['遮挡转场', '用前景边缘接力揭示场景，保留主体的识别标记。',
    '遮挡物抵达前与离开后，主体识别标记可对照。交界处背景沿遮挡物轮廓截止。'],
  morph: ['形态演化', '从一个轮廓的锚点过渡到另一形态，明确中间态的形状。',
    '起形、中间态和落形有共同锚点，能从中间态辨认前后形状的对应部分。'],
  portal: ['空间穿越', '让同一标志物穿过有厚度的洞口，交代近壁、远壁与出口。',
    '标志物依次处于洞前、洞内、洞后，入口和出口边缘按遮挡关系切断主体。'],
  dolly: ['推拉与视差', '用近、中、远三层表达推近或拉远，给各层安排可追踪的地标。',
    '前景与远景的相对尺度和遮挡关系有可见变化，主角保留可识别轮廓。'],
  pan: ['横移与摇镜', '沿一个方向揭示环境，利用近处掠过物和远处地标区分镜头移动。',
    '三次构图中可核对近远地标的相对位移，画面边缘有物体进出，主体未被截断。'],
  focus: ['景深与焦点', '在不同深度的两个主体间交接清晰区域，保持空间关系。',
    '前景和背景纹理的清晰度主次发生交换，过渡构图仍可辨认两个主体。'],
  glass: ['玻璃', '用边缘厚度、反射和折射表现玻璃。', '透过玻璃的背景有局部偏折，边缘和内部亮度有区别。'],
  water: ['水面', '围绕水面分界安排倒影和波纹。', '倒影与实体对应，在水面边界处中断，波纹改变局部形状。'],
  metal: ['金属', '按照曲率组织镜面高光和暗部。', '转折面有方向不同的高光，遮挡处存在接触暗部。'],
  paper: ['纸张', '以纸纤维、折痕和投影表现厚度。', '折痕两侧受光不同，纸边与下层之间有方向合理的投影。'],
  smoke: ['烟雾', '让半透明烟团具有卷曲边缘和内部密度差。', '可见层叠、薄边与浓核，背景在不同密度下的透出程度有差异。'],
  ink: ['墨迹', '区分湿锋、洇染边缘和干笔留白。', '可辨浓淡变化和不规则渗边，留白保留纸纹。'],
  type: ['中文排版与笔画', '核对原文。按字面重心调整字距，保持偏旁和主笔完整。',
    '原文逐字可读，字距无碰撞或异常断档，边缘字与末笔无裁切。'],
  path: ['沿路径排字', '以一条可读曲线为基线，按弧长安排汉字和标点。',
    '字心沿同一曲线排列，转折处无重叠、倒字和阅读方向突变。'],
  glyph: ['字形与图形互化', '选一笔作为图形的构造线，再回收为完整汉字。',
    '初态能辨认汉字，中间态保留笔画与图形的公共边，收束时文字完整可读。'],
};
const STILL = new Set(['glass','water','metal','paper','smoke','ink','type','path']);

export function craftPlan(keys, duration = null) {
  if (!keys.length) return null;
  const film = duration !== null;
  if (keys.length > 2 || new Set(keys).size !== keys.length ||
      keys.some(key => !Object.hasOwn(SKILLS, key) || (!film && !STILL.has(key)))) {
    throw Error('请选择可用于本次实验的不同技巧');
  }
  if (film && (!Number.isFinite(duration) || duration < 2 || duration > 60)) throw Error('请先填写有效的样片时长');
  const at = fractions => fractions.map(f => +(Math.floor(f * duration * 24) / 24).toFixed(6)).join('、') + ' 秒';
  const checks = [];
  const brief = keys.map((key, index) => {
    const [name, instruction, observation] = SKILLS[key];
    const staticSubject = STILL.has(key);
    const sample = !film ? '' : staticSubject ? at([.3, .7]) : at([.15, .5, .85]);
    const lighting = film && staticSubject && !['type', 'path'].includes(key)
      ? '对照两帧中材质细节与物体边界的位置，标出脱离表面的纹理或高光。' : '';
    checks.push({id: 'craft-' + key, requires_motion: false,
      description: [name, sample, observation, lighting].filter(Boolean).join(' · ')});
    return (index ? '辅助' : '主要') + '技巧「' + name + '」' + instruction + (sample ? ' 在 ' + sample + ' 交代关键状态。' : '');
  });
  if (keys.length === 2) {
    const [main, support] = keys.map(key => SKILLS[key][0]);
    brief.push('两种技巧作用于同一主体。保留各自的识别线索，避免辅助层抢眼或遮挡。'
      + (film ? ' 在 ' + at([.5]) + ' 同时呈现两种技巧并留出各自的可辨部分。' : ''));
    checks.push({id: 'craft-pair', requires_motion: false,
      description: (film ? at([.5]) + ' ' : '') + '能同时指出「' + main + '」和「' + support +
        '」的可见依据，辅助层未意外遮挡主轮廓或关键文字，主要技巧也未掩盖辅助技巧的识别线索。'
        + '逐项核查轮廓、空间层次和对比度，标注可见线索和冲突处。'});
  }
  return {brief: brief.join('\n'), checks};
}

export function extendCraft(body, fields, film) {
  const keys = [fields.craft_primary, fields.craft_secondary].filter(Boolean);
  const plan = craftPlan(keys, film ? body.duration_seconds : null);
  if (!plan) return body;
  const goal = body.goal + '\n' + plan.brief;
  if (goal.length > 8000) throw Error('加上技巧说明后目标超过 8000 字，请缩短内容');
  const criteria = [...(body.criteria ?? []), ...plan.checks.map(item => film ? item : item.description)];
  if (criteria.length > (film ? 16 : 32)) throw Error('验收标准已满，请为技巧留出判据空间');
  return {...body, goal, criteria};
}

export function mountCraft(doc, film) {
  const prefix = film ? 'experiment-' : 'picture-';
  const target = doc.getElementById(prefix + 'goal')?.closest?.('label');
  if (!target?.after) return null;
  const create = (tag, value = '') => { const e = doc.createElement(tag); e.textContent = value; return e; };
  const panel = create('details');
  panel.className = 'form-details';
  panel.append(create('summary', '专项练习 · 单项或两项组合（可选）'));
  const preview = create('div');
  const selectors = ['主要技巧', '辅助技巧'].map((caption, index) => {
    const label = create('label', caption);
    const select = create('select'); select.name = index ? 'craft_secondary' : 'craft_primary';
    const empty = create('option', '不指定'); empty.value = ''; select.append(empty);
    for (const [key,[name]] of Object.entries(SKILLS)) {
      if (!film && !STILL.has(key)) continue;
      const option = create('option', name); option.value = key; select.append(option);
    }
    label.append(select); panel.append(label);
    return select;
  });
  const duration = film && doc.getElementById(prefix + 'duration');
  function refresh() {
    preview.replaceChildren();
    try {
      const plan = craftPlan(selectors.map(node => node.value).filter(Boolean), film ? Number(duration.value) : null);
      if (plan) for (const check of plan.checks) preview.append(create('p', check.description));
    } catch (error) { preview.append(create('p', error.message)); }
  }
  for (const select of selectors) select.addEventListener('change', refresh);
  if (duration) duration.addEventListener('input', refresh);
  panel.append(create('small', '选中后将追加下列画面判据。原有标准保留，连续运动仍需另行核验。'), preview);
  target.after(panel);
  return visible => {
    panel.hidden = !visible;
    panel.open = false;
    for (const selector of selectors) selector.value = '';
    refresh();
  };
}
