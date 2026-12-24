"""Narrative guidance is frozen only for newly opted-in storyboard work."""
from copy import deepcopy

from agent_service.profiles.video_joint_plan_direction import DIRECTION_REVISION
from agent_service.profiles.video_joint_plan_staged import _creative_prompt
from agent_service.profiles.video_joint_plan_staged_contract import VISUAL_CONTINUITY_INSTRUCTION_REVISION
from agent_service.profiles.video_storyboard_narrative import (
    STORYBOARD_NARRATIVE_GUIDANCE, STORYBOARD_NARRATIVE_REVISION,
)


def test_only_opted_in_director_storyboard_changes_and_old_task_replays():
    old = dict(instruction_revision=VISUAL_CONTINUITY_INSTRUCTION_REVISION,
               direction_revision=DIRECTION_REVISION)
    original = deepcopy(old)
    new = dict(old, storyboard_narrative_revision=STORYBOARD_NARRATIVE_REVISION)
    old_storyboard = _creative_prompt('storyboard', old)
    new_storyboard = _creative_prompt('storyboard', new)
    assert new_storyboard == old_storyboard + '\n' + STORYBOARD_NARRATIVE_GUIDANCE
    for step in ('script', 'narration'):
        assert _creative_prompt(step, new) == _creative_prompt(step, old)
    assert _creative_prompt('storyboard', old) == old_storyboard
    assert old == original
