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


def attach_narrative_skills(document, library, owner, domains, *, input_mode='structured'):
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
