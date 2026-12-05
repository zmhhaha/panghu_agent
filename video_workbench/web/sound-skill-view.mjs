const skillsEndpoint = '/api/v1/sound-learning/skills';
const recipesEndpoint = '/api/v1/sound-learning/pause-studies';

export function soundSkillId(sourceId, target, candidateIndex) {
  return `${sourceId}-${target}-${candidateIndex}`;
}

export function verifiedPauseRecipes(studies) {
  return studies.filter(study => study.decision?.decision === 'approve');
}

export function mountSoundSkillView(list, detail, tools, pagePath) {
  const {element, request, originalLink, mediaSource, evidenceTime, targetLabels, notification, count} = tools;
  let selected = new URLSearchParams(window.location.search).get('id');
  let entries = [];
  let linkedSkill;
  let revision = 0;

  function recipeTitle(recipe) {
    return recipe.source_observation?.candidate?.title || '旁白停顿配方';
  }

  function appendHeading(title, status, style) {
    const heading = element('div', '', 'panel-heading learning-view-heading');
    heading.append(element('h2', title), element('span', status, `badge ${style}`));
    detail.append(heading);
  }

  function appendEvidence(sourceUrl, span, evidence) {
    if (!sourceUrl) return;
    const time = evidenceTime(span);
    detail.append(originalLink(sourceUrl, span.start_seconds, time ? '回听原片 · ' + time : '回听原片'));
    const media = mediaSource(evidence?.media_url, window.location.origin);
    if (media) {
      const video = /\.(mp4|mov)$/i.test(media.pathname);
      const player = element(video ? 'video' : 'audio', '', 'sound-evidence-media');
      player.src = media.href;
      player.controls = true;
      player.preload = 'none';
      player.setAttribute('aria-label', evidence.label || '原片采样');
      if (video) player.playsInline = true;
      detail.append(player);
    }
  }

  function renderLearnedSkill(skill) {
    appendHeading(skill.title, '未做对照', 'review');
    detail.append(element('p', [targetLabels[skill.target], skill.source_title].filter(Boolean).join(' · '), 'learning-meta'),
      element('p', skill.description, 'learning-whitespace'),
      element('p', skill.target === 'narration' ? '可作为旁白写作与试配参考。' : '可用于制作参考。', 'learning-meta'));
    appendEvidence(skill.source_url, skill, skill.evidence);
    const source = element('a', '查看原片学习记录', 'button secondary');
    source.href = pagePath('sources', {id: skill.source_id});
    const controls = element('div', '', 'learning-controls');
    controls.append(source);
    detail.append(controls);
  }

  function renderRecipe(recipe) {
    appendHeading(recipeTitle(recipe), '已通过对照', 'published');
    const confirmed = recipe.confirmation;
    if (confirmed) {
      detail.append(element('p', confirmed.boundary_type + ' · ' + confirmed.before_anchor + ' … '
        + confirmed.after_anchor + ' · ' + confirmed.recipe_total_ms + ' 毫秒'));
    }
    if (recipe.synthesis?.model) {
      detail.append(element('p', [recipe.synthesis.model, recipe.synthesis.voice].filter(Boolean).join(' · '),
        'learning-meta'));
    }
    detail.append(element('h3', '验收结论'), element('p', recipe.decision.reason, 'learning-whitespace'));
    appendEvidence(recipe.source_observation?.url, {start_seconds: recipe.source_start_seconds,
      end_seconds: recipe.source_end_seconds}, recipe.source_observation?.evidence);
    const comparison = element('a', '查看对照与验收记录', 'button secondary');
    comparison.href = pagePath('validations', {id: recipe.id});
    const controls = element('div', '', 'learning-controls');
    controls.append(comparison);
    detail.append(controls);
  }

  function render() {
    let current = selected ? entries.find(entry => entry.row.id === selected) : entries[0];
    if (!current && selected && linkedSkill?.id === selected) current = {row: linkedSkill};
    count.textContent = String(entries.length);
    detail.setAttribute('aria-busy', 'false');
    detail.replaceChildren();

    const buttons = entries.map(({row, recipe}) => {
      const button = element('button', '', 'learning-record');
      button.type = 'button';
      button.setAttribute('aria-pressed', String(current?.row.id === row.id));
      button.append(element('strong', recipe ? recipeTitle(row) : row.title),
        element('span', recipe ? '已通过对照' : '未做对照', recipe ? 'badge published' : 'badge review'),
        element('span', recipe ? row.source_observation?.title : row.source_title, 'learning-meta'));
      button.addEventListener('click', () => {
        selected = row.id;
        window.history.replaceState(null, '', pagePath('skills', {id: row.id}));
        render();
      });
      return button;
    });
    list.replaceChildren(...(buttons.length ? buttons : [element('p', '暂无收录的声音技法。', 'learning-muted')]));
    if (!current) {
      detail.append(element('p', selected ? '这条技法暂不可查看。' : '原片学习中的候选技法会收录到这里。', 'learning-muted'));
      return;
    }
    selected = current.row.id;
    if (current.recipe) renderRecipe(current.row);
    else renderLearnedSkill(current.row);
  }

  async function refresh() {
    const call = ++revision;
    try {
      const [learning, comparison] = await Promise.all([request(skillsEndpoint), request(recipesEndpoint)]);
      if (call !== revision) return;
      if (!Array.isArray(learning.skills) || !Array.isArray(comparison.studies)) {
        throw new Error('声音技法列表格式异常，请刷新后重试。');
      }
      entries = [
        ...learning.skills.map(row => ({row})),
        ...verifiedPauseRecipes(comparison.studies).map(row => ({row, recipe: true})),
      ];
      const id = selected;
      if (id && /^[0-9a-f]{32}-(?:narration|music|sound_effects)-\d+$/.test(id)
          && !entries.some(entry => entry.row.id === id)) {
        try {
          const skill = await request(skillsEndpoint + '/' + encodeURIComponent(id));
          if (call !== revision) return;
          linkedSkill = skill;
        } catch (error) {
          if (call !== revision) return;
          if (error.status !== 404) throw error;
          linkedSkill = undefined;
        }
      }
      render();
    } catch (error) {
      if (call !== revision) return;
      detail.setAttribute('aria-busy', 'false');
      notification(null, error, error.refreshPage ? () => window.location.reload() : refresh);
    }
  }
  refresh();
  return {refresh};
}
