"""Publish a discoverable case catalogue from the exact admitted archive records."""
from copy import deepcopy
import re

from agent_service.animation_skills_contract import build_skill_package
from agent_service.animation_wikiskill_contract import (
    ADMITTED_VIDEO_METHOD_KIND, ADMITTED_VIDEO_WORK_KIND, require,
)


SKILL_PREFIX = 'video-learning-cases'
ROOT_GUIDE = (
    '\n\n## Reviewed video-learning cases\n\n'
    'The catalogue also lists `video-learning-cases-*` Skills. Read a case index to find a similar '
    'visual goal or method, then open its linked attachment for the evidence and limits.\n'
)
_CASES_PER_SKILL = 200
_CASES_PER_FILE = 20
_REMOTE = re.compile(r'(?:(?:https?|ftp|file)://|www\.|space\.bilibili\.com)\S+', re.I)
_TOPICS = {
    'astronomy': '天体 太阳 日面 地球 行星 星球 黑洞 吸积盘 光学 光谱 折射 球面 sun solar earth planet globe sphere black-hole optics',
    'space-camera': '空间 镜头 视差 透视 遮挡 远近 深度 景深 推进 运镜 camera parallax depth occlusion perspective',
    'surface-light': '材质 纹理 光影 反光 辉光 照明 体积 光斑 轮廓 glow material texture lighting reflection volume',
    'ink-water': '水墨 山水 皴法 笔触 留白 云海 水面 涟漪 ink brush water wash ripples mist',
    'motion-effects': '传播 粒子 裂纹 破碎 熔融 流束 碰撞 波前 循环 particle propagation fracture flow wave',
    'diagrams-data': '标注 标签 图解 数值 数据 图例 时间轴 坐标 对照 对比 diagram label chart data timeline comparison',
    'general': '构图 节奏 转场 动画 演示 composition animation transition staging',
}


def _text(value, limit):
    if not isinstance(value, str):
        return ''
    value = _REMOTE.sub('', value)
    value = ''.join(' ' if char in '`[]<>' or not char.isprintable() else char for char in value)
    return ' '.join(value.split())[:limit].strip()


def _cases(snapshot):
    work, methods = {}, {}
    for entry in snapshot.manifest_entries():
        kind = entry['kind']
        if kind == ADMITTED_VIDEO_WORK_KIND:
            work[entry['record_id'].removeprefix('video-work:')] = entry['record_id']
        elif kind == ADMITTED_VIDEO_METHOD_KIND:
            methods[entry['record_id'].removeprefix('video-rendering-method:')] = entry['record_id']
    require(methods.keys() <= work.keys(), 'animation_wikiskill_video_case_binding_invalid')
    for case_id, identity in work.items():
        row = snapshot.read_record(identity)
        content = row['content']
        admission = content['wikiskill_admission']
        method = snapshot.read_record(methods[case_id]) if case_id in methods else None
        description = method['content'] if method else {}
        require(content['id'] == case_id and (not method or description['wikiskill_admission'] == admission),
            'animation_wikiskill_video_case_binding_invalid')
        eligible_sources = [row, method] if method else [row]
        goal = _text(description.get('visual_goal', {}).get('goal') or content.get('case_goal'), 220)
        title = _text(content.get('case_title'), 92) or goal[:92] or case_id
        technique = _text(description.get('mechanism', {}).get('declaration'), 200)
        review = content['review']
        yield dict(id=case_id, title=title, goal=goal, technique=technique,
            engine=_text(content.get('source', {}).get('engine'), 16), score=admission['score'],
            observation=_text(review.get('summary'), 210),
            limitation=_text(' '.join(review.get('issues', [])[:1]), 150),
            review_sha256=admission['review_result_sha256'],
            comparison=admission.get('comparison_anchor', {
                'output': {'sha256': admission['reviewed_output_frame_sha256s'][0]},
            }),
            sources={record['record_id']: record['sha256'] for record in eligible_sources})


def _frame_text(label, frame):
    clock = ' · '.join(f'{title} {frame[key]:.4f} s' for key, title in
        (('clip_time', 'clip'), ('actual_pts', 'source PTS')) if key in frame)
    return '- ' + label + ((' · ' + clock) if clock else '') + ' · SHA-256 `' + frame['sha256'] + '`'


