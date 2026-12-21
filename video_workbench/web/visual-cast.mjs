/** Only the adopted visual plan decides whether formal production needs an actor. */
export function hasNoVisualCast(project) {
  if (project?.workflow_brief_visual_cast === 'none') return true;
  const direction = project?.joint_plan?.direction;
  return !!(project?.joint_plan?.version_id && direction
    && ['direct', 'assets'].includes(direction.depth)
    && !direction.lead?.trim()
    && !direction.plan?.scenes?.some(scene => scene.actor === true));
}
