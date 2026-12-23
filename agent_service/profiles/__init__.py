"""Explicit reviewed implementations; configuration never imports code."""
from .base import ProfileImplementation, ProfileLimits


def implementation_for_binding(policy):
    if policy.name == 'video.joint-plan.v3':
        from .video_joint_plan_mixed import VideoJointPlanMixedProfile
        if policy.execution_binding is None:
            raise ValueError('Missing joint planner execution binding')
        return VideoJointPlanMixedProfile(policy.execution_binding.bundle_revision)
    if policy.name == 'video.animation-film-module.v2':
        from .video_animation_film_module_mixed import FILM_PREVIEW_REVISIONS, VideoAnimationFilmModuleMixedProfile
        if policy.execution_binding is None:
            raise ValueError('Missing film module execution binding')
        from ..skill_tools import FILM_PREVIEW_ENVIRONMENT_NAME, FILM_REVISION_ENVIRONMENT_NAME
        preview = policy.revision in FILM_PREVIEW_REVISIONS
        if ((policy.revision != '1' and not preview)
                or preview != (policy.execution_binding.tool_environment_name == FILM_PREVIEW_ENVIRONMENT_NAME)):
            raise ValueError('Incompatible film module execution binding')
        return VideoAnimationFilmModuleMixedProfile(policy.execution_binding.bundle_revision,
            preview=preview, profile_revision=policy.revision,
            revision_vision=policy.execution_binding.tool_environment_name == FILM_REVISION_ENVIRONMENT_NAME)
    return implementation(policy.name, policy.revision)


