"""Small, frozen creative grant for newly commissioned formal scene authors."""

import os

FIRST_AUTHOR_GUIDANCE = (
    '正式首次制作：在尊重剧情事实、表达目的、配音词点、已建立的连续性和用户明确要求的前提下，'
    '你可以自主选择镜内切换、短反应、视觉笑点、环境细节等表现，按作品需要决定是否采用；'
    '预览实际画面后，自主保留、调整或舍弃这些选择。若指定无人出镜，不得新增人物。'
)


FRAMING_GUIDANCE = (
    '从实际试画检查关键动作前后的轮廓、接触和遮挡。若多个姿势反复出现断开或接触不清，先判断构图和前后关系。'
    '保留可用稿，按需调整站位、道具、景别或机位，复看相同时刻，保护原有表演和节奏。'
    '保留有意遮挡，画面清楚时不必换镜。遵守角色锁、明确要求、录音与留白及前后衔接。'
    '预算不足或改坏时回到已验证稿。'
)

def authorize_first_author(core, *, revision_evidence=None, frozen_retry=None, character_drawing=False,
                           profile_revision=None, framing_boundary=None):
    """Call only at the formal commissioning boundary, after study/revision resolution.

    Historical retries keep their exact input; predecessors are continuity inputs,
    not base drafts of the current scene. No prompt or historical package is rewritten.
    """
    if frozen_retry is not None:
        from .production_terminal_module_retry import core as frozen_core
        original = frozen_core(frozen_retry[0]['document'])
        # Reproduce the exact grant originally frozen, including older wording.
        # Other input bytes remain independently checked by guard_child.
        before = original['scene']['instruction']
        instruction = core['scene']['instruction']
        marker = instruction + '\n\n正式首次制作：'
        if before.startswith(marker):
            grant = before[len(instruction) + 2:].split('\n', 1)[0]
            core['scene']['instruction'] = instruction + '\n\n' + grant
        return core
    if (core.get('base_module') is not None or revision_evidence is not None or character_drawing
            or any(key in core.get('constraints', {}) for key in ('canvas_revision', 'canvas_candidate'))):
        return core
    instruction = core['scene']['instruction']
    from .film_appearance_context import STRUCTURED_GUIDANCE
    continuity_room = len(STRUCTURED_GUIDANCE) + 2 if core.get('film_context', {}).get('predecessor') else 0
    from agent_service.profiles.video_animation_film_module_mixed import FILM_SHOT_REVISIONS
    from agent_service.profiles.video_animation_film_module_mixed_contract import character_study
    framing = (os.environ.get('VIDEO_WORKBENCH_FIRST_AUTHOR_FRAMING') == '1'
        and profile_revision in FILM_SHOT_REVISIONS and not character_study(core))
    if framing and framing_boundary is not None:
        framing_boundary['instruction_prefix'] = None
    if len(instruction) + 2 + len(FIRST_AUTHOR_GUIDANCE) + continuity_room > 16000:
        return core
    core['scene']['instruction'] = '\n\n'.join(filter(None, (instruction, FIRST_AUTHOR_GUIDANCE)))
    if framing and framing_boundary is not None:
        framing_boundary['instruction_prefix'] = core['scene']['instruction']
    return core


def attach_first_author_framing(core, boundary):
    """Append optional guidance at its owned grant boundary after full continuity.

    The baseline is never trimmed or revalidated against a stricter budget. Only
    this addition reserves the catalog's existing maximum and JSON envelope.
    """
    if not boundary:
        return {}
    from agent_service.contracts import canonical_bytes, digest
    from agent_service.animation_skills_contract import MAX_CATALOG_BYTES
    from agent_service.profiles.video_animation_film_module_mixed_contract import (
        INPUT_SCHEMA, STRUCTURED_INPUT_MAX_BYTES,
    )
    evidence = dict(applied=False, reason='instruction_budget',
                    guidance_sha256=digest(FRAMING_GUIDANCE))
    prefix = boundary['instruction_prefix']
    instruction = core['scene']['instruction']
    if prefix is None or not instruction.startswith(prefix) or len(instruction) + len(FRAMING_GUIDANCE) > 16000:
        return evidence
    candidate = dict(core, scene=dict(core['scene'], instruction=(prefix + FRAMING_GUIDANCE
        + instruction[len(prefix):])))
    # An empty catalog occupies two bytes. Replace that with the admitted
    # maximum, retaining the exact enclosing schema/key/punctuation overhead.
    envelope_bytes = len(canonical_bytes(dict(schema=INPUT_SCHEMA, **candidate, skill_catalog={})))
    if envelope_bytes - 2 + MAX_CATALOG_BYTES > STRUCTURED_INPUT_MAX_BYTES:
        evidence['reason'] = 'input_budget'
        return evidence
    core['scene']['instruction'] = candidate['scene']['instruction']
    evidence.update(applied=True, reason='applied')
    return evidence
