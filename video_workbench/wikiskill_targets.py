"""Shared, explicit expression objectives for WikiSkill discovery."""
from functools import lru_cache
import unicodedata


# A target's aliases describe the relationship or intended effect, including
# common descriptions from existing published evidence.
_TARGETS = {
    'revise-expectation': (
        'understanding', '用后文线索修正观众的预期', ('script', 'storyboard'),
        ('铺垫与揭晓', '先铺垫再揭晓', '预期落差', '埋线索', '先埋关键词', '前后呼应',
         '重新理解前面的信息', '修正判断', 'setup and payoff', 'revise an expectation')),
    'ask-before-reveal': (
        'understanding', '让观众先尝试回答，再揭示原因', ('script', 'storyboard'),
        ('先提问再揭晓', '先猜再揭晓', '提出问题后', '提问之后', '留出思考时间',
         '引出疑问', '让观众先猜', 'question before reveal', 'predict before explaining')),
    'example-to-principle': (
        'understanding', '从具体例子看懂一般关系', ('script', 'storyboard', 'animation'),
        ('最小例子', '用一个例子', '用具体例子', '从局部推到整体', '从局部机制推到总体',
         '先讲例子再讲原理', 'example to principle', 'concrete example')),
    'common-reference-comparison': (
        'understanding', '通过共同参照看出差异', ('script', 'storyboard', 'animation'),
        ('固定比较版式', '同屏对照', '共同参照', '同一参照', '共同基准', '固定基准',
         '固定图表基准', '固定坐标', '同一坐标', 'shared reference', 'fixed baseline')),
    'carry-attention-across-cuts': (
        'understanding', '让观众在切镜后认出同一对象', ('storyboard', 'animation'),
        ('切到细节后仍能认出', '切镜后认出', '延续视线', '匹配动作', '同一个参照物',
         '跨镜头保持主体', '回切', '切回同一场景', '切回同一个场景', '回到同一场景',
         '回到开场', '回用开场', '回到带有熟悉地标的全景', '画面首尾呼应',
         'match on action', 'continuity across cuts', 'return to the established scene')),
    'common-origin-branching': (
        'understanding', '辨认共同起点和不同去向', ('script', 'storyboard', 'animation'),
        ('同源不同路', '同一场雨两条路线', '同一起点', '同一个起点', '从一处出发',
         '从同一处出发', '从同一个地方出发', '从同一地点出发', 'same origin', 'shared starting point')),
    'staggered-arrival': (
        'understanding', '辨认不同路径的抵达先后', ('storyboard', 'animation'),
        ('错峰到达', '错峰抵达', '谁先抵达', '哪条先到', '先后抵达', '先后到达',
         '前后到达', '到达顺序', 'staggered arrival', 'arrival order')),
    'linked-changes': (
        'understanding', '看清同一变化怎样影响多个视图', ('storyboard', 'animation'),
        ('同一个变量', '共享同一进度', '共享进度', '共享纵坐标', '同步更新', '联动更新',
         '光谱色样', '分屏更新', 'sync views', 'linked visual state', 'shared state')),
    'spatial-depth': (
        'expression', '表现前后层次与空间纵深', ('storyboard', 'animation'),
        ('空间纵深', '空间层次', '空间分层', '远近层次', '前后层次', '景深层次',
         '远山视差', 'depth through parallax', 'spatial depth', 'depth layering')),
    'surface-material': (
        'expression', '让材质通过受光和纹理可辨认', ('storyboard', 'animation'),
        ('材质体积感', '厚重的材质', '材质质感', '材质与光影', '水墨材质', '湿反光',
         '表面纹理', '漫反射', 'material texture', 'surface texture', 'material response')),
    'impact-weight': (
        'expression', '让动作或撞击有重量感', ('storyboard', 'animation'),
        ('撞击有重量感', '动作有重量感', '碰撞的重量', '受撞物反作用', '接触后停顿',
         '撞击后停一拍', '冲击有力度', 'impact weight', 'weight of the impact')),
    'staged-reveal': (
        'expression', '通过分阶段揭示制造悬念', ('script', 'storyboard', 'animation'),
        ('制造悬念', '分阶段揭示', '分步揭示', '核心逐步露出', '先遮后露',
         '逐步露出', 'progressive reveal', 'staged reveal')),
    'reading-pause': (
        'expression', '在切换前给观众留出观察时间', ('script', 'storyboard', 'animation'),
        ('无字观察画面', '观察时间', '观察一拍', '看清再切', '留出辨认时间',
         '停留一拍', 'time to observe', 'hold for readability')),
}


# Broad query wording can direct a filmmaker to a target. It is insufficient
# on its own to infer the target from the source technique.
_SEARCH_ONLY_ALIASES = {
    ('storyboard', 'carry-attention-across-cuts'): ('首尾呼应',),
}


_NARRATIVE_PRODUCTION_GUIDANCE = {
    'script': {
        'example-to-principle': (
            '先用主问题已有的对象和数值解释关系。只有主例仍讲不清新关系或容易产生具体误解时，'
            '才另举小例。仅换数字、按比例放大或重复同一推理时，直接沿主例计算。'
            '简报明确要求举例时，优先在主场景内示意，保留既有主体和参照。'
        ),
    },
    'storyboard': {
        'carry-attention-across-cuts': (
            '需要回切时，在分镜交接标明源镜号、需复用的画面或可辨认的地标、朝向、比例和光影，'
            '以及切回时的动作状态。要求回到同一画面时引用已选源镜或素材版本。'
            '同场景换角度时保留可辨认的地标。用连续粗剪核对离开前、插段和回切后的画面。'
        ),
    },
}


def narrative_production_guidance(domain, relations):
    return ' '.join(note for target, note in _NARRATIVE_PRODUCTION_GUIDANCE.get(domain, {}).items()
                    if target in relations)


def _key(text):
    return ''.join(character for character in unicodedata.normalize('NFKC', text).casefold()
                   if character.isalnum())


def target_catalogue(domain, *, evidence=False):
    return [dict(id=identifier, kind=kind, label=label,
                 aliases=list(aliases if evidence else aliases + _SEARCH_ONLY_ALIASES.get((domain, identifier), ())))
            for identifier, (kind, label, domains, aliases) in _TARGETS.items()
            if domain in domains]


def _keys(rows):
    return tuple((row['id'], tuple(map(_key, (row['id'], row['label'], *row['aliases']))))
                 for row in rows)


@lru_cache(maxsize=6)
def _target_keys(domain, evidence):
    return _keys(target_catalogue(domain, evidence=evidence))


def target_ids(domain, text, *, catalogue=None, evidence=False):
    """Return targets supported by explicit wording, with stricter source attribution."""
    if not isinstance(text, str):
        return ()
    query = _key(text)
    keys = _target_keys(domain, evidence) if catalogue is None else _keys(catalogue)
    return tuple(identifier for identifier, aliases in keys
                 if any(alias in query for alias in aliases))
