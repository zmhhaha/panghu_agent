"""Freeze narrative intent at writing time and carry the validated script into production."""

from agent_service.contracts import ServiceError, canonical_bytes, digest


SCHEMA = 'video.whole-film-direction.v1'
POINTER = ('全片导演要求见 binding.whole_film_direction。仅执行当前步骤的要求，遵守已有输出格式。'
           '两个 review 项仅供独立编审使用。')


def guidance(*, silent):
    """New operations only. Edits, reviews and retries read this exact saved policy."""
    result = dict(
        schema=SCHEMA,
        script=(
            '2.1 全片导演。先确定观众最想看懂什么、为何按这个顺序展开、情绪节奏在哪改变、结尾兑现什么。'
            '把全片安排和必要的连续性要求精炼写进 continuity。每段 understanding 写清观众在上段基础上'
            '新理解什么、为何此刻讲它。完成后连读首尾和相邻段，修正重复、跳脱、缺少铺垫和没有回收的问题。'
            '按题材选择顺叙、倒叙、并列或悬念，允许观众可以理解的有意跳转。涉及时序才交代关键先后与跨度，'
            '区分事件发生、证据出现和资料发表。保留原稿约束与事实限定，避免虚构因果或时间。'
            '定向改一段时沿用全片方案和其他段，整稿修订才调整主线。'),
        storyboard=(
            '4.1–4.2 对照剧本 continuity 与每段 understanding，让观众看懂时间、地点、动机和情绪的变化。'
            '按冻结时钟安排揭示与回收，交代上一镜留下什么、下一镜如何承接或为何有意切换，'
            '同一物件保持可辨认。' + ('无声片仅靠可见动作和必要文字传达。' if silent else
                                      '服从已确认的口播与词点，不能靠画面偷偷改写事实。')),
        technical=(
            '4.3 对照剧本 continuity 复核镜头分组、素材继承和关键动作时点能否落实全片叙事。'
            '保留已冻结的段序、切镜、时间和信息揭示顺序，定向修改不扩大范围。'),
        writing_review=(
            '仅文稿编审。' + ('按段序通读无声剧本。' if silent else '先按播放顺序连读完整旁白，再与剧本核对。')
            + '结合可用 transitions，从首次观看者角度检查主线、铺垫与回收、相邻段为何相接。'
            '涉及时序时核对时间跨度及事发与资料发表的区别。判断有意跳转是否可理解，不要求固定结构或年份。'
            'summary 说明全片判断。关键前提缺失导致误解或主线断裂时按原标准报 blocking。'
            '跨段问题的 evidence 只填 [segment_id] 原文片段，右括号后一个空格，逐字摘自缺口所在段'
            + ('的 title、understanding 或一条 key_points。' if silent else '的旁白。')
            + 'shot_id 为 null。impact 写相邻段号、原句与理解障碍，recommendation 指明'
            + ('退回 2.1 的修改范围。' if silent else '退回 2.1 改结构或 2.2 改口播的范围。')),
        visual_review=(
            '仅合稿编审。按真实镜头顺序对照全片 continuity、各段原文及可用 transitions，'
            '复核揭示顺序、人物动机、时间变化、交接与结尾。summary 说明全片判断。'
            'evidence 引用关联段号、原句与镜头号，shot_id 只用 draft.shots 中的 id，全片问题可为 null。'
            '按原标准定级，category 标明受影响步骤，recommendation 区分画面调整与'
            + ('需退回 2.1 的结构问题。' if silent else
               '需退回 2.1 或 2.2 的正文及重录范围。不得仅凭文字和时间戳声称听过录音。')))
    if not silent:
        result['narration'] = (
            '2.2 继承剧本 continuity 和各段 understanding。按播放顺序连读全部旁白，'
            '只用观众已听到的信息检查每一处段尾接段首，代词、追问和数字有来由，转折和情绪有动机，'
            '结尾回应开场。需要时自然交代时间跨度，区分事件和报道时间。'
            '用具体内容承接，避免机械加过渡词。保留关键事实、限定和自然换气，改稿遵守指定范围。')
    return result


def enabled(staged):
    return (staged or {}).get('binding', {}).get('whole_film_direction', {}).get('schema') == SCHEMA


def fit_references(binding):
    """Before first freeze, drop only complete optional sound examples if the 64 KiB cap binds."""
    while binding.get('sound_references') and len(canonical_bytes(binding)) > 64 * 1024:
        binding['sound_references'] = binding['sound_references'][:-1]


def from_staged(staged):
    if not enabled(staged):
        return None
    source = staged['creative_result']['stages'][0]
    script = source['result']
    if source['step'] != 'script' or digest(script) != source['output_sha256']:
        raise ServiceError('direction_changed', 409)
    plan = dict(schema=SCHEMA, script_sha256=source['output_sha256'],
                summary=script['summary'], understanding_goal=script['understanding_goal'],
                continuity=script['continuity'], segments=[
                    {key: row[key] for key in ('segment_id', 'title', 'understanding')}
                    for row in script['segments']])
    return dict(plan, sha256=digest(plan))


def checked_plan(joint_plan):
    if 'whole_film_direction' not in (joint_plan or {}):
        return None
    plan = joint_plan['whole_film_direction']
    if (type(plan) is not dict or plan.get('schema') != SCHEMA
            or digest({k: v for k, v in plan.items() if k != 'sha256'}) != plan.get('sha256')):
        raise ServiceError('direction_changed', 409)
    return plan
