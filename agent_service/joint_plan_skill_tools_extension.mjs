// Register the existing animation Skill tools with a technical-planning budget.
import registerSkillTools from './skill_tools_extension.mjs';

const LIMITS = Object.freeze({ skill_search: 1, skill_read: 3 });

export default function (pi) {
  const used = { skill_search: 0, skill_read: 0 };
  registerSkillTools({
    registerTool(tool) {
      if (!Object.hasOwn(LIMITS, tool.name)) {
        throw new Error('joint_plan_skill_tool_unexpected');
      }
      pi.registerTool({
        ...tool,
        async execute(...args) {
          if (used[tool.name] >= LIMITS[tool.name]) {
            throw new Error('joint_plan_skill_lookup_budget_exhausted');
          }
          // Reserve before invoking the tool so concurrent and failed calls
          // consume their slot and cannot exceed the same session-wide limit.
          used[tool.name] += 1;
          return tool.execute(...args);
        },
      });
    },
  });
}
