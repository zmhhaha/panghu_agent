"""Independently frozen framing guidance for new director storyboards."""
import os

from ..contracts import digest


DIRECTOR_FRAMING_GUIDANCE = (
    'First decide what the audience needs to see clearly now and when they should discover it. '
    'Imagine the action from beginning to end and compare compositions for whether viewers can '
    'follow attention, contact and the result. When equally expressive, prefer a composition '
    'with a readable action silhouette and stable occlusion relationships. Preserve intentional '
    'concealment and delayed reveals. Report only chosen views and essential relationships. '
    'Use direction.shots[].camera for viewpoint and field of view, blocking for relative '
    'relationships to preserve, and visual_relation for the change the viewer should understand. '
    'Preserve explicit user camera requirements, narrative intent and performance. '
    'Do not remove important actions, reactions or deliberate occlusion merely to simplify '
    'the composition. Deliver no alternatives or reasoning trace.'
)
DIRECTOR_FRAMING_REVISION = digest(DIRECTOR_FRAMING_GUIDANCE)


def freeze_director_framing(binding):
    """Only call for a new visual task, never for replay or a scoped revision."""
    binding.pop('director_framing_revision', None)
    if os.environ.get('VIDEO_WORKBENCH_DIRECTOR_FRAMING') == '1':
        binding['director_framing_revision'] = DIRECTOR_FRAMING_REVISION
