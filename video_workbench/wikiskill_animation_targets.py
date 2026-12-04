"""Freeze expression objectives alongside their published animation evidence."""
from collections import defaultdict
import json
import re

from agent_service.animation_skills_contract import ENGINES, _tokens, build_skill_package
from agent_service.animation_wikiskill_contract import require, validate_release
from agent_service.contracts import ServiceError, canonical_bytes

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
_CASE_REVIEW = re.compile(r'^- Review SHA-256 `[a-f0-9]{64}`$', re.MULTILINE)
_CASE_OUTPUT_SAMPLE = re.compile(r'^- Output sample(?: · [^\n]+)? · SHA-256 `[a-f0-9]{64}`$', re.MULTILINE)
OBJECTIVE_INDEX = 'references/animation-objectives.json'
GROUP_GUIDE = 'references/animation-group-guide.md'
_INDEX_SCHEMA = 'video.animation-wikiskill-objectives.v1'
_SCOPE_INDEX_SCHEMA = 'video.animation-wikiskill-objectives.v2'
_PRODUCTION_SCOPE = {
    'case': dict(applicability='具体适用条件待补。按已记录的视觉目标和实现引擎评估后试用。',
                 limitations='验证仅覆盖已评审的输出抽帧。连续运动、声音、跨引擎和异题材迁移需另验。',
                 evidence_kind='sampled_frames_only', verified_scope='sampled_output'),
    'technique': dict(applicability='按技法正文的条件和当前镜头的对象、尺度、节奏及引擎选择。',
                      limitations='本索引记录已发布技法及其来源。具体失效条件和制作验证见正文或关联案例。',
                      evidence_kind='published_skill', verified_scope='not_documented'),
}
_UNVERIFIED_CASE_SCOPE = dict(applicability='具体适用条件待补。先查原始案例及其评审凭证。',
                              limitations='当前条目缺少可核对的评审或输出抽帧凭证。',
                              evidence_kind='undocumented', verified_scope='not_documented')
_ROOT_LINK = '\n\n## 按表达目标选用动画技法\n\n[动画组入口与目标索引](references/animation-group-guide.md)\n'
_REVIEWED_RELATIONS = {
    '3502b61fbfb641ae905608eea3c4f870': ('common-origin-branching', 'staggered-arrival'),
}


def _root_package(value):
    root, = (row['skill_id'] for row in value['index'] if row['parent_skill_id'] is None)
    return next(package for package in value['packages'] if package['skill_id'] == root)


def _source_rows(release):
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
                body = text[heading.end():stop]
                fields = {field: '' for field in _CASE_FIELDS.values()}
                for line in body.splitlines():
                    key, marker, value = line.removeprefix('- ').partition(' · ')
                    if marker and key in _CASE_FIELDS:
                        fields[_CASE_FIELDS[key]] = value
                engine = case['engine'] if case['engine'] in ENGINES else None
                yield dict(identity, id=case['id'], kind='case', title=case['title'], path=path,
                           engine=engine, engines=[engine] if engine else [], applicability='',
                           sampled_output_evidence=bool(_CASE_REVIEW.search(body) and _CASE_OUTPUT_SAMPLE.search(body)),
                           **fields)


def _location(row):
    return row['skill_id'], row['path'], row['id']


def _relations(row):
    words = ' '.join(row[key] for key in ('title', 'goal', 'technique'))
    return list(dict.fromkeys((*target_ids('animation', words), *_REVIEWED_RELATIONS.get(row['id'], ()))))


def _scoped_rows(sources, scope_templates):
    for source in sources:
        row = dict(source)
        sampled_output = row.pop('sampled_output_evidence', False)
        template = (_UNVERIFIED_CASE_SCOPE if row['kind'] == 'case' and not sampled_output
                    else scope_templates[row['kind']])
        scope = dict(template)
        if sampled_output:
            if row['goal']:
                scope['applicability'] += ' 目标为「' + row['goal'] + '」。'
            if row['engine']:
                scope['applicability'] += ' 已评审实现使用 ' + row['engine'] + '。'
            if row['limitation'] and row['limitation'] != 'See the original review scope.':
                scope['limitations'] += ' 评审原有限制可见案例附件。'
        yield dict(row, production_scope=scope)


