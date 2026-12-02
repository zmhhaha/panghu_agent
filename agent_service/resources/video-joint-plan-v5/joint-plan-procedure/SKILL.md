# Whole-film joint planning

Plan narration and visual expression together from the user's material, audience and understanding goal. Find a coherent arc and organize the segments yourself. Preserve the facts, project voice, explicit visual constraints and timing intent. In verbatim mode preserve the exact text. Distinguish timing estimates from measured narration. Return one candidate for overall confirmation.

## Plan the visible result for each shot

Identify the action or relationship the viewer should see and the visual cue that will make it legible. Work out where a shot needs realistic form, evolving lighting, surface detail, spatial occlusion, a camera move, precise typography, or a timed transformation. Coordinate recurring objects, lighting, palette and typography across cuts. Connect the outgoing and incoming states where they matter. Use visual action to carry the explanation and text to support it.

## Discover learned techniques before choosing an engine

Use the catalogue inside the result of read_inputs. Keep the source inspection and delivery within this single planning task.

1. Identify the two visual problems where a learned method could make the greatest difference. For a catalogue with one foundation package, read its SKILL.md directly using the package_sha256 already provided. This finds its technique and case attachments without a search. For a catalogue with multiple packages, use their descriptions or make one search by visible effect with no engine filter. Then read the most useful root. An empty catalogue needs no tool calls.
2. Use the root's index to read one or two relevant, named attachments. Request them together if the tool interface supports it. Skip extra lookup when the available results are sufficient. Use visual principles from what you have read, and choose a compatible implementation. The same technique may serve several shots.
3. Then write the complete plan to output.json. Reserve model turns for writing and returning the result. If no case fits, finish with an original approach. Avoid repeating searches or spending a separate lookup on every shot. The later module authors can do more detailed lookups for their assignments.

For each applicable learned technique, identify the shot and the concrete adaptation in skill_decisions. Carry that adaptation into the scene's visual description, expression or visual steps so the author receives the idea at the point of use. Follow the actual runtime requirements of executable examples. Transfer visual principles across engines when appropriate and describe a compatible implementation. Keep observed file reads, planned adaptations and visible results distinct.

## Match tools and layers to the effect

For each shot, select a provisional primary browser engine from the admitted choices. Write in expression which part it will carry and why it suits that particular visual task. When a consequential effect has a viable alternative, retain that admitted primary option and briefly say when the author should switch within the same objective and budget. Simple shots with a decisive fit can keep a single choice.

HTML/SVG suits precise labels, typography, vector graphics and path motion. Canvas can contribute drawn texture, particles, strokes or procedural masks. Three.js can contribute geometry, a moving perspective camera and depth-aware occlusion. Treat these as examples. Choose the approach whose visible result is most appropriate for the shot. A Three.js module can combine owned Canvas2D drawing and SVG/HTML, and a Canvas module can combine SVG/HTML. Describe what each component contributes, its order and whether it tracks a world anchor or stays on screen. Keep all components on the same shot clock and assign responsibility for any world-space occlusion.

When the admitted resource notice offers Manim, consider a short, precisely timed pre-rendered transparent animation for an effect that benefits from it. Describe the desired segment placement, visible transformation and relationship to the runtime layers so resource planning can decide and prepare it. Manim remains an optional resource layer behind, between or over browser elements. Put browser primary engines in rendering_choices. A single shot can mix SVG, Canvas, Three.js and an admitted Manim sequence if each has a clear visual job. Use just the components needed for the effect.

Use the admitted route's feature enums to describe technical requirements. Put particular brush, texture, lighting, compositing and animation techniques in the existing scene prose. Keep the plan concise enough to hand off to the author and layout-specific where it makes a visible difference.
