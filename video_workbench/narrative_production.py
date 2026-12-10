"""Freeze goal-matched narrative WikiSkills into a planning input."""
import hashlib
import json
import re
from bisect import bisect_right
from collections import Counter
from itertools import accumulate, zip_longest

from agent_service.contracts import canonical_bytes
from agent_service.narrative_skill_contract import FIELDS
from agent_service.profiles.video_explanation_contract import INPUT_MAX_BYTES
from agent_service.profiles.video_references import strip_reference_urls

from .wikiskill_targets import _key, target_catalogue, target_ids


MAX_NARRATIVE_RECOMMENDATIONS = 6
MAX_PER_DECISION = 2
MAX_STYLE_CHARS = 4000
MAX_SKILL_MARKDOWN_CHARS = 24000
MAX_WHOLE_SCRIPT_REFERENCES = 2
MAX_WHOLE_SCRIPT_GUIDANCE_CHARS = 620
_WHOLE_SCRIPT_GUIDANCE = '整剧本 WikiSkill 提供叙事方法。只迁移与本片目标相符的组织方式，片中事实和引文仍以项目资料为准。'
_WHOLE_SCRIPT_GOALS = {
    '围绕同一参照比较差异': ('同一问题', '同一个问题', '同一任务', '同一个模型', '同一个对象',
                         '共同参照', '固定基准', '固定任务规模', '保持不变', '对照', '对比'),
    '逐步讲清作用机制': ('作用机制', '说明机制', '解释原理', '解释过程', '怎样检索', '怎么检索',
                    '怎样改变', '如何改变', '随证据改变', '拆开', '哪一步', '顺着一个', '因果链', '逐步'),
    '检验证据与结论的适用范围': ('核对', '证据', '检验', '支持答案', '适用边界', '适用范围',
                          '验证', '限制条件', '可比', '不能归因', '不能单独归因'),
    '铺垫与回收': ('开场', '悬念', '铺垫', '揭晓', '回扣', '回应前', '兑现', '收束'),
    '从具体情境引出原理': ('具体例子', '从例子', '实际例子', '生活例子', '具体情境', '贴近生活',
                     '放进日常', '落进日常', '先演示', '手演一次'),
    '用反例或改变条件推进': ('反例', '反事实', '反常', '改变条件', '改变一个', '改变前段',
                      '换一个条件', '方向相反', '重新判断'),
}
_LEGACY_STYLE_INTRO = (
    '\n\n以下 WikiSkill 供参考表达方法。按本次目标选用技法，策划结果仅引用项目指定的来源。\n'
)
_CLAUSE_BOUNDARY = re.compile(r'[。!?！？；;，,\r\n]+|\.(?=\s|$)')


def skill_markdown(skill, *, include_source_url=True):
    """Render a published skill or its excerpt for legacy production planners."""
    name = f"{skill['library']}-{skill['id']}"
    description = json.dumps(skill['applicability'][:900], ensure_ascii=False)
    lines = ['---', f'name: {name}', f'description: {description}', '---', '', '# ' + skill['title'], '']
    if skill.get('publication_mode') == 'automatic':
        lines.extend(['## 收录方式', '', '学习后自动收录', '', '## 适用目标'])
    else:
        lines.append('## 获批用途')
    source = skill['source_url'] if include_source_url else skill['source_title']
    lines.extend(['', skill['goal'], '', '## 应用方法', '', skill['technique'], '',
                  '## 适用条件', '', skill['applicability'], ''])
    if skill.get('production_guidance'):
        lines.extend(['## 制作选用提示', '', skill['production_guidance'], ''])
    if scope := skill.get('production_scope'):
        verification = ('已有通过人工审核的换题对照。' if scope['verified_scope'] == 'approved_transfer'
                        else '目前依据原片观察。')
        lines.extend(['## 证据范围与限制', '', verification + scope['limitations'], ''])
    lines.extend(['## 原片依据', '', source, ''])
    for item in skill['evidence']:
        if 'evidence_time' in item:
            at = f"{item['evidence_time']:g} 秒的画面"
        else:
            at = f"{item['start_seconds']:g}–{item['end_seconds']:g} 秒"
        lines.append(f"- {at}　{item['description'][:300]}")
    markdown = '\n'.join(lines) + '\n'
    return markdown if include_source_url else strip_reference_urls(markdown)


def _explicit_clauses(document):
    brief = document.get('brief', {})
    for label, text in [('简报', brief.get('goal')), ('制作指令', document.get('instruction'))]:
        if text:
            clauses = [part.strip() for part in _CLAUSE_BOUNDARY.split(text[:4000]) if part.strip()]
            yield label, clauses


def _decision_texts(document):
    for label, clauses in _explicit_clauses(document):
        for number, clause in enumerate(clauses, 1):
            yield f'{label}第 {number} 句', clause
    for number, scene in enumerate(document.get('scenes', ()), 1):
        if text := scene.get('visual_description'):
            yield f'现有第 {number} 镜的视觉说明', text[:4000]


