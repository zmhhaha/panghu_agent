"""Small, frozen creative grant for newly commissioned formal scene authors."""

FIRST_AUTHOR_GUIDANCE = (
    '正式首次制作：在尊重剧情事实、表达目的、配音词点、已建立的连续性和用户明确要求的前提下，'
    '你可以自主选择镜内切换、短反应、视觉笑点、环境细节等表现，按作品需要决定是否采用；'
    '预览实际画面后，自主保留、调整或舍弃这些选择。若指定无人出镜，不得新增人物。'
)


def authorize_first_author(core, *, revision_evidence=None, frozen_retry=None, character_drawing=False):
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
    if len(instruction) + 2 + len(FIRST_AUTHOR_GUIDANCE) + continuity_room > 16000:
        return core
    core['scene']['instruction'] = '\n\n'.join(filter(None, (instruction, FIRST_AUTHOR_GUIDANCE)))
    return core
