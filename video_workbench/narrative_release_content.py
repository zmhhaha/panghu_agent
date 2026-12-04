"""Compile immutable narrative release content from published technique records."""
from copy import deepcopy

from agent_service.contracts import digest

from .narrative_production import skill_markdown
from .wikiskill_targets import _key, target_catalogue


_ENTRYPOINTS = {
    'script': {
        'title': '剧本 WikiSkill',
        'when_to_use': '在确定讲解顺序、设置铺垫、解释关系或选择例子时查找写法。',
        'search': '从观众需要理解的关系进入，或搜索本次简报中的表达目标。',
        'choose': '查看技法如何处理信息顺序、适用条件及原片对应的词句或画面。',
        'validate': '保留原稿与改稿的具体段落，用相同事实和条件对照，再检查复述、理解和节奏。',
        'record': '在制作方案登记改前改后的原句、对应段落、采用的技法及观察结果。',
    },
    'storyboard': {
        'title': '分镜与剪辑 WikiSkill',
        'when_to_use': '在安排镜头、改变切点、设定停留或规划比较布局时查找做法。',
        'search': '从镜头顺序、视线、切换、节奏或布局需要实现的目标进入。',
        'choose': '比较镜头关系和适用条件，打开原片区间查看这条技法引用的切点或抽样画面。',
        'validate': '以相同旁白和材料对照两版连续粗剪，记录实测时间码及可观察差异。',
        'record': '在制作方案登记镜头或切点位置、改前改后、采用的技法及验证范围。',
    },
}

_LIBRARY_PAGES = {'script': '/dev/scripts/', 'storyboard': '/dev/storyboards/'}


def _evidence_kind(domain, source, coverage):
    if source.get('evidence_kind'):
        return source['evidence_kind']
    evidence = source['evidence']
    if evidence and all(item.get('frame_sha256') and 'evidence_time' in item for item in evidence):
        return 'visual_sample' if domain == 'script' else 'storyboard_visual_sample'
    if domain == 'storyboard':
        return 'shot_intervals'
    return coverage.get('transcript_kind') or 'transcript_intervals'


def _case(domain, source, coverage, limitation):
    source_id, candidate_id = source['source_id'], source['candidate_id']
    identity = f'{source_id}:{candidate_id}'
    evidence_kind = _evidence_kind(domain, source, coverage)
    result = dict(
        id=identity,
        source_id=source_id,
        candidate_id=candidate_id,
        title=source['title'],
        source_title=source['source_title'],
        source_url=source['source_url'],
        source_href=f"{_LIBRARY_PAGES[domain]}?view=sources&id={source_id}",
        evidence_kind=evidence_kind,
        evidence=deepcopy(source['evidence']),
        limitation=limitation,
        technique_ids=[],
        target_ids=[],
        locator=dict(section='cases', id=identity),
    )
    if source.get('source_study_sha256'):
        result['source_study_sha256'] = source['source_study_sha256']
    if coverage.get('human_verified') is not None:
        result['source_human_verified'] = coverage['human_verified']
    return result


def _original_goal_relation(domain, goal, objectives):
    key = _key(goal) or goal.strip()
    identity = 'published-goal-' + digest({'domain': domain, 'goal': key})
    objective = objectives.setdefault(
        identity, dict(id=identity, kind='original_goal', label=goal, aliases=[], links=[]),
    )
    if goal not in objective['aliases']:
        objective['aliases'].append(goal)
    return dict(target_id=identity, field='goal', excerpt=goal, origin='published_goal')


def build_narrative_content(domain, skills, cards):
    """Build a release from eligible publication rows and their frozen target cards."""
    entrypoint = dict(_ENTRYPOINTS[domain])
    objectives = {target['id']: dict(target, links=[]) for target in target_catalogue(domain)}
    techniques = []
    cases = {}
    comparison = []
    by_id = {card['id']: card for card in cards}
    for skill, review in skills:
        identity = skill['id']
        card = by_id[identity]
        metadata = skill.get('_release_source') or {}
        coverage = metadata.get('coverage') or {}
        primary = _case(domain, skill, coverage, card['limitation'])
        case_ids = [primary['id']]
        cases.setdefault(primary['id'], primary)
        for related in metadata.get('cases', skill.get('cases', ())):
            related_case = _case(domain, related, related.get('coverage') or {}, related.get('limitations'))
            related_id = related_case['id']
            cases.setdefault(related_id, related_case)
            if related_id not in case_ids:
                case_ids.append(related_id)

        technique = dict(
            card,
            files={'SKILL.md': skill_markdown(skill)},
            case_ids=case_ids,
            primary_case_id=primary['id'],
            locator=dict(section='techniques', id=identity, path='SKILL.md'),
        )
        relations = card.get('target_relations') or [_original_goal_relation(domain, skill['goal'], objectives)]
        technique['target_ids'] = list(dict.fromkeys(relation['target_id'] for relation in relations))
        technique['target_relations'] = []
        if review:
            technique['evidence_recheck'] = deepcopy(review)
        techniques.append(technique)
        for case_id in case_ids:
            cases[case_id]['technique_ids'].append(identity)
        for relation in relations:
            target_id = relation['target_id']
            # The primary source supports the projected target. A related case
            # carries its own evidence and only gains a target through its own technique.
            linked = dict(
                relation,
                technique_id=identity,
                case_ids=[primary['id']],
                technique_locator=technique['locator'],
                case_locator=primary['locator'],
            )
            technique['target_relations'].append(linked)
            objectives[target_id]['links'].append(linked)
            primary_case = cases[primary['id']]
            if target_id not in primary_case['target_ids']:
                primary_case['target_ids'].append(target_id)
            row = {key: card[key] for key in (
                'title', 'technique', 'applicability', 'limitation', 'evidence_summary',
            )}
            row.update(target_id=target_id, technique_id=identity, case_id=primary['id'],
                       technique_locator=technique['locator'], case_locator=primary['locator'])
            for key in ('core_relationship', 'adjustable_parameters', 'cost', 'failure_conditions'):
                if skill.get(key):
                    row[key] = deepcopy(skill[key])
            comparison.append(row)

    return dict(entrypoint=entrypoint, objectives=list(objectives.values()),
                techniques=techniques, cases=list(cases.values()), comparison=comparison)
