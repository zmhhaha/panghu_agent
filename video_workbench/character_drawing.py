"""Private original-character studies for explicitly commissioned Canvas pilots."""

from agent_service.profiles.video_animation_film_module_mixed import FILM_PREVIEW_PROFILE_REVISION
from .production_layers import require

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