def _details(cases):
    lines = ['# Reviewed video-learning cases', '',
        'Scores and observations come from the original sampled-frame review. Engine and technique '
        'describe the learning work. Transfer, continuous motion and audio require their own evidence.']
    for case in cases:
        lines.extend(['', '## ' + case['title'], '',
            '- Case `' + case['id'] + '` · ' + (case['engine'] or 'engine unrecorded') + ' · '
                + str(case['score']) + '/100',
            '- Goal · ' + (case['goal'] or 'No short goal available.'),
            '- Technique · ' + (case['technique'] or 'No short technique declaration available.'),
            '- Sampled review · ' + (case['observation'] or 'No short review summary available.'),
            '- Observed limitation · ' + (case['limitation'] or 'See the original review scope.'),
            '- Review SHA-256 `' + case['review_sha256'] + '`',
            _frame_text('Output sample', case['comparison']['output'])])
        if 'nearest_reference' in case['comparison']:
            lines.append(_frame_text('Nearest reference sample', case['comparison']['nearest_reference']))
        lines.extend('- Source `' + key + '` SHA-256 `' + checksum + '`'
            for key, checksum in case['sources'].items())
    return '\n'.join(lines) + '\n'


def _topic(case):
    subject = (case['title'].rsplit('｜', 1)[-1] + ' ' + case['goal']).casefold()
    technique = case['technique'].casefold()
    def matches(label):
        terms = _TOPICS[label].split()
        return 3 * sum(term in subject for term in terms) + sum(term in technique for term in terms)
    choice = max(_TOPICS, key=matches)
    return choice if matches(choice) else 'general'


def _package(topic, group, cases, parent):
    skill_id = f'{SKILL_PREFIX}-{topic}-{group:02d}'
    root = ['---', f'name: {skill_id}',
        'description: Reviewed video-learning cases with original visual goals and sampled-frame findings. '
        + _TOPICS[topic],
        '---', '', '# Reviewed video-learning cases', '',
        'Search these case titles and visual terms, then open the linked evidence page before adapting a case.', '']
    files = {}
    for start in range(0, len(cases), _CASES_PER_FILE):
        page = cases[start:start + _CASES_PER_FILE]
        path = f'references/cases-{start // _CASES_PER_FILE + 1:02d}.md'
        files[path] = _details(page)
        for case in page:
            title = case['title']
            terms = (case['technique'] or case['goal'])[:100]
            root.append(f'- [{title}]({path}) · {case["engine"]} · {terms}')
    files['SKILL.md'] = '\n'.join(root) + '\n'
    package = build_skill_package(skill_id=skill_id, version=1, kind='expression', files=files,
        runtime_requirements={'engines': ['html-svg', 'canvas', 'three']})
    return package, dict(skill_id=skill_id, parent_skill_id=parent,
        source_record_ids=sorted(key for case in cases for key in case['sources']))


def attach_cases(result, snapshot):
    topics = {topic: [] for topic in _TOPICS}
    for case in _cases(snapshot):
        topics[_topic(case)].append(case)
    if not any(topics.values()):
        return result
    value = deepcopy(result)
    reserved_ids = {package['skill_id'] for package in value['packages']
        if package['skill_id'].startswith(SKILL_PREFIX + '-')}
    value['packages'] = [p for p in value['packages'] if p['skill_id'] not in reserved_ids]
    value['index'] = [row for row in value['index'] if row['skill_id'] not in reserved_ids]
    root, = (row['skill_id'] for row in value['index'] if row['parent_skill_id'] is None)
    require(all(row['parent_skill_id'] not in reserved_ids for row in value['index']),
        'animation_wikiskill_video_case_reserved_skill')
    for position, package in enumerate(value['packages']):
        if package['skill_id'] == root:
            files = dict(package['files'])
            files['SKILL.md'] = files['SKILL.md'].removesuffix(ROOT_GUIDE) + ROOT_GUIDE
            value['packages'][position] = build_skill_package(skill_id=root, version=package['version'],
                kind=package['kind'], files=files, runtime_requirements=package['runtime_requirements'])
            break
    admitted_ids = {key for cases in topics.values() for case in cases for key in case['sources']}
    value['exclusions'] = [row for row in value['exclusions'] if row['record_id'] not in admitted_ids]
    for topic, cases in topics.items():
        cases.sort(key=lambda case: (case['title'].casefold(), case['id']))
        for start in range(0, len(cases), _CASES_PER_SKILL):
            package, index = _package(topic, start // _CASES_PER_SKILL + 1,
                cases[start:start + _CASES_PER_SKILL], root)
            value['packages'].append(package)
            value['index'].append(index)
    return value
