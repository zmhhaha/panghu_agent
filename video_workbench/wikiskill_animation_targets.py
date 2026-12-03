"""Read-only target discovery over the exact case files of a published release."""
import re

from agent_service.animation_skills_contract import ENGINES, _tokens
from agent_service.animation_wikiskill_contract import validate_release
from agent_service.contracts import ServiceError

from .wikiskill_targets import target_catalogue, target_ids
from .wikiskill_video_catalog import SKILL_PREFIX


_CASE_PATH = re.compile(r'references/cases-[0-9]+\.md')
_CASE_ROW = re.compile(r'^## (?P<title>[^\n]+)\n\n- Case `(?P<id>[A-Za-z0-9_.:-]{1,160})`'
                       r' · (?P<engine>[^\n]+) · (?P<score>[0-9.]+)/100$', re.MULTILINE)
_CASE_FIELDS = {
    'Goal': 'goal',
    'Technique': 'technique',
    'Sampled review': 'evidence_summary',
    'Observed limitation': 'limitation',
}


def _matches(release):
    source_index = {row['skill_id']: set(row['source_record_ids']) for row in release['index']}
    for package in release['packages']:
        skill_id = package['skill_id']
        identity = dict(skill_id=skill_id, version=package['version'], package_sha256=package['sha256'],
                        engines=package['runtime_requirements']['engines'])
        if not skill_id.startswith(SKILL_PREFIX + '-'):
            goal = package['description']
            engines = identity['engines']
            yield dict(identity, id=skill_id, kind='technique', title=package['name'], goal=goal,
                       technique='', applicability='', limitation='', evidence_summary='',
                       target_ids=list(target_ids('animation', goal + ' ' + package['name'])),
                       path='SKILL.md', engine=engines[0] if len(engines) == 1 else None)
            continue
        for path, text in sorted(package['files'].items()):
            if not _CASE_PATH.fullmatch(path):
                continue
            headings = list(_CASE_ROW.finditer(text))
            for index, heading in enumerate(headings):
                case = heading.groupdict()
                if 'video-work:' + case['id'] not in source_index[skill_id]:
                    continue
                stop = headings[index + 1].start() if index + 1 < len(headings) else len(text)
                fields = {field: '' for field in _CASE_FIELDS.values()}
                for line in text[heading.end():stop].splitlines():
                    key, marker, value = line.removeprefix('- ').partition(' · ')
                    if marker and key in _CASE_FIELDS:
                        fields[_CASE_FIELDS[key]] = value
                engine = case['engine'] if case['engine'] in ENGINES else None
                targets = target_ids('animation', ' '.join((case['title'], fields['goal'], fields['technique'])))
                yield dict(identity, id=case['id'], kind='case', title=case['title'], path=path,
                           engine=engine, engines=[engine] if engine else [], applicability='',
                           target_ids=list(targets), **fields)


def _search(release, query, targets, engines):
    if release is None:
        return []
    terms = _tokens(query)
    ranked = []
    for row in _matches(release):
        if engines and not set(row['engines']) & engines:
            continue
        found_targets = set(row['target_ids']) & targets
        terms_found = terms & _tokens(' '.join(row[key] for key in ('title', 'goal', 'technique', 'id')))
        if (terms or targets) and not (terms_found or found_targets):
            continue
        order = (len(found_targets), len(terms_found), row['kind'] == 'case')
        ranked.append((order, row))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in ranked]


def animation_target_index(release, *, q='', target='', engine=''):
    """Project the selected release for a developer's target and engine query."""
    targets = target_catalogue('animation')
    if ((target and target not in {row['id'] for row in targets}) or (engine and engine not in ENGINES)
            or len(q) > 256 or any(not char.isprintable() for char in q)):
        raise ServiceError('animation_wikiskill_target_query_invalid', 422)
    query_targets = set(target_ids('animation', q))
    rows = _search(validate_release(release) if release is not None else None,
        q, query_targets, {engine} if engine else set())
    if target:
        rows = [row for row in rows if target in row['target_ids']]
    return dict(targets=targets, matches=rows)


def append_planning_target_hints(document, release, user_instruction):
    """Put exact reads on new plans before computing their immutable input hashes."""
    project = document['project']
    query = ' '.join((document['brief']['goal'], user_instruction, project['title']))[:1200]
    hits = _search(release, query, set(target_ids('animation', query)), set(document['allowed_engines']))
    if not _tokens(query) or not hits:
        return False
    header = ('\n\nWikiSkill animation references matched to the brief. Open SKILL.md and any listed reference '
        'using skill_read with the exact package hash. Compare the case goal, technique and limits with this plan.')
    instruction = document['instruction']
    additions = []
    for row in hits[:3]:
        label = ('Case ' + row['id']) if row['kind'] == 'case' else 'Technique'
        hint = f"\n{label} {row['package_sha256']} {row['path']}"
        if len(instruction) + len(header) + sum(map(len, additions)) + len(hint) <= 2000:
            additions.append(hint)
    if additions:
        document['instruction'] = instruction + header + ''.join(additions)
    return bool(additions)
