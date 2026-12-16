"""Index a frozen drawing library under Canvas during explicit publication."""
from copy import deepcopy
import hashlib

from agent_service.animation_skills_contract import build_skill_package, MAX_FILE_BYTES
from agent_service.animation_wikiskill_contract import ADMITTED_VIDEO_METHOD_KIND, require
from agent_service.contracts import digest

from .wikiskill_video_catalog import _text


INK_SKILL = 'canvas-ink-landscape'
CANVAS_SKILL = 'canvas-drawing-libraries'
_METHODS = {'picture_rendering_method', ADMITTED_VIDEO_METHOD_KIND, 'effect_rendering_method'}
_GUIDE = ('\n\n## Canvas 2D 可选绘图库\n\n'
    '水墨、皴法、笔触、积墨和湿边可查子条目 `canvas-ink-landscape`。'
    '先核对当前任务的绘图库版本与入口。未提供该库时继续用原生 Canvas。\n')


def _lessons(snapshot, entries, library):
    exports = set(library['api_functions'])
    for entry in entries:
        if entry['kind'] not in _METHODS:
            continue
        method = snapshot.read_record(entry['record_id'])['content']
        implementation = method.get('implementation', {})
        proof = implementation.get('drawing_library_execution')
        if not proof or implementation.get('primary_engine') != 'canvas':
            continue
        if (proof['descriptor_sha256'] != library['descriptor_sha256']
                or method['runtime_requirements'].get('drawing_libraries')
                != library['runtime_requirements']['drawing_libraries']):
            continue
        called = sorted(set(proof['functions']) & exports)
        if not called:
            continue
        goal = _text(method['visual_goal'].get('goal'), 130)
        technique = _text(method['mechanism'].get('declaration'), 300) or '未提供'
        scope = method['evidence']['scope']
        yield entry['record_id'], (f"- `{entry['record_id']}` · {scope} · {goal}\n"
            f"  调用 {', '.join(called)}。作品方法说明 {technique}\n"
            f"  回执摘要 `{proof['observation_sha256']}`\n\n")


def _append_lessons(files, sources, lessons):
    header = ('# 同版本作品与调用记录\n\n实际调用只能证明函数执行过。'
        '方法来自作者声明，需另行核验可见效果、连续运动与艺术质量。\n\n')
    page, size = 0, MAX_FILE_BYTES
    for identity, text in lessons:
        length = len(text.encode('utf-8'))
        if size + length > MAX_FILE_BYTES:
            page += 1
            path = f'references/canvas-works-{page:02d}.md'
            files[path] = header
            size = len(header.encode('utf-8'))
            files['SKILL.md'] += f'\n[同版本作品与调用记录 {page}]({path})\n'
        files[path] += text
        size += length
        sources.append(identity)


def _files(snapshot, entries, library):
    files, sources = {}, []
    documents = {row['path']: row['sha256'] for row in library['documentation']}
    for entry in entries:
        if entry['kind'] != 'drawing_library_documentation':
            continue
        document = snapshot.read_record(entry['record_id'])['content']
        if (document['library_descriptor_sha256'] != library['descriptor_sha256']
                or document['documentation_role'] != 'portable_skill'):
            continue
        path = document['path']
        require(path not in files and documents.get(path) == document['text_sha256']
            == hashlib.sha256(document['text'].encode('utf-8')).hexdigest(),
            'animation_wikiskill_canvas_document_mismatch')
        files[path] = document['text']
        sources.append(entry['record_id'])
    require(set(files) == {path for path in documents if not path.startswith('docs/')} and 'SKILL.md' in files,
            'animation_wikiskill_canvas_document_missing')
    # The portable text also covers the upstream research API and has an
    # outdated overlay note. Correct the release copy only, keeping the exact
    # original documents in the source archive for attribution.
    files['SKILL.md'] = files['SKILL.md'].replace('name: ink-landscape', 'name: ' + INK_SKILL, 1).replace(
        '需要更细的技法资料时，可使用固定运行时中的 `getTechnique(id)`、`getTechniqueReading(id)`、'
        '`getTechniqueStudies(id)` 查询适用范围。', '当前模块只提供绘图接口。技法资料见本条目的相关章节。')
    runtime = 'references/runtime-and-validation.md'
    if runtime in files:
        files[runtime] = files[runtime].replace('此入口没有 `clear:false` 叠画参数，也不接受普通 `paperTexture` 选项。',
            '本版可用 `clear:false` 透明叠画，支持 `profile:"refined"`。分层组合见[当前 API](canvas-api.md)。')
    files['SKILL.md'] += '\n\n## Canvas 2D\n\n[当前版本 API 与动画接口](references/canvas-api.md)\n'
    descriptor = library['descriptor']
    files['references/canvas-api.md'] = (
        f"# ink-landscape · {descriptor['source_revision']}\n\n"
        f"模块 SHA-256 `{descriptor['assets']['ink-landscape.mjs']}`\n\n"
        + library['runtime_api'] + '\n\n导出函数\n\n' + ', '.join(library['api_functions']) + '\n')
    _append_lessons(files, sources, _lessons(snapshot, entries, library))
    return files, sources


def attach_canvas_library(result, snapshot):
    """Use archive bytes only, also when finishing a job after an image upgrade."""
    entries = list(snapshot.manifest_entries())
    for entry in entries:
        if entry['kind'] == 'drawing_library':
            library = snapshot.read_record(entry['record_id'])['content']
            if library.get('skill_id') == INK_SKILL:
                break
    else:
        return result
    require(library['library_id'] == 'ink-landscape' and library['descriptor_sha256'] == digest(library['descriptor'])
            and library['runtime_requirements'] == dict(engines=['canvas'],
                drawing_libraries={'ink-landscape': library['descriptor']}),
            'animation_wikiskill_canvas_dependency_mismatch')
    files, sources = _files(snapshot, entries, library)
    sources.append(entry['record_id'])
    value = deepcopy(result)
    root, = (row['skill_id'] for row in value['index'] if row['parent_skill_id'] is None)
    parent = next((item for item in value['packages']
        if (item['skill_id'] in ('canvas', CANVAS_SKILL) or item['name'] == 'canvas')
        and item['runtime_requirements'] == {'engines': ['canvas']}), None)
    if parent is None:
        parent = dict(skill_id=CANVAS_SKILL, kind='expression', runtime_requirements=dict(engines=['canvas']),
            files={'SKILL.md': f'---\nname: {CANVAS_SKILL}\ndescription: Canvas 2D 绘图与可选绘图库\n---\n# Canvas'})
        value['packages'].append(parent)
        value['index'].append(dict(skill_id=CANVAS_SKILL, parent_skill_id=root, source_record_ids=[entry['record_id']]))
    overview = dict(parent['files'])
    overview['SKILL.md'] = overview['SKILL.md'].replace(_GUIDE, '') + _GUIDE
    parent.update(build_skill_package(skill_id=parent['skill_id'], version=1, kind=parent['kind'],
        files=overview, runtime_requirements=parent['runtime_requirements']))
    value['packages'] = [item for item in value['packages'] if item['skill_id'] != INK_SKILL]
    value['index'] = [row for row in value['index'] if row['skill_id'] != INK_SKILL]
    value['packages'].append(build_skill_package(skill_id=INK_SKILL, version=1, kind='expression',
        files=files, runtime_requirements=library['runtime_requirements']))
    value['index'].append(dict(skill_id=INK_SKILL, parent_skill_id=parent['skill_id'],
        source_record_ids=sorted(sources)))
    used = set(sources)
    value['exclusions'] = [row for row in value['exclusions'] if row['record_id'] not in used]
    return value
