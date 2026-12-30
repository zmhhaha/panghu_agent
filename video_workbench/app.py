"""Video authoring workbench; trusted proxy authentication or explicit loopback mode."""
from __future__ import annotations

import hashlib
import html
import io
import json
import base64
import os
import re
import sqlite3
import zipfile
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Query
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_service.client import AgentClient
from agent_service.contracts import ServiceError
from agent_service.profiles.video_joint_plan_mixed_contract import REFINEMENT_MAX_NOTES, REFINEMENT_MAX_NOTE_LENGTH
from service_auth import authenticate, issue_csrf, require_write
from .agent import VideoAgentGateway
from .config import (AgentSettings, ExplanationSettings, MotionSettings,
                     ProductionMethodSettings, ProductionAgentSettings, SkillProductionAgentSettings, JointPlanAgentSettings,
                     ResourcePlanningAgentSettings, JointPlanEditorialAgentSettings,
                     creative_runtime_capabilities)
from .service import Workflow
from .store import Store
from .speech import SpeechClient, SpeechSettings, MAX_AUDIO_BYTES
from .audio_workflow import AudioWorkflow
from .production import Production
from .hyperframes_film_limits import MAX_SECONDS as MAX_FILM_SECONDS, SILENT_MAX_SECONDS
from .explanation_gateway import ExplanationAgentGateway
from .explanation_store import ExplanationStore
from .explanation_workflow import ExplanationWorkflow
from .joint_plan_gateway import JointPlanAgentGateway
from .joint_plan_store import JointPlanStore
from .joint_plan_workflow import JointPlanWorkflow
from .wikiskill_usage import UsageEvidenceUpdate, UsageRequest, WikiSkillUsageStore
from .direction_studio import DirectionStudio, register_routes as direction_routes
from .resource_planning_gateway import ResourcePlanningAgentGateway
from .resource_planning_coordinator import ResourcePlanningCoordinator
from .resource_producer_catalog import admitted_resource_producers
from .motion_store import MotionStore
from .motion_timing import MotionTiming
from .motion_workflow import MotionWorkflow
from .motion_gateway import MotionAgentGateway, ProcessAgentGateway, ProductionCreativeAgentGateway
from .skill_production_gateway import SkillProductionAgentGateway
from .continuity_store import ContinuityStore
from .batch_store import BatchStore
from .batch_workflow import BatchWorkflow
from .production_run_store import ProductionRunStore
from .production_animatic import ProductionAnimaticStore
from .production_review_passes import ProductionReviewStore
from .production_revision_budgets import ProductionRevisionBudgetStore
from .production_references import ProductionReferenceStore
from .production_layers import ProductionLayerStore
from .production_tasks import ProductionTaskStore
from .production_task_execution import ProductionTaskExecutionStore
from .production_prefabs import ProductionPrefabStore
from .production_engine_comparisons import ProductionEngineComparisonStore
from .visual_reference import ProductionReferenceUseStore, VisualReferenceSearch
from .production_sequence_store import ProductionSequenceStore
from .production_run_workflow import ProductionRunWorkflow
from .film_production_config import FilmModuleAgentSettings, FilmProductionSettings, FilmManimSettings, execution_readiness

WEB = Path(__file__).parent / 'web'
PREVIEW_CSP = ("sandbox; default-src 'none'; script-src 'none'; "
               "style-src 'unsafe-inline'; img-src data:; font-src data:; connect-src 'none'; "
               "object-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")
UI_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
          "media-src 'self'; frame-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")

MESSAGES = {
    'character_canvas_required': '首段没有可用的 Canvas 方案，请先调整画面策划。',
    'character_preview_prefab_conflict': '角色试制预览暂时无法加载首段的 Manim 或 Python2D 预制动画。',
    'character_trial_required': '已发布角色当前用于整片工作流的首段试制，请关闭分层协作。',
    'character_not_published': '此角色尚未在当前项目发布。',
    'character_study_busy': '这个项目还有角色正在试演，请稍后查看。',
    'character_approval_required': '请先修订角色，通过结构预检和画面评价后再发布。',
    'character_publication_pending': '上次发布结果尚未确认，请重试原候选。',
    'scene_space_production_unavailable': '场景漫游制作尚未就绪，暂未开始新的制作任务。',
    'scene_space_production_runtime_unavailable': '场景漫游渲染服务尚未就绪，暂未开始新的制作任务。',
    'scene_space_production_plan_required': '场景规划未完成，已保留已有结果，尚未启动视频导出。',
    'scene_space_production_resource_not_admitted': '本次场景漫游尚不支持所选外部制作资源，请使用原整片制作流程。',
    'scene_space_export_budget_unavailable': '制作额度不足或实际用量尚未确认，已保留已有结果并停止后续导出。',
    'scene_space_render_budget_insufficient': '本次可用渲染时间不足，已保留规划和已有预演，没有继续导出整片。',
    'scene_space_preview_coverage_budget_exceeded': '本次场景覆盖超过预演限额，已保留规划和绘制结果，尚未启动整片导出。',
    'film_creation_unavailable': '整片动画制作暂未就绪，尚未开始新的制作任务。',
    'hyperframes_film_not_admitted': '整片渲染服务暂未就绪，尚未开始新的制作任务。',
    'production_run_film_unavailable': '整片制作依赖暂未就绪，尚未开始新的制作任务。',
    'production_run_silent_requires_film': '无旁白制作需要整片制作服务，尚未开始新的制作任务。',
    'production_run_silent_audio_reuse_conflict': '无旁白制作不能同时选择复用录音。',
    'production_run_film_plan_too_long': '当前有声整片支持最长 10 分钟，请缩短制作方案。尚未开始配音。',
    'production_run_film_too_long': '实际录音与留白超过有声整片 10 分钟上限，请缩短内容后再制作。',
    'film_creation_duration_budget': '实际录音与留白超过有声整片 10 分钟上限，请缩短内容后再制作。',
    'creative_skills_unavailable': '暂时无法读取已发布的动画 Skill 目录，尚未提交制作任务。',
    'creative_film_context_required': '请从整片草稿制作入口生成动画，以绑定完整内容和真实配音时钟。',
    'skill_production_profile_unavailable': '通用 Agent 的动画 Skill 制作能力尚未完成独立准入或配置，暂不能开始新的制作任务。',
    'skill_production_preflight_unavailable': '未能确认动画 Skill 制作能力，尚未提交任务，请稍后重试。',
    'project_delete_busy': '项目仍有制作任务正在运行，或上次提交尚未确认结束。请等待任务完成或确认取消后再移到回收站。',
    'production_runs_disabled': '整片草稿制作尚未启用或制作依赖尚未就绪。',
    'production_run_in_progress': '项目已有整片制作任务，或上次任务尚未确认停止。',
    'production_run_project_busy': '项目仍有其他制作任务，请等待结束后再制作整片草稿。',
    'production_run_inputs_changed': '已确认方案、文稿或配音设置已变化，已停止后续制作。',
    'production_run_scope_requires_confirmed_audio': '分批制作需要先确认本批及必要段落的原音，尚未开始新的制作任务。',
    'production_run_scope_requires_resources': '当前批次包含未授权的预制资源。请先授权相关段落或改用整章制作，尚未开始付费预制。',
    'production_run_art_series_mismatch': '所选美术模块锁不属于当前项目系列，尚未开始新的制作任务。',
    'production_shot_scope_changed': '制作范围已更新，请按最新范围和版本重新确认。',
    'production_shot_scope_paused': '制作已暂停，请先恢复后再继续。',
    'production_shot_scope_blockers_unresolved': '当前试片仍有未解决的预演问题，不能继续下一批。',
    'production_run_cancellation_pending': '已申请取消，正在等待制作任务确认停止。',
    'production_run_sequence_registration_pending': '正在保存成片的制作关联记录，请稍后再继续制作。',
    'production_run_sequence_source_not_completed': '来源成片尚未完整制作完成，暂不能复用。',
    'production_run_sequence_binding_missing': '制作关联记录缺失，暂不能开始后续制作，请联系维护者恢复记录。',
    'production_run_sequence_source_changed': '来源成片的内容校验不一致，请检查所选的制作记录。',
    'production_run_sequence_media_changed': '来源成片的文件校验未通过，暂不能复用。',
    'production_run_sequence_unavailable': '制作关联记录暂不可用，尚未开始新的制作任务，请稍后重试。',
    'production_run_sequence_registration_interrupted': '制作记录保存中断，正在按原记录恢复，请稍后重试。',
    'production_sequence_not_found': '制作关联记录暂不可用，请联系维护者检查。',
    'joint_plan_disabled': '整片联合方案尚未启用。',
    'joint_plan_topic_replan_required': '这份旧方案的资源任务已结束。请按内容方向和参考资料重新生成整片方案。',
    'joint_plan_profile_unavailable': '通用 Agent 尚未启用整片联合规划能力。',
    'joint_plan_editorial_unavailable': '剧本和分镜评审服务暂未就绪。',
    'joint_plan_editorial_review_required': '这份草案需要通过剧本和分镜评审才能采用。',
    'production_workflow_brief_unconfirmed': '请先确认本项目的制作需求，再开始联合策划。',
    'production_workflow_brief_busy': '当前仍有制作任务在执行，请等它暂停或结束后再保存新版需求。',
    'joint_plan_visual_cast_requires_visual_planning': '录音已确认，请到画面策划调整人物出镜并明确提交，已确认的录音会保留。',
    'direction_visual_cast_conflict': '无人出镜时无需授权发布角色，请取消角色发布授权。',
    'joint_plan_silent_unavailable': '无旁白策划暂未开放，可在需求确认里选择有旁白。',
    'production_workflow_replan_required': '需求已有修改，请先确认新版需求并采用重新生成的方案。',
    'production_workflow_automatic_running': '项目正在自动制作，可查看进度和阶段产物。',
    'production_workflow_checkpoint_unavailable': '当前阶段还无法确认，请刷新项目查看最新进度。',
    'production_run_narration_alignment_closed': '本次配音核对已结束。',
    'production_run_narration_evidence_changed': '配音对齐已更新，请核对最新的提示点时间。',
    'production_workflow_human_required': '请在工作台中确认当前阶段。',
    'production_workflow_manual_required': '只有逐步确认项目需要人工确认。',
    'production_workflow_refinement_active': '整片评审或打磨仍在进行，请等结果就绪后再确认。',
    'production_workflow_review_unconfirmed': '请先确认整片审阅结果，再采用交付版本。',
    'production_staged_beat_evidence_pending': '所选成片仍有节拍待补验，请在审阅打磨阶段确认画面证据。',
    'production_staged_rendering_selection_infeasible': '画面证据确认当前制作选型无法表达关键节拍，请从已采用方案发起微调。',
    'production_workflow_requires_motion': '阶段制作适用于动态视频项目。',
    'joint_plan_editorial_revision_required': '请查看评审意见并修改后重新统筹。',
    'joint_plan_staged_revision_invalid': '请为所选方案选择有效的修改起点和范围。',
    'joint_plan_staged_revision_unavailable': '当前未启用按步骤微调整片方案。',
    'joint_plan_staged_revision_target_unknown': '所选段落或镜头已变化，请重新读取方案。',
    'joint_plan_staged_revision_brief_change_required': '修改涉及段落结构或全片视觉设定，请先更新并确认制作需求。',
    'joint_plan_creative_reuse_source_invalid': '无法校验所选方案的原步骤产物。',
    'joint_plan_creative_reuse_parent_changed': '所选方案已变化，请重新读取后再微调。',
    'joint_plan_creative_reuse_dependencies_changed': '简报、知识或作业依赖已变化，请重新生成方案。',
    'joint_plan_preflight_unavailable': '未能确认整片规划能力，尚未提交任务，请稍后再试。',
    'joint_plan_operation_in_progress': '项目已有规划任务，请等待完成或申请取消。',
    'joint_plan_technical_retry_unavailable': '本次技术策划已更新或无法重试，请刷新查看当前进度。',
    'joint_plan_stale': '文稿、镜头或配音设置已变化，请基于当前项目重新生成方案。',
    'joint_plan_trailing_invalid': '请核对分段和结尾留白，每段可设置 0 到 10 秒。',
    'joint_plan_trailing_unavailable': '只能在首次采用已确认录音的方案时设置段尾留白。',
    'joint_plan_trailing_duration_exceeded': '加入留白后超出单段或全片时长限制，请缩短留白。',
    'joint_plan_head_conflict': '已采用方案发生变化，请重新读取后核对。',
    'joint_plan_shot_objective_invalid': '请检查逐镜表达目标，旁白摘录须逐字来自本镜旁白。',
    'joint_plan_visual_requires_split': '规划的画面说明过长，请缩短说明或拆分为更短的片段。',
    'joint_plan_storage_limit': '本项目的规划记录已达到当前存储限制。',
    'joint_plan_candidate_limit': '本项目的规划候选数量已达到限制。',
    'joint_plan_operation_limit': '本项目的规划任务记录已达到限制。',
    'joint_plan_queue_limit': '规划任务较多，请等待已有任务完成。',
    'not_found': '项目或资源不存在。', 'revision_conflict': '项目已更新，请核对最新内容后重试。',
    'narration_review_busy': '另一个旁白检查正在运行，请稍后重试。',
    'narration_sentence_unavailable': '这句的边界尚未确认，或关联问题尚未确认。',
    'narration_repair_format_mismatch': '这句新音频的格式与原录音不同。',
    'narration_review_too_long': '这段录音超过 120 秒，请先拆成较短的镜头旁白。',
    'head_conflict': '采用版本已变化，请核对后重试。', 'idempotency_conflict': '请求标识已用于另一次操作。',
    'operation_in_progress': '这个镜头或项目已有任务，请等待完成。',
    'agent_not_configured': '尚未配置通用 Agent 服务；可以先创建项目和编辑镜头。',
    'video_profile_unavailable': '通用 Agent 服务尚未启用所需的视觉任务。',
    'video_preflight_unavailable': '未能确认 Agent 服务能力，尚未提交任务；请稍后重试。',
    'storyboard_requires_empty_project': '仅支持对尚无镜头的项目进行自动拆镜。',
    'unadopted_scenes': '请先为每个镜头采用一个版本，再导出素材。',
    'authentication_required': '请通过已配置身份认证的入口访问。',
    'learning_library_developer_required': '当前账号已登录，但没有访问这个学习库的权限。',
    'csrf_rejected': '会话校验失败，请刷新页面后重试。',
    'origin_rejected': '会话来源校验失败，请刷新页面后重试。',
    'speech_not_configured': '尚未配置配音服务，可以先上传 WAV 录音。',
    'missing_current_audio': '请为每个镜头采用与当前旁白一致的配音。',
    'audio_stale': '这条配音对应旧版旁白或设置，请重新生成或上传。',
    'audio_head_conflict': '采用的配音已变化，请刷新后重试。',
    'stale_captions': '字幕已过期，请重新生成或校正。',
    'missing_captions': '请先生成并检查各镜头字幕。',
    'render_not_configured': '成片导出服务尚未启用。',
    'render_in_progress': '已有成片导出任务，请等待或取消后再试。',
    'render_not_ready': '成片尚未完成。',
    'project_audio_limit': '项目配音总量超过当前导出限制。',
    'audio_upload_too_large': '录音文件过大，最多支持 32 MiB。',
    'explanation_not_enabled': '讲解方案尚未启用。',
    'explanation_disabled': '讲解方案尚未启用。',
    'explanation_operation_in_progress': '项目已有讲解方案任务，请等待完成或申请取消。',
    'explanation_profile_unavailable': '通用 Agent 尚未启用讲解统筹任务。',
    'explanation_preflight_unavailable': '未能确认讲解统筹能力，尚未提交任务，请稍后再试。',
    'explanation_requires_scenes': '请先拆分或添加镜头，再统筹整片讲解。',
    'explanation_plan_stale': '镜头或配音设置已变化，请基于当前内容重新生成讲解方案。',
    'explanation_head_conflict': '已采用的讲解方案发生变化，请重新读取后核对。',
    'explanation_storage_limit': '讲解方案记录已达到当前存储限制。',
    'motion_disabled': '动态图解尚未启用，仍可查看历史和取消在途任务。',
    'creative_disabled': '创意动画尚未启用，原动画和录音仍可查看。',
    'creative_profile_unavailable': '创意动画的通用 Agent 服务尚未就绪，请稍后重试。',
    'creative_methods_unavailable': '正式动画的方法服务尚未配置，请联系维护者完成接入。',
    'creative_audio_binding_mismatch': '这份动画对应的旁白录音已变化，请为当前录音重新生成。',
    'creative_timing_requires_regeneration': '这份动画按固定录音时间制作，调整节拍后需要重新生成。',
    'creative_scene_engine_not_admitted': '当前创意动画支持 HTML/SVG，这种渲染方式尚未启用。',
    'spatial_rendering_route_unavailable': '这份画面方案所需的制作能力尚未启用，未启动新的制作任务。',
    'spatial_rendering_engine_unavailable': '这份方案选择的绘画引擎当前不可用。',
    'spatial_rendering_required_features_unavailable': '当前制作环境无法满足这份方案的必要画面要求，已停止继续生成。',
    'spatial_rendering_optional_downgrade_forbidden': '部分可选效果不可用，而这份方案未允许降低效果。',
    'spatial_rendering_audio_mode_not_admitted': '所选画面制作方式尚不支持这份影片的声音要求。',
    'production_rendering_choices_required': '请先更新整体方案，为每个镜头确定可用的制作方式，再开始新的制作。',
    'spatial_rendering_choices_changed': '镜头的制作方案已更新，请基于当前方案重新安排制作。',
    'rendering_choices_engine_not_offered': '镜头选择了当前制作环境未提供的渲染方式。',
    'film_creation_rendering_quality_changed': '镜头的画面能力绑定已变化，请重新读取制作方案。',
    'spatial_rendering_intent_changed': '画面制作方案已更新，请基于当前方案重新安排制作。',
    'creative_render_observation_mismatch': '动画的播放与复验画面不一致，请重新制作候选。',
    'creative_reverse_seek_mismatch': '动画反向定位不一致，请重新制作候选。',
    'process_disabled': '过程演示尚未启用，已有候选和录音仍可查看。',
    'process_profile_unavailable': '过程演示生成服务尚未就绪，请稍后重新读取。',
    'process_continuity_not_supported': '过程演示暂不支持跨镜连续衔接，可制作单镜或普通整片草稿。',
    'invalid_process_continuity_plan': '过程对象的连续关系不符合要求，请核对相邻镜头后重新保存候选。',
    'process_continuity_requires_process': '这份连续方案需要全部镜头采用有效过程演示。',
    'process_continuity_mixed_not_supported': '过程演示与通用图解混合时，请制作普通整片草稿；连续方案需要全部镜头使用同一种图解方式。',
    'process_continuity_source_unsupported': '这份过程演示的版本尚不支持连续衔接，请生成并采用新的过程候选；原画面和录音保留。',
    'process_continuity_compiler_unsupported': '这份过程演示的版本尚不支持连续衔接，请生成并采用新的过程候选；原画面和录音保留。',
    'process_continuity_source_invalid': '过程演示的状态或请求流转尚不能连续衔接，请检查该镜头后修改方案。',
    'process_continuity_source_not_visible': '上一镜结束时关联对象不可见，请修改过程方案或取消关联。',
    'process_continuity_slot_conflict': '延续对象的位置与下一镜起点不同，请修改过程方案或取消关联。',
    'process_continuity_state_conflict': '延续后的节点状态无法接上下一镜动作，请修改过程方案或取消关联。',
    'process_continuity_card_copy_not_supported': '过程演示目前只支持复制请求对象，处理节点请使用延续或取消关联。',
    'process_continuity_copy_content_changed': '请求内容不同，不能作为保持原内容的复制。',
    'process_continuity_copy_archive_unavailable': '没有可供保留原请求的安全位置，请改为延续或取消这处关联。',
    'process_continuity_unsafe_transition': '过程衔接存在位置冲突，请修改方案或取消该处关联。',
    'motion_diagram_kind_mismatch': '修改应沿用所选方案的图解方式，切换方式请生成新候选。',
    'motion_base_kind_mismatch': '修改应沿用所选方案的图解方式，切换方式请生成新候选。',
    'project_production_mode_busy': '项目有制作任务正在执行，请等待完成或取消后再转为动态制作。',
    'dynamic_workflow_required': '请使用动态视频的预览与导出入口，先完成动态图解并核对配音时序。',
    'motion_plan_stale': '这份动态图解对应旧内容，请重新生成。',
    'motion_head_conflict': '采用的动态图解已变化，请刷新核对。',
    'motion_alignment_conflict': '录音时间已被修改，请重新读取后核对。',
    'motion_timing_needs_review': '正式导出前，请试听并核对每个动态镜头的录音时间。',
    'motion_runtime_not_configured': '动态图解渲染环境尚未配置。',
    'motion_render_not_configured': '动态图解导出服务尚未配置。',
    'missing_motion_plan': '请先生成并采用动态图解。',
    'motion_beats_need_explicit_mapping': '发音设置改变了分句，请保持原分句标点后重新配音。',
    'motion_operation_in_progress': '该镜头已有动态图解任务，请等待或取消。',
    'motion_scene_duration_exceeded': '当前动态镜头最长支持 60 秒，请缩短旁白或拆分镜头。',
    'motion_audio_size_exceeded': '动态镜头的录音超过当前 8 MiB 限制，请降低采样率或拆分镜头。',
    'batch_in_progress': '项目已有批量制作任务，请先等待或申请取消。',
    'batch_inputs_changed': '批次所依据的内容或设置已变化，请核对后重新安排未完成部分。',
    'batch_plan_changed': '本次制作清单已变化，请重新预览并确认。',
    'batch_retry_uncertain': '原任务的执行结果尚未确认，请先重新读取状态，避免重复生成。',
    'explanation_queue_limit': '讲解方案任务较多，请等待已有任务完成。',
    'explanation_candidate_limit': '本项目的讲解方案候选数量已达到限制。',
    'explanation_operation_limit': '本项目的讲解方案任务记录已达到限制。',
    'explanation_narration_requires_split': '这段旁白或读音展开后超过配音长度限制，请拆成更短的镜头后重新整理。',
    'audio_operation_in_progress': '项目有配音任务正在执行，请等待结束后再采用方案。',
    'motion_operation_in_progress': '项目有动画方案正在生成，请等待结束后再采用讲解方案。',
    'continuity_plan_stale': '连续方案所依据的镜头或图解已变化，请重新规划。',
    'continuity_head_conflict': '已采用的连续方案发生变化，请刷新核对。',
    'continuity_requires_motion': '请先为各镜头采用有效的动态图解，再规划整片连续关系。',
    'continuity_requires_scenes': '连续图解至少需要两个镜头。',
    'continuity_copy_space_unavailable': '复制后没有安全的原件保留位置，请减少画面对象或改为延续。',
    'continuity_copy_archive_unavailable': '复制后没有安全的原件保留位置，请减少画面对象或改为延续。',
    'continuity_transition_path_unavailable': '跨镜移动路径没有足够空间，请减少同屏对象或取消该对象关联。',
    'continuity_candidate_limit': '本项目的连续方案候选已达到数量限制。',
    'continuity_storage_limit': '连续方案记录已达到当前存储限制。',
    'continuity_inputs_unavailable': '请先为至少两个镜头采用有效动态图解，再规划连续关系。',
    'continuity_compiler_version_unsupported': '这份连续方案的制作版本暂不支持，请重新规划；历史记录保留。',
    'continuity_compiler_schema_mismatch': '连续方案的制作方式与图解不匹配，请重新规划；历史记录保留。',
    'continuity_source_stale': '连续制作对应的图解、录音或时序已变化，请重新读取并制作新的草稿。',
    'continuity_segment_budget_exceeded': '加入跨镜衔接后的镜头超过当前制作限制，请缩短旁白或拆分镜头。',
    'continuity_missing_motion': '请先为全部镜头采用有效动态图解。',
    'continuity_motion_stale': '已采用的动态图解对应旧内容，请先更新图解。',
    'continuity_ambiguous_link': '对象关联不明确，请检查是否重复选择了同一来源或目标。',
    'continuity_not_configured': '连续图解服务尚未配置。',
    'invalid_continuity_render_selection': '连续制作需要整片图解和配音，并关闭字幕。',
    'invalid_continuity_plan': '连续关系不符合要求，请重新核对相邻镜头的对象。',
}


