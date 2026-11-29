"""Frozen content admission adds no alternate task or evaluation protocol."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError
from agent_service.evaluation_skills import freeze
from agent_service.deploy.evaluation_review_task import REVIEW_SKILLS, review_task_matches


@pytest.mark.parametrize('profile,skill_id', REVIEW_SKILLS.items())
def test_review_accepts_only_exact_original_identity_plus_matching_frozen_content(profile, skill_id):
    original = dict(input_sha256='a' * 64)
    task = dict(original, evaluation_skill_binding=freeze(skill_id))
    before = deepcopy(task)
    assert review_task_matches(profile, original, original)
    assert review_task_matches(profile, task, original)
    assert task == before
    assert not review_task_matches(profile, dict(task, input_sha256='b' * 64), original)
    assert not review_task_matches(profile, dict(task, unrelated=True), original)


def test_source_handoff_and_role_are_never_discarded():
    profile = 'video.picture-learning-review.v1'
    original = dict(input_sha256='a' * 64)
    task = dict(original, evaluation_skill_binding=freeze('picture-learning-review'))
    for other in ('video.picture-learning-author.v1', 'video.animation-review.v3',
            'video.picture-learning-review.v2', 'video.animation-method-review.v1'):
        assert not review_task_matches(other, task, original)
    assert not review_task_matches(profile, dict(task, source_handoff={}), original)
    with pytest.raises(ServiceError):
        review_task_matches(profile, dict(task, evaluation_skill_binding=freeze('effect-review')), original)
    task['evaluation_skill_binding']['files']['references/guidance.md'] += '\ncorruption'
    with pytest.raises(ServiceError):
        review_task_matches(profile, task, original)
