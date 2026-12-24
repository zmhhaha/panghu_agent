"""Opt-in, frozen technical planning guidance for action visibility."""
from ..contracts import digest

TECHNICAL_VISIBILITY_GUIDANCE = (
    'Within the selected camera and expressive intention, check front-to-back relationships '
    'as actions approach, make contact and separate. If a prop edge could sever a subject silhouette, '
    'hide a necessary contact point or merge distinct objects, briefly state when the viewer could '
    'misread the action, the relationship to keep clear, and a feasible direction within the original '
    'composition. Preserve intentional occlusion and the author\'s choice of specific actions. '
    'Use existing shot_selections[].implementation concisely, preserving performance guidance '
    'within existing shot and merged-scene limits. If the view makes this impossible, flag the '
    'need for a storyboard revision without changing the shot or timing. With no clear risk, '
    'stay brief and add no template.'
)
TECHNICAL_VISIBILITY_REVISION = digest(TECHNICAL_VISIBILITY_GUIDANCE)
