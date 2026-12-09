"""Bounded, immutable narrative WikiSkill excerpts supplied to production planners."""
import hashlib
import re

from .contracts import ServiceError


FIELDS = ('id', 'sha256', 'library', 'title', 'technique', 'applicability', 'goal')
TECHNIQUE_GUIDANCE = (
    'When narrative_wikiskills is present, use the published techniques whose goal and '
    'applicability fit this brief. Use script techniques for information order and writing, '
    'and storyboard techniques for shot progression, cuts and narration cues. '
)
GUIDANCE = TECHNIQUE_GUIDANCE + 'Keep the requested facts. Use excerpts as reference material for your narration.'


def validate_narrative_skills(rows, domains):
    valid = isinstance(rows, list) and 0 < len(rows) <= 6
    seen = set()
    for row in rows if valid else ():
        if (type(row) is not dict or set(row) not in (set(FIELDS), set(FIELDS) | {'skill_md', 'skill_md_sha256'})
                or not all(type(row[k]) is str and row[k].strip() for k in FIELDS)
                or row['library'] not in domains or row['id'] in seen
                or not re.fullmatch(r'[0-9a-f]{64}', row['sha256'])
                or len(row['id']) > 100 or any(len(row[k]) > 4000 for k in FIELDS)):
            valid = False
            break
        if 'skill_md' in row:
            markdown = row['skill_md']
            if (not isinstance(markdown, str) or len(markdown) > 24000
                    or hashlib.sha256(markdown.encode()).hexdigest() != row['skill_md_sha256']):
                valid = False
                break
        seen.add(row['id'])
    if not valid:
        raise ServiceError('invalid_narrative_wikiskills', 422)