def _group_guide(targets, entries, examples_by_target, *, include_production_scope=False):
    lines = [
        '# 动画组入口', '',
        '设计画面时先说清观众要理解的关系，或镜头要呈现的质感、空间和节奏。',
        '以目标检索已发布的技法和案例，再根据镜头尺度、节奏、可用引擎及证据范围选用。',
        '正式制作使用本版包和文件位置读取正文。交付前在短预览核验关键动作，回写到对应段落或镜头。',
        '', '## 表达目标索引', '',
        '[读取本版目标、别名和条目位置](animation-objectives.json)',
    ]
    for kind, heading in [('understanding', '理解目标'), ('expression', '表现目标')]:
        lines.extend(['', '### ' + heading, ''])
        for target in targets:
            if target['kind'] != kind:
                continue
            identity = target['id']
            examples = examples_by_target[identity]
            methods, cases = examples['technique'], examples['case']
            if methods or cases:
                lines.append(f'- {target["label"]} · `{identity}` · {len(methods)} 项技法 · {len(cases)} 个案例')
                for example in methods[:1] + cases[:1]:
                    location = f'`{example["skill_id"]}` · `{example["path"]}`'
                    if example['kind'] == 'case':
                        location += f' · 案例 `{example["id"]}`'
                    lines.append(f'  - {example["title"]} · {location}')
            else:
                lines.append(f'- {target["label"]} · `{identity}` · 待补案例或技法')
    lines.extend(['', '## 技法与案例', '',
        '方法见对应包的 SKILL.md。比较核心关系、适用条件、反例及实际使用的引擎。',
        '案例见索引标注的包、文件和案例 ID。先读取原始评审摘要、抽样时点与限制，再决定迁移。',
        f'本版有 {len(entries)} 个条目关联到目标。关联供检索和选用，验证依据以对应文件为准。',
        '', '## 采用与验证', '',
        '在制作记录中填写镜头位置、采用方式、实际改变的参数和可对照的结果。',
        '原样采用、参数改编和换用技法分别记录。换用后得到的证据归实际使用的技法。',
        '原片观察、原题复现抽帧、异题材迁移和正式制作对照各自注明范围。',
        '连续运动、声音或跨引擎表现需要对应证据，未验证的范围记为证据不足。',
    ])
    if include_production_scope:
        lines.extend(['', '## 选用边界', '',
            '先找当前镜头仍难讲清的关系，或需要改善的画面表现。既有做法已经满足目标时，可以略过候选。',
            '按案例原来的对象、尺度、节奏、引擎和可核对证据判断是否直接采用。条件不同而核心机制相通时，先改编再做短预览。',
            '每个案例的评审与输出抽帧凭证限定了已验证范围。技法正文可以辅助试用，正式验证记录须有对应案例证据。',
        ])
    return '\n'.join(lines) + '\n'


def freeze_animation_objectives(result, *, include_production_scope=False):
    """Add canonical target associations to the same release as their evidence."""
    entries = []
    examples_by_target = defaultdict(lambda: {'technique': [], 'case': []})
    targets = target_catalogue('animation')
    for row in _source_rows(result):
        relations = _relations(row)
        if not relations:
            continue
        for target in relations:
            examples_by_target[target][row['kind']].append(row)
        entries.append(dict(id=row['id'], skill_id=row['skill_id'], path=row['path'], kind=row['kind'],
                            target_ids=relations, evidence_scope='sampled_frames_only' if row['kind'] == 'case'
                            else 'published_skill_evidence_as_recorded'))
    entries.sort(key=_location)
    index = dict(schema=_INDEX_SCHEMA, targets=targets, entries=entries)
    if include_production_scope:
        index.update(schema=_SCOPE_INDEX_SCHEMA, production_scope=_PRODUCTION_SCOPE)
    root = _root_package(result)
    files = dict(root['files'])
    files[OBJECTIVE_INDEX] = canonical_bytes(index).decode('utf-8')
    files[GROUP_GUIDE] = _group_guide(targets, entries, examples_by_target,
                                     include_production_scope=include_production_scope)
    files['SKILL.md'] = files['SKILL.md'].replace(_ROOT_LINK, '') + _ROOT_LINK
    package = build_skill_package(skill_id=root['skill_id'], version=root['version'], kind=root['kind'],
                                  runtime_requirements=root['runtime_requirements'], files=files)
    updated = dict(result, packages=[package if item is root else item for item in result['packages']])
    _index_rows(updated, list(_source_rows(updated)))
    return updated


