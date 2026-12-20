"""Private original-character studies for explicitly commissioned Canvas pilots."""

import json
import re

from agent_service.profiles.video_animation_film_module_mixed import FILM_PREVIEW_PROFILE_REVISION
from .production_layers import require

FRAME_GUIDANCE = ('试画和正式镜头的 draw(ctx,frame,options) 共用同一种帧对象。'
                  '请从 frame.local_frame 读取从零开始的镜头帧号，正式镜头将 renderAt 收到的帧对象原样传给 draw。')

EXPRESSION_STUDY = """自主角色原画 · 表情试画
造型和画法由你决定。先想人物的性格、视线和当下的念头。先看整个人的轮廓、服装、受光与五官是否像同一件作品，再看表演。像素画尤其要保持概括程度一致，体积可以靠遮挡、色块和光影表达。近距离留意肢体的尺度与附着。细微的神态也能传达心理。不要为了区分情绪而加符号、堆细节或夸张五官。

将角色独立写到 modules/<target.namespace>/art/character.mjs，只导出同步函数 draw(ctx,frame,options={})，无外部依赖。调用 inspect_frames 时传 components:["character"] 和 frames:[0]，可先只写 module.files。宿主用同一份源码和同一时点排成六格，每格使用 1280×720 的绘制空间。前五格 options.view 为 face，options.expression 为 0 至 4，由你选择角色的五个心理瞬间，可有相近神态。保持头部角度、尺度、视线输入与光照一致，画清楚脸，不写标签。末格 view 为 body，画这一时点的全身姿态。与正片共用绘制函数，不要在正片排试画表。

看实际图判断，成立的初稿可以保留。若单张脸看不清动机，先补看实际景别和前后动作，例如呼吸要结合全身判断。只对确认的问题改画。改过角色源码后用同一参数再看试画。正式场景导入该 draw，在 renderAt 里实际绘制。省略 components 用 inspect_frames 复看成稿的出场和关键表情，运动用 inspect_motion 检查完整步态或接触前后。四次渲染共用，留足成稿复看。strategy 简记观察、取舍和仍有的不确定性。"""


def author_instruction(instruction):
    """Keep the artist's actual brief verbatim. Never send another actor's data."""
    if not isinstance(instruction, str) or EXPRESSION_STUDY in instruction:
        return instruction
    return '\n\n'.join(filter(None, (instruction, EXPRESSION_STUDY)))


def study_direction():
    """Only the controller constructs this component. Never repurpose a scene/prop named character."""
    return dict(style='', continuity='', components={},
        assets=[dict(id='character', kind='character', brief='按 scene.instruction 自主设计并试演同一角色。')],
        scene_plan=dict(action='按当前镜头的内容表演。', blocking='保持角色与环境的空间关系。',
                        shots=[dict(at=0, camera='由作者按镜头意图构图。')]))


_GAIT = re.compile(r'走向|走到|走过|走进|走出|走路|走来|走开|步行|迈步|脚步|行走|跑|奔|踱步|'
                   r'\b(?:walk|run|sprint|stride|jog)(?:s|ing|ning|ging|ed)?\b', re.I)
_CONTACT = re.compile(r'接触|接住|握|拿|拾|捡|抓|伸手|触碰|碰到|按下|接过|扶|抬起|敲|递|翻书|翻页|推开|放下|提起|捧|抱起|'
                     r'\b(?:reach|grip|grab|touch|hold|pick|lift|catch|pass|take|hand over)(?:s|es|ing|ping|ed)?\b', re.I)


def character_observation(instruction, context):
    """Plan a bounded same-shot sample grid using the already commissioned blocking."""
    from agent_service.profiles.video_animation_film_module_mixed_contract import _art_direction
    direction = study_direction()
    # The director's brief is a single JSON line. Never mine other scene text,
    # author examples, style instructions or the tool prompt for actions.
    for line in instruction.splitlines() if isinstance(instruction, str) else []:
        if not line.startswith('{'):
            continue
        try:
            brief = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(brief, dict) and set(brief) == {'role','style','action','blocking','shots'}:
            direction['scene_plan'] = {k:brief[k] for k in ('action','blocking','shots')}
            _art_direction(direction, ['canvas'])
            break
    plan = direction['scene_plan']
    action = plan['action'] + ' ' + plan['blocking']
    action = re.sub(r'(?:没有|无需|不要|禁止|不再|不得|不|未|without |no |never )[^，。；,.;\n]{0,14}', '', action, flags=re.I)
    events = sorted((hit.start(), kind) for kind, pattern in [('gait',_GAIT),('contact',_CONTACT)]
                    if (hit := pattern.search(action)))
    row = context['film']['scenes'][context['current_scene_index']]
    length = round((row['end_seconds'] - row['start_seconds']) * 24)
    cuts = sorted({min(length-1, int(shot['at']*length+.5)) for shot in plan['shots']}) + [length]
    shots = list(zip(cuts,cuts[1:]))
    windows = {}
    events = events or [(0,'motion')]
    for i, (_, kind) in enumerate(events):
        # At most five gait phases, plus three contact frames. Keep each
        # comparison inside a single camera interval, even near a hard cut.
        size = 5 if kind == 'gait' else 3
        target = length*(i+1)/(len(events)+1)
        usable = [(a,b) for a,b in shots if b-a >= size]
        if kind == 'motion' and not usable:
            usable = [max(shots,key=lambda p:p[1]-p[0])]
            size = usable[0][1]-usable[0][0]
        require(usable, 'film_character_' + kind + '_window_too_short', 409)
        a,b = min(usable,key=lambda p:max(p[0]-target,target-p[1],0))
        step = min(5 if kind == 'gait' else 3, (b-a-1)//max(1,size-1))
        start = min(b-1-step*(size-1), max(a,round(target-step*(size-1)/2)))
        windows[kind] = [start+j*step for j in range(size)]
    direction['character_windows'] = windows
    prompts = dict(gait='同一完整步态周期，依次看一侧着地、换步、另一侧着地、换步及回到起相。留意手脚交替、脚底与场景位移。',
                   contact='同一目标、同一机位的接触前、接触时、接触后。看视线、手与握点。',
                   motion='角色出场和心理或动作节拍。')
    notes = ['正式镜头必看帧按本地 24 fps 编号。以下各组分别调用一次 inspect_frames，不传 components，逐帧画出角色。',
             '保持已确认的动作、配音和节拍。按剧情组织动作，不为抽帧额外添加情节。若与原意冲突，在策略中指出仍需补看的地方。']
    notes.extend('frames=' + json.dumps(samples) + ' ' + prompts[k] for k,samples in windows.items())
    return direction, author_instruction(instruction) + '\n\n' + '\n'.join(notes)


def drawing_assignment(request, revision, engines, *, correcting):
    """No natural-language triggers or inherited art in an original-character pilot."""
    explicit = request.get('character_drawing', False)
    require(type(explicit) is bool, 'film_character_drawing_invalid', 422)
    if not explicit:
        return False
    require(revision == FILM_PREVIEW_PROFILE_REVISION and engines == ['canvas']
            and not correcting and request.get('current_scene_index', 0) == 0
            and not any(request.get(k) for k in (
                'art_direction', 'art_lock', 'require_online_character', 'base_module_version_id',
                'predecessor_version_id', 'layer_manifests', 'resource_references',
                'resource_authoring', 'cross_shot_references')),
            'film_character_drawing_conflict', 409)
    return True