class Fields(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    @field_validator('*')
    @classmethod
    def text_characters(cls, value):
        if isinstance(value, str) and any((ord(c) < 32 and c not in '\t\r\n') or ord(c) == 127
                                         or 0xD800 <= ord(c) <= 0xDFFF for c in value):
            raise ValueError('Unsupported text characters')
        return value


class ProjectFields(Fields):
    auto_publish_cast: bool = Field(default=False, strict=True)
    title: str = Field(min_length=1, max_length=300)
    script: str = Field(min_length=1, max_length=50000)
    style: str = Field(default='', max_length=4000)
    series_id: str | None = Field(default=None, pattern=r'^[a-z0-9][a-z0-9_-]{0,99}$')
    production_mode: Literal['static', 'motion'] | None = None
    workflow_mode: Literal['manual', 'automatic'] | None = None
    audio_mode: Literal['narration', 'silent'] | None = None
    visual_cast: Literal['auto', 'none'] | None = None


class WorkflowConfirmation(Fields):
    checkpoint: Literal['audio', 'assets', 'shots', 'preview', 'draft', 'review']
    audio_evidence_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    image_manifest_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


class ImageRetry(Fields):
    pause_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class WorkflowBriefConfirmation(Fields):
    expected_revision: int | None = Field(default=None, strict=True, ge=1)


class WorkflowFactSource(Fields):
    kind: Literal['project_script', 'source_scene_narration']
    scene_id: str | None = Field(default=None, min_length=1, max_length=100)
    start: int = Field(ge=0, strict=True)
    end: int = Field(ge=1, strict=True)


class WorkflowLockedFact(Fields):
    id: str = Field(min_length=1, max_length=100)
    quote: str = Field(min_length=1, max_length=4000)
    source: WorkflowFactSource
    kind: Literal['fact', 'term', 'quote'] = 'fact'
    statement: str | None = Field(default=None, min_length=1, max_length=1200)


class WorkflowBriefEdit(WorkflowBriefConfirmation):
    expected_revision: int = Field(strict=True, ge=1)
    script: str = Field(min_length=1, max_length=50000)
    style: str = Field(max_length=4000)
    audio_mode: Literal['narration', 'silent'] | None = None
    visual_cast: Literal['auto', 'none'] | None = None
    locked_facts: list[WorkflowLockedFact] | None = Field(default=None, max_length=192)
    duration_range_seconds: tuple[
        Annotated[float, Field(gt=0, allow_inf_nan=False)],
        Annotated[float, Field(gt=0, allow_inf_nan=False)],
    ] | None = None
    duration_range_mode: Literal['reference', 'hard'] | None = None


class SceneFields(Fields):
    title: str = Field(min_length=1, max_length=300)
    narration: str = Field(min_length=1, max_length=10000)
    visual_description: str = Field(min_length=1, max_length=10000)
    duration_seconds: float = Field(default=8, ge=1, le=120, allow_inf_nan=False)
    format: Literal['svg', 'html'] = 'svg'


class SceneBaseFields(SceneFields):
    # Generated scenes can contain meaningful original whitespace. The editor
    # base is an exact comparison value, not a new editable payload to trim.
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=False)


class SceneEdit(SceneFields):
    expected_revision: int = Field(ge=1, strict=True)
    base_fields: SceneBaseFields | None = None


class Revision(Fields):
    expected_revision: int = Field(ge=1, strict=True)


class NarrationIssueReview(Fields):
    issue_id: str = Field(min_length=1, max_length=140)
    status: Literal['confirmed', 'cleared']


class NarrationSentenceRevoice(Revision):
    sentence_id: str = Field(min_length=1, max_length=8, pattern=r'^\d+$')


class ProductionExportRetry(Revision):
    timeout_seconds: int = Field(ge=1, le=3600, strict=True)
    execution_mode: Literal['streaming-png-v2']


class ProjectProductionMode(Revision):
    mode: Literal['motion']


class BatchRequest(Revision):
    scene_ids: list[str] = Field(min_length=1, max_length=12)
    steps: list[Literal['motion', 'audio', 'draft']] = Field(min_length=1, max_length=3)
    reuse_current: bool = Field(default=True, strict=True)


class BatchStart(BatchRequest):
    plan_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class BatchRetry(Revision):
    item_ids: list[str] = Field(min_length=1, max_length=36)


class BatchSelection(Fields):
    scene_id: str = Field(min_length=1, max_length=100)
    motion_version_id: str | None = Field(default=None, min_length=1, max_length=100)
    audio_version_id: str | None = Field(default=None, min_length=1, max_length=100)
    expected_motion_head_version_id: str | None = Field(default=None, max_length=100)
    expected_audio_head_version_id: str | None = Field(default=None, max_length=100)


class BatchAdoption(Revision):
    selections: list[BatchSelection] = Field(min_length=1, max_length=12)


class Storyboard(Revision):
    max_scenes: int = Field(default=12, ge=1, le=12, strict=True)


class ExplanationBrief(Fields):
    audience: str = Field(default='', max_length=300)
    goal: str = Field(default='', max_length=1200)
    tone: Literal['conversational', 'precise', 'storytelling'] = 'conversational'


class ExplanationRequest(Revision):
    brief: ExplanationBrief = Field(default_factory=ExplanationBrief)
    instruction: str = Field(default='', max_length=2000)


class ExplanationAdoption(Revision):
    version_id: str = Field(min_length=1, max_length=100)
    expected_head_version_id: str | None = Field(max_length=100)


class ProductionHold(Fields):
    segment_id: str = Field(min_length=1, max_length=40, pattern=r'^[a-z][a-z0-9_-]{0,39}$')
    event_id: str = Field(min_length=1, max_length=100)
    position: Literal['before', 'after']
    seconds: float = Field(strict=True, ge=0, le=60, allow_inf_nan=False)


class JointPlanAdoption(ExplanationAdoption):
    communication_objectives: dict[str, dict[str, str]] = Field(default_factory=dict, max_length=24)
    trailing_seconds_by_segment: dict[
        Annotated[str, Field(pattern=r'^[a-z][a-z0-9_-]{0,39}$')],
        Annotated[float, Field(strict=True, ge=0, le=10, allow_inf_nan=False)],
    ] = Field(default_factory=dict, max_length=24)
    holds: list[ProductionHold] = Field(default_factory=list, max_length=96)


class JointPlanRefinement(Fields):
    version_id: str = Field(min_length=1, max_length=100)
    notes: list[Annotated[str, Field(min_length=1, max_length=REFINEMENT_MAX_NOTE_LENGTH)]] = Field(
        min_length=1, max_length=REFINEMENT_MAX_NOTES)


class JointPlanStagedRevision(Fields):
    restart_step: Literal['script', 'narration', 'storyboard', 'technical']
    segment_id: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,39}$')
    shot_id: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,39}$')
    restructure_segment: bool | None = Field(default=None, strict=True)


class RecordingDurationPolicy(Fields):
    mode: Literal['maximum', 'target']
    seconds: float = Field(strict=True, gt=0, le=MAX_FILM_SECONDS)


class RecordingAction(Fields):
    segment_id: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,39}$')
    narration_style: Literal['conversational', 'neutral', 'lively'] | None = None
    action: Literal['start', 'sample', 'retry_alignment', 'import_alignment', 'rerecord',
                    'revise_script', 'revise_narration', 'confirm_timeline', 'reuse', 'revoke']
    expected_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    await_visuals: bool | None = Field(default=None, strict=True)
    recording_unit_id: str | None = Field(default=None, max_length=36)
    source_unit_id: str | None = Field(default=None, max_length=36)
    holds: list[ProductionHold] | None = Field(default=None, max_length=96)
    voices: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(
        default=None, min_length=2, max_length=3)
    voice: str | None = Field(default=None, min_length=1, max_length=200)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    segment_voices: dict[str, Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(
        default=None, max_length=24)
    segment_instructions: dict[str, Annotated[str, Field(max_length=300)]] | None = Field(
        default=None, max_length=24)
    speed: float | None = Field(default=None, strict=True, ge=0.5, le=2)
    alignment: dict | None = None
    notes: list[Annotated[str, Field(min_length=1, max_length=REFINEMENT_MAX_NOTE_LENGTH)]] | None = Field(
        default=None, min_length=1, max_length=REFINEMENT_MAX_NOTES)


class JointPlanRequest(ExplanationRequest):
    recording_first: bool | None = Field(default=None, strict=True)
    recording_model: str | None = Field(default=None, min_length=1, max_length=200)
    duration_policy: RecordingDurationPolicy | None = None
    library_release_id: str | None = Field(default=None, min_length=1, max_length=200)
    use_wikiskill: bool = Field(default=True, strict=True)
    rendering_engine: Literal['html-svg', 'canvas', 'three'] | None = None
    refinement: JointPlanRefinement | None = None
    staged_revision: JointPlanStagedRevision | None = None


class JointPlanCreativeRetry(Fields):
    creative_retry_token: str = Field(pattern=r'^[0-9a-f]{64}$')
    shelve_script_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


class JointPlanTechnicalRetry(Fields):
    technical_retry_token: str = Field(pattern=r'^[0-9a-f]{64}$')


class VisualPlanningRequest(Fields):
    visual_cast: Literal['auto', 'none'] | None = None
    confirmed_holds: list[dict] | None = Field(default=None, max_length=96)
    token: str = Field(pattern=r'^[0-9a-f]{64}$')
    style: str = Field(min_length=1, max_length=1200)


class JointPlanStepReview(Fields):
    action: Literal['confirm', 'revise']
    expected_output_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    notes: list[Annotated[str, Field(min_length=1, max_length=REFINEMENT_MAX_NOTE_LENGTH)]] | None = Field(
        default=None, min_length=1, max_length=REFINEMENT_MAX_NOTES)
    segment_id: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,39}$')
    shot_id: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9_-]{0,39}$')


class JointPlanFactConfirmation(Revision):
    review_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    fact_ids: list[Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]] = Field(min_length=1, max_length=192)


class JointPlanDraftConfirmation(Revision):
    draft_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class JointPlanResourceRecovery(Revision):
    source_version_id: str = Field(min_length=1, max_length=100)
    expected_head_version_id: str | None = Field(max_length=100)
    expected_joint_input_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_joint_result_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_resource_input_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    expected_producer_catalog_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    recovery_mode: Literal['blocked_rendering_admission'] | None = None
    timeout_seconds: int = Field(ge=1, le=600, strict=True)
    execution_deadline_at: float = Field(gt=0, allow_inf_nan=False)


class ProductionNarrationResume(Revision):
    speed: float = Field(ge=0.25, le=4, allow_inf_nan=False)


class SceneSourceRecovery(Revision):
    expected_source_run_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_scene_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_usage_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_author_job_id: str = Field(min_length=1,max_length=100)
    expected_author_input_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_author_result_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_source_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_plan_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_configuration_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_usage_evidence_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    execution_deadline_at: float = Field(gt=0,allow_inf_nan=False)


class SceneReviewContinuation(SceneSourceRecovery):
    expected_task_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_review_job_id: str = Field(min_length=1,max_length=100)
    expected_review_input_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_review_usage_evidence_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_lineage_job_ids: list[str] = Field(min_length=1,max_length=6)
    accept_legacy_usage_unknown: bool = Field(strict=True)
    accept_original_token_cap_unproven: bool = Field(strict=True)
    allow_export_with_legacy_unknown: bool = Field(strict=True)


class SceneSourceImport(Revision):
    expected_source_run_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_scene_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_task_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_parent_usage_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_author_job_id: str = Field(min_length=1,max_length=100)
    expected_author_input_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_author_result_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_source_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_plan_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_parent_configuration_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_configuration_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_usage_evidence_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_lineage_job_ids: list[str] = Field(min_length=1,max_length=6)
    authorization_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    execution_deadline_at: float = Field(gt=0,allow_inf_nan=False)
    accept_parent_cumulative_usage_unknown: bool = Field(strict=True)
    accept_original_token_cap_unproven: bool = Field(strict=True)
    allow_export_with_parent_unknown: bool = Field(strict=True)


class SceneSourceImportResume(Revision):
    expected_source_run_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_scene_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_task_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_usage_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_configuration_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_artifacts_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_grant_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    authorization_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    execution_deadline_at: float = Field(gt=0,allow_inf_nan=False)


class SceneSourceImportResumeWindow(SceneSourceImportResume):
    renewal_authorization_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    phase_execution_deadline_at: float = Field(gt=0,allow_inf_nan=False)
    ack_unused_allocation_only: bool = Field(strict=True)


class ProductionWordKeyword(BaseModel):
    model_config = ConfigDict(extra='forbid')
    scene_id: str = Field(min_length=1, max_length=100)
    spoken_start: int = Field(strict=True, ge=0, le=10000)
    spoken_end: int = Field(strict=True, ge=1, le=10000)


class ProductionRunRequest(Revision):
    creative_inheritance: bool | None = Field(default=None, strict=True)
    direction_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    character_candidate_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    layer_team_budget: int | None = Field(default=None, strict=True, ge=4, le=9)
    joint_plan_version_id: str = Field(min_length=1, max_length=100)
    audio_mode: Literal['narration', 'silent'] | None = Field(default=None)
    reuse_audio_from_run_id: str | None = Field(default=None, min_length=1, max_length=100)
    reuse_staged_recordings_from_run_id: str | None = Field(default=None, min_length=1, max_length=100)
    reuse_staged_final_cut_from_run_id: str | None = Field(default=None, min_length=1, max_length=100)
    word_keywords: list[ProductionWordKeyword] | None = Field(default=None, min_length=1, max_length=12)
    reuse_completed_prefix_from_run_id: str | None = Field(default=None, min_length=1, max_length=100)
    resource_authoring: dict[str, dict] | None = Field(default=None, min_length=1, max_length=8)
    resource_plan: dict | None = Field(default=None)
    image_budget: dict | None = Field(default=None)
    production_scope: dict | None = Field(default=None)
    art_lock: dict | None = Field(default=None)


class ProductionScopeAction(Fields):
    action: Literal['continue', 'adopt', 'adopt_and_continue', 'pause', 'resume', 'change_style', 'replan_visuals', 'retry_preview']
    expected_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    count: int | None = Field(default=None, ge=1, le=24, strict=True)
    through_index: int | None = Field(default=None, ge=1, le=24, strict=True)
    all: bool | None = Field(default=None, strict=True)
    style: str | None = Field(default=None, min_length=1, max_length=1200)


class Generation(Revision):
    base_version_id: str | None = Field(default=None, max_length=100)
    instruction: str = Field(default='', max_length=8000)


class MotionGeneration(Generation):
    diagram_kind: Literal['diagram', 'process', 'creative'] = 'diagram'
    expected_semantic_binding_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    expected_audio_version_id: str | None = Field(default=None, min_length=1, max_length=100)


class Adoption(Fields):
    version_id: str = Field(min_length=1, max_length=100)
    expected_head_version_id: str | None = Field(max_length=100)


class ProjectSpeechEdit(Revision):
    voice: str = Field(min_length=1, max_length=200)


class SpeechEdit(Revision):
    speed: float = Field(default=1, ge=0.5, le=2, allow_inf_nan=False)
    pronunciation: dict[str, str] = Field(default_factory=dict, max_length=32)

    @field_validator('pronunciation')
    @classmethod
    def pronunciation_values(cls, value):
        if any(not 1 <= len(k) <= 80 or not 1 <= len(v) <= 200
               or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in k + v)
               for k, v in value.items()):
            raise ValueError('Invalid pronunciation')
        return value


class AudioAdoption(Fields):
    version_id: str = Field(min_length=1, max_length=100)
    expected_head_audio_version_id: str | None = Field(max_length=100)


class TimingEdit(Revision):
    leading_seconds: float = Field(default=0, ge=0, le=10, allow_inf_nan=False)
    trailing_seconds: float = Field(default=0, ge=0, le=10, allow_inf_nan=False)


class Cue(Fields):
    start: float = Field(ge=0, le=1800, allow_inf_nan=False)
    end: float = Field(gt=0, le=1800, allow_inf_nan=False)
    text: str = Field(min_length=1, max_length=500)


class CaptionEdit(Revision):
    audio_version_id: str = Field(min_length=1, max_length=100)
    cues: list[Cue] = Field(min_length=1, max_length=200)


class RenderRequest(Revision):
    silent: bool = Field(default=False, strict=True)
    subtitles: bool = Field(default=True, strict=True)


class MotionAdoption(Revision):
    version_id: str = Field(min_length=1, max_length=100)
    expected_head_version_id: str | None = Field(max_length=100)


class VisualMode(Revision):
    mode: Literal['static', 'motion']


class MotionAnchor(Fields):
    beat_id: str = Field(min_length=1, max_length=100)
    start: float = Field(ge=0, le=300, allow_inf_nan=False)
    end: float = Field(gt=0, le=300, allow_inf_nan=False)


