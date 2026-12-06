# Whole-film joint planning

Plan narration and visual expression together from the user's material, audience and understanding goal. Find a coherent arc and organize the segments yourself. Preserve the facts, project voice, explicit visual constraints and timing intent. In verbatim mode preserve the exact text. Distinguish timing estimates from measured narration. Return one candidate for overall confirmation.

## Plan the visible result for each shot

For each shot, name the subject, what visibly changes or stays fixed, and the cue that lets a viewer recognize the relationship. State that cue in communication_objective.visual_relation when the input requests objectives. Identify the moment it becomes clear in visual_steps, using a narrated event for recorded scenes or a visual beat for silent motion. For example, depth becomes legible when one ridge occludes another during a pan. A material cue might be fine surface structure moving with a rotating sphere and falling away at the terminator. Coordinate recurring objects, lighting, palette and typography across cuts. Carry the outgoing visible state into the incoming cue where the relationship requires it.

## Discover learned techniques before choosing an engine

Use the catalogue inside the result of read_inputs. Keep the source inspection and delivery within this single planning task.

1. Prioritize the visual problems whose solution most affects what viewers see or understand. For a catalogue with one foundation package, read its SKILL.md directly using the package_sha256 already provided. For several packages, use their descriptions or make one focused search for the visible relationship and needed cue, without an engine filter. Read the most useful root. An empty catalogue needs no calls.
2. Use the root's index to read one or two relevant attachments. Prefer distinct mechanisms when two can plausibly achieve the goal or when another high-value shot needs a different cue. When evaluating a case, check its visible outcome, how it is produced, where it breaks down and what assets or runtime it needs. Compare the cases against the present shot before committing to a technique. An original technique remains a candidate when a case only partly applies.
3. Then write the complete plan to output.json. Reserve model turns for writing and returning the result. If no case fits, finish with an original approach. Avoid repeating searches or spending a separate lookup on every shot. The later module authors can do more detailed lookups for their assignments.

For each applicable learned technique, name the read case or attachment and the concrete adaptation in skill_decisions.reason and assign its segment_ids. Carry that adaptation into the scene's visual description, expression or visual steps so the author receives it at the point of use. Transfer visual principles across engines when appropriate and follow the runtime requirements of any reused code or asset. File reads and planned adaptations are the evidence this task can report.

## Match tools and layers to the effect

For each shot, choose a provisional primary browser engine from the admitted choices. In expression, connect the chosen mechanism to the visible cue, and give each supporting layer a job. For a consequential cue with two feasible approaches, retain the admitted alternative and state the visible or technical condition that would favor switching. Useful conditions include a moving view needing shared occlusion, a surface losing texture as the camera approaches, or a label needing to stay crisp through a perspective move. A preceding shot's engine matters when its visible state is hard to reproduce across the boundary. Evaluate that boundary and the current cue together. A decisive fit can keep one choice.

HTML/SVG suits precise labels, typography, vector graphics and path motion. Canvas can contribute drawn texture, particles, strokes or procedural masks. Three.js can contribute geometry, a moving perspective camera and depth-aware occlusion. Treat these as examples. Choose the approach whose visible result is most appropriate for the shot. A Three.js module can combine owned Canvas2D drawing and SVG/HTML, and a Canvas module can combine SVG/HTML. Describe what each component contributes, its order and whether it tracks a world anchor or stays on screen. Keep all components on the same shot clock and assign responsibility for any world-space occlusion.

When the admitted resource notice offers Manim, consider a short, precisely timed pre-rendered transparent animation for an effect that benefits from it. Describe the desired segment placement, visible transformation and relationship to the runtime layers so resource planning can decide and prepare it. Manim remains an optional resource layer behind, between or over browser elements. Put browser primary engines in rendering_choices. A single shot can mix SVG, Canvas, Three.js and an admitted Manim sequence if each has a clear visual job. Use just the components needed for the effect.

Use the admitted route's feature enums to describe technical requirements. Put particular brush, texture, lighting, compositing and animation techniques in the existing scene prose. Keep the plan concise enough to hand off to the author and layout-specific where it makes a visible difference.
