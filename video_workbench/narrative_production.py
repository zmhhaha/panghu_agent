"""Freeze only owner-approved, goal-matched learning into a planning input."""
import hashlib
import json

from agent_service.contracts import canonical_bytes
from agent_service.narrative_skill_contract import FIELDS
from agent_service.profiles.video_explanation_contract import INPUT_MAX_BYTES


def skill_markdown(skill):
    """Produce the same human-readable file for download and for the planner."""
    name = f"{skill['library']}-{skill['id']}"
    description = json.dumps(skill['applicability'][:900], ensure_ascii=False)
    lines = ['---', f'name: {name}', f'description: {description}', '---', '',
             '# ' + skill['title'], '', '## 获批用途', '', skill['goal'], '',
             '## 应用方法', '', skill['technique'], '', '## 适用条件', '', skill['applicability'],
             '', '## 原片依据', '', skill['source_url'], '']
    for item in skill['evidence']:
        lines.append(f"- {item['start_seconds']:g}–{item['end_seconds']:g} 秒　{item['description'][:300]}")
    return '\n'.join(lines) + '\n'


def attach_narrative_skills(document, library, owner, domains):
    if library is None:
        return
    project = document.get('project', document)
    brief = document.get('brief', {})
    goal = '\n'.join(str(part) for part in (
        brief.get('goal'), document.get('instruction'), project.get('title'),
        project.get('style'), project.get('script')) if part)[:4000]
    if not goal.strip():
        return
    rows = []
    remaining = INPUT_MAX_BYTES - len(canonical_bytes(dict(document, narrative_wikiskills=[])))
    for domain in domains:
        for skill in library.search_skills(owner, domain, goal, limit=3):
            markdown = skill_markdown(skill)
            row = {key: skill[key] for key in FIELDS}
            row.update(skill_md=markdown, skill_md_sha256=hashlib.sha256(markdown.encode()).hexdigest())
            size = len(canonical_bytes(row)) + int(bool(rows))
            if size <= remaining:
                rows.append(row)
                remaining -= size
    if rows:
        document['narrative_wikiskills'] = rows
