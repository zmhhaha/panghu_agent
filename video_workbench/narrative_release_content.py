"""Compile immutable narrative release content from published technique records."""
from copy import deepcopy
import math
import re

from agent_service.contracts import ServiceError, digest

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


def freeze_whole_script_case(source_id, source, analysis, result):
    """Project the learned structure into a release without storing transcript text."""
    if result.get('schema_version') != 'video.whole-script-study.v1' or not result.get('chapters'):
        return None

    def compact(text, limit=240):
        text = text.strip()
        return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'

    def evidence(row):
        return {key: row[key] for key in ('id', 'start_seconds', 'end_seconds')}

    chapters = [
        dict(id=row['id'], title=compact(row['title']), start_seconds=row['start_seconds'],
             end_seconds=row['end_seconds'], purpose=compact(row['purpose']),
             development=compact(row['development']), transition=compact(row['transition']),
             pacing=compact(row['pacing']), evidence=[evidence(item) for item in row['evidence']])
        for row in result['chapters']
    ]
    setup_payoffs = [
        dict(setup_chapter_id=row['setup_chapter_id'], payoff_chapter_id=row['payoff_chapter_id'],
             setup=compact(row['setup']), payoff=compact(row['payoff']),
             setup_evidence=evidence(row['setup_evidence']), payoff_evidence=evidence(row['payoff_evidence']))
        for row in result['setup_payoffs']
    ]
    reuse = [
        dict(principle=compact(row['principle']), how_to_apply=compact(row['how_to_apply']),
             limitations=compact(row['limitations']), chapter_ids=list(row['chapter_ids']))
        for row in result['reuse']
    ]
    return dict(
        source_id=source_id, source_title=source['title'], source_url=source['url'],
        source_href=f"{_LIBRARY_PAGES['script']}?view=sources&id={source_id}",
        duration_seconds=source['duration_seconds'], analysis_id=analysis['id'],
        transcript_revision=analysis['transcript_revision'], transcript_sha256=analysis['transcript_sha256'],
        analysis_sha256=digest(result), throughline=compact(result['throughline'], 480),
        chapters=chapters, setup_payoffs=setup_payoffs, reuse=reuse,
    )


def source_evidence_kind(domain, source, coverage):
    if source.get('evidence_kind'):
        return source['evidence_kind']
    evidence = source['evidence']
    if evidence and all(item.get('frame_sha256') and 'evidence_time' in item for item in evidence):
        return 'visual_sample' if domain == 'script' else 'storyboard_visual_sample'
    if domain == 'storyboard':
        return 'shot_intervals'
    return coverage.get('transcript_kind') or 'transcript_intervals'


def narrative_production_scope(skill, evidence_kind, limitation):
    approved = skill.get('validation_id') and (skill.get('approval') or {}).get('decision') == 'approve'
    return dict(applicability=skill['applicability'], limitations=limitation,
                evidence_kind=evidence_kind,
                verified_scope='approved_transfer' if approved else 'original_observation')


def _valid_source_evidence(evidence):
    if not isinstance(evidence, list) or not evidence:
        return False
    for item in evidence:
        if not isinstance(item, dict):
            return False
        start, end = item.get('start_seconds'), item.get('end_seconds')
        if not all(type(value) in (int, float) and math.isfinite(value) for value in (start, end)):
            return False
        description = item.get('description')
        if not (0 <= start < end and isinstance(description, str) and _key(description)):
            return False
        if 'evidence_time' in item or 'frame_sha256' in item:
            moment, frame_hash = item.get('evidence_time'), item.get('frame_sha256')
            if not (type(moment) in (int, float) and start <= moment <= end
                    and isinstance(frame_hash, str) and re.fullmatch(r'[a-f0-9]{64}', frame_hash)):
                return False
    return True


