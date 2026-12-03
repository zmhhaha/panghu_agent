"""Freeze goal-matched narrative WikiSkills into a planning input."""
import hashlib
import json

from agent_service.contracts import canonical_bytes
from agent_service.narrative_skill_contract import FIELDS
from agent_service.profiles.video_explanation_contract import INPUT_MAX_BYTES
from agent_service.profiles.video_references import strip_reference_urls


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
                  '## 适用条件', '', skill['applicability'], '', '## 原片依据', '', source, ''])
    for item in skill['evidence']:
        if 'evidence_time' in item:
            at = f"{item['evidence_time']:g} 秒的画面"
        else:
            at = f"{item['start_seconds']:g}–{item['end_seconds']:g} 秒"
        lines.append(f"- {at}　{item['description'][:300]}")
    markdown = '\n'.join(lines) + '\n'
    return markdown if include_source_url else strip_reference_urls(markdown)


def attach_narrative_skills(document, library, owner, domains, *, input_mode='structured'):
    if library is None:
        return []
    project = document.get('project', document)
    brief = document.get('brief', {})
    goal = '\n'.join(str(part) for part in (
        brief.get('goal'), document.get('instruction'), project.get('title'),
        project.get('style'), project.get('script')) if part)[:4000]
    if not goal.strip():
        return []
    rows = []
    baseline = document if input_mode == 'style' else dict(document, narrative_wikiskills=[])
    remaining = INPUT_MAX_BYTES - len(canonical_bytes(baseline))
    for domain in domains:
        for skill in library.search_skills(owner, domain, goal, limit=3):
            markdown = skill_markdown(skill, include_source_url=input_mode != 'style')
            row = {key: skill[key] for key in FIELDS}
            row.update(skill_md=markdown, skill_md_sha256=hashlib.sha256(markdown.encode()).hexdigest())
            if input_mode == 'style':
                # Legacy planners accept style on all three production routes.
                # Reference URLs in style are not authorized project source links.
                addition = ('\n\n以下 WikiSkill 供参考表达方法。按本次目标选用技法，策划结果仅引用项目指定的来源。\n'
                            + markdown)
                size = len(canonical_bytes(addition)) - 2
                if len(project['style']) + len(addition) <= 4000 and size <= remaining:
                    project['style'] += addition
                    rows.append(row)
                    remaining -= size
                continue
            size = len(canonical_bytes(row)) + int(bool(rows))
            if size <= remaining:
                rows.append(row)
                remaining -= size
    if rows and input_mode == 'structured':
        document['narrative_wikiskills'] = rows
    return rows
