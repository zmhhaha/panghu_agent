"""Canvas author direction included in the frozen task before the Pi session starts."""

import re

from agent_service.profiles.video_animation_film_module_mixed import FILM_PREVIEW_PROFILE_REVISION
from .production_layers import require

EXPRESSION_STUDY = """自主角色原画 · 表情试画
你是这位角色的原画作者。造型、画法和表演语言由你决定。先想清楚这个人平时是什么性子，每一种表情下他正在想什么。用同一张脸画出不同的念头，让人单看一张静止画就能认出他的个性。留意目光在看谁、眼睑如何包住眼睛、眉毛和嘴角如何配合。让相近的情绪也有各自的神态，允许克制和不对称。眨眼、换视线、加符号或只换嘴形都不能代替表情设计。

先做一次独立原画试画。用第一次 write 写出有效的完整草稿，临时入口在第 0 帧并排展示同一角色的各款表情，使用交付用的同一个头部绘制函数。固定头部角度、大小、视线输入和光照，睁眼，去掉文字与身体动作的提示。让脸在缩小的预览图上仍清晰，必要时分两排。先用 inspect_frames 看第 0 帧。对照实际图像，指出最容易混淆的一对，遮住嘴想一想眉眼传达了什么。保持角色身份，按实际判断重画缺乏个性的表情，保留有说服力的设计。

下一次 write 换回正式入口，使用同一套修订后的绘制代码完成交付。成片任何帧都不能残留表情表或测试画面。用 inspect_frames 复看成稿第 0 帧和关键表情，用 inspect_motion 检查动作。预算内优先留足成稿复看。strategy 简记实际看到的区别、取舍和仍有的不足。"""


def author_instruction(instruction):
    """Keep the artist's actual brief verbatim. Never send another actor's data."""
    if not isinstance(instruction, str) or EXPRESSION_STUDY in instruction:
        return instruction
    return '\n\n'.join(filter(None, (instruction, EXPRESSION_STUDY)))


def artist_brief(instruction):
    """Recognize an explicit reusable actor handoff, never infer a new actor from a name or style."""
    return (isinstance(instruction, str)
            and not re.search(r'沿用|(?<!可)复用|(?:不要|不得).*(?:重画|设计)|use the existing', instruction, re.I)
            and bool(re.search(r'独立设计(?:角色|人物|主角)|原创(?:一个|一位)?(?:主角|角色|人物)|'
                               r'角色(?:美术|作者)|design (?:an? )?(?:original |new )?(?:character|actor)\b',
                               instruction, re.I))
            and bool(re.search(r'表情|神态|expressions?\b|emotion\b', instruction, re.I))
            and bool(re.search(r'\.m?js\b|绘制函数|独立模块|reusable (?:actor|character)', instruction, re.I)))


def drawing_assignment(request, revision, engines, *, correcting):
    """Only new character commissions may spend a preview on a private model sheet."""
    explicit = request.get('character_drawing')
    if 'character_drawing' in request:
        require(type(explicit) is bool, 'film_character_drawing_invalid', 422)
    if explicit is False or (explicit is None and not artist_brief(request.get('instruction'))):
        return False
    eligible = (revision == FILM_PREVIEW_PROFILE_REVISION and engines == ['canvas']
            and not correcting and not request.get('require_online_character')
            and not any(request.get(k) for k in ('art_direction', 'base_module_version_id',
                                                 'layer_manifests', 'cross_shot_references'))
            and not any(m['kind'] == 'character' for m in
                        (request.get('art_lock') or {}).get('modules', {}).values()))
    if explicit is True:
        require(eligible, 'film_character_drawing_conflict', 409)
    return eligible
