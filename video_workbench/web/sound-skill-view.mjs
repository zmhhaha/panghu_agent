const endpoint = '/api/v1/sound-learning/pause-studies';

export function verifiedPauseRecipes(studies) {
  return studies.filter(study => study.decision?.decision === 'approve');
}

export function mountSoundSkillView(list, detail, tools, pagePath) {
  const {element, request, originalLink, evidenceTime, notification, count} = tools;
  let selected = new URLSearchParams(window.location.search).get('id');
  let recipes = [];
  let revision = 0;

  function recipeTitle(recipe) {
    return recipe.source_observation?.candidate?.title || '旁白停顿配方';
  }

  function render() {
    const current = recipes.find(recipe => recipe.id === selected) || recipes[0];
    count.textContent = String(recipes.length);
    detail.setAttribute('aria-busy', 'false');
    detail.replaceChildren();

    const entries = recipes.map(recipe => {
      const button = element('button', '', 'learning-record');
      button.type = 'button';
      button.setAttribute('aria-pressed', String(current?.id === recipe.id));
      button.append(element('strong', recipeTitle(recipe)),
        element('span', recipe.source_observation?.title, 'learning-meta'));
      button.addEventListener('click', () => {
        selected = recipe.id;
        window.history.replaceState(null, '', pagePath('skills', {id: recipe.id}));
        render();
      });
      return button;
    });
    list.replaceChildren(...(entries.length ? entries : [element('p', '暂无已验收的配方。', 'learning-muted')]));
    if (!current) {
      const link = element('a', '前往声音 A/B 对照', 'button secondary');
      link.href = pagePath('validations');
      detail.append(element('p', '在声音 A/B 对照中通过验收的配方会显示在这里。', 'learning-muted'), link);
      return;
    }
    selected = current.id;
    const heading = element('div', '', 'panel-heading learning-view-heading');
    heading.append(element('h2', recipeTitle(current)), element('span', '待制作', 'badge review'));
    detail.append(heading);
    const confirmed = current.confirmation;
    if (confirmed) {
      detail.append(element('p', confirmed.boundary_type + ' · ' + confirmed.before_anchor + ' … '
        + confirmed.after_anchor + ' · ' + confirmed.recipe_total_ms + ' 毫秒'));
    }
    if (current.synthesis?.model) {
      detail.append(element('p', [current.synthesis.model, current.synthesis.voice].filter(Boolean).join(' · '),
        'learning-meta'));
    }
    detail.append(element('h3', '验收结论'), element('p', current.decision.reason, 'learning-whitespace'));
    const links = element('div', '', 'learning-controls');
    if (current.source_observation?.url) {
      const time = evidenceTime({start_seconds: current.source_start_seconds, end_seconds: current.source_end_seconds});
      links.append(originalLink(current.source_observation.url, current.source_start_seconds,
        time ? '回听原片 · ' + time : '回听原片'));
    }
    const comparison = element('a', '查看对照与验收记录', 'button secondary');
    comparison.href = pagePath('validations', {id: current.id});
    links.append(comparison);
    detail.append(links);
  }

  async function refresh() {
    const call = ++revision;
    try {
      const result = await request(endpoint);
      if (call !== revision) return;
      if (!Array.isArray(result.studies)) throw new Error('配方列表格式异常，请刷新后重试。');
      recipes = verifiedPauseRecipes(result.studies);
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