class MotionTimingReview(Revision):
    audio_version_id: str = Field(min_length=1, max_length=100)
    expected_alignment_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')


class MotionTimingEdit(MotionTimingReview):
    segments: list[MotionAnchor] = Field(min_length=1, max_length=24)
    correction_reason: str = Field(default='Manually adjusted audio anchors', min_length=1, max_length=240)


class MotionRenderRequest(Revision):
    purpose: Literal['draft', 'delivery'] = 'draft'
    subtitles: bool = Field(default=False, strict=True)
    scene_id: str | None = Field(default=None, min_length=1, max_length=100)
    motion_version_id: str | None = Field(default=None, min_length=1, max_length=100)
    audio_version_id: str | None = Field(default=None, min_length=1, max_length=100)
    end_hold_seconds: int = Field(default=0, ge=0, le=5, strict=True)
    continuity_version_id: str | None = Field(default=None, min_length=1, max_length=100)


class ContinuityLink(Fields):
    from_scene_id: str = Field(min_length=1, max_length=100)
    from_element_id: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,31}$')
    to_scene_id: str = Field(min_length=1, max_length=100)
    to_element_id: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,31}$')
    mode: Literal['retain', 'copy']


class ContinuityProposal(Revision):
    links: list[ContinuityLink] | None = Field(default=None, max_length=207)


class ContinuityAdoption(Revision):
    version_id: str = Field(min_length=1, max_length=100)
    expected_head_version_id: str | None = Field(default=None, max_length=100)


def media_response(data, request, media_type, filename):
    """Serve one bounded byte range so the authenticated player can seek."""
    headers = {'Accept-Ranges': 'bytes', 'Content-Disposition': f'inline; filename="{filename}"'}
    value = request.headers.get('range')
    if value:
        matched = re.fullmatch(r'bytes=([0-9]{0,12})-([0-9]{0,12})', value)
        if not matched or not any(matched.groups()):
            return Response(status_code=416, headers={'Content-Range': f'bytes */{len(data)}'})
        left, right = matched.groups()
        if left:
            start, end = int(left), min(int(right) if right else len(data) - 1, len(data) - 1)
        else:
            length = int(right)
            start, end = max(0, len(data) - length), len(data) - 1
        if start > end or start >= len(data):
            return Response(status_code=416, headers={'Content-Range': f'bytes */{len(data)}'})
        headers['Content-Range'] = f'bytes {start}-{end}/{len(data)}'
        return Response(data[start:end + 1], media_type=media_type, status_code=206, headers=headers)
    return Response(data, media_type=media_type, headers=headers)


def preview_html(source, format):
    if format == 'html':
        return source
    return ('<!doctype html><html><head><meta charset="utf-8"><style>'
            'html,body{margin:0;width:100%;height:100%;background:#0e1420;overflow:hidden}'
            'svg{display:block;width:100%;height:100%;object-fit:contain}</style></head><body>' + source + '</body></html>')


def export_project(store, owner, project):
    if not project['scenes'] or any(not scene['head_version_id'] for scene in project['scenes']):
        raise ServiceError('unadopted_scenes', 409)
    buffer = io.BytesIO()
    manifest = dict(schema_version='1', title=project['title'], style=project['style'], scenes=[])
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for i, scene in enumerate(project['scenes'], 1):
            version = store.version(owner, scene['head_version_id'])
            name = f'scenes/{i:03d}.{version["format"]}'
            page = f'preview/{i:03d}.html'
            archive.writestr(name, version['source'])
            archive.writestr(page, preview_html(version['source'], version['format']))
            manifest['scenes'].append(dict(index=i, title=scene['title'], narration=scene['narration'],
                                          duration_seconds=scene['duration_seconds'], format=version['format'],
                                          source=name, preview=page, version_id=version['id'],
                                          source_sha256=hashlib.sha256(version['source'].encode()).hexdigest()))
        archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
        # Inline sources in isolated srcdoc frames work when opened from file:// too.
        frames = ''.join(f'<iframe sandbox="" title="镜头 {i}" data-seconds="{s["duration_seconds"]}" '
                         f'srcdoc="{html.escape(preview_html(store.version(owner, s["version_id"])["source"], s["format"]), quote=True)}"></iframe>'
                         for i, s in enumerate(manifest['scenes'], 1))
        archive.writestr('index.html', '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src &apos;none&apos;; '
            'script-src &apos;unsafe-inline&apos;; style-src &apos;unsafe-inline&apos;; frame-src about:;">'
            '<title>' + html.escape(project['title']) + '</title><style>'
            'body{margin:0;background:#0e1420;color:white;font:16px sans-serif;text-align:center}'
            'iframe{display:none;width:100vw;height:calc(100vh - 64px);border:0}'
            'iframe.active{display:block}button{margin:12px;padding:8px 20px}</style>'
            + frames + '<button id="play">播放 / 暂停</button><button id="prev">上一镜</button>'
            '<button id="next">下一镜</button><span id="position"></span>'
            '<script>const fs=[...document.querySelectorAll("iframe")];let i=0,t=null;'
            'function show(n){i=(n+fs.length)%fs.length;fs.forEach((f,k)=>f.classList.toggle("active",i===k));'
            'document.getElementById("position").textContent=(i+1)+" / "+fs.length}'
            'function stop(){clearTimeout(t);t=null}function step(){show(i+1);schedule()}'
            'function schedule(){t=setTimeout(step,Number(fs[i].dataset.seconds)*1000)}'
            'document.getElementById("play").onclick=()=>{if(t)stop();else schedule()};'
            'document.getElementById("prev").onclick=()=>{stop();show(i-1)};'
            'document.getElementById("next").onclick=()=>{stop();show(i+1)};show(0);</script></html>')
        archive.writestr('README.txt', '打开 index.html 查看已采用版本的顺序预览。\n'
                          '这是 SVG/HTML 素材包，不包含配音、音画同步或 MP4 编码。\n'
                          '动画在各 iframe 载入时开始；顺序播放器用于审阅，不是帧精确时间轴。\n')
    return buffer.getvalue()


_SEQUENCE_TABLES = frozenset({'production_sequences', 'production_sequence_sources',
    'production_sequence_runs', 'production_sequence_rounds', 'production_requirement_batches',
    'production_sequence_requests', 'production_sequence_events'})