def implementation(name, revision='1'):
    if name == 'video.art-studio.v1':
        if revision not in {'1', '2'}:
            raise ValueError('No reviewed profile implementation')
        from .video_art_studio import VideoArtStudioProfile
        return VideoArtStudioProfile(revision)
    if name in {'video.joint-plan-creative.v1', 'video.joint-plan-technical.v1'}:
        if revision != '1':
            raise ValueError('No reviewed profile implementation')
        from .video_joint_plan_staged import VideoJointPlanCreativeProfile, VideoJointPlanTechnicalProfile
        return (VideoJointPlanCreativeProfile() if name == 'video.joint-plan-creative.v1'
                else VideoJointPlanTechnicalProfile())
    if name == 'video.joint-plan.v3':
        from .video_joint_plan_mixed import JOINT_PLAN_TIMEOUT_PROFILE_REVISION, VideoJointPlanMixedProfile
        if revision not in {'1', JOINT_PLAN_TIMEOUT_PROFILE_REVISION}:
            raise ValueError('No reviewed profile implementation')
        return VideoJointPlanMixedProfile()
    if name == 'video.joint-plan-editorial-review.v1':
        if revision != '1':
            raise ValueError('No reviewed profile implementation')
        from .video_joint_plan_editorial import VideoJointPlanEditorialProfile
        return VideoJointPlanEditorialProfile()
    if name == 'video.animation-film-module.v2':
        from .video_animation_film_module_mixed import FILM_PREVIEW_REVISIONS, VideoAnimationFilmModuleMixedProfile
        if revision != '1' and revision not in FILM_PREVIEW_REVISIONS:
            raise ValueError('No reviewed profile implementation')
        return VideoAnimationFilmModuleMixedProfile(preview=revision in FILM_PREVIEW_REVISIONS,
                                                    profile_revision=revision)
    if name == 'video.resource-plan.v2':
        if revision != '1':
            raise ValueError('No reviewed profile implementation')
        from .video_resource_plan_mixed import VideoResourcePlanMixedProfile
        return VideoResourcePlanMixedProfile()
    if name == 'video.picture-learning-review.v2':
        if revision != '1':
            raise ValueError('No reviewed profile implementation')
        from .video_picture_review_v2 import VideoPictureReviewV2Profile
        return VideoPictureReviewV2Profile()
    if name in {'video.reference-learning-author.v1', 'video.reference-learning-review.v1'}:
        from .video_reference_learning import VideoReferenceLearningProfile
        return VideoReferenceLearningProfile(review=name == 'video.reference-learning-review.v1')
    if name in {'video.picture-learning-author.v1', 'video.picture-learning-review.v1'}:
        from .video_picture_learning import VideoPictureLearningProfile
        return VideoPictureLearningProfile(review=name == 'video.picture-learning-review.v1')
    if name == 'video.animation-collaboration.v1':
        from .video_animation_collaboration import VideoAnimationCollaborationProfile
        return VideoAnimationCollaborationProfile()
    if name == 'video.animation-wikiskill-compile.v4':
        from .video_animation_wikiskill_v4 import VideoAnimationWikiSkillV4Profile
        return VideoAnimationWikiSkillV4Profile(profile_revision=revision)
    if name == 'video.animation-wikiskill-compile.v3':
        from .video_animation_wikiskill_v3 import VideoAnimationWikiSkillV3Profile
        return VideoAnimationWikiSkillV3Profile()
    if name == 'video.animation-wikiskill-compile.v2':
        from .video_animation_wikiskill_v2 import VideoAnimationWikiSkillV2Profile
        return VideoAnimationWikiSkillV2Profile()
    if name == 'video.animation-wikiskill-compile.v1':
        from .video_animation_wikiskill import VideoAnimationWikiSkillProfile
        return VideoAnimationWikiSkillProfile()
    if name == 'video.joint-plan.v2':
        from .video_joint_plan_skills import VideoJointPlanSkillsProfile
        return VideoJointPlanSkillsProfile()
    if name == 'video.resource-plan.v1':
        from .video_resource_plan import VideoResourcePlanProfile
        return VideoResourcePlanProfile()
    if name == 'video.animation-manim-recipe.v1':
        from .video_animation_manim_recipe import VideoAnimationManimRecipeProfile
        return VideoAnimationManimRecipeProfile()
    if name == 'video.animation-film-module.v1':
        from .video_animation_film_module import VideoAnimationFilmModuleProfile
        return VideoAnimationFilmModuleProfile()
    if name == 'video.joint-plan.v1':
        from .video_joint_plan import VideoJointPlanProfile
        return VideoJointPlanProfile()
    if name == 'workspace-task.v1':
        from .text import TextProfile
        return TextProfile()
    if name in {'ppt.plan_initial.v1', 'ppt.plan_options.v1', 'ppt.prepare.v1', 'ppt.generate.v1', 'ppt.revise.v1'}:
        from .ppt import PPTProfile
        return PPTProfile(name.split('.')[1])
    if name in {'research.generate.v1', 'research.revise.v1'}:
        from .research import ResearchProfile, ResearchRevisionProfile
        return ResearchProfile() if name == 'research.generate.v1' else ResearchRevisionProfile()
    if name in {'research.plan.v1', 'research.retrieve.v1', 'research.outline.v1', 'research.draft.v1'}:
        from .research_workflow import ResearchWorkflowProfile
        return ResearchWorkflowProfile(name.split('.')[1])
    if name in {'video.storyboard.v1', 'video.scene.v1'}:
        from .video import VideoProfile
        return VideoProfile(name.split('.')[1])
    if name == 'video.motion-plan.v1':
        from .video_motion import VideoMotionProfile
        return VideoMotionProfile()
    if name == 'video.process-plan.v1':
        from .video_process import VideoProcessProfile
        return VideoProcessProfile()
    if name == 'video.explanation-plan.v1':
        from .video_explanation import VideoExplanationProfile
        return VideoExplanationProfile()
    if name == 'video.animation-experiment.v1':
        from .video_animation_experiment import VideoAnimationExperimentProfile
        return VideoAnimationExperimentProfile()
    if name == 'video.animation-observe.v1':
        from .video_animation_review import VideoAnimationObserveProfile
        return VideoAnimationObserveProfile()
    if name == 'video.animation-review.v1':
        from .video_animation_review import VideoAnimationReviewProfile
        return VideoAnimationReviewProfile()
    if name == 'video.animation-review.v2':
        from .video_animation_review import VideoAnimationReviewSequenceProfile
        return VideoAnimationReviewSequenceProfile()
    if name == 'video.animation-review.v3':
        from .video_animation_review import VideoAnimationReviewBatchProfile
        return VideoAnimationReviewBatchProfile()
    if name == 'video.animation-review.v4':
        from .video_animation_review import VideoAnimationReviewInputProfile
        return VideoAnimationReviewInputProfile()
    if name == 'video.animation-create.v2':
        from .video_animation_create import VideoAnimationCreateProfile
        return VideoAnimationCreateProfile()
    if name in {'video.animation-method-author.v1', 'video.animation-method-review.v1'}:
        from .video_animation_method import VideoAnimationMethodProfile
        return VideoAnimationMethodProfile(review=name == 'video.animation-method-review.v1')
    if name in {'video.animation-method-author.v2', 'video.animation-method-review.v2'}:
        from .video_animation_skill_method import VideoAnimationSkillMethodProfile
        return VideoAnimationSkillMethodProfile(review=name == 'video.animation-method-review.v2')
    if name == 'video.animation-production.v1':
        from .video_animation_production import VideoAnimationProductionProfile
        return VideoAnimationProductionProfile()
    if name == 'video.animation-production.v2':
        from .video_animation_production import VideoAnimationFilmProductionProfile
        return VideoAnimationFilmProductionProfile()
    if name == 'video.animation-production.v3':
        from .video_animation_skill_production import VideoAnimationSkillProductionProfile
        return VideoAnimationSkillProductionProfile()
    raise ValueError('No reviewed profile implementation')