def _case(domain, source, coverage, limitation):
    source_id, candidate_id = source['source_id'], source['candidate_id']
    identity = f'{source_id}:{candidate_id}'
    evidence_kind = source_evidence_kind(domain, source, coverage)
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
            for key in ('core_relationship', 'adjustable_parameters', 'cost', 'failure_conditions',
                        'production_guidance'):
                if skill.get(key):
                    row[key] = deepcopy(skill[key])
            comparison.append(row)

    return dict(entrypoint=entrypoint, objectives=list(objectives.values()),
                techniques=techniques, cases=list(cases.values()), comparison=comparison)



def validate_narrative_content(domain, content, frozen_skills):
    """Require every frozen technique to retain its original evidence and objective paths."""
    def require(condition):
        if not condition:
            raise ServiceError('narrative_wikiskill_release_content_invalid', 500)

    expected = {skill['id']: skill for skill, _ in frozen_skills}
    techniques = {row['id']: row for row in content['techniques']}
    cases = {row['id']: row for row in content['cases']}
    objectives = {row['id']: row for row in content['objectives']}
    require(len(techniques) == len(content['techniques']) == len(frozen_skills) and techniques.keys() == expected.keys())
    require(len(cases) == len(content['cases']) and len(objectives) == len(content['objectives']))
    require(content['entrypoint'] == _ENTRYPOINTS[domain])
    expected_edges = set()
    expected_case_techniques = {identity: set() for identity in cases}
    expected_case_targets = {identity: set() for identity in cases}
    for identity, technique in techniques.items():
        frozen = expected[identity]
        case_id = technique['primary_case_id']
        case = cases.get(case_id)
        require(case is not None and case_id in technique['case_ids'])
        require(frozen['library'] == domain and technique['version'] == frozen['sha256'])
        scope = frozen.get('production_scope')
        require(isinstance(scope, dict) and all(isinstance(value, str) and bool(_key(value)) for value in scope.values()))
        require(all(technique.get(key) == frozen.get(key)
                    for key in ('production_guidance', 'production_scope', 'source_skill_sha256')))
        require(scope == narrative_production_scope(frozen, case['evidence_kind'], case['limitation']))
        require(technique['files']['SKILL.md'] == skill_markdown(frozen))
        require(technique['applicability'] == scope['applicability']
                and technique['limitation'] == scope['limitations'])
        require(all(case.get(key) == frozen.get(key) for key in (
            'source_id', 'source_title', 'source_url', 'candidate_id', 'evidence', 'source_study_sha256',
        )))
        require(bool(technique['target_ids']))
        require(set(technique['case_ids']) <= cases.keys())
        for linked in technique['case_ids']:
            expected_case_techniques[linked].add(identity)
        relations = technique['target_relations']
        require({row['target_id'] for row in relations} == set(technique['target_ids']) <= objectives.keys())
        for relation in relations:
            target_id = relation['target_id']
            require(relation['technique_id'] == identity and relation['case_ids'] == [case_id])
            require(relation['excerpt'] == frozen.get(relation['field']))
            require(relation in objectives[target_id]['links'])
            expected_edges.add((target_id, identity, case_id))
            expected_case_targets[case_id].add(target_id)
    for identity, case in cases.items():
        require(_valid_source_evidence(case['evidence']))
        require(set(case['technique_ids']) == expected_case_techniques[identity])
        require(set(case['target_ids']) == expected_case_targets[identity])
    objective_edges = {(target_id, link['technique_id'], case_id)
                       for target_id, objective in objectives.items()
                       for link in objective['links'] for case_id in link['case_ids']}
    comparison_edges = {(row['target_id'], row['technique_id'], row['case_id']) for row in content['comparison']}
    require(objective_edges == expected_edges == comparison_edges)
    require(len(comparison_edges) == len(content['comparison']))
    for row in content['comparison']:
        scope = techniques[row['technique_id']]['production_scope']
        require(row['applicability'] == scope['applicability'] and row['limitation'] == scope['limitations'])