def _check_sequence_database(path):
    with closing(sqlite3.connect(Path(path).as_uri() + '?mode=rw', uri=True, timeout=1)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not _SEQUENCE_TABLES <= tables:
            raise sqlite3.DatabaseError('Production sequence schema is missing')


def _production_sequence_ledger(store):
    path = Path(store.path).with_name('production-sequences.sqlite3')
    # An outbox with no acknowledged ID may already have committed in the
    # sidecar. Refuse to replace missing history, including that crash window.
    with store.transaction() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = False
        if 'production_runs' in tables:
            for row in db.execute('SELECT document FROM production_runs'):
                run = json.loads(row[0])
                registration = run.get('sequence_registration') or {}
                if 'sequence_intent' in run or registration.get('sequence_id') is not None:
                    required = True
                    break
    if required:
        try:
            _check_sequence_database(path)
        except sqlite3.Error:
            raise ValueError('Restore the existing production sequence database before starting the workbench') from None
    return ProductionSequenceStore(path)


def create_app(*, db_path=None, gateway=None, local_mode=False, background=True, trusted_hosts=None,
               speech_client=None, renderer=None, render_enabled=None,
               explanation_gateway=None, explanation_enabled=None, motion_gateway=None,
               motion_enabled=None, motion_renderer=None, motion_runtime=None,
               process_gateway=None, process_enabled=None, creative_gateway=None, creative_enabled=None,
               method_adapter=None, creative_capabilities=None, joint_plan_gateway=None,
               joint_plan_enabled=None, production_runs_enabled=None,
               skill_gateway=None, skill_adapter=None, skill_production=True, film_creation=None,
               resource_planning_gateway=None, resource_producer_catalog=None, python2d_renderer=None,
               image_reviewer=None, image_producer_options=None,
               refinement_service=None, refinement_enabled=None, scene_space_adapter=None,
               rendering_foundation_enabled=None, evaluation_skills=None, narrative_learning=None,
               sound_learning=None, joint_plan_editorial_gateway=None, joint_plan_editorial_enabled=None,
               refinement_timeline_review=None, staged_joint_plan_enabled=None,
               staged_creative_gateway=None, staged_technical_gateway=None,
               staged_independent_enabled=None, staged_independent_gateway=None,
               staged_silent_enabled=None, recording_first_enabled=None, recording_aligner=None):
    if type(skill_production) is not bool:
        raise ValueError('An explicit boolean Skill production mode is required')
    explanation_settings = ExplanationSettings.from_env()
    enabled = explanation_settings.enabled if explanation_enabled is None else explanation_enabled
    if type(enabled) is not bool:
        raise ValueError('An explicit boolean explanation feature gate is required')
    joint_setting = os.environ.get('VIDEO_JOINT_PLAN_ENABLED', '1' if enabled else '0')
    if joint_plan_enabled is None and joint_setting not in {'0', '1'}:
        raise ValueError('Invalid joint plan feature settings')
    joint_gate = joint_setting == '1' if joint_plan_enabled is None else joint_plan_enabled
    if type(joint_gate) is not bool:
        raise ValueError('An explicit boolean joint plan feature gate is required')
    staged_setting = os.environ.get('VIDEO_STAGED_JOINT_PLAN_ENABLED', '0')
    if staged_joint_plan_enabled is None and staged_setting not in {'0', '1'}:
        raise ValueError('Invalid staged joint plan feature settings')
    staged_gate = staged_setting == '1' if staged_joint_plan_enabled is None else staged_joint_plan_enabled
    if type(staged_gate) is not bool:
        raise ValueError('An explicit boolean staged joint plan feature gate is required')
    independent_setting = os.environ.get('VIDEO_STAGED_INDEPENDENT_JOINT_PLAN_ENABLED', '0')
    if staged_independent_enabled is None and independent_setting not in {'0', '1'}:
        raise ValueError('Invalid independent joint plan feature settings')
    independent_gate = independent_setting == '1' if staged_independent_enabled is None else staged_independent_enabled
    if type(independent_gate) is not bool or independent_gate and not staged_gate:
        raise ValueError('Independent joint planning requires staged joint planning')
    silent_setting = os.environ.get('VIDEO_STAGED_SILENT_JOINT_PLAN_ENABLED', '0')
    if staged_silent_enabled is None and silent_setting not in {'0', '1'}:
        raise ValueError('Invalid silent joint plan feature settings')
    silent_gate = silent_setting == '1' if staged_silent_enabled is None else staged_silent_enabled
    if type(silent_gate) is not bool or silent_gate and not independent_gate:
        raise ValueError('Silent joint planning requires independent joint planning')
    editorial_setting = os.environ.get('VIDEO_JOINT_PLAN_EDITORIAL_REVIEW_ENABLED', '0')
    recording_setting = os.environ.get('VIDEO_RECORDING_FIRST_ENABLED', '0')
    if recording_first_enabled is None and recording_setting not in {'0', '1'}:
        raise ValueError('Invalid recording-first feature settings')
    recording_gate = recording_setting == '1' if recording_first_enabled is None else recording_first_enabled
    if type(recording_gate) is not bool or recording_gate and not independent_gate:
        raise ValueError('Recording first requires independent joint planning')
    if joint_plan_editorial_enabled is None and editorial_setting not in {'0', '1'}:
        raise ValueError('Invalid joint plan editorial review feature settings')
    editorial_gate = editorial_setting == '1' if joint_plan_editorial_enabled is None else joint_plan_editorial_enabled
    if type(editorial_gate) is not bool:
        raise ValueError('An explicit boolean joint plan editorial review feature gate is required')
    motion_settings = MotionSettings.from_env()
    if creative_capabilities is None:
        creative_capabilities = creative_runtime_capabilities(
            motion_settings.runtime_fingerprint if motion_runtime is None else motion_runtime,
            skill_production=skill_production)
    motion_gate = motion_settings.enabled if motion_enabled is None else motion_enabled
    if type(motion_gate) is not bool:
        raise ValueError('An explicit boolean motion feature gate is required')
    process_gate = motion_settings.process_enabled if process_enabled is None else process_enabled
    if type(process_gate) is not bool:
        raise ValueError('An explicit boolean process feature gate is required')
    process_gate = process_gate and motion_gate
    creative_gate = motion_settings.creative_enabled if creative_enabled is None else creative_enabled
    if type(creative_gate) is not bool:
        raise ValueError('An explicit boolean creative feature gate is required')
    creative_gate = creative_gate and motion_gate
    owned_client = None
    owned_production_client = None
    owned_skill_client = None
    owned_joint_plan_client = None
    owned_joint_plan_editorial_client = None
    owned_resource_planning_client = None
    owned_film_client = None
    owned_film_renderer = None
    owned_recorded_export_renderer = None
    owned_speech_client = None
    owned_scene_space_client = None
    if gateway is None:
        settings = AgentSettings.from_env()
        if settings:
            owned_client = AgentClient(settings.base_url, settings.token)
            gateway = VideoAgentGateway(owned_client, settings.revision)
    store = Store(db_path or os.environ.get('VIDEO_WORKBENCH_DB', '.runtime/video-workbench/workbench.db'),
                  narrative_publisher=os.environ.get('VIDEO_NARRATIVE_PUBLISHER_OWNER')
                  or os.environ.get('VIDEO_METHOD_LAB_PUBLISHER_OWNER'),
                  narrative_input_mode=os.environ.get('VIDEO_NARRATIVE_AGENT_INPUT_MODE', 'structured'))
    if narrative_learning is None:
        from .narrative_runtime import build_narrative_library
        narrative_learning = build_narrative_library(store.path)
    store.narrative_library = narrative_learning
    if sound_learning is None:
        from .sound_learning_runtime import build_sound_library
        sound_learning = build_sound_library(store.path)
    if speech_client is None:
        speech_settings = SpeechSettings.from_env()
        if speech_settings:
            speech_client = owned_speech_client = SpeechClient(speech_settings)
    if speech_client:
        if speech_client.settings.voice_discovery:
            speech_client.discover_voices()
        store.configure_speech_provider(speech_client.settings.model, speech_client.settings.voice,
                                        [v['id'] for v in speech_client.voice_catalog])
    from .sound_pause_service import PauseStudyService
    pause_studies = PauseStudyService(sound_learning.path.with_name('pause-studies.db'),
                                      sound_learning, speech_client)
    from .narrative_learning_media import ZipformerNarrativeASR
    from .sound_reference_audio import SoundReferenceAudio
    from .sound_reference_comparison_service import ReferenceComparisonService
    from .sound_reference_subtitles import SoundReferenceSubtitles
    reference_audio = SoundReferenceAudio(ZipformerNarrativeASR.from_env() if sound_learning.engine else None)
    from .narration_review import NarrationReview
    narration_review = NarrationReview(store, reference_audio)
    sound_media = getattr(sound_learning.engine, 'media', None)
    subtitle_reader = (SoundReferenceSubtitles(sound_media.source, getattr(sound_learning.engine, 'model', None))
                       if sound_media is not None else None)
    reference_comparisons = ReferenceComparisonService(
        sound_learning.path.with_name('reference-comparisons.db'), sound_learning, speech_client,
        audio_diagnostics=reference_audio, subtitle_reader=subtitle_reader,
    )
    workflow = Workflow(store, gateway)
    # Keep an Agent handle for reconciling already admitted work even when new
    # explanation generation is disabled. The public admission gate stays shut.
    if explanation_gateway is None and isinstance(gateway, VideoAgentGateway):
        explanation_gateway = ExplanationAgentGateway(gateway.client, explanation_settings.revision)
    explanation_store = ExplanationStore(store)
    explanation_workflow = ExplanationWorkflow(explanation_store, explanation_gateway, enabled=enabled)
    motion_store = MotionStore(store, runtime_capabilities=creative_capabilities,
                               skill_production=skill_production)
    continuity_store = ContinuityStore(store, motion_store)
    motion_timing = MotionTiming(motion_store)
    if motion_gateway is None and isinstance(gateway, VideoAgentGateway):
        motion_gateway = MotionAgentGateway(gateway.client, motion_settings.revision)
    if process_gateway is None and isinstance(gateway, VideoAgentGateway):
        process_gateway = ProcessAgentGateway(gateway.client, motion_settings.process_revision)
    if creative_gateway is None:
        production_settings = ProductionAgentSettings.from_env()
        if production_settings:
            owned_production_client = AgentClient(production_settings.base_url, production_settings.token)
            creative_gateway = ProductionCreativeAgentGateway(owned_production_client, production_settings.revision)
    method_client = None
    if method_adapter is None or skill_adapter is None:
        method_settings = ProductionMethodSettings.from_env()
        if method_settings:
            from .animation_method_http import MethodLabClient, CreationTransportError
            from .animation_method_production import MethodProductionAdapter
            from .animation_wikiskill_production import LibrarySkillProductionAdapter
            method_client = MethodLabClient(method_settings.base_url, method_settings.token)

            def method_request(call, *args):
                try:
                    return call(*args)
                except CreationTransportError as error:
                    raise ServiceError('creative_methods_unavailable', error.status) from None

            # Only released packages are read as the configured publisher.
            # Recipient identity and task freezes remain the real project owner;
            # no browser input can select another publisher or read their Wiki.
            def released_catalogue(owner):
                return method_request(method_client.published_catalog, method_settings.publisher_owner or owner)

            def released_methods(owner, body):
                return method_request(method_client.published_methods, method_settings.publisher_owner or owner, body)

            if method_adapter is None:
                method_adapter = MethodProductionAdapter(
                    lambda owner: method_request(method_client.published_catalog, owner),
                    lambda owner, body: method_request(method_client.published_methods, owner, body),
                    ledger_path=Path(store.path).with_name('production-method-freezes.sqlite3'))
            if skill_adapter is None:
                skill_adapter = LibrarySkillProductionAdapter(
                    lambda owner: method_request(method_client.wikiskill_active, method_settings.publisher_owner or owner),
                    lambda owner, release_id: method_request(method_client.wikiskill_release,
                        method_settings.publisher_owner or owner, release_id),
                    lambda owner: method_request(method_client.wikiskill_catalogue, method_settings.publisher_owner or owner),
                    ledger_path=Path(store.path).with_name('production-skill-freezes.sqlite3'),
                    legacy_read=released_methods)
    if skill_gateway is None and skill_adapter is not None:
        skill_settings = SkillProductionAgentSettings.from_env()
        if skill_settings:
            owned_skill_client = AgentClient(skill_settings.base_url, skill_settings.token)
            skill_gateway = SkillProductionAgentGateway(owned_skill_client, skill_adapter, skill_settings.revision)
    if joint_plan_gateway is None:
        joint_settings = JointPlanAgentSettings.from_env()
        if joint_settings:
            owned_joint_plan_client = AgentClient(joint_settings.base_url, joint_settings.token)
        joint_client = owned_joint_plan_client or owned_production_client or (
            gateway.client if isinstance(gateway, VideoAgentGateway) else None)
        if joint_client is not None:
            joint_plan_gateway = JointPlanAgentGateway(joint_client,
                os.environ.get('VIDEO_JOINT_PLAN_PROFILE_REVISION', '1'), skill_adapter=skill_adapter)
    if isinstance(joint_plan_gateway, JointPlanAgentGateway):
        from .joint_plan_gateway import (
            StagedJointPlanCreativeGateway, StagedJointPlanCreativeStepGateway, StagedJointPlanTechnicalGateway,
        )

        if staged_creative_gateway is None:
            staged_creative_gateway = StagedJointPlanCreativeGateway(joint_plan_gateway.client)
        if staged_independent_gateway is None:
            staged_independent_gateway = StagedJointPlanCreativeStepGateway(joint_plan_gateway.client)
        if staged_technical_gateway is None and callable(getattr(skill_adapter, 'get_bundle', None)):
            staged_technical_gateway = StagedJointPlanTechnicalGateway(joint_plan_gateway.client, skill_adapter)
    if rendering_foundation_enabled is None:
        rendering_foundation_enabled = os.environ.get('VIDEO_SPATIAL_FOUNDATION_PLANNING_ENABLED', '0') == '1'
    from .staged_plan_sound_references import freeze_staged_sound_references

    def staged_sound_references(owner, planning_input):
        return freeze_staged_sound_references(owner, sound_learning, pause_studies, planning_input)

    if recording_aligner is None and os.environ.get('VIDEO_RECORDING_WENET_DIR'):
        from .candidate_recording import local_aligner
        recording_aligner = local_aligner(os.environ['VIDEO_RECORDING_WENET_DIR'],
                                          os.environ.get('VIDEO_RECORDING_SENSEVOICE_DIR'))
    if recording_gate and (speech_client is None or recording_aligner is None):
        raise ValueError('Recording first requires speech and alignment providers')
    joint_plan_store = JointPlanStore(store, runtime_capabilities=creative_capabilities, skill_adapter=skill_adapter,
        recording_first_enabled=recording_gate, recording_speech=speech_client, recording_aligner=recording_aligner,
        rendering_foundation=rendering_foundation_enabled,
        narrative_attribution=os.environ.get('VIDEO_JOINT_PLAN_NARRATIVE_ATTRIBUTION_ENABLED', '0') == '1',
        staged_enabled=staged_gate, staged_sound_references=staged_sound_references,
        staged_independent_enabled=independent_gate, staged_silent_enabled=silent_gate)
    if resource_planning_gateway is None:
        resource_settings = ResourcePlanningAgentSettings.from_env()
        if resource_settings is not None:
            owned_resource_planning_client = AgentClient(resource_settings.base_url, resource_settings.token)
            resource_planning_gateway = ResourcePlanningAgentGateway(
                owned_resource_planning_client, resource_settings.revision)
    resource_planner = None
    extra_producers = {}
    if resource_planning_gateway is not None:
        resource_planner = ResourcePlanningCoordinator(joint_plan_store, resource_planning_gateway,
            producer_catalog=resource_producer_catalog or (
                lambda owner: admitted_resource_producers(film_creation, owner, extra_producers=extra_producers)))
        joint_plan_store.resource_producer_catalog = resource_planner.producer_catalog
    if joint_plan_editorial_gateway is None:
        editorial_settings = JointPlanEditorialAgentSettings.from_env()
        if editorial_settings is not None:
            from .joint_plan_editorial_gateway import JointPlanEditorialAgentGateway
            owned_joint_plan_editorial_client = AgentClient(editorial_settings.base_url, editorial_settings.token)
            joint_plan_editorial_gateway = JointPlanEditorialAgentGateway(owned_joint_plan_editorial_client,
                editorial_settings.revision, skill_repository=evaluation_skills)
    joint_plan_workflow = JointPlanWorkflow(joint_plan_store, joint_plan_gateway, enabled=joint_gate,
        method_adapter=skill_adapter if callable(getattr(skill_adapter, 'pin', None)) else method_adapter,
        resource_planner=resource_planner, editorial_gateway=joint_plan_editorial_gateway,
        staged_creative_gateway=staged_creative_gateway, staged_technical_gateway=staged_technical_gateway,
        staged_independent_gateway=staged_independent_gateway)
    motion_workflow = MotionWorkflow(motion_store, motion_gateway, enabled=motion_gate,
                                    process_gateway=process_gateway, process_enabled=process_gate,
                                    creative_gateway=creative_gateway, creative_enabled=creative_gate,
                                    method_adapter=method_adapter, skill_adapter=skill_adapter,
                                    skill_gateway=skill_gateway)
    owned_motion_renderer = None
    if motion_renderer is None and os.environ.get('VIDEO_MOTION_RENDER_URL'):
        from .motion_render_adapter import configured_motion_renderer
        motion_renderer = owned_motion_renderer = configured_motion_renderer()
    runtime = motion_settings.runtime_fingerprint if motion_runtime is None else motion_runtime
    audio_workflow = AudioWorkflow(store, speech_client)
    production = Production(store, renderer=renderer,
        enabled=render_enabled if render_enabled is not None else os.environ.get('VIDEO_RENDER_ENABLED') == '1',
        motion_store=motion_store, motion_timing=motion_timing, motion_renderer=motion_renderer,
        motion_enabled=motion_gate, runtime_fingerprint=runtime, continuity_store=continuity_store)
    batch_store = BatchStore(store, motion_store, production)
    batch_workflow = BatchWorkflow(batch_store, enabled=motion_gate)
    if film_creation is None:
        film_settings = FilmProductionSettings.from_env()
        with store.transaction() as db:
            film_tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            film_history = any(db.execute('SELECT 1 FROM ' + table + ' LIMIT 1').fetchone()
                for table in ('film_module_operations', 'film_render_operations') if table in film_tables)
            if not film_history:
                film_history = any(json.loads(row[0]).get('renderer_mode') == 'hyperframes-film'
                    for row in db.execute('SELECT document FROM production_runs')) if 'production_runs' in film_tables else False
        if film_settings is not None or film_history:
            from .film_creation_store import FilmCreationStore
            from .film_creation_workflow import FilmCreationWorkflow
            from .film_module_gateway import FilmModuleAgentGateway
            from .film_preview_config import FilmPreviewRelease
            from .film_render_adapter import RemoteFilmRenderer
            from .film_source_runtime_admission_export_settings import FilmRecordedExportSettings
            from .motion_render_adapter import read_secret
            module_settings = FilmModuleAgentSettings.from_env()
            manim_settings = FilmManimSettings.from_env(film_settings)
            recorded_export_settings = FilmRecordedExportSettings.from_env()
            if recorded_export_settings is not None:
                owned_recorded_export_renderer = recorded_export_settings.renderer()
            resource_client = None
            if manim_settings is not None:
                from .manim_film_resource_http import ManimFilmResourceClient
                resource_client = ManimFilmResourceClient(manim_settings.base_url, manim_settings.token)
            module_gateway = None
            if module_settings is not None and skill_adapter is not None:
                owned_film_client = AgentClient(module_settings.base_url, module_settings.token)
                module_gateway = FilmModuleAgentGateway(owned_film_client, skill_adapter, module_settings.revision)
            film_url = os.environ.get('VIDEO_FILM_RENDER_URL', '')
            film_token = os.environ.get('VIDEO_FILM_RENDER_TOKEN_FILE', '')
            if bool(film_url) != bool(film_token):
                raise ValueError('Configure the dedicated whole-film renderer origin and credential together')
            if film_url:
                owned_film_renderer = RemoteFilmRenderer(film_url, read_secret(film_token))
            preview_settings = FilmPreviewRelease.from_env(None if film_settings is None else dict(
                image=film_settings.image, runtime_fingerprint=film_settings.runtime_fingerprint,
                trusted_host_sha256=film_settings.trusted_host_sha256))
            if film_settings is None:
                creation_store = FilmCreationStore.for_recovery(store)
            else:
                creation_store = FilmCreationStore(store,
                    profile_revision=module_settings.revision if module_settings else '1',
                    runtime_capabilities=film_settings.runtime_capabilities,
                    runtime_fingerprint=film_settings.runtime_fingerprint,
                    host_files=film_settings.host_files, trusted_host_sha256=film_settings.trusted_host_sha256,
                    image=film_settings.image, assets=film_settings.assets, enabled=film_settings.enabled,
                    capture_policy=getattr(film_settings, 'capture_policy', None),
                    resource_authoring=manim_settings.context if manim_settings is not None else None,
                    source_runtime_admission=getattr(film_settings, 'source_runtime_admission', None),
                    source_runtime_admission_file=getattr(film_settings, 'source_runtime_admission_file', None),
                    execution_admission_sha256=getattr(film_settings, 'admission', {}).get('sha256'),
                    recorded_export=recorded_export_settings)
            film_creation = FilmCreationWorkflow(creation_store, module_gateway, skill_adapter,
                owned_film_renderer, enabled=film_settings.enabled if film_settings is not None else False,
                render_readiness=lambda: execution_readiness(owned_film_renderer, film_settings)
                    if film_settings is not None else {'available': False}, resource_client=resource_client,
                recorded_export_renderer=owned_recorded_export_renderer,
                recorded_export_readiness=lambda: recorded_export_settings.readiness(owned_recorded_export_renderer)
                    if recorded_export_settings is not None else {'available': False},
                git_preview_release=preview_settings.release if preview_settings is not None else None,
                git_preview_readiness=lambda: preview_settings.readiness(owned_film_renderer)
                    if preview_settings is not None else {'available': False})
    if scene_space_adapter is None:
        from .scene_space_production import configured_scene_space_production
        scene_space_adapter,owned_scene_space_client=configured_scene_space_production(store,
            library_adapter=skill_adapter,fallback_agent_client=owned_production_client or (
                gateway.client if isinstance(gateway,VideoAgentGateway) else None))
    if rendering_foundation_enabled:
        from .spatial_rendering_route import planning_capabilities
        joint_plan_store.rendering_capabilities = lambda owner, project_id: planning_capabilities(
            owner, project_id, film_creation, scene_space_adapter)
    production_sequence_store = _production_sequence_ledger(store)
    from .production_workspace import ProductionWorkspace
    production_workspace = ProductionWorkspace.configured(store, production_sequence_store,
                                                          film_creation, scene_space_adapter)
    catalog_owner = os.environ.get('VIDEO_PROJECT_CATALOG_OWNER', '').strip()
    catalog = None
    if production_workspace and catalog_owner:
        from .project_catalog import ProjectCatalog
        catalog = ProjectCatalog(store, production_workspace.git, catalog_owner)
        if os.environ.get('VIDEO_PROJECT_HISTORY_DB'):
            from .catalog_history import CatalogHistory
            catalog.history = CatalogHistory.configured(os.environ['VIDEO_PROJECT_HISTORY_DB'], catalog_owner,
                                                       os.environ.get('VIDEO_PROJECT_HISTORY_SCOPE'))
    production_prefab_store = ProductionPrefabStore(store)
    production_reference_store = ProductionReferenceStore(store)
    production_layer_store = ProductionLayerStore(store)
    if image_producer_options is None and os.environ.get('VIDEO_GENERATED_IMAGES') == '1':
        from .generated_image_producer import options_from_env
        from .generated_image_review import reviewer_from_env
        image_producer_options = options_from_env()
        if image_reviewer is None:
            image_reviewer = reviewer_from_env()
    production_run_store = ProductionRunStore(store, joint_plan_store, motion_store, production,
        image_reviewer=image_reviewer, image_producer_options=image_producer_options,
        film_creation=film_creation, sequence_store=production_sequence_store, scene_space_adapter=scene_space_adapter,
        workspace=production_workspace, resource_prefab_store=production_prefab_store,
        reference_store=production_reference_store, layer_store=production_layer_store)
    if production_run_store.resource_stage is not None and (
            python2d_renderer is not None or os.environ.get('VIDEO_PYTHON2D_PREFABS') == '1'):
        from .python2d_production import create_producer, offer
        python2d = create_producer(store, runtime=python2d_renderer)
        if python2d is not None:
            production_run_store.resource_stage.producers['python2d'] = python2d
            extra_producers['python2d'] = offer(film_creation, python2d)
    production_animatic_store = ProductionAnimaticStore(store)
    production_run_store.animatic_store = production_animatic_store
    joint_plan_store.animatic_store = production_animatic_store
    production_review_store = ProductionReviewStore(store)
    production_revision_budget_store = ProductionRevisionBudgetStore(store)
    reference_use_store = ProductionReferenceUseStore(store)
    production_task_store = ProductionTaskStore(store)
    production_task_execution_store = ProductionTaskExecutionStore(store)
    production_engine_comparison_store = ProductionEngineComparisonStore(store)
    if production_workspace is not None and film_creation is not None:
        from .art_library import ArtRepository
        film_creation.art_repository = ArtRepository(production_workspace.git)
    from .character_studies import CharacterStudies
    from .art_agent import ArtAgent, from_env as art_gateway_from_env
    art_gateway = art_gateway_from_env()
    character_studies = CharacterStudies(store, getattr(film_creation, 'art_repository', None),
                                         agent=ArtAgent(store, art_gateway, evaluation_skills))
    production_run_store.character_studies = character_studies
    directions = DirectionStudio(store, character_studies, film=film_creation)
    production_run_store.directions = directions
    author_configured = ((skill_gateway is not None and skill_adapter is not None) if skill_production
                         else (creative_gateway is not None and method_adapter is not None))
    run_dependencies = (joint_gate and motion_gate and speech_client is not None and creative_gate
        and author_configured
        and motion_renderer is not None and runtime is not None)
    if film_creation is not None:
        # A configured whole-film path never falls back to per-scene rendering.
        # Fresh exact release/profile preflight belongs to start(), before TTS.
        run_dependencies = joint_gate and speech_client is not None and film_creation.enabled
    if scene_space_adapter is not None and scene_space_adapter.enabled:
        run_dependencies = joint_gate
    if production_runs_enabled is not None and type(production_runs_enabled) is not bool:
        raise ValueError('An explicit boolean production run feature gate is required')
    production_run_workflow = ProductionRunWorkflow(production_run_store,
        enabled=bool(run_dependencies) if production_runs_enabled is None else production_runs_enabled)
    from .production_refinement_workflow import ProductionRefinementWorkflow
    refinement_setting = os.environ.get('VIDEO_PRODUCTION_REFINEMENT_ENABLED', '0')
    if refinement_enabled is None:
        if refinement_setting not in {'0', '1'}:
            raise ValueError('Invalid VIDEO_PRODUCTION_REFINEMENT_ENABLED')
        refinement_enabled = refinement_service is not None or refinement_setting == '1'
    if type(refinement_enabled) is not bool:
        raise ValueError('An explicit boolean formal refinement feature gate is required')
    if refinement_timeline_review is None:
        timeline_setting = os.environ.get('VIDEO_REFINEMENT_TIMELINE_REVIEW_ENABLED', '0')
        if timeline_setting not in {'0', '1'}:
            raise ValueError('Invalid VIDEO_REFINEMENT_TIMELINE_REVIEW_ENABLED')
        refinement_timeline_review = timeline_setting == '1'
    if type(refinement_timeline_review) is not bool:
        raise ValueError('An explicit boolean timeline review setting is required')
    if refinement_service is None and refinement_enabled and film_creation is not None:
        if method_client is None:
            refinement_methods = ProductionMethodSettings.from_env()
            if refinement_methods is not None:
                from .animation_method_http import MethodLabClient
                method_client = MethodLabClient(refinement_methods.base_url, refinement_methods.token)
        if method_client is not None:
            from .film_review_client import FilmReviewGateway
            from .visual_sampling_http import VisualSamplingClient
            from .production_refinement_driver import ProductionRefinementDriver
            from .production_refinement_service import ProductionRefinementService
            from .evaluation_skill_delivery import configured_repository
            refinement_root = Path(store.path).with_name('formal-refinement')
            refinement_service = ProductionRefinementService(
                Path(store.path).with_name('production-refinements.sqlite3'), production_sequence_store,
                ProductionRefinementDriver(store, film_creation, FilmReviewGateway(method_client), refinement_root,
                    evaluation_skills=configured_repository(evaluation_skills),
                    sampling_client=VisualSamplingClient(method_client), timeline_review=refinement_timeline_review))
    refinement_workflow = ProductionRefinementWorkflow(store, production_sequence_store, refinement_service,
        enabled=bool(refinement_enabled and refinement_service is not None),
        activation_path=Path(store.path).with_name('production-refinement-activation.json'))
    shot_previews = None
    local_previews = None
    if film_creation is not None and film_creation.git_preview_available and method_client is not None:
        from .evaluation_skill_delivery import configured_repository
        from .film_review_client import FilmReviewGateway
        from .production_clip_review import ProductionClipReview
        from .production_shot_previews import ProductionShotPreviews
        from .visual_sampling_http import VisualSamplingClient
        shot_review = ProductionClipReview(VisualSamplingClient(method_client), FilmReviewGateway(method_client),
            evaluation_skills=configured_repository(evaluation_skills))
        directions.sampler = shot_review.sampler
        shot_previews = ProductionShotPreviews(store, film_creation, shot_review)
        shot_previews.budgets = production_revision_budget_store
        production_run_store.shot_previews = shot_previews
        from .production_local_preview import LocalPreviews
        local_previews = LocalPreviews(production_run_store, shot_previews)
        if (resource_planner is not None and os.environ.get('VIDEO_IMAGE_PLANNING') == '1'
                and shot_previews.available and callable(image_reviewer) and image_producer_options):
            adapter = production_run_store.resource_stage.producers.get('generated-image')
            capabilities = adapter.capabilities() if adapter else {}
            if capabilities.get('admitted'):
                from .generated_image_planning import select_from_env
                resource_planner.image_revision = capabilities['revision']
                resource_planner.image_selector = select_from_env
                resource_planner.image_postprocess = {'cutout', 'upscale', 'depth'} <= set(capabilities['capabilities'])

    from .formal_workflow import FormalWorkflow
    formal_workflow = FormalWorkflow(store, joint_plan_store, production_run_store, production_sequence_store,
        joint_plan_workflow=joint_plan_workflow, production_run_workflow=production_run_workflow,
        refinement_workflow=refinement_workflow, editorial_gate=editorial_gate)

    @asynccontextmanager
    async def lifespan(app):
        if background:
            narrative_learning.start()
            sound_learning.start()
            pause_studies.start()
            reference_comparisons.start()
            workflow.start()
            explanation_workflow.start()
            joint_plan_workflow.start()
            motion_workflow.start()
            audio_workflow.start()
            production.start()
            batch_workflow.start()
            if film_creation is not None:
                film_creation.start()
            if shot_previews is not None:
                shot_previews.start()
                local_previews.start()
            production_run_workflow.start()
            if production_workspace is not None:
                production_workspace.start()
                if catalog:
                    catalog.start()
            refinement_workflow.start()
            formal_workflow.start()
            character_studies.start()
            directions.start()
        yield
        directions.stop()
        character_studies.stop()
        formal_workflow.stop()
        reference_comparisons.close()
        pause_studies.close()
        sound_learning.close()
        narrative_learning.close()
        if shot_previews is not None:
            shot_previews.stop()
            local_previews.stop()
        refinement_workflow.stop()
        if production_workspace is not None:
            production_workspace.stop()
            if catalog:
                catalog.stop()
        production_run_workflow.stop()
        if film_creation is not None:
            film_creation.stop()
        batch_workflow.stop()
        production.stop()
        audio_workflow.stop()
        workflow.stop()
        explanation_workflow.stop()
        joint_plan_workflow.stop()
        motion_workflow.stop()
        if owned_motion_renderer is not None and hasattr(owned_motion_renderer, 'close'):
            owned_motion_renderer.close()
        if owned_client:
            owned_client.close()
        if owned_production_client:
            owned_production_client.close()
        if owned_skill_client:
            owned_skill_client.close()
        if owned_joint_plan_client:
            owned_joint_plan_client.close()
        if owned_joint_plan_editorial_client:
            owned_joint_plan_editorial_client.close()
        if owned_resource_planning_client:
            owned_resource_planning_client.close()
        if art_gateway is not None:
            art_gateway.client.close()
        if owned_film_client:
            owned_film_client.close()
        if owned_film_renderer is not None:
            owned_film_renderer.close()
        if owned_recorded_export_renderer is not None:
            owned_recorded_export_renderer.close()
        if owned_speech_client:
            owned_speech_client.close()
        if owned_scene_space_client:
            owned_scene_space_client.close()

    app = FastAPI(title='动态视频工作台', lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.store, app.state.workflow = store, workflow
    app.state.narrative_learning = narrative_learning
    app.state.sound_learning = sound_learning
    app.state.pause_studies = pause_studies
    app.state.sound_reference_comparisons = reference_comparisons
    app.state.audio_workflow, app.state.production = audio_workflow, production
    app.state.explanation_store, app.state.explanation_workflow = explanation_store, explanation_workflow
    app.state.joint_plan_store, app.state.joint_plan_workflow = joint_plan_store, joint_plan_workflow
    app.state.motion_store, app.state.motion_workflow, app.state.motion_timing = motion_store, motion_workflow, motion_timing
    app.state.continuity_store = continuity_store
    app.state.batch_store, app.state.batch_workflow = batch_store, batch_workflow
    app.state.production_run_store, app.state.production_run_workflow = production_run_store, production_run_workflow
    app.state.character_studies = character_studies
    app.state.directions = directions
    app.state.production_animatic_store = production_animatic_store
    app.state.production_review_store = production_review_store
    app.state.production_revision_budget_store = production_revision_budget_store
    app.state.reference_use_store = reference_use_store
    app.state.production_reference_store = production_reference_store
    app.state.production_layer_store = production_layer_store
    app.state.production_task_store = production_task_store
    app.state.production_task_execution_store = production_task_execution_store
    app.state.production_prefab_store = production_prefab_store
    app.state.production_engine_comparison_store = production_engine_comparison_store
    app.state.production_sequence_store = production_sequence_store
    app.state.refinement_service, app.state.refinement_workflow = refinement_service, refinement_workflow
    app.state.film_creation = film_creation
    app.state.scene_space_production = scene_space_adapter
    # Proxy mode must be bound behind an authenticated, header-scrubbing proxy.
    app.state.trusted_hosts = set(trusted_hosts or {'127.0.0.1', 'localhost', '[::1]'})

    def principal(request: Request):
        return authenticate(request, service='video-service',
                            local_subject='local-developer' if local_mode else None)

    def identity(authenticated=Depends(principal)):
        return authenticated.subject

    def mutation(request: Request, authenticated=Depends(principal)):
        origins = None if local_mode else (f'https://{request.headers["host"]}',)
        require_write(request, authenticated, allowed_origins=origins, local_mode=local_mode)
        return authenticated.subject

    def require_workflow_human(request):
        if principal(request).auth_kind == 'service':
            raise ServiceError('production_workflow_human_required', 403)

    def human_mutation(request: Request, owner=Depends(mutation)):
        require_workflow_human(request)
        return owner

    def require_workflow_available(project):
        if (project.get('workflow_mode') == 'automatic'
                and project.get('workflow_automation', {}).get('state') == 'running'):
            raise ServiceError('production_workflow_automatic_running', 409)

    def idempotency(value):
        if value is None or not re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', value):
            raise ServiceError('idempotency_key_required', 422)
        return value

    # These URLs are developer workspaces under the same authenticated site as the animation lab.
    developers = {s.strip() for s in os.environ.get('VIDEO_NARRATIVE_DEVELOPERS',
                  os.environ.get('VIDEO_LEARNING_OWNER', '')).split(',') if s.strip()}

    def library_identity(owner=Depends(identity)):
        if not local_mode and owner not in developers:
            raise ServiceError('learning_library_developer_required', 403)
        return owner

    def library_mutation(owner=Depends(mutation), developer=Depends(library_identity)):
        return owner

    from .learning_library_pages import register_learning_library_pages
    from .narrative_learning_http import register_narrative_learning_routes
    from .sound_learning_http import register_sound_learning_routes
    from .sound_pause_http import register_sound_pause_routes
    from .sound_reference_comparison_http import register_sound_reference_comparison_routes
    register_learning_library_pages(app, library_identity, listener_identity=identity, local_mode=local_mode)
    register_narrative_learning_routes(app, learning=narrative_learning,
                                       identity=library_identity, mutation=library_mutation)
    register_sound_learning_routes(app, learning=sound_learning,
                                   identity=library_identity, mutation=library_mutation)
    register_sound_pause_routes(app, studies=pause_studies, identity=library_identity,
                                mutation=library_mutation, listener_identity=identity, listener_mutation=mutation)
    register_sound_reference_comparison_routes(app, comparisons=reference_comparisons,
                                               identity=library_identity, mutation=library_mutation)

    @app.post('/api/v1/production-runs/{run_id}/shot-previews/{preview_id}/viewings', status_code=201)
    @app.post('/api/production-runs/{run_id}/shot-previews/{preview_id}/viewings', status_code=201)
    def start_preview_viewing(run_id: str, preview_id: str, body: dict, owner=Depends(mutation),
                              idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        if shot_previews is None:
            raise ServiceError('production_shot_preview_not_found', 404)
        result = production_review_store.start_viewing(owner, run_id, preview_id,
            body.get('reviewer_kind'), idempotency(idempotency_key))
        return dict(id=result['id'], duration_seconds=result['media']['duration_seconds'])

    @app.get('/api/v1/production-runs/{run_id}/creative-evidence')
    @app.get('/api/production-runs/{run_id}/creative-evidence')
    def production_creative_evidence(run_id: str, owner=Depends(identity)):
        if shot_previews is None:
            raise ServiceError('production_shot_preview_not_found', 404)
        return shot_previews.creative_evidence(owner, run_id)

    @app.get('/api/v1/production-runs/{run_id}/shot-previews/{preview_id}/video')
    @app.get('/api/production-runs/{run_id}/shot-previews/{preview_id}/video')
    def shot_preview_video(request: Request, run_id: str, preview_id: str, owner=Depends(identity)):
        if shot_previews is None:
            raise ServiceError('production_shot_preview_not_found', 404)
        _, raw = shot_previews.get(owner, run_id, preview_id, media=True)
        return media_response(raw, request, 'video/mp4', f'shot-preview-{preview_id}.mp4')

    learning_owner = os.environ.get('VIDEO_LEARNING_OWNER')
    if learning_owner:
        from .animation_method_http import MethodLabClient
        from .machine_learning_http import register_machine_learning_routes
        learning_settings = ProductionMethodSettings.from_env()
        learning_client = (MethodLabClient(learning_settings.base_url, learning_settings.token, timeout=150)
                           if learning_settings else None)
        register_machine_learning_routes(app, principal=principal, client=learning_client, owner=learning_owner)

    from .production_refinement_http import register_refinement_routes
    register_refinement_routes(app, store=store, sequences=production_sequence_store,
        runs=production_run_store, service=refinement_service, workflow=refinement_workflow,
        identity=identity, mutation=mutation)

    from .production_recovery_http import register_production_recovery_routes
    register_production_recovery_routes(app, identity=identity, film_creation=film_creation)

    from .production_git_preview_http import register_git_preview_routes
    from .production_local_preview import register_routes as register_local_preview_routes
    register_local_preview_routes(app, local_previews, identity=identity, mutation=mutation,
                                  media_response=media_response)
    register_git_preview_routes(app, store=store, workspace=production_workspace, identity=identity,
        mutation=mutation, idempotency=idempotency, media_response=media_response)

    from .production_selection_http import register_production_selection_routes
    register_production_selection_routes(app, store=store, sequences=production_sequence_store,
        identity=identity, mutation=mutation, idempotency=idempotency,
        require_workflow_human=require_workflow_human, require_workflow_available=require_workflow_available,
        refinements=refinement_service)

    from .audio_word_alignment_http import register_word_alignment_routes
    register_word_alignment_routes(app, store=store, runs=production_run_store, identity=identity, mutation=mutation)
    from .character_studies_http import register_character_routes
    register_character_routes(app, character_studies, identity, human_mutation, idempotency)
    direction_routes(app, directions, identity, human_mutation, idempotency)

    from .production_status_http import register_production_status_routes
    register_production_status_routes(app, store=store, joint=joint_plan_store, joint_workflow=joint_plan_workflow,
        runs=production_run_store, run_workflow=production_run_workflow, sequences=production_sequence_store,
        refinements=refinement_service, refinement_workflow=refinement_workflow, identity=identity,
        narration_configured=speech_client is not None,
        scene_space_enabled=bool(scene_space_adapter is not None and scene_space_adapter.enabled))

    @app.middleware('http')
    async def headers(request, call_next):
        # Host validation prevents DNS rebinding of the loopback development service.
        host = request.headers.get('host', '').rsplit(':', 1)[0] if ':' in request.headers.get('host', '') else request.headers.get('host', '')
        if request.headers.get('host', '').startswith('['):
            host = request.headers['host'].split(']')[0] + ']'
        if host not in app.state.trusted_hosts:
            return JSONResponse({'detail': {'code': 'invalid_host', 'message': '访问域名未配置。'}}, status_code=400)
        # The public proxy maps this prefix in production. Local development
        # serves the same browser assets directly on the loopback listener.
        if local_mode and request.scope['path'].startswith('/api/v1/'):
            request.scope['path'] = '/api/' + request.scope['path'][len('/api/v1/'):]
            raw_path = request.scope.get('raw_path')
            if raw_path and raw_path.startswith(b'/api/v1/'):
                request.scope['raw_path'] = b'/api/' + raw_path[len(b'/api/v1/'):]
        response = await call_next(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Cache-Control'] = 'no-store'
        if '/preview' not in request.url.path:
            response.headers['Content-Security-Policy'] = UI_CSP
        return response

    @app.exception_handler(ServiceError)
    @app.exception_handler(HTTPException)
    async def service_error(request, exc):
        if isinstance(exc, ServiceError):
            code, status, headers = exc.code, exc.status, None
        elif isinstance(exc.detail, dict) and isinstance(exc.detail.get('code'), str):
            code, status, headers = exc.detail['code'], exc.status_code, exc.headers
        else:
            return await http_exception_handler(request, exc)
        detail = {'code': code, 'message': MESSAGES.get(code, code)}
        if isinstance(exc, ServiceError) and code in {'spatial_rendering_engine_unavailable',
                'spatial_rendering_required_features_unavailable', 'spatial_rendering_optional_downgrade_forbidden'}:
            detail.update(getattr(exc, 'details', {}))
        return JSONResponse({'detail': detail},
                            status_code=status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse({'detail': {'code': 'invalid_request', 'message': '请检查输入字段和长度。'}}, status_code=422)

    def dispatchers_healthy(*, readiness=False):
        if not background:
            return True
        if workflow.gateway is not None and not workflow.healthy(readiness=readiness):
            return False
        if joint_plan_workflow.gateway is not None or any(joint_plan_workflow.staged_gateways.values()):
            return joint_plan_workflow.healthy(readiness=readiness)
        return True

    @app.get('/healthz')
    def health():
        if not dispatchers_healthy():
            return JSONResponse({'status': 'unhealthy'}, status_code=503)
        return {'status': 'ok'}

    @app.get('/readyz')
    def ready():
        # Readiness is local: never spend model calls or depend on an upstream
        # network round trip. mode=rw refuses to recreate a missing database.
        if gateway is None or not dispatchers_healthy(readiness=True):
            return JSONResponse({'status': 'not_ready'}, status_code=503)
        try:
            with closing(sqlite3.connect(Path(store.path).as_uri() + '?mode=rw', uri=True, timeout=1)) as db:
                db.execute('SELECT id FROM projects LIMIT 1').fetchone()
            _check_sequence_database(production_sequence_store.path)
        except sqlite3.Error:
            return JSONResponse({'status': 'not_ready'}, status_code=503)
        return {'status': 'ready'}

    reference_search = VisualReferenceSearch(method_client=method_client,
        narrative_learning=narrative_learning)

    def silent_planning_available():
        return silent_gate and motion_gate and joint_gate and joint_plan_workflow.configured

    @app.get('/api/v1/session', include_in_schema=False)
    @app.get('/api/session')
    def session(request: Request, response: Response, authenticated=Depends(principal)):
        return dict(user_id=authenticated.subject, csrf_token=issue_csrf(request, response, local_mode=local_mode),
                    narrative_learning_available=narrative_learning.engine is not None,
                    agent_configured=gateway is not None,
                    speech_configured=speech_client is not None,
                    speech_model=speech_client.settings.model if speech_client else None,
                    speech_voice=speech_client.settings.voice if speech_client else None,
                    speech_voices=speech_client.voice_catalog if speech_client else [],
                    media_configured=production.enabled,
                    explanation_configured=enabled and explanation_gateway is not None,
                    joint_plan_configured=joint_gate and joint_plan_workflow.configured,
                    staged_joint_plan_enabled=joint_gate and staged_gate,
                    recording_first_enabled=joint_gate and recording_gate,
                    staged_silent_joint_plan_enabled=silent_planning_available(),
                    production_runs_enabled=production_run_workflow.enabled,
                    production_refinement_enabled=refinement_workflow.enabled,
                    production_run_max_seconds=(MAX_FILM_SECONDS if film_creation is not None else
                        SILENT_MAX_SECONDS if scene_space_adapter is not None else None),
                    scene_space_production=bool(scene_space_adapter is not None and scene_space_adapter.enabled),
                    motion_enabled=motion_gate, motion_configured=motion_gate and motion_gateway is not None,
                    process_enabled=process_gate, process_configured=process_gate and process_gateway is not None,
                    creative_enabled=creative_gate, creative_configured=creative_gate and author_configured,
                    batch_enabled=motion_gate, continuity_enabled=motion_gate,
                    default_production_mode='motion' if motion_gate else 'static',
                    motion_render_configured=motion_gate and motion_renderer is not None and runtime is not None)

    @app.get('/api/projects')
    def projects(deleted: bool = False, archived: bool = False, owner=Depends(identity)):
        if archived and deleted:
            raise ServiceError('invalid_request', 422)
        if catalog and owner == catalog_owner:
            return catalog.listing(owner, deleted=deleted, archived=archived)
        if archived:
            return dict(projects=[])
        return dict(projects=store.list_projects(owner, deleted=deleted))

    @app.get('/api/projects/{project_id}/catalog-history')
    def catalog_history(project_id: str, owner=Depends(identity)):
        if not catalog:
            raise ServiceError('not_found', 404)
        return catalog.history_entry(owner, project_id)

    @app.get('/api/projects/{project_id}/catalog-history/media/{token}')
    def catalog_media(project_id: str, token: str, request: Request, owner=Depends(identity)):
        if not catalog or not catalog.history:
            raise ServiceError('not_found', 404)
        catalog.history_entry(owner, project_id)
        return catalog.history.media(project_id, token, request)

    @app.post('/api/projects/{project_id}/archive')
    def archive_project(project_id: str, body: Revision, owner=Depends(human_mutation)):
        if not catalog:
            raise ServiceError('not_found', 404)
        return dict(project=catalog.archive(owner, project_id, body.expected_revision, True))

    @app.post('/api/projects/{project_id}/unarchive')
    def unarchive_project(project_id: str, body: Revision, owner=Depends(human_mutation)):
        if not catalog:
            raise ServiceError('not_found', 404)
        return dict(project=catalog.archive(owner, project_id, body.expected_revision, False))

    @app.post('/api/projects/{project_id}/trash')
    def trash_project(project_id: str, body: Revision, owner=Depends(mutation)):
        if refinement_service is not None and any(row['status'] not in {'completed', 'failed', 'cancelled'}
                for row in refinement_service.list(owner, project_id)):
            raise ServiceError('project_delete_busy', 409)
        return dict(project=store.set_project_deleted(owner, project_id, body.expected_revision, deleted=True))

    @app.post('/api/projects/{project_id}/restore')
    def restore_project(project_id: str, body: Revision, owner=Depends(mutation)):
        return dict(project=store.set_project_deleted(owner, project_id, body.expected_revision, deleted=False))

    @app.post('/api/projects')
    def create_project(body: ProjectFields, request: Request, owner=Depends(mutation)):
        fields = body.model_dump(exclude={'workflow_mode', 'audio_mode', 'visual_cast', 'auto_publish_cast'})
        if body.visual_cast is not None:
            fields['workflow_brief_visual_cast'] = body.visual_cast
        if body.auto_publish_cast:
            require_workflow_human(request)
            if body.visual_cast == 'none':
                raise ServiceError('direction_visual_cast_conflict', 422)
            if body.workflow_mode != 'automatic':
                raise ServiceError('direction_automatic_consent_required',422)
            fields['auto_publish_cast'] = True
        if fields.get('series_id') is None:
            fields.pop('series_id', None)
        fields['production_mode'] = body.production_mode or ('motion' if motion_gate else 'static')
        if fields['production_mode'] == 'motion' and not motion_gate:
            raise ServiceError('motion_disabled', 503)
        if body.audio_mode == 'silent':
            if fields['production_mode'] != 'motion':
                raise ServiceError('production_workflow_requires_motion', 422)
            if not silent_planning_available():
                raise ServiceError('joint_plan_silent_unavailable', 503)
            fields['workflow_brief_audio_mode'] = 'silent'
        if fields['production_mode'] == 'motion':
            mode = body.workflow_mode or 'manual'
            if mode == 'automatic':
                if recording_gate and body.audio_mode != 'silent':
                    raise ServiceError('production_workflow_manual_required', 409)
                joint_plan_workflow.require_gateway()
                production_run_workflow.require_enabled()
                fields['workflow_automation'] = dict(state='running', phase='plan')
            fields.update(workflow_mode=mode, workflow_brief_confirmed=mode == 'automatic')
        elif body.workflow_mode is not None:
            raise ServiceError('production_workflow_requires_motion', 422)
        project = store.create_project(owner, fields)
        return motion_store.project(owner, project['id'])

    @app.get('/api/projects/{project_id}')
    def project(project_id: str, owner=Depends(identity)):
        return motion_store.project(owner, project_id)

    def brief_can_apply(db, owner, project_id):
        try:
            store._project_delete_busy(db, project_id, allow_paused_production=True)
        except ServiceError as error:
            if error.code == 'project_delete_busy':
                return False
            raise
        return refinement_service is None or not refinement_service.has_active(owner, project_id)

    @app.patch('/api/projects/{project_id}/workflow/brief')
    def edit_workflow_brief(project_id: str, body: WorkflowBriefEdit, owner=Depends(human_mutation)):
        with store.transaction() as db:
            project = store._project(db, owner, project_id)
            if project.get('production_mode') != 'motion' and not project.get('joint_plan'):
                raise ServiceError('production_workflow_requires_motion', 409)
            store._revision(project, body.expected_revision)
            values = dict(script=body.script, style=body.style)
            if body.visual_cast is not None and body.visual_cast != project.get('workflow_brief_visual_cast', 'auto'):
                values['workflow_brief_visual_cast'] = body.visual_cast
            if body.audio_mode is not None and body.audio_mode != project.get('workflow_brief_audio_mode', 'narration'):
                if body.audio_mode == 'silent' and not silent_planning_available():
                    raise ServiceError('joint_plan_silent_unavailable', 503)
                values['workflow_brief_audio_mode'] = body.audio_mode
            existing_facts = project.get('workflow_brief_locked_facts', [])
            locked_facts = (existing_facts if body.locked_facts is None else
                            [fact.model_dump(exclude_none=True) for fact in body.locked_facts])
            if locked_facts:
                from .staged_plan_facts import validate_staged_fact_locks
                frozen = joint_plan_store._content(dict(project, **values))
                validate_staged_fact_locks(frozen, locked_facts)
            if locked_facts != existing_facts:
                values['workflow_brief_locked_facts'] = locked_facts
            if 'duration_range_seconds' in body.model_fields_set:
                bounds = body.duration_range_seconds
                mode = values.get('workflow_brief_audio_mode', project.get('workflow_brief_audio_mode'))
                upper = SILENT_MAX_SECONDS if mode == 'silent' else MAX_FILM_SECONDS
                if bounds is not None and not 0 < bounds[0] <= bounds[1] <= upper:
                    raise ServiceError('joint_plan_brief_duration_range_invalid', 422)
                if bounds is not None or 'workflow_brief_duration_range_seconds' in project:
                    values['workflow_brief_duration_range_seconds'] = list(bounds) if bounds is not None else None
                if bounds is not None:
                    values['workflow_brief_duration_mode'] = project.get('workflow_brief_duration_mode', 'hard')
                elif 'workflow_brief_duration_mode' in project:
                    values['workflow_brief_duration_mode'] = None
            if 'duration_range_mode' in body.model_fields_set:
                mode = body.duration_range_mode
                bounds = values.get('workflow_brief_duration_range_seconds',
                    project.get('workflow_brief_duration_range_seconds'))
                if mode is not None and bounds is None:
                    raise ServiceError('joint_plan_brief_duration_mode_requires_range', 422)
                if mode is not None or 'workflow_brief_duration_mode' in project:
                    values['workflow_brief_duration_mode'] = mode
            changed = any(project.get(key, '') != value for key, value in values.items())
            visual_only = (changed and body.visual_cast is not None
                and all(key == 'workflow_brief_visual_cast' or project.get(key, '') == value
                        for key, value in values.items()))
            if visual_only:
                source = joint_plan_store._latest_operation(db, owner, project_id)
                if source and source.get('staged', {}).get('recording_first', {}).get('status') == 'confirmed':
                    raise ServiceError('joint_plan_visual_cast_requires_visual_planning', 409)
            if changed:
                if not brief_can_apply(db, owner, project_id):
                    raise ServiceError('production_workflow_brief_busy', 409)
                revision = project.get('workflow_brief_revision', 1) + 1
                project.update(values, workflow_mode='manual', workflow_brief_confirmed=False,
                    workflow_brief_revision=revision, workflow_brief_generation=revision,
                    workflow_needs_plan=bool(project.get('joint_plan')))
                project.pop('workflow_automation', None)
                project.pop('auto_publish_cast', None)
                project.pop('workflow_brief_draft', None)
                project.pop('workflow_brief_draft_revision', None)
                store._save(db, project)
        return dict(project=motion_store.project(owner, project_id), restarted=changed)

    @app.post('/api/projects/{project_id}/workflow/confirm-brief')
    def confirm_workflow_brief(project_id: str, body: WorkflowBriefConfirmation | None = None,
                               owner=Depends(human_mutation)):
        with store.transaction() as db:
            project = store._project(db, owner, project_id)
            if project.get('workflow_mode') != 'manual':
                raise ServiceError('production_workflow_manual_required', 409)
            if body is not None and body.expected_revision is not None:
                store._revision(project, body.expected_revision)
            if not project.get('workflow_brief_confirmed'):
                if project.get('workflow_brief_audio_mode') == 'silent' and not silent_planning_available():
                    raise ServiceError('joint_plan_silent_unavailable', 503)
                project['workflow_brief_confirmed'] = True
                store._save(db, project)
        return dict(project=motion_store.project(owner, project_id))

    def require_motion():
        if not motion_gate:
            raise ServiceError('motion_disabled', 503)

    @app.get('/api/projects/{project_id}/continuity')
    def project_continuity(project_id: str, owner=Depends(identity)):
        return continuity_store.project_projection(owner, project_id)

    @app.post('/api/projects/{project_id}/continuity/proposals', status_code=201)
    def propose_continuity(project_id: str, body: ContinuityProposal, owner=Depends(mutation)):
        require_motion()
        return continuity_store.propose(owner, project_id, body.expected_revision,
            links=None if body.links is None else [link.model_dump() for link in body.links])

    @app.post('/api/projects/{project_id}/continuity/adopt')
    def adopt_continuity(project_id: str, body: ContinuityAdoption, owner=Depends(mutation)):
        require_motion()
        continuity_store.adopt(owner, project_id, body.version_id, body.expected_revision,
                               body.expected_head_version_id)
        return motion_store.project(owner, project_id)

    def require_batch_steps(steps):
        if 'motion' in steps:
            motion_workflow.require_gateway()
        if 'audio' in steps:
            audio_workflow.require_client()
        if 'draft' in steps and (motion_renderer is None or runtime is None):
            raise ServiceError('motion_render_not_configured', 503)

    @app.post('/api/projects/{project_id}/batches/preview')
    def preview_batch(project_id: str, body: BatchRequest, owner=Depends(mutation)):
        require_motion()
        return batch_store.preview(owner, project_id, body.model_dump())

    @app.post('/api/projects/{project_id}/batches', status_code=202)
    def start_batch(project_id: str, body: BatchStart, owner=Depends(mutation),
                    idempotency_key: str | None = Header(default=None)):
        require_motion()
        require_batch_steps(body.steps)
        return batch_store.start(owner, project_id, body.model_dump(), idempotency(idempotency_key))

    @app.get('/api/projects/{project_id}/batches')
    def project_batches(project_id: str, owner=Depends(identity)):
        return dict(batches=batch_store.list(owner, project_id))

    @app.get('/api/batches/{batch_id}')
    def read_batch(batch_id: str, owner=Depends(identity)):
        return batch_store.get(owner, batch_id)

    @app.post('/api/batches/{batch_id}/cancel')
    def cancel_batch(batch_id: str, owner=Depends(mutation)):
        return batch_store.cancel(owner, batch_id)

    @app.post('/api/batches/{batch_id}/retry', status_code=202)
    def retry_batch(batch_id: str, body: BatchRetry, owner=Depends(mutation),
                    idempotency_key: str | None = Header(default=None)):
        require_motion()
        return batch_store.retry(owner, batch_id, body.expected_revision, body.item_ids,
                                 idempotency(idempotency_key))

    @app.post('/api/projects/{project_id}/batch-adopt')
    def adopt_batch(project_id: str, body: BatchAdoption, owner=Depends(mutation)):
        require_motion()
        return batch_store.adopt(owner, project_id, body.expected_revision,
                                 [item.model_dump(exclude_unset=True) for item in body.selections])

    @app.patch('/api/projects/{project_id}/production-mode')
    def project_production_mode(project_id: str, body: ProjectProductionMode, owner=Depends(mutation)):
        require_motion()
        return motion_store.enable_project_motion(owner, project_id, body.expected_revision)

    @app.get('/api/projects/{project_id}/motion')
    def motion_project(project_id: str, owner=Depends(identity)):
        return motion_store.project(owner, project_id)

    @app.post('/api/scenes/{scene_id}/motion', status_code=202)
    def generate_motion(scene_id: str, body: MotionGeneration, owner=Depends(mutation),
                        idempotency_key: str | None = Header(default=None)):
        motion_workflow.require_gateway(body.diagram_kind)
        document = body.model_dump()
        if document['expected_semantic_binding_sha256'] is None:
            document.pop('expected_semantic_binding_sha256')
        if document['expected_audio_version_id'] is None:
            document.pop('expected_audio_version_id')
        if document['diagram_kind'] == 'diagram':
            # Preserve exact old generation request identities across upgrades.
            document.pop('diagram_kind')
        return motion_store.start(owner, scene_id, document, idempotency(idempotency_key))

    @app.get('/api/motion-versions/{version_id}')
    def motion_version(version_id: str, owner=Depends(identity)):
        return motion_store.version(owner, version_id)

    @app.post('/api/scenes/{scene_id}/motion/adopt')
    def adopt_motion(scene_id: str, body: MotionAdoption, owner=Depends(mutation)):
        require_motion()
        return motion_store.adopt(owner, scene_id, body.version_id, body.expected_head_version_id, body.expected_revision)

    @app.post('/api/scenes/{scene_id}/visual-mode')
    def visual_mode(scene_id: str, body: VisualMode, owner=Depends(mutation)):
        if body.mode != 'static':
            require_motion()
        return motion_store.set_mode(owner, scene_id, body.mode, body.expected_revision)

    @app.post('/api/motion-operations/{operation_id}/cancel')
    def cancel_motion(operation_id: str, owner=Depends(mutation)):
        return motion_store.cancel(owner, operation_id)

    @app.get('/api/motion-versions/{version_id}/timing')
    def motion_recording_timing(version_id: str, audio_version_id: str = Query(min_length=1, max_length=100),
                                owner=Depends(identity)):
        return motion_timing.get(owner, version_id, audio_version_id)

    @app.patch('/api/motion-versions/{version_id}/timing')
    def edit_motion_timing(version_id: str, body: MotionTimingEdit, owner=Depends(mutation)):
        require_motion()
        return motion_timing.save(owner, version_id, body.model_dump())

    @app.post('/api/motion-versions/{version_id}/timing/verify')
    def verify_motion_timing(version_id: str, body: MotionTimingReview, owner=Depends(mutation)):
        require_motion()
        return motion_timing.save(owner, version_id, body.model_dump(), verify=True)

    @app.post('/api/projects/{project_id}/motion-renders', status_code=202)
    def render_motion(project_id: str, body: MotionRenderRequest, owner=Depends(mutation),
                      idempotency_key: str | None = Header(default=None)):
        return production.start_motion_render(owner, project_id, body.model_dump(), idempotency(idempotency_key))

    @app.get('/api/projects/{project_id}/joint-plan')
    @app.get('/api/v1/projects/{project_id}/joint-plan')
    def joint_plan(project_id: str, owner=Depends(identity)):
        return joint_plan_store.project(owner, project_id)

    wikiskill_usage = WikiSkillUsageStore(joint_plan_store)

    @app.get('/api/projects/{project_id}/joint-plan-versions/{version_id}/wikiskill-usage')
    @app.get('/api/v1/projects/{project_id}/joint-plan-versions/{version_id}/wikiskill-usage')
    def read_wikiskill_usage(project_id: str, version_id: str, owner=Depends(identity)):
        return wikiskill_usage.read(owner, project_id, version_id)

    @app.post('/api/projects/{project_id}/joint-plan-versions/{version_id}/wikiskill-usage')
    @app.post('/api/v1/projects/{project_id}/joint-plan-versions/{version_id}/wikiskill-usage')
    def record_wikiskill_usage(project_id: str, version_id: str, body: UsageRequest,
                               owner=Depends(mutation),
                               idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return wikiskill_usage.record(owner, project_id, version_id, body, idempotency(idempotency_key))

    @app.post('/api/projects/{project_id}/joint-plan-versions/{version_id}/wikiskill-usage/{record_id}/evidence')
    @app.post('/api/v1/projects/{project_id}/joint-plan-versions/{version_id}/wikiskill-usage/{record_id}/evidence')
    def add_wikiskill_usage_evidence(project_id: str, version_id: str, record_id: str,
                                    body: UsageEvidenceUpdate, owner=Depends(mutation),
                                    idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return wikiskill_usage.add_evidence(owner, project_id, version_id, record_id,
                                           body, idempotency(idempotency_key))

    @app.get('/api/wikiskill/releases')
    @app.get('/api/v1/wikiskill/releases')
    def wikiskill_releases(owner=Depends(identity)):
        if not callable(getattr(skill_adapter, 'list_releases', None)):
            return dict(active_release_id=None, releases=[])
        return skill_adapter.list_releases(owner)

    @app.post('/api/projects/{project_id}/production-runs', status_code=202)
    def start_production_run(project_id: str, body: ProductionRunRequest, owner=Depends(mutation),
                             idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        production_run_workflow.require_enabled()
        with store.transaction() as db:
            project = store._project(db, owner, project_id)
            require_workflow_available(project)
            if project.get('workflow_needs_plan'):
                raise ServiceError('production_workflow_replan_required', 409)
        return production_run_store.start(owner, project_id, body.model_dump(exclude_none=True),
                                          idempotency(idempotency_key))

    @app.get('/api/projects/{project_id}/production-runs')
    def project_production_runs(project_id: str, owner=Depends(identity)):
        return dict(runs=production_run_store.list(owner, project_id))

    @app.post('/api/v1/projects/{project_id}/animatic-comparisons', status_code=201)
    @app.post('/api/projects/{project_id}/animatic-comparisons', status_code=201)
    def create_animatic_comparison(project_id: str, body: dict, owner=Depends(mutation),
                                   idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_animatic_store.create(owner, project_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/animatic-comparisons')
    @app.get('/api/projects/{project_id}/animatic-comparisons')
    def list_animatic_comparisons(project_id: str, owner=Depends(identity)):
        return dict(comparisons=production_animatic_store.list(owner, project_id))

    @app.get('/api/v1/animatic-comparisons/{comparison_id}')
    @app.get('/api/animatic-comparisons/{comparison_id}')
    def read_animatic_comparison(comparison_id: str, owner=Depends(identity)):
        return production_animatic_store.get(owner, comparison_id)

    @app.post('/api/v1/animatic-comparisons/{comparison_id}/select')
    @app.post('/api/animatic-comparisons/{comparison_id}/select')
    def select_animatic_comparison(comparison_id: str, body: dict,
                                   owner=Depends(human_mutation),
                                   idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_animatic_store.select(owner, comparison_id, body,
            idempotency(idempotency_key))

    @app.post('/api/v1/projects/{project_id}/animatic-assets', status_code=201)
    @app.post('/api/projects/{project_id}/animatic-assets', status_code=201)
    def upload_animatic_asset(project_id: str, body: dict, owner=Depends(mutation)):
        if type(body) is not dict or set(body) != {'mime_type', 'data_base64'}:
            raise ServiceError('production_animatic_asset_request_invalid', 422)
        try:
            data = base64.b64decode(body['data_base64'], validate=True)
        except Exception:
            raise ServiceError('production_animatic_asset_data_invalid', 422) from None
        return production_animatic_store.store_asset(owner, project_id, body['mime_type'],
            data)

    @app.post('/api/v1/projects/{project_id}/animatic-comparisons/{comparison_id}/render')
    @app.post('/api/projects/{project_id}/animatic-comparisons/{comparison_id}/render')
    def render_animatic_comparison(project_id: str, comparison_id: str,
                                   owner=Depends(mutation),
                                   idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_animatic_store.render(owner, project_id, comparison_id,
            idempotency(idempotency_key))

    @app.get('/api/v1/animatic-renders/{render_id}')
    @app.get('/api/animatic-renders/{render_id}')
    def read_animatic_render(render_id: str, owner=Depends(identity)):
        media = production_animatic_store.render_media(owner, render_id)
        return dict(media['document'], id=media['id'], project_id=media['project_id'])

    @app.get('/api/v1/animatic-renders/{render_id}/media')
    @app.get('/api/animatic-renders/{render_id}/media')
    def read_animatic_render_media(render_id: str, owner=Depends(identity)):
        media = production_animatic_store.render_media(owner, render_id)
        return Response(media['video'], media_type=media['document']['mime_type'])

    @app.get('/api/v1/animatic-render-batches/{batch_id}')
    @app.get('/api/animatic-render-batches/{batch_id}')
    def read_animatic_render_batch(batch_id: str, owner=Depends(identity)):
        return production_animatic_store.render_batch(owner, batch_id)

    @app.post('/api/v1/projects/{project_id}/review-passes', status_code=201)
    @app.post('/api/projects/{project_id}/review-passes', status_code=201)
    def create_review_first_pass(project_id: str, body: dict, owner=Depends(mutation),
                                 idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_review_store.create_first(owner, project_id, body,
            idempotency(idempotency_key))

    @app.post('/api/v1/review-passes/{review_id}/recall')
    @app.post('/api/review-passes/{review_id}/recall')
    def submit_review_recall(review_id: str, body: dict, owner=Depends(mutation),
                             idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_review_store.submit_recall(owner, review_id, body,
            idempotency(idempotency_key))

    @app.post('/api/v1/review-passes/{review_id}/professional')
    @app.post('/api/review-passes/{review_id}/professional')
    def open_review_professional(review_id: str, body: dict, owner=Depends(mutation),
                                 idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_review_store.open_professional(owner, review_id, body,
            idempotency(idempotency_key))

    @app.post('/api/v1/review-passes/{review_id}/findings')
    @app.post('/api/review-passes/{review_id}/findings')
    def submit_review_findings(review_id: str, body: dict, owner=Depends(mutation),
                               idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_review_store.submit_findings(owner, review_id, body,
            idempotency(idempotency_key))

    @app.post('/api/v1/projects/{project_id}/production-revision-budgets/{shot_id}',
              status_code=201)
    @app.post('/api/projects/{project_id}/production-revision-budgets/{shot_id}',
              status_code=201)
    def configure_revision_budget(project_id: str, shot_id: str, body: dict,
                                  owner=Depends(mutation)):
        return production_revision_budget_store.configure(owner, project_id,
            shot_id, body)

    @app.get('/api/v1/projects/{project_id}/production-revision-budgets/{shot_id}')
    @app.get('/api/projects/{project_id}/production-revision-budgets/{shot_id}')
    def read_revision_budget(project_id: str, shot_id: str,
                             owner=Depends(identity)):
        return production_revision_budget_store.get(owner, project_id, shot_id)

    @app.post('/api/v1/projects/{project_id}/production-revision-budgets/{shot_id}/plan')
    @app.post('/api/projects/{project_id}/production-revision-budgets/{shot_id}/plan')
    def plan_revision_budget(project_id: str, shot_id: str, body: dict,
                             owner=Depends(identity)):
        return production_revision_budget_store.plan(owner, project_id, shot_id,
            body.get('findings'), cost_micros=body.get('cost_micros'))

    @app.post('/api/v1/projects/{project_id}/production-revision-budgets/{shot_id}/attempts',
              status_code=201)
    @app.post('/api/projects/{project_id}/production-revision-budgets/{shot_id}/attempts',
              status_code=201)
    def begin_revision_budget_attempt(project_id: str, shot_id: str, body: dict,
                                      owner=Depends(mutation),
                                      idempotency_key: str | None = Header(default=None,
                                          alias='Idempotency-Key')):
        return production_revision_budget_store.begin(owner, project_id, shot_id,
            body, idempotency(idempotency_key))

    @app.post('/api/v1/production-revision-attempts/{attempt_id}/finish')
    @app.post('/api/production-revision-attempts/{attempt_id}/finish')
    def finish_revision_budget_attempt(attempt_id: str, body: dict,
                                       owner=Depends(mutation)):
        return production_revision_budget_store.finish(owner, attempt_id, body)

    @app.get('/api/v1/projects/{project_id}/visual-reference-search')
    @app.get('/api/projects/{project_id}/visual-reference-search')
    def search_visual_references(project_id: str, q: str = Query(min_length=1, max_length=4000),
                                 limit: int = Query(default=5, ge=1, le=20),
                                 owner=Depends(identity)):
        with store.transaction() as db:
            store._project(db, owner, project_id)
        return reference_search.search(owner, q, limit=limit)

    @app.post('/api/v1/projects/{project_id}/visual-reference-uses', status_code=201)
    @app.post('/api/projects/{project_id}/visual-reference-uses', status_code=201)
    def create_visual_reference_use(project_id: str, body: dict, owner=Depends(mutation),
                                    idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return reference_use_store.create(owner, project_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/visual-reference-uses')
    @app.get('/api/projects/{project_id}/visual-reference-uses')
    def list_visual_reference_uses(project_id: str, owner=Depends(identity)):
        return dict(uses=reference_use_store.list(owner, project_id))

    @app.get('/api/v1/visual-reference-uses/{use_id}')
    @app.get('/api/visual-reference-uses/{use_id}')
    def read_visual_reference_use(use_id: str, owner=Depends(identity)):
        return reference_use_store.get(owner, use_id)

    @app.post('/api/v1/projects/{project_id}/production-references', status_code=201)
    @app.post('/api/projects/{project_id}/production-references', status_code=201)
    def create_production_reference(project_id: str, body: dict, owner=Depends(mutation),
                                    idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_reference_store.create(owner, project_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/production-references')
    @app.get('/api/projects/{project_id}/production-references')
    def list_production_references(project_id: str, owner=Depends(identity)):
        return dict(references=production_reference_store.list(owner, project_id))

    @app.get('/api/v1/projects/{project_id}/production-references/graph')
    @app.get('/api/projects/{project_id}/production-references/graph')
    def production_reference_graph(project_id: str, owner=Depends(identity)):
        with store.transaction() as db:
            store._project(db, owner, project_id)
        return production_reference_store.graph(owner, project_id)

    @app.post('/api/v1/projects/{project_id}/production-references/impact')
    @app.post('/api/projects/{project_id}/production-references/impact')
    def production_reference_impact(project_id: str, body: dict, owner=Depends(identity)):
        if (type(body) is not dict or 'source' not in body
                or set(body) - {'source', 'new_input_sha256'}
                or type(body['source']) is not dict
                or body['source'].get('project_id') != project_id):
            raise ServiceError('production_reference_impact_invalid', 422)
        with store.transaction() as db:
            store._project(db, owner, project_id)
        if 'new_input_sha256' in body:
            return production_reference_store.upgrade_impact(owner, body['source'],
                body['new_input_sha256'])
        return production_reference_store.impact(owner, body['source'])

    @app.post('/api/v1/projects/{project_id}/production-references/follow-up',
              status_code=201)
    @app.post('/api/projects/{project_id}/production-references/follow-up',
              status_code=201)
    def production_reference_follow_up(project_id: str, body: dict,
                                       owner=Depends(mutation),
                                       idempotency_key: str | None = Header(
                                           default=None,
                                           alias='Idempotency-Key')):
        return production_reference_store.follow_up(owner, project_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/production-reference-follow-ups')
    @app.get('/api/projects/{project_id}/production-reference-follow-ups')
    def production_reference_follow_ups(project_id: str,
                                        owner=Depends(identity)):
        return dict(follow_ups=production_reference_store.list_follow_ups(
            owner, project_id))

    @app.get('/api/v1/production-reference-follow-ups/{follow_up_id}')
    @app.get('/api/production-reference-follow-ups/{follow_up_id}')
    def production_reference_follow_up_get(follow_up_id: str,
                                           owner=Depends(identity)):
        return production_reference_store.get_follow_up(owner, follow_up_id)

    @app.get('/api/v1/projects/{project_id}/production-reference-follow-ups/{follow_up_id}/reopen-plan')
    @app.get('/api/projects/{project_id}/production-reference-follow-ups/{follow_up_id}/reopen-plan')
    def production_reference_reopen_plan(project_id: str, follow_up_id: str,
                                         owner=Depends(identity)):
        follow_up = production_reference_store.get_follow_up(owner, follow_up_id)
        return production_run_store.reference_follow_up_plan(owner, project_id,
            follow_up)

    @app.post('/api/v1/projects/{project_id}/production-layers', status_code=201)
    @app.post('/api/projects/{project_id}/production-layers', status_code=201)
    def create_production_layer(project_id: str, body: dict, owner=Depends(mutation),
                                idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_layer_store.create(owner, project_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/production-layers')
    @app.get('/api/projects/{project_id}/production-layers')
    def list_production_layers(project_id: str, owner=Depends(identity)):
        return dict(layers=production_layer_store.list(owner, project_id))

    @app.get('/api/v1/projects/{project_id}/production-layers/graph')
    @app.get('/api/projects/{project_id}/production-layers/graph')
    def production_layer_graph(project_id: str, run_id: str = Query(min_length=1, max_length=200),
                               scene_id: str = Query(min_length=1, max_length=200),
                               shot_id: str = Query(min_length=1, max_length=200),
                               version_id: str = Query(min_length=1, max_length=200),
                               owner=Depends(identity)):
        return production_layer_store.graph(owner, project_id, run_id, scene_id, shot_id,
            version_id)

    @app.post('/api/v1/projects/{project_id}/production-layers/composition')
    @app.post('/api/projects/{project_id}/production-layers/composition')
    def production_layer_composition(project_id: str, body: dict,
                                     owner=Depends(identity)):
        return production_layer_store.composition(owner, project_id,
            body.get('shot'))

    @app.post('/api/v1/production-runs/{run_id}/character-upgrade')
    @app.post('/api/production-runs/{run_id}/character-upgrade')
    def upgrade_run_character(run_id: str, body: dict, owner=Depends(human_mutation),
                              idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        production_run_workflow.require_enabled()
        return production_run_store.upgrade_character(owner, run_id, body, idempotency(idempotency_key))

    @app.post('/api/v1/production-runs/{run_id}/character-continuity-review')
    @app.post('/api/production-runs/{run_id}/character-continuity-review')
    def review_run_character_continuity(run_id: str, body: dict, owner=Depends(human_mutation)):
        production_run_workflow.require_enabled()
        return production_run_store.review_character_continuity(owner, run_id, body)

    @app.post('/api/v1/production-runs/{run_id}/layers/prepare')
    @app.post('/api/production-runs/{run_id}/layers/prepare')
    def prepare_trial_layers(run_id: str, body: dict, owner=Depends(human_mutation)):
        from .production_layer_producers import create_program_layers, planned_layers
        shot = body.get('shot')
        if type(shot) is not dict or shot.get('run_id') != run_id:
            raise ServiceError('production_layer_shot_invalid',422)
        with store.transaction() as db:
            run = production_run_store._read(db,run_id,owner)
            item = next((i for i in run['items'] if i['scene_id']==shot.get('scene_id')),None)
            if not item or not item.get('module_version_id') or item['module_version_id']!=shot.get('version_id') or item.get('module_sha256')!=shot.get('input_sha256'):
                raise ServiceError('production_overlay_version_changed',409)
            count = (item.get('shot_preview') or {}).get('shot_frames')
            program = planned_layers(run,item)
            if not count or not program:
                raise ServiceError('production_layer_program_unavailable',409)
        return create_program_layers(production_layer_store, production_animatic_store,
            owner, run['project_id'], shot, program, count)

    @app.post('/api/v1/production-runs/{run_id}/layers/apply')
    @app.post('/api/production-runs/{run_id}/layers/apply')
    def apply_trial_layers(run_id: str, body: dict, owner=Depends(human_mutation)):
        from .production_overlays import attach
        production_run_workflow.require_enabled()
        return attach(production_run_store, owner, run_id, body)

    @app.post('/api/v1/projects/{project_id}/production-layers/prefabricate')
    @app.post('/api/projects/{project_id}/production-layers/prefabricate')
    def prefabricate_layer(project_id: str, body: dict, owner=Depends(human_mutation)):
        from .production_layer_producers import produce
        return produce(production_animatic_store, owner, project_id, body)

    @app.post('/api/v1/projects/{project_id}/production-layers/preview-clip')
    @app.post('/api/projects/{project_id}/production-layers/preview-clip')
    def preview_layer_clip(project_id: str, body: dict, owner=Depends(mutation)):
        from .production_compositor import render
        return Response(render(production_layer_store, owner, project_id, body),
                        media_type='video/mp4', headers={'Cache-Control': 'no-store'})

    @app.post('/api/v1/projects/{project_id}/production-layers/preview-frame')
    @app.post('/api/projects/{project_id}/production-layers/preview-frame')
    def preview_layer_frame(project_id: str, body: dict, owner=Depends(mutation)):
        return Response(production_layer_store.preview_frame(owner, project_id, body),
                        media_type='image/png', headers={'Cache-Control': 'no-store'})

    @app.get('/api/v1/production-layers/{layer_record_id}')
    @app.get('/api/production-layers/{layer_record_id}')
    def read_production_layer(layer_record_id: str, owner=Depends(identity)):
        return production_layer_store.get(owner, layer_record_id)

    @app.post('/api/v1/projects/{project_id}/production-layer-revisions', status_code=201)
    @app.post('/api/projects/{project_id}/production-layer-revisions', status_code=201)
    def apply_production_layer_revision(project_id: str, body: dict, owner=Depends(mutation),
                                        idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_layer_store.apply(owner, project_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/production-layer-revisions')
    @app.get('/api/projects/{project_id}/production-layer-revisions')
    def list_production_layer_revisions(project_id: str, owner=Depends(identity)):
        return dict(revisions=production_layer_store.revisions(owner, project_id))

    @app.get('/api/v1/production-layer-revisions/{revision_id}')
    @app.get('/api/production-layer-revisions/{revision_id}')
    def read_production_layer_revision(revision_id: str, owner=Depends(identity)):
        return production_layer_store.revision(owner, revision_id)

    @app.post('/api/v1/projects/{project_id}/production-layer-split-scope')
    @app.post('/api/projects/{project_id}/production-layer-split-scope')
    def production_layer_split_scope(project_id: str, body: dict, owner=Depends(identity)):
        if type(body) is not dict or set(body) != {'shot', 'layer_id'}:
            raise ServiceError('production_layer_split_scope_request_invalid', 422)
        with store.transaction() as db:
            store._project(db, owner, project_id)
        return production_layer_store.split_scope(owner, project_id, body['shot'],
            body['layer_id'])

    @app.post('/api/v1/projects/{project_id}/production-tasks', status_code=201)
    @app.post('/api/projects/{project_id}/production-tasks', status_code=201)
    def create_production_task(project_id: str, body: dict, owner=Depends(mutation),
                               idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        return production_task_store.create(owner, project_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/production-tasks')
    @app.get('/api/projects/{project_id}/production-tasks')
    def list_production_tasks(project_id: str, run_id: str | None = None,
                              owner=Depends(identity)):
        return dict(tasks=production_task_store.list(owner, project_id, run_id))

    @app.get('/api/v1/projects/{project_id}/production-tasks/graph')
    @app.get('/api/projects/{project_id}/production-tasks/graph')
    def production_task_graph(project_id: str, run_id: str, owner=Depends(identity)):
        return production_task_store.graph(owner, project_id, run_id)

    @app.post('/api/v1/projects/{project_id}/production-task-plans')
    @app.post('/api/projects/{project_id}/production-task-plans')
    def plan_production_tasks(project_id: str, body: dict, owner=Depends(identity)):
        return production_task_store.plan_split(owner, project_id, body)

    @app.put('/api/v1/projects/{project_id}/production-task-runs/{run_id}')
    @app.put('/api/projects/{project_id}/production-task-runs/{run_id}')
    def configure_production_task_run(project_id: str, run_id: str, body: dict,
                                      owner=Depends(mutation)):
        return production_task_execution_store.configure_run(owner, project_id, run_id,
            body)

    @app.get('/api/v1/projects/{project_id}/production-task-runs/{run_id}')
    @app.get('/api/projects/{project_id}/production-task-runs/{run_id}')
    def read_production_task_run(project_id: str, run_id: str, owner=Depends(identity)):
        return production_task_execution_store.run_status(owner, project_id, run_id)

    @app.post('/api/v1/projects/{project_id}/production-task-runs/{run_id}/tasks/'
        '{task_id}/claim')
    @app.post('/api/projects/{project_id}/production-task-runs/{run_id}/tasks/'
        '{task_id}/claim')
    def claim_production_task(project_id: str, run_id: str, task_id: str,
                              owner=Depends(mutation),
                              idempotency_key: str | None = Header(default=None,
                                  alias='Idempotency-Key')):
        return production_task_execution_store.claim(owner, project_id, run_id, task_id,
            idempotency(idempotency_key))

    @app.post('/api/v1/projects/{project_id}/production-task-runs/{run_id}/tasks/'
        '{task_id}/complete')
    @app.post('/api/projects/{project_id}/production-task-runs/{run_id}/tasks/'
        '{task_id}/complete')
    def complete_production_task(project_id: str, run_id: str, task_id: str, body: dict,
                                 owner=Depends(mutation),
                                 idempotency_key: str | None = Header(default=None,
                                     alias='Idempotency-Key')):
        return production_task_execution_store.complete(owner, project_id, run_id,
            task_id, body, idempotency(idempotency_key))

    @app.post('/api/v1/projects/{project_id}/production-task-runs/{run_id}/tasks/'
        '{task_id}/fail')
    @app.post('/api/projects/{project_id}/production-task-runs/{run_id}/tasks/'
        '{task_id}/fail')
    def fail_production_task(project_id: str, run_id: str, task_id: str, body: dict,
                             owner=Depends(mutation),
                             idempotency_key: str | None = Header(default=None,
                                 alias='Idempotency-Key')):
        return production_task_execution_store.fail(owner, project_id, run_id,
            task_id, body, idempotency(idempotency_key))

    @app.post('/api/v1/projects/{project_id}/production-task-runs/{run_id}/tasks/'
        '{task_id}/retry')
    @app.post('/api/projects/{project_id}/production-task-runs/{run_id}/tasks/'
        '{task_id}/retry')
    def retry_production_task(project_id: str, run_id: str, task_id: str,
                              owner=Depends(mutation),
                              idempotency_key: str | None = Header(default=None,
                                  alias='Idempotency-Key')):
        return production_task_execution_store.retry(owner, project_id, run_id, task_id,
            idempotency(idempotency_key))

    @app.post('/api/v1/projects/{project_id}/production-task-runs/{run_id}/collapse')
    @app.post('/api/projects/{project_id}/production-task-runs/{run_id}/collapse')
    def collapse_production_task_run(project_id: str, run_id: str, body: dict,
                                     owner=Depends(mutation),
                                     idempotency_key: str | None = Header(default=None,
                                         alias='Idempotency-Key')):
        return production_task_execution_store.collapse(owner, project_id, run_id, body,
            idempotency(idempotency_key))

    @app.post('/api/v1/projects/{project_id}/production-prefabs', status_code=201)
    @app.post('/api/projects/{project_id}/production-prefabs', status_code=201)
    def record_production_prefab(project_id: str, body: dict, owner=Depends(mutation),
                                 idempotency_key: str | None = Header(default=None,
                                     alias='Idempotency-Key')):
        return production_prefab_store.record(owner, project_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/production-prefabs')
    @app.get('/api/projects/{project_id}/production-prefabs')
    def list_production_prefabs(project_id: str, owner=Depends(identity)):
        return dict(prefabs=production_prefab_store.list(owner, project_id))

    @app.get('/api/v1/production-prefabs/{prefab_id}')
    @app.get('/api/production-prefabs/{prefab_id}')
    def read_production_prefab(prefab_id: str, owner=Depends(identity)):
        return production_prefab_store.get(owner, prefab_id)

    @app.post('/api/v1/projects/{project_id}/production-prefabs/{prefab_id}/compositions',
        status_code=201)
    @app.post('/api/projects/{project_id}/production-prefabs/{prefab_id}/compositions',
        status_code=201)
    def compose_production_prefab(project_id: str, prefab_id: str, body: dict,
                                  owner=Depends(mutation),
                                  idempotency_key: str | None = Header(default=None,
                                      alias='Idempotency-Key')):
        return production_prefab_store.compose(owner, project_id, prefab_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/production-prefabs/{prefab_id}/compositions')
    @app.get('/api/projects/{project_id}/production-prefabs/{prefab_id}/compositions')
    def list_production_prefab_compositions(project_id: str, prefab_id: str,
                                            owner=Depends(identity)):
        return dict(compositions=production_prefab_store.compositions(
            owner, project_id, prefab_id))

    @app.post('/api/v1/projects/{project_id}/production-engine-comparisons',
        status_code=201)
    @app.post('/api/projects/{project_id}/production-engine-comparisons', status_code=201)
    def create_production_engine_comparison(project_id: str, body: dict,
                                            owner=Depends(mutation),
                                            idempotency_key: str | None = Header(default=None,
                                                alias='Idempotency-Key')):
        return production_engine_comparison_store.create(owner, project_id, body,
            idempotency(idempotency_key))

    @app.get('/api/v1/projects/{project_id}/production-engine-comparisons')
    @app.get('/api/projects/{project_id}/production-engine-comparisons')
    def list_production_engine_comparisons(project_id: str, owner=Depends(identity)):
        return dict(comparisons=production_engine_comparison_store.list(owner,
            project_id))

    @app.get('/api/v1/production-engine-comparisons/{comparison_id}')
    @app.get('/api/production-engine-comparisons/{comparison_id}')
    def read_production_engine_comparison(comparison_id: str, owner=Depends(identity)):
        return production_engine_comparison_store.get(owner, comparison_id)

    @app.get('/api/v1/production-tasks/{record_id}')
    @app.get('/api/production-tasks/{record_id}')
    def read_production_task(record_id: str, owner=Depends(identity)):
        return production_task_store.get(owner, record_id)

    @app.post('/api/v1/production-references/{reference_id}/check-change')
    @app.post('/api/production-references/{reference_id}/check-change')
    def check_production_reference_change(reference_id: str, body: dict,
                                          owner=Depends(identity)):
        if type(body) is not dict or set(body) != {'changes'}:
            raise ServiceError('production_reference_change_invalid', 422)
        return production_reference_store.check_object_changes(owner, reference_id,
            body['changes'])

    @app.get('/api/v1/production-references/{reference_id}')
    @app.get('/api/production-references/{reference_id}')
    def read_production_reference(reference_id: str, owner=Depends(identity)):
        return production_reference_store.get(owner, reference_id)

    @app.get('/api/v1/projects/{project_id}/review-passes')
    @app.get('/api/projects/{project_id}/review-passes')
    def list_review_passes(project_id: str, owner=Depends(identity)):
        return dict(passes=production_review_store.list(owner, project_id))

    @app.get('/api/v1/review-passes/{review_id}')
    @app.get('/api/review-passes/{review_id}')
    def read_review_pass(review_id: str, owner=Depends(identity)):
        return production_review_store.get(owner, review_id)

    @app.get('/api/projects/{project_id}/production-workspace')
    def project_production_workspace(project_id: str, owner=Depends(identity)):
        if production_workspace is None:
            raise ServiceError('production_workspace_unavailable', 503)
        return production_workspace.status(owner, project_id)

    @app.get('/api/projects/{project_id}/production-workspace/versions/{version_id}/bundle')
    def restore_production_workspace(project_id: str, version_id: str, owner=Depends(identity)):
        if production_workspace is None:
            raise ServiceError('production_workspace_unavailable', 503)
        return Response(production_workspace.restore(owner, project_id, version_id), media_type='application/zip',
                        headers={'Content-Disposition': 'attachment; filename="video-production-workspace.zip"',
                                 'Cache-Control': 'private, no-store'})

    @app.get('/api/production-runs/{run_id}')
    def read_production_run(run_id: str, owner=Depends(identity)):
        return production_run_store.get(owner, run_id)

    @app.get('/api/production-runs/{run_id}/images/{sha256}')
    @app.get('/api/v1/production-runs/{run_id}/images/{sha256}')
    def read_production_image(run_id: str, sha256: str, owner=Depends(identity)):
        return Response(production_run_store.image_bytes(owner, run_id, sha256), media_type='image/png',
                        headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})

    @app.post('/api/production-runs/{run_id}/images/retry')
    @app.post('/api/v1/production-runs/{run_id}/images/retry')
    def retry_production_image(run_id: str, body: ImageRetry, owner=Depends(human_mutation)):
        production_run_workflow.require_enabled()
        return production_run_store.retry_image(owner, run_id, body.pause_sha256)

    @app.post('/api/production-runs/{run_id}/production-scope')
    @app.post('/api/v1/production-runs/{run_id}/production-scope')
    def apply_production_scope(run_id: str, body: ProductionScopeAction,
                               owner=Depends(human_mutation),
                               idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        production_run_workflow.require_enabled()
        return production_run_store.scope_action(owner, run_id,
            body.model_dump(exclude_none=True), idempotency(idempotency_key))

    @app.post('/api/production-runs/{run_id}/workflow/confirm')
    def confirm_workflow_checkpoint(run_id: str, body: WorkflowConfirmation, owner=Depends(human_mutation)):
        if body.checkpoint == 'review':
            from .production_sequence_store import TERMINAL
            with store.transaction() as db:
                run = production_run_store._read(db, run_id, owner)
            if 'review' not in run.get('workflow_approved', []):
                registration = run.get('sequence_registration') or {}
                sequence_id = registration.get('sequence_id')
                if registration.get('status') != 'registered' or not sequence_id:
                    raise ServiceError('production_workflow_checkpoint_unavailable', 409)
                work = production_sequence_store.operations(owner, run['project_id'], sequence_id)
                if (any(row['status'] not in TERMINAL for row in work)
                        or refinement_workflow.admits_default_round(run) and not any(
                            row.get('kind') == 'automatic' for row in work)):
                    raise ServiceError('production_workflow_refinement_active', 409)
        return production_run_store.approve_checkpoint(owner, run_id, body.checkpoint,
            audio_evidence_sha256=body.audio_evidence_sha256, image_manifest_sha256=body.image_manifest_sha256)

    @app.post('/api/production-runs/{run_id}/resume-narration', status_code=202)
    def resume_production_narration(run_id: str, body: ProductionNarrationResume,
                                    owner=Depends(mutation),
                                    idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        production_run_workflow.require_enabled()
        return production_run_store.resume_narration(
            owner, run_id, body.expected_revision, body.speed, idempotency(idempotency_key),
            audio_workflow.require_client())

    @app.post('/api/production-runs/{run_id}/scene-source-recovery',status_code=202)
    def recover_production_scene_source(run_id: str,body: SceneSourceRecovery,owner=Depends(mutation),
            idempotency_key: str | None=Header(default=None,alias='Idempotency-Key')):
        production_run_workflow.require_enabled()
        return production_run_store.recover_scene_source(owner,run_id,body.model_dump(),idempotency(idempotency_key))

    @app.post('/api/production-runs/{run_id}/scene-review-continuation',status_code=202)
    def continue_production_scene_review(run_id: str,body: SceneReviewContinuation,owner=Depends(mutation),
            idempotency_key: str | None=Header(default=None,alias='Idempotency-Key')):
        production_run_workflow.require_enabled()
        return production_run_store.continue_scene_review(owner,run_id,body.model_dump(),idempotency(idempotency_key))

    @app.get('/api/production-runs/{run_id}/scene-source-import')
    def production_scene_source_import_preflight(run_id: str,owner=Depends(identity)):
        production_run_workflow.require_enabled()
        return production_run_store.source_import_preflight(owner,run_id)

    @app.post('/api/production-runs/{run_id}/scene-source-import',status_code=202)
    def import_production_scene_source(run_id: str,body: SceneSourceImport,owner=Depends(mutation),
            idempotency_key: str | None=Header(default=None,alias='Idempotency-Key')):
        from .learning_review_reliability import require_existing_review_standard
        require_existing_review_standard('classified_source_import')
        production_run_workflow.require_enabled()
        return production_run_store.import_scene_source(owner,run_id,body.model_dump(),idempotency(idempotency_key))

    @app.get('/api/production-runs/{run_id}/scene-source-import-resume')
    def production_scene_source_import_resume_preflight(run_id: str,owner=Depends(identity)):
        production_run_workflow.require_enabled()
        return production_run_store.source_import_resume_preflight(owner,run_id)

    @app.post('/api/production-runs/{run_id}/scene-source-import-resume',status_code=202)
    def resume_production_scene_source_import(run_id: str,body: SceneSourceImportResume,owner=Depends(mutation),
            idempotency_key: str | None=Header(default=None,alias='Idempotency-Key')):
        from .learning_review_reliability import require_existing_review_standard
        require_existing_review_standard('classified_source_import')
        production_run_workflow.require_enabled()
        return production_run_store.resume_scene_source_import(owner,run_id,body.model_dump(),idempotency(idempotency_key))

    @app.get('/api/production-runs/{run_id}/scene-source-import-resume-window')
    def production_scene_source_import_resume_window_preflight(run_id: str,owner=Depends(identity)):
        production_run_workflow.require_enabled()
        return production_run_store.source_import_resume_window_preflight(owner,run_id)

    @app.post('/api/production-runs/{run_id}/scene-source-import-resume-window',status_code=202)
    def resume_production_scene_source_import_window(run_id: str,body: SceneSourceImportResumeWindow,owner=Depends(mutation),
            idempotency_key: str | None=Header(default=None,alias='Idempotency-Key')):
        from .learning_review_reliability import require_existing_review_standard
        require_existing_review_standard('classified_source_import')
        production_run_workflow.require_enabled()
        return production_run_store.resume_scene_source_import_window(owner,run_id,body.model_dump(),idempotency(idempotency_key))

    @app.post('/api/production-runs/{run_id}/resume-resources', status_code=202)
    def resume_production_resources(run_id: str, body: Revision, owner=Depends(mutation),
                                    idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        production_run_workflow.require_enabled()
        return production_run_store.resume_resources(owner, run_id, body.expected_revision, idempotency(idempotency_key))

    @app.get('/api/production-runs/{run_id}/retry-module')
    @app.get('/api/v1/production-runs/{run_id}/retry-module')
    def production_module_retry_preflight(run_id: str, owner=Depends(identity)):
        return production_run_store.module_retry_preflight(owner, run_id)

    @app.post('/api/production-runs/{run_id}/retry-module', status_code=202)
    @app.post('/api/v1/production-runs/{run_id}/retry-module', status_code=202)
    def retry_production_module(run_id: str, body: Revision, owner=Depends(mutation),
                                idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        production_run_workflow.require_enabled()
        return production_run_store.retry_module(owner, run_id, body.expected_revision, idempotency(idempotency_key))

    @app.get('/api/production-runs/{run_id}/retry-export')
    @app.get('/api/v1/production-runs/{run_id}/retry-export')
    def production_export_retry_preflight(run_id: str, owner=Depends(identity)):
        return production_run_store.export_retry_preflight(owner, run_id)

    @app.post('/api/production-runs/{run_id}/retry-export', status_code=202)
    @app.post('/api/v1/production-runs/{run_id}/retry-export', status_code=202)
    def retry_production_export(run_id: str, body: ProductionExportRetry, owner=Depends(mutation),
                                idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        production_run_workflow.require_enabled()
        return production_run_store.retry_export(owner, run_id, body.model_dump(), idempotency(idempotency_key))

    @app.post('/api/production-runs/{run_id}/cancel')
    def cancel_production_run(run_id: str, owner=Depends(mutation)):
        return production_run_store.cancel(owner, run_id)

    @app.post('/api/projects/{project_id}/joint-plan', status_code=202)
    @app.post('/api/v1/projects/{project_id}/joint-plan', status_code=202)
    def generate_joint_plan(project_id: str, body: JointPlanRequest, owner=Depends(mutation),
                            idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        joint_plan_workflow.require_gateway(legacy=body.refinement is not None and body.staged_revision is None)
        with store.transaction() as db:
            project = store._project(db, owner, project_id)
            require_workflow_available(project)
            if project.get('workflow_mode') == 'manual' and not project.get('workflow_brief_confirmed'):
                raise ServiceError('production_workflow_brief_unconfirmed', 409)
        return joint_plan_store.start(owner, project_id, body.model_dump(exclude_none=True), idempotency(idempotency_key),
            freeze_editorial_skill=joint_plan_workflow.freeze_editorial_skill if editorial_gate else None)

    @app.post('/api/projects/{project_id}/joint-plan/{version_id}/confirm-facts')
    @app.post('/api/v1/projects/{project_id}/joint-plan/{version_id}/confirm-facts')
    def confirm_joint_plan_facts(project_id: str, version_id: str, body: JointPlanFactConfirmation,
                                 owner=Depends(human_mutation)):
        return joint_plan_store.confirm_staged_candidate_facts(owner, project_id, version_id, body.model_dump())

    @app.post('/api/projects/{project_id}/joint-plan/{version_id}/confirm-draft')
    @app.post('/api/v1/projects/{project_id}/joint-plan/{version_id}/confirm-draft')
    def confirm_joint_plan_draft(project_id: str, version_id: str, body: JointPlanDraftConfirmation,
                                 request: Request, owner=Depends(mutation)):
        require_workflow_human(request)
        with store.transaction() as db:
            require_workflow_available(store._project(db, owner, project_id))
        return joint_plan_store.confirm_staged_draft(
            owner, project_id, version_id, body.expected_revision, body.draft_sha256)

    @app.post('/api/projects/{project_id}/joint-plan/adopt')
    @app.post('/api/v1/projects/{project_id}/joint-plan/adopt')
    def adopt_joint_plan(project_id: str, body: JointPlanAdoption, request: Request, owner=Depends(mutation)):
        with store.transaction() as db:
            project = store._project(db, owner, project_id)
            require_workflow_available(project)
            if project.get('workflow_mode') == 'manual':
                require_workflow_human(request)
                if not project.get('workflow_brief_confirmed'):
                    raise ServiceError('production_workflow_brief_unconfirmed', 409)
        return joint_plan_store.adopt(owner, project_id, body.model_dump(exclude_unset=True))

    @app.post('/api/projects/{project_id}/joint-plan-operations/{operation_id}/resource-recovery', status_code=202)
    @app.post('/api/v1/projects/{project_id}/joint-plan-operations/{operation_id}/resource-recovery', status_code=202)
    def recover_joint_plan_resources(project_id: str, operation_id: str, body: JointPlanResourceRecovery,
                                     owner=Depends(mutation),
                                     idempotency_key: str | None = Header(default=None, alias='Idempotency-Key')):
        planner_gateway = joint_plan_workflow.require_gateway(legacy=True)
        if resource_planner is None:
            raise ServiceError('resource_planning_unavailable', 503)
        return resource_planner.recover(owner, project_id, operation_id, body.model_dump(exclude_unset=True),
                                        idempotency(idempotency_key), planner_gateway=planner_gateway,
                                        staged_technical_gateway=staged_technical_gateway)

    @app.post('/api/joint-plan-operations/{operation_id}/creative-step/{step}')
    @app.post('/api/v1/joint-plan-operations/{operation_id}/creative-step/{step}')
    def review_joint_plan_step(operation_id: str, step: Literal['script', 'narration', 'storyboard'],
                               body: JointPlanStepReview, owner=Depends(human_mutation)):
        return joint_plan_store.review_creative_step(owner, operation_id, step, body.model_dump(exclude_none=True))

    @app.get('/api/joint-plan-operations/{operation_id}/creative-retry')
    @app.get('/api/v1/joint-plan-operations/{operation_id}/creative-retry')
    def creative_retry_options(operation_id: str, owner=Depends(identity)):
        return joint_plan_store.creative_retry_options(owner, operation_id)

    @app.post('/api/joint-plan-operations/{operation_id}/retry-creative', status_code=202)
    @app.post('/api/v1/joint-plan-operations/{operation_id}/retry-creative', status_code=202)
    def retry_creative_plan(operation_id: str, body: JointPlanCreativeRetry, owner=Depends(human_mutation)):
        joint_plan_workflow.require_gateway()
        return joint_plan_store.retry_creative(owner, operation_id, body.model_dump(exclude_none=True),
                                              gateway=staged_independent_gateway)

    @app.post('/api/joint-plan-operations/{operation_id}/retry-technical', status_code=202)
    @app.post('/api/v1/joint-plan-operations/{operation_id}/retry-technical', status_code=202)
    def retry_technical_plan(operation_id: str, body: JointPlanTechnicalRetry, owner=Depends(human_mutation)):
        joint_plan_workflow.require_gateway()
        return joint_plan_store.retry_technical(owner, operation_id, body.technical_retry_token,
                                                technical_gateway=staged_technical_gateway)

    @app.post('/api/joint-plan-operations/{operation_id}/visual-planning', status_code=202)
    @app.post('/api/v1/joint-plan-operations/{operation_id}/visual-planning', status_code=202)
    def start_visual_planning(operation_id: str, body: VisualPlanningRequest, owner=Depends(human_mutation)):
        joint_plan_workflow.require_gateway()
        return joint_plan_store.start_visual_planning(owner, operation_id, body.token, body.style,
            confirmed_holds=body.confirmed_holds, visual_cast=body.visual_cast)

    @app.post('/api/joint-plan-operations/{operation_id}/recording-first')
    @app.post('/api/v1/joint-plan-operations/{operation_id}/recording-first')
    def recording_action(operation_id: str, body: RecordingAction, owner=Depends(human_mutation)):
        return joint_plan_store.recording_action(owner, operation_id, body.model_dump(exclude_none=True))

    @app.get('/api/joint-plan-operations/{operation_id}/recording-preview/{checksum}')
    @app.get('/api/v1/joint-plan-operations/{operation_id}/recording-preview/{checksum}')
    def candidate_preview(operation_id: str, checksum: str, owner=Depends(identity)):
        return Response(content=joint_plan_store.candidate_preview(owner, operation_id, checksum),
                        media_type='audio/wav', headers={'Cache-Control': 'private, no-store'})

    @app.get('/api/joint-plan-operations/{operation_id}/recordings/{unit_id}')
    @app.get('/api/v1/joint-plan-operations/{operation_id}/recordings/{unit_id}')
    def candidate_audio(operation_id: str, unit_id: str, owner=Depends(identity)):
        return Response(content=joint_plan_store.candidate_audio(owner, operation_id, unit_id),
                        media_type='audio/wav', headers={'Cache-Control': 'private, no-store'})

    @app.post('/api/joint-plan-operations/{operation_id}/cancel')
    @app.post('/api/v1/joint-plan-operations/{operation_id}/cancel')
    def cancel_joint_plan(operation_id: str, owner=Depends(mutation)):
        return joint_plan_store.cancel(owner, operation_id)

    @app.get('/api/projects/{project_id}/explanation')
    def explanation(project_id: str, owner=Depends(identity)):
        return explanation_store.project(owner, project_id)

    @app.post('/api/projects/{project_id}/explanation', status_code=202)
    def generate_explanation(project_id: str, body: ExplanationRequest, owner=Depends(mutation),
                             idempotency_key: str | None = Header(default=None)):
        explanation_workflow.require_gateway()
        return explanation_store.start(owner, project_id, body.model_dump(), idempotency(idempotency_key))

    @app.post('/api/projects/{project_id}/explanation/adopt')
    def adopt_explanation(project_id: str, body: ExplanationAdoption, owner=Depends(mutation)):
        explanation_workflow.require_gateway()
        return explanation_store.adopt(owner, project_id, body.model_dump())

    @app.post('/api/explanation-operations/{operation_id}/cancel')
    def cancel_explanation(operation_id: str, owner=Depends(mutation)):
        # Even after disabling new generation, an owner can cancel existing work.
        return explanation_store.cancel(owner, operation_id)

    @app.post('/api/projects/{project_id}/scenes')
    def create_scene(project_id: str, body: SceneFields, owner=Depends(mutation)):
        store.save_scene(owner, project_id, body.model_dump())
        return motion_store.project(owner, project_id)

    @app.patch('/api/scenes/{scene_id}')
    def edit_scene(scene_id: str, body: SceneEdit, owner=Depends(mutation)):
        project_id = store.scene_project(owner, scene_id)
        store.save_scene(owner, project_id, body.model_dump(exclude={'expected_revision', 'base_fields'}),
                         scene_id, body.expected_revision,
                         base_fields=body.base_fields.model_dump() if body.base_fields else None)
        return motion_store.project(owner, project_id)

    @app.post('/api/projects/{project_id}/storyboard', status_code=202)
    def storyboard(project_id: str, body: Storyboard, owner=Depends(mutation), idempotency_key: str | None = Header(default=None)):
        workflow.require_gateway()
        return store.start(owner, project_id, 'storyboard', body.model_dump(), idempotency(idempotency_key))

    def generation(scene_id, kind, body, owner, idem):
        workflow.require_gateway()
        return store.start(owner, store.scene_project(owner, scene_id), kind, body.model_dump(), idempotency(idem), scene_id=scene_id)

    @app.post('/api/scenes/{scene_id}/generate', status_code=202)
    def generate(scene_id: str, body: Generation, owner=Depends(mutation), idempotency_key: str | None = Header(default=None)):
        return generation(scene_id, 'scene', body, owner, idempotency_key)

    @app.post('/api/scenes/{scene_id}/revise', status_code=202)
    def revise(scene_id: str, body: Generation, owner=Depends(mutation), idempotency_key: str | None = Header(default=None)):
        return generation(scene_id, 'revise', body, owner, idempotency_key)

    @app.post('/api/scenes/{scene_id}/adopt')
    def adopt(scene_id: str, body: Adoption, owner=Depends(mutation)):
        return store.adopt(owner, scene_id, body.version_id, body.expected_head_version_id)

    @app.post('/api/operations/{operation_id}/cancel')
    def cancel(operation_id: str, owner=Depends(mutation)):
        return store.cancel(owner, operation_id)

    @app.patch('/api/projects/{project_id}/speech')
    def project_speech_settings(project_id: str, body: ProjectSpeechEdit, owner=Depends(mutation)):
        if speech_client is None:
            raise ServiceError('speech_not_configured', 503)
        return store.save_project_speech_settings(owner, project_id, body.model_dump())

    @app.patch('/api/scenes/{scene_id}/speech')
    def speech_settings(scene_id: str, body: SpeechEdit, owner=Depends(mutation)):
        return store.save_speech_settings(owner, scene_id, body.model_dump())

    @app.post('/api/scenes/{scene_id}/audio/generate', status_code=202)
    def generate_audio(scene_id: str, body: Revision, owner=Depends(mutation), idempotency_key: str | None = Header(default=None)):
        if speech_client is None:
            raise ServiceError('speech_not_configured', 503)
        return store.start_audio(owner, scene_id, body.model_dump(), idempotency(idempotency_key))

    @app.post('/api/audio-versions/{version_id}/triage')
    @app.post('/api/v1/audio-versions/{version_id}/triage')
    def analyze_narration(version_id: str, owner=Depends(mutation)):
        return narration_review.analyze(owner, version_id)

    @app.post('/api/audio-versions/{version_id}/triage/review')
    @app.post('/api/v1/audio-versions/{version_id}/triage/review')
    def mark_narration_issue(version_id: str, body: NarrationIssueReview, owner=Depends(mutation)):
        return narration_review.mark(owner, version_id, body.issue_id, body.status)

    @app.post('/api/audio-versions/{version_id}/triage/revoice', status_code=202)
    @app.post('/api/v1/audio-versions/{version_id}/triage/revoice', status_code=202)
    def revoice_sentence(version_id: str, body: NarrationSentenceRevoice, owner=Depends(mutation),
                         idempotency_key: str | None = Header(default=None)):
        audio_workflow.require_client()
        audio = store.audio_version(owner, version_id)
        return store.start_audio(owner, audio['scene_id'], {'expected_revision': body.expected_revision},
                                 idempotency(idempotency_key),
                                 repair={'audio_version_id': version_id, 'sentence_id': body.sentence_id})

    @app.post('/api/scenes/{scene_id}/audio/upload')
    async def upload_audio(scene_id: str, request: Request, expected_revision: int = Query(ge=1),
                           owner=Depends(mutation), idempotency_key: str | None = Header(default=None)):
        store.scene_project(owner, scene_id)
        idem = idempotency(idempotency_key)
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > MAX_AUDIO_BYTES:
                raise ServiceError('audio_upload_too_large', 413)
            raw.extend(part)
        # Only actual decoded PCM WAV enters storage, regardless of filename.
        return store.upload_audio(owner, scene_id, {'expected_revision': expected_revision}, idem, bytes(raw), source_name='upload.wav')

    @app.post('/api/scenes/{scene_id}/audio/adopt')
    def adopt_audio(scene_id: str, body: AudioAdoption, owner=Depends(mutation)):
        return store.adopt_audio(owner, scene_id, body.version_id, body.expected_head_audio_version_id)

    @app.post('/api/audio-operations/{operation_id}/cancel')
    def cancel_audio(operation_id: str, owner=Depends(mutation)):
        return store.cancel_audio(owner, operation_id)

    @app.get('/api/audio-versions/{version_id}/audio')
    def audio(version_id: str, request: Request, owner=Depends(identity)):
        version = store.audio_version(owner, version_id)
        return media_response(version['data'], request, 'audio/wav', f'audio-{version_id}.wav')

    @app.patch('/api/scenes/{scene_id}/timing')
    def timing(scene_id: str, body: TimingEdit, owner=Depends(mutation)):
        return production.timing(owner, scene_id, body.model_dump(), body.expected_revision)

    @app.post('/api/scenes/{scene_id}/captions/estimate')
    def estimate_captions(scene_id: str, body: Revision, owner=Depends(mutation)):
        return production.captions(owner, scene_id, body.expected_revision)

    @app.put('/api/scenes/{scene_id}/captions')
    def save_captions(scene_id: str, body: CaptionEdit, owner=Depends(mutation)):
        return production.captions(owner, scene_id, body.expected_revision,
                                   cues=[cue.model_dump() for cue in body.cues], audio_version_id=body.audio_version_id)

    @app.get('/api/projects/{project_id}/timeline')
    def timeline(project_id: str, silent: bool = False, subtitles: bool = True, owner=Depends(identity)):
        return production.timeline(owner, project_id, silent=silent, subtitles=subtitles)

    @app.get('/api/projects/{project_id}/subtitles')
    def subtitles(project_id: str, owner=Depends(identity)):
        return Response(production.subtitles(owner, project_id).encode('utf-8'), media_type='application/x-subrip',
                        headers={'Content-Disposition': f'attachment; filename="video-{project_id}.srt"'})

    @app.post('/api/projects/{project_id}/renders', status_code=202)
    def render(project_id: str, body: RenderRequest, owner=Depends(mutation), idempotency_key: str | None = Header(default=None)):
        return production.start_render(owner, project_id, body.model_dump(), idempotency(idempotency_key))

    @app.get('/api/projects/{project_id}/renders')
    def renders(project_id: str, owner=Depends(identity)):
        rows = production.renders(owner, project_id)
        if film_creation is not None:
            rows += film_creation.renders(owner, project_id)
        if scene_space_adapter is not None:
            store.project(owner,project_id)
            rows += scene_space_adapter.renders(owner,project_id)
        return {'renders': sorted(rows, key=lambda row: row.get('created_at', 0), reverse=True)}

    @app.post('/api/renders/{render_id}/cancel')
    def cancel_render(render_id: str, owner=Depends(mutation)):
        try:
            return production.cancel(owner, render_id)
        except ServiceError as error:
            if error.code != 'not_found':
                raise
        if film_creation is not None:
            try:return film_creation.cancel_render(owner,render_id)
            except ServiceError as error:
                if error.code!='not_found':raise
        if scene_space_adapter is not None:return scene_space_adapter.cancel_render(owner,render_id)
        raise ServiceError('not_found',404)

    @app.get('/api/renders/{render_id}/video')
    def video(render_id: str, request: Request, owner=Depends(identity)):
        try:
            raw = production.video(owner, render_id)
        except ServiceError as error:
            if error.code != 'not_found':
                raise
            raw=None
            if film_creation is not None:
                try:raw=film_creation.video(owner,render_id)
                except ServiceError as error:
                    if error.code!='not_found':raise
            if raw is None and scene_space_adapter is not None:
                media=scene_space_adapter.video(owner,render_id)
                raw=media[0] if type(media) is tuple else media
            if raw is None:raise ServiceError('not_found',404)
        return media_response(raw, request, 'video/mp4', f'video-{render_id}.mp4')

    @app.get('/api/production-runs/{run_id}/scene-previews/{render_id}')
    def scene_preview(run_id: str,render_id: str,owner=Depends(identity)):
        if scene_space_adapter is None:raise ServiceError('not_found',404)
        production_run_store.get(owner,run_id)
        raw,mime=scene_space_adapter.preview(owner,run_id,render_id)
        return Response(raw,media_type=mime,headers={'Cache-Control':'private, no-store'})

    @app.get('/api/versions/{version_id}/preview')
    def preview(version_id: str, owner=Depends(identity)):
        version = store.version(owner, version_id)
        return HTMLResponse(preview_html(version['source'], version['format']), headers={'Content-Security-Policy': PREVIEW_CSP})

    @app.get('/api/versions/{version_id}/source')
    def source(version_id: str, owner=Depends(identity)):
        version = store.version(owner, version_id)
        return Response(version['source'], media_type='text/plain', headers={
            'Content-Disposition': f'attachment; filename="scene-{version_id}.{version["format"]}"'})

    @app.get('/api/projects/{project_id}/export')
    def export(project_id: str, owner=Depends(identity)):
        content = export_project(store, owner, store.project(owner, project_id))
        return Response(content, media_type='application/zip', headers={
            'Content-Disposition': f'attachment; filename="video-{project_id}.zip"'})

    @app.get('/')
    def index(owner=Depends(identity)):
        return HTMLResponse((WEB / 'index.html').read_text(encoding='utf-8'))

    if WEB.exists():
        app.mount('/assets', StaticFiles(directory=WEB), name='assets')
    return app
