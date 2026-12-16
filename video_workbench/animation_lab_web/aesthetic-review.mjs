const textField = value => typeof value === 'string' ? value : '';
const AESTHETIC_DIMENSIONS = [
  ['composition', '构图与视觉层次'], ['color_light', '色彩与光影'], ['depth', '空间层次'],
  ['material_detail', '材质与细节'], ['style', '风格统一性'],
];
const AESTHETIC_STATUS = {positive: '表现良好', advisory: '优化建议',
  visible_harm: '可见损害', insufficient_evidence: '证据不足'};

// Keep the model's frame references as text. Only the existing reviewed findings
// carry trusted player coordinates or affect acceptance.
export function renderAestheticReview(doc, assessment, context = '') {
  const dimensions = AESTHETIC_DIMENSIONS.filter(([id]) => {
    const row = assessment?.[id];
    return row && typeof row.status === 'string' && Object.hasOwn(AESTHETIC_STATUS, row.status);
  });
  if (!dimensions.length) return null;
  const part = (tag, value, className = '') => {
    const element = doc.createElement(tag);
    element.className = className;
    if (value) element.textContent = value;
    return element;
  };
  const details = part('details', '', 'technical-details evaluation-context aesthetic-review');
  const counts = ['visible_harm', 'advisory', 'insufficient_evidence', 'positive'].flatMap(status => {
    const count = dimensions.filter(([id]) => assessment[id].status === status).length;
    return count ? [AESTHETIC_STATUS[status] + ' ' + count] : [];
  });
  const summary = part('summary', ['视觉美学评价', context].filter(Boolean).join(' · '));
  summary.append(part('span', counts.join(' · '), 'small muted'));
  details.append(summary, part('p', '美学意见单独记录，验收以业务标准和实际证据为准。', 'small muted'));
  for (const [id, label] of dimensions) {
    const row = assessment[id], section = part('section', '', 'aesthetic-dimension');
    section.append(part('strong', label), part('span', AESTHETIC_STATUS[row.status], 'aesthetic-status ' + row.status));
    const frames = Array.isArray(row.frame_ids) ? row.frame_ids.filter(id => textField(id).trim()) : [];
    if (textField(row.evidence)) section.append(part('p', row.evidence));
    if (textField(row.suggestion).trim()) section.append(part('p', '建议 · ' + row.suggestion));
    if (frames.length) section.append(part('p', '证据帧 · ' + frames.join('、'), 'small muted'));
    details.append(section);
  }
  return details;
}
