"""Build the workbench from an exact allowlist and verify any pushed digest.

Run with ``python -m video_workbench.build_image``. ``--context FILE`` only
creates an inspectable TAR; ``--no-push`` builds locally without a release
receipt. No deployment, model call, service credential or Agent runtime is used.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import uuid

from agent_service.build_image import (
    BuildError, PYTHON_BASE, SHA256, VIDEO_FILES, VIDEO_MANIFEST_SHA256,
    checked_directory, evaluation_runtime_resources, immutable_image, local_image, native_platform,
    native_push, read_regular, reset_receipt, tagged_image, unique_pairs,
)


ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = 'video_workbench/Dockerfile'
RESOURCE = 'agent_service/resources/video-workbench-v1/'
# This is a file allowlist, not an extension/directory glob. In particular,
# configuration, credentials, databases, runtime state and deploy code never
# enter the context, even if placed beside application code or web assets.
SOURCE_FILES = frozenset({
    DOCKERFILE,
    'service_auth/__init__.py',
    'video_workbench/__init__.py', 'video_workbench/__main__.py',
    'video_workbench/agent.py', 'video_workbench/app.py', 'video_workbench/config.py',
    'video_workbench/machine_learning_http.py',
    'video_workbench/service.py', 'video_workbench/store.py', 'video_workbench/reconciliation.py',
    'video_workbench/storage_maintenance.py',
    'video_workbench/speech.py', 'video_workbench/audio_store.py',
    'video_workbench/audio_workflow.py', 'video_workbench/media.py',
    'video_workbench/production.py', 'video_workbench/static_render_worker.py',
    'video_workbench/render_metadata.py',
    'video_workbench/explanation_store.py', 'video_workbench/explanation_workflow.py',
    'video_workbench/explanation_gateway.py',
    'video_workbench/motion.py', 'video_workbench/motion_snapshot.py',
    'video_workbench/animation_capabilities.py', 'video_workbench/creative_contract.py',
    'video_workbench/creative_renderer.py', 'video_workbench/creative_snapshot.py',
    'video_workbench/motion_dispatch.py', 'video_workbench/motion_process.py',
    'video_workbench/process_review.py',
    'video_workbench/process_continuity.py', 'video_workbench/process_continuity_review.py',
    'video_workbench/continuity.py', 'video_workbench/continuity_store.py',
    'video_workbench/continuity_snapshot.py', 'video_workbench/continuity_review.py',
    'video_workbench/motion_geometry.py', 'video_workbench/motion_semantic.py',
    'video_workbench/motion_store.py', 'video_workbench/motion_timing.py',
    'video_workbench/motion_workflow.py', 'video_workbench/motion_gateway.py',
    'video_workbench/batch_store.py', 'video_workbench/batch_workflow.py',
    'video_workbench/motion_render_adapter.py',
    'video_workbench/motion_render_service.py', 'video_workbench/motion_render_k8s.py',
    'video_workbench/motion_review.py', 'video_workbench/motion_demo.py',
    'video_workbench/motion_renderer/job.py',
    'video_workbench/requirements.txt',
    'video_workbench/requirements-python2d-renderer.txt',
    'video_workbench/web/index.html', 'video_workbench/web/app.mjs',
    'video_workbench/web/model.mjs', 'video_workbench/web/styles.css',
    'video_workbench/web/duration.mjs',
    'video_workbench/web/python2d-frame-layer.mjs',
    'video_workbench/web/visual-cast.mjs',
    'video_workbench/execution_identity.py',
    'video_workbench/python2d_preview.py',
    'video_workbench/web/explanation.mjs',
    'video_workbench/web/motion.mjs',
    'video_workbench/web/continuity.mjs',
    'video_workbench/web/batch.mjs',
    'agent_service/__init__.py', 'agent_service/client.py',
    'agent_service/contracts.py', 'agent_service/artifacts.py',
    'agent_service/engines.py', 'agent_service/diagnostics.py',
    'agent_service/profiles/__init__.py', 'agent_service/profiles/base.py',
    'agent_service/profiles/video.py', 'agent_service/profiles/video_references.py', RESOURCE + 'manifest.json',
    'agent_service/profiles/video_explanation.py',
    'agent_service/profiles/video_explanation_contract.py',
    'agent_service/profiles/video_motion.py', 'agent_service/profiles/video_motion_contract.py',
    'agent_service/profiles/video_process.py', 'agent_service/profiles/video_process_contract.py',
    'agent_service/profiles/video_animation_experiment.py',
    'agent_service/resources/animation-experiment-v1/manifest.json',
    'agent_service/resources/animation-experiment-v1/CONTRACT.md',
    'agent_service/resources/animation-experiment-v1/LICENSE',
    'agent_service/resources/animation-experiment-v1/animation-procedure/SKILL.md',
    *(RESOURCE + name for name in VIDEO_FILES),
})
# Fixed tracked runtime dependency closure and browser entry points. Keep this
# explicit: runtime state and unreviewed neighboring files must never be packed.
SOURCE_FILES = SOURCE_FILES | frozenset({
    'agent_service/animation_knowledge_contract.py',
    'agent_service/animation_skills_contract.py',
    'agent_service/animation_wikiskill_compact.py',
    'agent_service/animation_wikiskill_contract.py',
    'agent_service/animation_wikiskill_incremental.py',
    'agent_service/canvas_revision.py',
    'agent_service/compilation_large_preflight.py',
    'agent_service/engine_profiles.py',
    'agent_service/evaluation_skills.py',
    'agent_service/execution_budget.py',
    'agent_service/film_revision_evidence.py',
    'agent_service/hermes_client.py',
    'agent_service/input_tools.py',
    'agent_service/layer_program.py',
    'agent_service/learning_source_tools.py',
    'agent_service/learning_source_validation.py',
    'agent_service/manim_resource_contract.py',
    'agent_service/mixed_rendering_contract.py',
    'agent_service/mounts.py',
    'agent_service/narrative_skill_contract.py',
    'agent_service/pi_cage.py',
    'agent_service/picture_learning_tools.py',
    'agent_service/production_continuity.py',
    'agent_service/profiles/evaluation_skill_task.py',
    'agent_service/profiles/ppt.py',
    'agent_service/profiles/ppt_text_layout.py',
    'agent_service/profiles/research.py',
    'agent_service/profiles/research_workflow.py',
    'agent_service/profiles/text.py',
    'agent_service/profiles/video_animation_collaboration.py',
    'agent_service/profiles/video_animation_collaboration_contract.py',
    'agent_service/profiles/video_animation_create.py',
    'agent_service/profiles/video_animation_film_module.py',
    'agent_service/profiles/video_animation_film_module_contract.py',
    'agent_service/profiles/video_animation_film_module_mixed.py',
    'agent_service/profiles/video_animation_film_module_mixed_contract.py',
    'agent_service/profiles/video_animation_film_module_spatial.py',
    'agent_service/profiles/video_animation_manim_contract.py',
    'agent_service/profiles/video_animation_manim_recipe.py',
    'agent_service/profiles/video_animation_method.py',
    'agent_service/profiles/video_animation_production.py',
    'agent_service/profiles/video_animation_production_contract.py',
    'agent_service/profiles/video_animation_review.py',
    'agent_service/profiles/video_animation_skill_method.py',
    'agent_service/profiles/video_animation_skill_production.py',
    'agent_service/profiles/video_animation_skill_production_contract.py',
    'agent_service/profiles/video_animation_wikiskill.py',
    'agent_service/profiles/video_animation_wikiskill_v2.py',
    'agent_service/profiles/video_animation_wikiskill_v3.py',
    'agent_service/profiles/video_animation_wikiskill_v4.py',
    'agent_service/profiles/native_output.py',
    'agent_service/profiles/video_art_studio.py',
    'agent_service/profiles/video_joint_plan.py',
    'agent_service/profiles/video_joint_plan_contract.py',
    'agent_service/profiles/video_joint_plan_direction.py',
    'agent_service/profiles/video_storyboard_narrative.py',
    'agent_service/profiles/video_director_framing.py',
    'agent_service/profiles/video_joint_plan_editorial.py',
    'agent_service/profiles/video_joint_plan_mixed.py',
    'agent_service/profiles/video_joint_plan_mixed_contract.py',
    'agent_service/profiles/video_joint_plan_recording_contract.py',
    'agent_service/profiles/video_joint_plan_silent_contract.py',
    'agent_service/profiles/video_joint_plan_skills.py',
    'agent_service/profiles/video_joint_plan_staged.py',
    'agent_service/profiles/video_joint_plan_staged_contract.py',
    'agent_service/profiles/video_technical_visibility.py',
    'agent_service/profiles/video_joint_plan_segment_revision.py',
    'agent_service/profiles/video_joint_plan_staged_scenes.py',
    'agent_service/profiles/video_learning_source_handoff.py',
    'agent_service/profiles/video_picture_learning.py',
    'agent_service/profiles/video_picture_review_v2.py',
    'agent_service/profiles/video_reference_learning.py',
    'agent_service/profiles/video_resource_plan.py',
    'agent_service/profiles/video_resource_plan_contract.py',
    'agent_service/profiles/video_python2d_contract.py',
    'agent_service/profiles/video_resource_plan_mixed.py',
    'agent_service/profiles/video_resource_plan_mixed_contract.py',
    'agent_service/reference_learning_tools.py',
    'agent_service/reference_observation_contract.py',
    'agent_service/research_context_view.py',
    'agent_service/scene_space_contract.py',
    'agent_service/skill_tool_evidence.py',
    'agent_service/skill_tools.py',
    'agent_service/spatial_rendering_contract.py',
    'agent_service/staging.py',
    'agent_service/video_shot_objective.py',
    'agent_service/visual_review_findings.py',
    'pi_worker/research_tools/bridge.py',
    'pi_worker/research_tools/prompt.py',
    'pi_worker/research_tools/schemas.py',
    'pi_worker/research_tools/transport.py',
    'pi_worker/research_tools/validation.py',
    'scientific_agent/__init__.py',
    'scientific_agent/academic_observations.py',
    'scientific_agent/pi_citations.py',
    'scientific_agent/pi_contracts.py',
    'scientific_agent/pi_revision_validation.py',
    'scientific_agent/pi_sections.py',
    'scientific_agent/retrieval_guidance.py',
    'scientific_agent/workflow_contracts.py',
    'scientific_agent/writing_requirements.py',
    'tools/academic/__init__.py',
    'tools/academic/http_client.py',
    'tools/academic/models.py',
    'tools/academic/providers.py',
    'tools/academic/query.py',
    'tools/academic/search.py',
    'video_workbench/alignment_assets.py',
    'video_workbench/alignment_lab.py',
    'video_workbench/alignment_zipformer.py',
    'video_workbench/animation_authoring_tools.py',
    'video_workbench/animation_creation_http.py',
    'video_workbench/animation_creation_policy.py',
    'video_workbench/animation_creation_selection.py',
    'video_workbench/animation_creation_service.py',
    'video_workbench/animation_experiment_definitions.py',
    'video_workbench/animation_experiments.py',
    'video_workbench/animation_lab_model.py',
    'video_workbench/animation_method_http.py',
    'video_workbench/animation_method_production.py',
    'video_workbench/animation_motion_evidence.py',
    'video_workbench/animation_motion_flow.py',
    'video_workbench/animation_observation.py',
    'video_workbench/animation_polish.py',
    'video_workbench/animation_review_gateway.py',
    'video_workbench/animation_revision_store.py',
    'video_workbench/animation_runtime_capabilities.py',
    'video_workbench/animation_skill_compatibility.py',
    'video_workbench/animation_skill_production.py',
    'video_workbench/animation_wikiskill_production.py',
    'video_workbench/animejs_library.py',
    'video_workbench/art_agent.py',
    'video_workbench/art_library.py',
    'video_workbench/audio_word_alignment_http.py',
    'video_workbench/candidate_recording.py',
    'video_workbench/candidate_recording_review.py',
    'video_workbench/canvas_budget.py',
    'video_workbench/canvas_candidates.py',
    'video_workbench/canvas_commission.py',
    'video_workbench/canvas_continuity.py',
    'video_workbench/canvas_director.py',
    'video_workbench/canvas_publication.py',
    'video_workbench/canvas_review.py',
    'video_workbench/character_motion_review.py',
    'video_workbench/canvas_revision.py',
    'video_workbench/canvas_supplement.py',
    'video_workbench/catalog_history.py',
    'video_workbench/character_acting.py',
    'video_workbench/character_art.py',
    'video_workbench/character_author.py',
    'video_workbench/character_drawing.py',
    'video_workbench/character_pixel_media.py',
    'video_workbench/character_quality.py',
    'video_workbench/character_rehearsal.py',
    'video_workbench/character_rig.py',
    'video_workbench/character_story.py',
    'video_workbench/character_studies.py',
    'video_workbench/character_studies_http.py',
    'video_workbench/character_studio.py',
    'video_workbench/character_style.py',
    'video_workbench/creative_film_module_contract.py',
    'video_workbench/creative_method_contract.py',
    'video_workbench/creative_skill_contract.py',
    'video_workbench/direction_studio.py',
    'video_workbench/evaluation_skill_delivery.py',
    'video_workbench/film_appearance_context.py',
    'video_workbench/film_authoring_resources.py',
    'video_workbench/film_python2d_resources.py',
    'video_workbench/film_composition_library.py',
    'video_workbench/film_pose_library.py',
    'agent_service/film_pose.py',
    'video_workbench/motion_renderer/film_pose.mjs',
    'video_workbench/film_creation_store.py',
    'video_workbench/generated_image_batch.py',
    'video_workbench/generated_image_budget.py',
    'video_workbench/generated_image_placement.py',
    'video_workbench/generated_image_planning.py',
    'video_workbench/generated_image_store.py',
    'video_workbench/generated_image_producer.py',
    'video_workbench/generated_image_processing.py',
    'video_workbench/generated_image_review.py',
    'video_workbench/film_author_autonomy.py',
    'video_workbench/film_creation_workflow.py',
    'video_workbench/film_cut_placement.py',
    'video_workbench/film_direction.py',
    'video_workbench/film_module_gateway.py',
    'video_workbench/film_preview_config.py',
    'video_workbench/film_production_assembly.py',
    'video_workbench/film_production_config.py',
    'video_workbench/film_production_hosts.py',
    'video_workbench/film_render_adapter.py',
    'video_workbench/gpu_render_client.py',
    'video_workbench/gpu_render_protocol.py',
    'video_workbench/film_review_client.py',
    'video_workbench/film_review_proxy.py',
    'video_workbench/film_review_proxy_http.py',
    'video_workbench/film_source_runtime_admission.py',
    'video_workbench/film_source_runtime_admission_export_settings.py',
    'video_workbench/film_source_runtime_admission_recorded.py',
    'video_workbench/formal_drawing_libraries.py',
    'video_workbench/formal_timeline_sampling.py',
    'video_workbench/formal_timeline_windows.py',
    'video_workbench/formal_workflow.py',
    'video_workbench/gpu_speech.py',
    'video_workbench/history_media.py',
    'video_workbench/hyperframes_film_audio.py',
    'video_workbench/hyperframes_film_browser.py',
    'video_workbench/hyperframes_film_execution.py',
    'video_workbench/hyperframes_film_export.py',
    'video_workbench/hyperframes_film_k8s.py',
    'video_workbench/hyperframes_film_limits.py',
    'video_workbench/hyperframes_film_project.py',
    'video_workbench/hyperframes_film_snapshot.py',
    'video_workbench/ink_landscape_library.py',
    'video_workbench/joint_plan_editorial_gateway.py',
    'video_workbench/joint_plan_editorial_review.py',
    'video_workbench/joint_plan_editorial_stages.py',
    'video_workbench/joint_plan_gateway.py',
    'video_workbench/joint_plan_store.py',
    'video_workbench/whole_film_direction.py',
    'video_workbench/whole_film_delivery.py',
    'video_workbench/joint_plan_workflow.py',
    'video_workbench/learning_catalog_page.py',
    'video_workbench/learning_drawing_libraries.py',
    'video_workbench/learning_library_pages.py',
    'video_workbench/learning_review_reliability.py',
    'video_workbench/manim_film_admission.py',
    'video_workbench/manim_film_resource_http.py',
    'video_workbench/manim_film_resource_service.py',
    'video_workbench/manim_generated_assets.py',
    'video_workbench/manim_method_coordinator.py',
    'video_workbench/manim_method_resources.py',
    'video_workbench/manim_resource.py',
    'video_workbench/manim_resource_job.py',
    'video_workbench/mixed_rendering.py',
    'video_workbench/narration_continuity.py',
    'video_workbench/narration_review.py',
    'video_workbench/narration_triage.py',
    'video_workbench/narrator_acoustics.py',
    'video_workbench/narrative_learning_engine.py',
    'video_workbench/narrative_checkpoints.py',
    'video_workbench/narrative_storyboard_motion.py',
    'video_workbench/learning_motion.py',
    'video_workbench/narrative_learning_http.py',
    'video_workbench/narrative_learning_media.py',
    'video_workbench/narrative_learning_service.py',
    'video_workbench/narrative_production.py',
    'video_workbench/narrative_release_content.py',
    'video_workbench/narrative_runtime.py',
    'video_workbench/native_sampling.py',
    'video_workbench/picture_learning_gateway.py',
    'video_workbench/picture_learning_http.py',
    'video_workbench/picture_learning_store.py',
    'video_workbench/picture_review_transport_budget.py',
    'video_workbench/production_animatic.py',
    'video_workbench/production_animatic_render.py',
    'video_workbench/production_clip_review.py',
    'video_workbench/production_compositor.py',
    'video_workbench/production_corrective_registration.py',
    'video_workbench/production_engine_comparisons.py',
    'video_workbench/production_export_retry.py',
    'video_workbench/production_film_context.py',
    'video_workbench/production_git_preview_http.py',
    'video_workbench/production_git_preview_render.py',
    'video_workbench/production_git_previews.py',
    'video_workbench/production_layer_producers.py',
    'video_workbench/production_layer_revision.py',
    'video_workbench/production_layer_team.py',
    'video_workbench/production_layers.py',
    'video_workbench/production_media_diagnostics.py',
    'video_workbench/production_module_completion.py',
    'video_workbench/production_module_reuse.py',
    'video_workbench/production_overlays.py',
    'video_workbench/production_prefabs.py',
    'video_workbench/production_preview_choice.py',
    'video_workbench/production_recording_reuse.py',
    'video_workbench/recorded_preparation_retry.py',
    'video_workbench/production_correction_retry.py',
    'video_workbench/production_review_retry.py',
    'video_workbench/production_context_review.py',
    'video_workbench/production_original_review.py',
    'video_workbench/production_spatial_followup.py',
    'video_workbench/production_directed_redraw.py',
    'video_workbench/production_directed_redraw_legacy.py',
    'video_workbench/production_review_grid.py',
    'video_workbench/production_revision_grid.py',
    'video_workbench/production_coverage_review.py',
    'video_workbench/production_review_pair.py',
    'video_workbench/production_reference_review.py',
    'video_workbench/production_strength_review.py',
    'video_workbench/production_recovery_http.py',
    'video_workbench/production_references.py',
    'video_workbench/production_refinement_driver.py',
    'video_workbench/production_refinement_http.py',
    'video_workbench/production_refinement_service.py',
    'video_workbench/production_creative_revision.py',
    'video_workbench/production_refinement_workflow.py',
    'video_workbench/production_resource_stage.py',
    'video_workbench/production_review_findings.py',
    'video_workbench/production_review_geometry.py',
    'video_workbench/production_review_passes.py',
    'video_workbench/production_revision_budgets.py',
    'video_workbench/production_revision_diff.py',
    'video_workbench/production_revision_evidence.py',
    'video_workbench/production_revision_selection.py',
    'video_workbench/production_run_store.py',
    'video_workbench/production_shot_pipeline.py',
    'video_workbench/production_run_workflow.py',
    'video_workbench/production_selection_http.py',
    'video_workbench/production_sequence_store.py',
    'video_workbench/production_shot_previews.py',
    'video_workbench/production_local_preview.py',
    'video_workbench/production_creative_evidence.py',
    'video_workbench/production_shot_sampling.py',
    'video_workbench/production_shot_scope.py',
    'video_workbench/production_status_http.py',
    'video_workbench/production_task_execution.py',
    'video_workbench/production_task_split.py',
    'video_workbench/production_tasks.py',
    'video_workbench/production_terminal_module_retry.py',
    'video_workbench/production_terminal_dispatch.py',
    'video_workbench/production_timeline.py',
    'video_workbench/production_timeline_review.py',
    'video_workbench/production_word_keywords.py',
    'video_workbench/production_workspace.py',
    'video_workbench/production_workspace_git.py',
    'video_workbench/project_catalog.py',
    'video_workbench/project_catalog_git.py',
    'video_workbench/project_lifecycle.py',
    'video_workbench/python2d_renderer.py',
    'video_workbench/python2d_resource.py',
    'video_workbench/python2d_production.py',
    'video_workbench/recording_adoption.py',
    'video_workbench/recording_evidence.py',
    'video_workbench/remote_reference_media.py',
    'video_workbench/resource_placement.py',
    'video_workbench/resource_plan.py',
    'video_workbench/resource_plan_store.py',
    'video_workbench/resource_plan_workflow.py',
    'video_workbench/resource_planning_coordinator.py',
    'video_workbench/resource_planning_gateway.py',
    'video_workbench/resource_producer_catalog.py',
    'video_workbench/scene_review_canonicalization.py',
    'video_workbench/scene_review_continuation.py',
    'video_workbench/scene_review_reliability.py',
    'video_workbench/scene_source_import.py',
    'video_workbench/scene_source_import_resume.py',
    'video_workbench/scene_source_import_resume_window.py',
    'video_workbench/scene_space_budget.py',
    'video_workbench/scene_space_capture.py',
    'video_workbench/scene_space_learning.py',
    'video_workbench/scene_space_plan.py',
    'video_workbench/scene_space_preview.py',
    'video_workbench/scene_space_production.py',
    'video_workbench/scene_space_render_http.py',
    'video_workbench/scene_space_store.py',
    'video_workbench/skill_production_gateway.py',
    'video_workbench/sound_learning_engine.py',
    'video_workbench/sound_learning_http.py',
    'video_workbench/sound_learning_media.py',
    'video_workbench/sound_learning_runtime.py',
    'video_workbench/sound_learning_service.py',
    'video_workbench/sound_pause_audio.py',
    'video_workbench/sound_pause_http.py',
    'video_workbench/sound_pause_service.py',
    'video_workbench/sound_reference_audio.py',
    'video_workbench/sound_reference_comparison_http.py',
    'video_workbench/sound_reference_comparison_service.py',
    'video_workbench/sound_reference_subtitles.py',
    'video_workbench/spatial_plan_repair.py',
    'video_workbench/spatial_rendering_route.py',
    'video_workbench/spatial_three_library.py',
    'video_workbench/staged_draft_evidence.py',
    'video_workbench/staged_narration_cues.py',
    'video_workbench/staged_plan_facts.py',
    'video_workbench/staged_plan_reuse.py',
    'video_workbench/segment_storyboard_revision.py',
    'video_workbench/creative_inheritance.py',
    'video_workbench/staged_plan_sound_references.py',
    'video_workbench/staged_preview_evidence.py',
    'video_workbench/staged_production_reuse.py',
    'video_workbench/staged_silent_candidate.py',
    'video_workbench/video_learning_http.py',
    'video_workbench/visual_planning.py',
    'video_workbench/visual_reference.py',
    'video_workbench/visual_sampling.py',
    'video_workbench/visual_sampling_http.py',
    'video_workbench/visual_sampling_incremental.py',
    'video_workbench/web/canvas-candidate-controls.mjs',
    'video_workbench/web/canvas-continuity-controls.mjs',
    'video_workbench/web/canvas-revision-controls.mjs',
    'video_workbench/web/catalog-history.mjs',
    'video_workbench/web/character-studies.mjs',
    'video_workbench/web/film-direction.mjs',
    'video_workbench/web/git-previews.mjs',
    'video_workbench/web/joint-plan.mjs',
    'video_workbench/web/learning-libraries.css',
    'video_workbench/web/learning-libraries.mjs',
    'video_workbench/web/narration-triage.mjs',
    'video_workbench/web/production-layer-panel.mjs',
    'video_workbench/web/production-runs.mjs',
    'video_workbench/web/production-local-previews.mjs',
    'video_workbench/web/production-selection.mjs',
    'video_workbench/web/production-workflow.mjs',
    'video_workbench/web/project-management.mjs',
    'video_workbench/web/recording-first.mjs',
    'video_workbench/web/refinements.mjs',
    'video_workbench/web/script-learning.html',
    'video_workbench/web/sound-learning-request.mjs',
    'video_workbench/web/sound-learning.html',
    'video_workbench/web/sound-learning.mjs',
    'video_workbench/web/sound-pause-review.html',
    'video_workbench/web/sound-pause-review.mjs',
    'video_workbench/web/sound-pause.mjs',
    'video_workbench/web/sound-reference-comparison.mjs',
    'video_workbench/web/sound-skill-view.mjs',
    'video_workbench/web/storyboard-learning.html',
    'video_workbench/web/wikiskill-targets.css',
    'video_workbench/web/wikiskill-targets.mjs',
    'video_workbench/web/wikiskill-usage.mjs',
    'video_workbench/web/word-alignment.mjs',
    'video_workbench/wikiskill_animation_targets.py',
    'video_workbench/wikiskill_targets.py',
    'video_workbench/wikiskill_usage.py',
    'video_workbench/wikiskill_video_catalog.py',
    'video_workbench/word_alignment.py',
})
SOURCE_FILES = SOURCE_FILES | frozenset({
    'agent_service/resources/evaluation-skill-recipes-v1.json',
    'agent_service/resources/evaluation-skills-v1/capability-review/SKILL.md',
    'agent_service/resources/evaluation-skills-v1/capability-review/provenance.json',
    'agent_service/resources/evaluation-skills-v1/capability-review/references/guidance.md',
    'agent_service/resources/evaluation-skills-v1/catalog.json',
    'agent_service/resources/evaluation-skills-v1/effect-review/SKILL.md',
    'agent_service/resources/evaluation-skills-v1/effect-review/provenance.json',
    'agent_service/resources/evaluation-skills-v1/effect-review/references/guidance.md',
    'agent_service/resources/evaluation-skills-v1/picture-learning-review/SKILL.md',
    'agent_service/resources/evaluation-skills-v1/picture-learning-review/provenance.json',
    'agent_service/resources/evaluation-skills-v1/picture-learning-review/references/guidance.md',
    'agent_service/resources/evaluation-skills-v1/production-review/SKILL.md',
    'agent_service/resources/evaluation-skills-v1/production-review/provenance.json',
    'agent_service/resources/evaluation-skills-v1/production-review/references/guidance.md',
    'agent_service/resources/evaluation-skills-v1/video-learning-review/SKILL.md',
    'agent_service/resources/evaluation-skills-v1/video-learning-review/provenance.json',
    'agent_service/resources/evaluation-skills-v1/video-learning-review/references/guidance.md',
})
MAX_CONTEXT_BYTES = 10 * 1024 * 1024
LABEL_PREFIX = 'video-workbench.panghuer.top/'


def _verify_resource(files):
    raw = files[RESOURCE + 'manifest.json']
    try:
        manifest = json.loads(raw, object_pairs_hook=unique_pairs)
        rows = manifest['local_files']
        if (hashlib.sha256(raw).hexdigest() != VIDEO_MANIFEST_SHA256
                or manifest.get('bundle_revision') != 'video-workbench-v1'
                or type(rows) is not list or len(rows) != len(VIDEO_FILES)
                or any(type(row) is not dict or set(row) != {'path', 'sha256'} for row in rows)
                or {row['path'] for row in rows} != VIDEO_FILES
                or any(hashlib.sha256(files[RESOURCE + row['path']]).hexdigest() != row['sha256']
                       for row in rows)):
            raise ValueError()
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        raise BuildError('invalid_video_resource_manifest') from None


def _destination(path):
    path = Path(path).absolute()
    checked_directory(path.parent)
    if path.exists() or path.is_symlink():
        read_regular(path, MAX_CONTEXT_BYTES + 1024 * 1024)
    return path


def context_archive(root, destination):
    """Write a deterministic ordinary-file TAR and return its exact identities."""
    root = checked_directory(root)
    destination = _destination(destination)
    if destination in {root / name for name in SOURCE_FILES}:
        raise BuildError('build_destination_is_source')
    files = {name: read_regular(root / name) for name in sorted(SOURCE_FILES)}
    if sum(map(len, files.values())) > MAX_CONTEXT_BYTES:
        raise BuildError('build_context_too_large')
    _verify_resource(files)
    evaluation_runtime_resources(root / "agent_service")
    manifest = [dict(path=name, size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
                for name, raw in sorted(files.items())]
    identity = json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode('utf-8')
    pending = destination.with_name('.video-context-' + uuid.uuid4().hex + '.tmp')
    try:
        with pending.open('xb') as output:
            with tarfile.open(fileobj=output, mode='w', format=tarfile.USTAR_FORMAT) as archive:
                for name, content in sorted(files.items()):
                    entry = tarfile.TarInfo(name)
                    entry.size, entry.mode, entry.mtime = len(content), 0o644, 0
                    archive.addfile(entry, io.BytesIO(content))
            output.flush()
            os.fsync(output.fileno())
        os.replace(pending, destination)
    finally:
        pending.unlink(missing_ok=True)
    return dict(source_sha256=hashlib.sha256(identity).hexdigest(),
                context_sha256=hashlib.sha256(read_regular(destination, MAX_CONTEXT_BYTES + 1024 * 1024)).hexdigest(),
                files=len(files))


def _write_receipt(receipt, image_digest):
    checked_directory(receipt.parent)
    pending = receipt.with_name('.workbench-image-' + uuid.uuid4().hex + '.tmp')
    try:
        with pending.open('x', encoding='utf-8', newline='\n') as output:
            output.write(image_digest + '\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(pending, receipt)
    finally:
        pending.unlink(missing_ok=True)


def build(*, root=ROOT, push=True, native=False, environ=None, runner=None):
    """Build once; a receipt exists only after this invocation verifies its push."""
    receipt = reset_receipt(Path(root) / 'video_workbench', 'workbench')
    if type(push) is not bool or type(native) is not bool:
        raise BuildError('invalid_build_mode')
    environ = os.environ if environ is None else environ
    runner = subprocess.run if runner is None else runner
    registry = environ.get('REGISTRY', 'arm-cluster-master:5000')
    tag = environ.get('IMAGE_TAG', 'latest')
    image = environ.get('IMAGE', registry + '/video-workbench:' + tag)
    name = tagged_image(image)
    if tag != 'latest' or image.rsplit(':', 1)[1] != 'latest':
        raise BuildError('latest_image_tag_required')
    platform = environ.get('PLATFORM', 'linux/arm64')
    if platform not in {'linux/amd64', 'linux/arm64'}:
        raise BuildError('invalid_build_platform')
    revision = environ.get('SOURCE_REVISION')
    if revision is not None and (type(revision) is not str or not re.fullmatch('[0-9a-f]{7,64}', revision)):
        raise BuildError('invalid_source_revision')
    base = immutable_image(environ.get('PYTHON_BASE_IMAGE', PYTHON_BASE))
    with tempfile.TemporaryDirectory(prefix='video-workbench-build-') as temporary:
        archive, metadata = Path(temporary) / 'context.tar', Path(temporary) / 'metadata.json'
        identities = context_archive(root, archive)
        arguments = ['--platform', platform, '--file', DOCKERFILE, '--tag', image,
                     '--build-arg', 'PYTHON_BASE_IMAGE=' + base,
                     '--label', 'org.opencontainers.image.created=' + datetime.now(timezone.utc).isoformat(),
                     '--label', LABEL_PREFIX + 'source-sha256=' + identities['source_sha256'],
                     '--label', LABEL_PREFIX + 'context-sha256=' + identities['context_sha256']]
        if revision is not None:
            arguments += ['--label', 'org.opencontainers.image.revision=' + revision]
        use_buildx = False
        if not native:
            probe = runner(['docker', 'buildx', 'version'], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, check=False)
            use_buildx = probe.returncode == 0
        if use_buildx:
            arguments = ['docker', 'buildx', 'build', *arguments, '--push' if push else '--load',
                         '--metadata-file', str(metadata), '-']
        else:
            native_platform(runner, platform)
            arguments = ['docker', 'build', *arguments, '-']
        with archive.open('rb') as stream:
            options = dict(stdin=stream, check=True)
            if not use_buildx:
                options['env'] = {**os.environ, 'DOCKER_BUILDKIT': '0'}
            runner(arguments, **options)
        if not push:
            local_image(runner, image, platform)
            return None
        if use_buildx:
            try:
                report = json.loads(read_regular(metadata, 128 * 1024), object_pairs_hook=unique_pairs)
                checksum = report['containerimage.digest']
                if (type(checksum) is not str or not SHA256.fullmatch(checksum)
                        or report.get('image.name', image) != image):
                    raise ValueError()
            except (ValueError, TypeError, KeyError, UnicodeError):
                raise BuildError('invalid_build_metadata') from None
            result = runner(['docker', 'buildx', 'imagetools', 'inspect', '--raw', image],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
            raw = result.stdout
            if (type(raw) is not bytes or not 0 < len(raw) <= 4 * 1024 * 1024
                    or 'sha256:' + hashlib.sha256(raw).hexdigest() != checksum):
                raise BuildError('pushed_manifest_mismatch')
        else:
            checksum = native_push(runner, image, name, platform)
        image_digest = image + '@' + checksum
        _write_receipt(receipt, image_digest)
        return image_digest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Environment: REGISTRY, IMAGE (explicit registry, latest tag only), IMAGE_TAG (latest only), '
        'PLATFORM (default linux/arm64), SOURCE_REVISION, PYTHON_BASE_IMAGE (immutable digest). '
        'Only a verified push writes video_workbench/rendered/workbench-image.txt.'))
    parser.add_argument('--context', metavar='FILE', help='仅生成可审查的构建 TAR，不调用 Docker')
    parser.add_argument('--no-push', action='store_true', help='只在本地构建，不生成发布回执')
    parser.add_argument('--native', action='store_true', help='使用与当前 Docker 主机一致的平台构建')
    args = parser.parse_args(argv)
    if args.context and (args.no_push or args.native):
        parser.error('--context 不能与构建选项一起使用')
    try:
        if args.context:
            identities = context_archive(ROOT, args.context)
            print(json.dumps(identities, sort_keys=True))
        else:
            result = build(push=not args.no_push, native=args.native)
            print('Published ' + result if result else 'Built locally; no registry digest receipt was retained.')
    except (BuildError, OSError, subprocess.SubprocessError):
        print('Workbench build failed; no new registry digest receipt was retained.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