def _index_rows(release, sources):
    files = _root_package(release)['files']
    error = 'animation_wikiskill_objective_index_invalid'
    require((OBJECTIVE_INDEX in files) == (GROUP_GUIDE in files), error)
    if OBJECTIVE_INDEX not in files:
        return target_catalogue('animation'), [dict(row, target_ids=_relations(row))
            for row in _scoped_rows(sources, _PRODUCTION_SCOPE)]
    try:
        index = json.loads(files[OBJECTIVE_INDEX])
    except ValueError:
        raise ServiceError(error, 422) from None
    require(type(index) is dict and index.get('schema') in {_INDEX_SCHEMA, _SCOPE_INDEX_SCHEMA}
            and type(index.get('targets')) is list and type(index.get('entries')) is list, error)
    scope_templates = _PRODUCTION_SCOPE
    if index['schema'] == _SCOPE_INDEX_SCHEMA:
        scope_templates = index.get('production_scope')
        require(set(index) == {'schema', 'targets', 'entries', 'production_scope'}
                and scope_templates == _PRODUCTION_SCOPE
                and all(row['kind'] != 'case' or row['sampled_output_evidence'] for row in sources), error)
    targets = index['targets']
    require(all(type(row) is dict and set(row) == {'id', 'label', 'kind', 'aliases'}
                and type(row['id']) is str and type(row['label']) is str
                and row['kind'] in {'understanding', 'expression'} and type(row['aliases']) is list
                and all(type(alias) is str and alias for alias in row['aliases']) for row in targets), error)
    known = {row['id'] for row in targets}
    require(len(known) == len(targets), error)
    locations = {_location(row): row['kind'] for row in sources}
    relations = {}
    evidence = {}
    for row in index['entries']:
        require(type(row) is dict and set(row) == {'id', 'skill_id', 'path', 'kind', 'target_ids', 'evidence_scope'}
                and all(type(row[key]) is str for key in ('id', 'skill_id', 'path', 'kind'))
                and type(row['target_ids']) is list and bool(row['target_ids'])
                and all(type(target) is str and target in known for target in row['target_ids']), error)
        location = _location(row)
        scope = 'sampled_frames_only' if row['kind'] == 'case' else 'published_skill_evidence_as_recorded'
        require(locations.get(location) == row['kind'] and location not in relations
                and row['evidence_scope'] == scope and len(set(row['target_ids'])) == len(row['target_ids']), error)
        relations[location] = row['target_ids']
        evidence[location] = scope
    return targets, [dict(row, target_ids=relations.get(_location(row), []),
        evidence_scope=evidence.get(_location(row))) for row in _scoped_rows(sources, scope_templates)]


def _catalogue(release):
    if release is None:
        return target_catalogue('animation'), []
    return _index_rows(release, list(_source_rows(release)))


def _search(rows, query, targets, engines):
    terms = _tokens(query)
    ranked = []
    for row in rows:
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
    targets, entries = _catalogue(validate_release(release) if release is not None else None)
    if ((target and target not in {row['id'] for row in targets}) or (engine and engine not in ENGINES)
            or len(q) > 256 or any(not char.isprintable() for char in q)):
        raise ServiceError('animation_wikiskill_target_query_invalid', 422)
    query_targets = set(target_ids('animation', q, catalogue=targets))
    rows = _search(entries, q, query_targets, {engine} if engine else set())
    if target:
        rows = [row for row in rows if target in row['target_ids']]
    return dict(targets=targets, matches=rows)


def append_planning_target_hints(document, release, user_instruction):
    """Put exact reads on new plans before computing their immutable input hashes."""
    project = document['project']
    query = ' '.join((document['brief']['goal'], user_instruction, project['title']))[:1200]
    targets, entries = _catalogue(release)
    hits = _search(entries, query, set(target_ids('animation', query, catalogue=targets)), set(document['allowed_engines']))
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
