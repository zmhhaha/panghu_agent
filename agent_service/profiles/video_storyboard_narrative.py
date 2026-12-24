"""Opt-in narrative thinking for newly frozen director storyboards only."""
from ..contracts import digest

STORYBOARD_NARRATIVE_GUIDANCE = (
    'Consider the film as a developing visual story: what must the viewer notice, understand '
    'or anticipate here, and how does this moment prepare, answer or reframe another segment? '
    'Use the existing communication_objective and visual_relation to make essential information '
    'and meaningful visual relationships readable, including information that speech alone does '
    'not convey. Consider where a held image, a reaction, a purposeful change or room for the '
    'viewer to infer would serve the intention. Let the story determine whether a connection '
    'across segments, a cut, a joke or no added device is useful. Express the chosen intent '
    'concisely in the existing storyboard and direction fields, preserving facts, confirmed cues, '
    'established continuity, explicit user requirements and no-cast requirements.'
)
STORYBOARD_NARRATIVE_REVISION = digest(STORYBOARD_NARRATIVE_GUIDANCE)