def _cross_clause_goals(document, catalogue):
    for label, clauses in _explicit_clauses(document):
        if len(clauses) < 2:
            continue
        parts = [_key(clause) for clause in clauses]
        ends = list(accumulate(map(len, parts)))
        text = ''.join(parts)
        for goal in catalogue:
            if goal['kind'] != 'original_goal':
                continue
            for alias in sorted({_key(value) for value in goal['aliases']} - {''}):
                start = text.find(alias)
                while start >= 0:
                    first = bisect_right(ends, start)
                    last = bisect_right(ends, start + len(alias) - 1)
                    if first < last:
                        location = f'{label}第 {first + 1}–{last + 1} 句'
                        yield location, goal['id'], '，'.join(clauses[first:last + 1])
                    start = text.find(alias, start + 1)


def _recommendations(library, owner, domains, document, intent, context, snapshots):
    decisions = {}
    for location, text in _decision_texts(document):
        for domain in domains:
            release, _ = snapshots[domain]
            for target in target_ids(domain, text, catalogue=release['targets'] if release else None):
                decisions.setdefault((location, target), {})[domain] = text
    for domain in domains:
        release, _ = snapshots[domain]
        if release:
            for location, target, text in _cross_clause_goals(document, release['targets']):
                decisions.setdefault((location, target), {})[domain] = text
    if not decisions:
        for domain in domains:
            for skill in library.search_skills(owner, domain, context, limit=3, primary_goal=intent,
                                               snapshot=snapshots[domain]):
                yield None, skill
        return

    groups = []
    for decision, phrases in decisions.items():
        _, target = decision
        by_domain = [
            library.search_skills(owner, domain, text, limit=3, primary_goal=text, target=target,
                                  snapshot=snapshots[domain])
            for domain, text in phrases.items()
        ]
        groups.append([
            (decision, skill) for layer in zip_longest(*by_domain) for skill in layer if skill is not None
        ])
    for layer in zip_longest(*groups):
        for recommendation in layer:
            if recommendation is not None:
                yield recommendation


def attach_narrative_skills(document, library, owner, domains, *, input_mode='structured', snapshots=None):
    if library is None:
        return []
    project = document.get('project', document)
    brief = document.get('brief', {})
    instruction = '\n'.join(str(part) for part in (brief.get('goal'), document.get('instruction')) if part)[:4000]
    goal = '\n'.join(str(part) for part in (
        instruction, project.get('title'), project.get('style'), project.get('script')) if part)[:4000]
    if not goal.strip():
        return []
    baseline = document if input_mode == 'style' else dict(document, narrative_wikiskills=[])
    remaining = INPUT_MAX_BYTES - len(canonical_bytes(baseline))
    style_mode = input_mode == 'style'
    style_length = len(project['style']) if style_mode else 0
    selected = {}
    per_decision = Counter()
    if snapshots is None:
        snapshots = library.narrative_snapshots(owner, domains)
    labels = {}
    for domain, (release, _) in snapshots.items():
        for entry in release['targets'] if release else target_catalogue(domain):
            labels[entry['id']] = entry['label']
    for decision, skill in _recommendations(library, owner, domains, document, instruction, goal, snapshots):
        previous = selected.get(skill['id'])
        if decision is not None and per_decision[decision] >= MAX_PER_DECISION:
            continue
        if previous is None and len(selected) >= MAX_NARRATIVE_RECOMMENDATIONS:
            continue

        if previous is None:
            markdown = skill_markdown(skill, include_source_url=not style_mode)
            release, _ = snapshots[skill['library']]
            if release:
                markdown += f"\n## 本次冻结的 WikiSkill 发布版\n\n{release['id']}\n"
        else:
            if decision is None or previous['sha256'] != skill['sha256']:
                continue
            markdown = previous['skill_md']
        if decision is not None:
            location, target = decision
            if previous is None:
                markdown += '\n## 本次建议用途\n\n'
            markdown += f'- {location} · {labels[target]}\n'

        if len(markdown) > MAX_SKILL_MARKDOWN_CHARS:
            continue
        row = {key: skill[key] for key in FIELDS} if previous is None else dict(previous)
        row.update(skill_md=markdown, skill_md_sha256=hashlib.sha256(markdown.encode()).hexdigest())
        if style_mode:
            # The style parameter must retain enough space for the original production instructions.
            addition = (_LEGACY_STYLE_INTRO + markdown) if previous is None else markdown[len(previous['skill_md']):]
            extra_chars = len(addition)
            size = len(canonical_bytes(addition)) - 2
            if style_length + extra_chars > MAX_STYLE_CHARS or size > remaining:
                continue
            style_length += extra_chars
        else:
            old_size = len(canonical_bytes(previous)) if previous is not None else 0
            size = len(canonical_bytes(row)) - old_size + int(previous is None and bool(selected))
            if size > remaining:
                continue
        selected[skill['id']] = row
        per_decision[decision] += 1
        remaining -= size

    rows = list(selected.values())
    if rows and style_mode:
        project['style'] += ''.join(_LEGACY_STYLE_INTRO + row['skill_md'] for row in rows)
    elif rows:
        document['narrative_wikiskills'] = rows
    return rows


def _whole_script_goals(*texts):
    words = [_key(text) for text in texts if text]
    return {goal for goal, aliases in _WHOLE_SCRIPT_GOALS.items()
            if any(_key(alias) in word for alias in aliases for word in words)}


def _guidance_excerpt(text, limit):
    clean = ' '.join(strip_reference_urls(text).split())
    return clean if len(clean) <= limit else clean[:limit - 1] + '…'


def _whole_script_outline(case, method):
    chapters = case['chapters']
    positions = {row['id']: index for index, row in enumerate(chapters)}
    relevant = sorted(positions[key] for key in method['chapter_ids'])
    relevant_ids = set(method['chapter_ids'])
    payoff = next((row for row in case['setup_payoffs']
                   if {row['setup_chapter_id'], row['payoff_chapter_id']} <= relevant_ids), None)
    if payoff:
        start = positions[payoff['setup_chapter_id']] + 1
        end = positions[payoff['payoff_chapter_id']] + 1
        setup = _guidance_excerpt(payoff['setup'], 25)
        resolved = _guidance_excerpt(payoff['payoff'], 25)
        return f'第{start}章铺垫「{setup}」→第{end}章回收「{resolved}」'
    if len(chapters) < 3:
        return ''
    if len(relevant) >= 3:
        selected = [relevant[0], relevant[len(relevant) // 2], relevant[-1]]
    else:
        start, end = relevant
        middle = (start + end) // 2
        adjacent = start - 1 if start > 0 else end + 1
        selected = sorted((start, middle if middle > start else adjacent, end))
    return '→'.join(f'第{index + 1}章「{_guidance_excerpt(chapters[index]["title"], 20)}」'
                    for index in selected)


def attach_whole_script_references(document, release, *, user_instruction=''):
    """Select applicable whole-script methods from an already frozen script release."""
    if not release:
        return None
    cases = release.get('content', {}).get('whole_scripts', ())
    goal_text = document.get('brief', {}).get('goal', '')
    project = document['project']
    primary = _whole_script_goals(goal_text, user_instruction)
    targets = primary | _whole_script_goals(project.get('title', ''))
    if not targets or not cases:
        return None

    ranked = []
    for case in cases:
        for index, method in enumerate(case['reuse']):
            principle = targets & _whole_script_goals(method['principle'])
            application = targets & _whole_script_goals(method['how_to_apply'])
            matched = principle | application
            if not matched:
                continue
            score = 4 * len(principle) + 2 * len(application) + len(primary & matched)
            ranked.append((-score, case['source_id'], index, case, method, matched))

    references, lines, transfers = [], [], []
    used = set()
    original = document['instruction']

    def combined_instructions(case_lines):
        guidance = '\n'.join((_WHOLE_SCRIPT_GUIDANCE, *case_lines))
        combined = '\n\n'.join(filter(None, (original, guidance)))
        if (len(guidance) <= MAX_WHOLE_SCRIPT_GUIDANCE_CHARS and len(combined) <= 2000
                and len(canonical_bytes(dict(document, instruction=combined))) <= INPUT_MAX_BYTES):
            return combined
        return None

    for _, source_id, _, case, method, matched in sorted(ranked, key=lambda row: row[:3]):
        if source_id in used:
            continue
        outline = _whole_script_outline(case, method)
        if not outline:
            continue
        label = _guidance_excerpt(case['source_title'], 46)
        principle = _guidance_excerpt(method['principle'], 84)
        limits = _guidance_excerpt(method['limitations'], 48)
        line = f'《{label}》原片顺序为{outline}。可借鉴的做法是{principle} 适用限制是{limits}'
        if combined_instructions([*lines, line]) is None:
            continue
        record = {key: case[key] for key in (
            'source_id', 'source_title', 'source_url', 'source_href', 'analysis_id',
            'analysis_sha256', 'transcript_revision')}
        record['matched_goals'] = [goal for goal in _WHOLE_SCRIPT_GOALS if goal in matched]
        references.append(record)
        used.add(source_id)
        lines.append(line)
        transfers.append(_guidance_excerpt(method['how_to_apply'], 58))
        if len(references) == MAX_WHOLE_SCRIPT_REFERENCES:
            break
    if references:
        for index, example in enumerate(transfers):
            expanded = list(lines)
            expanded[index] += f' 可参考换题示意。{example}'
            if combined_instructions(expanded) is not None:
                lines = expanded
        document['instruction'] = combined_instructions(lines)
        return dict(release_id=release['id'], release_sequence=release['sequence'],
                    release_sha256=release['sha256'], cases=references)
    return None


def narrative_attribution_sources(offered, whole_script_references):
    """Identify references the current joint planner actually received."""
    sources = [dict(id=row['id'], library=row['library'], title=row['title']) for row in offered]
    for case in (whole_script_references or {}).get('cases', ()):
        sources.append(dict(id=case['analysis_id'], library='whole_script', title=case['source_title']))
    return sources
