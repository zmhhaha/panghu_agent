"""Split one shot into role tasks, or keep a simple shot on one agent."""
from copy import deepcopy
import re

from agent_service.contracts import digest
from .production_layers import _anchors, _coordinate_system
from .production_tasks import (_TASK_ID, _art_lock, _budget, _camera, _checksum,
    _occlusion, _palette, _text, _writable_files, require, validate_request)


SPLIT_SCHEMA = 'video.production-task-split.v1'
CONTRIBUTOR_ROLES = frozenset({'performance', 'scene_props', 'effects', 'text'})
FINAL_FILES = ('module.html', 'module.js', 'module.css')
_PREFIX = re.compile(r'[A-Za-z][A-Za-z0-9_.:-]{0,63}\Z')
_SUBJECT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,31}\Z')


def _task_id(prefix, suffix):
    value = f'{prefix}.{suffix}'
    require(type(value) is str and _TASK_ID.fullmatch(value),
        'production_task_split_task_id_invalid')
    return value


def _roles(value):
    require(type(value) is dict and set(value) <= CONTRIBUTOR_ROLES)
    result = {}
    for role, requirement in value.items():
        if role == 'performance':
            require(type(requirement) is dict
                and {'subjects'} <= set(requirement) <= {'description', 'subjects'})
            description = requirement.get('description')
            if description is not None:
                _text(description, 4000)
            subjects = requirement['subjects']
            require(type(subjects) is list and 1 <= len(subjects) <= 16)
            seen, normalized = set(), []
            for subject in subjects:
                require(type(subject) is dict
                    and set(subject) == {'id', 'description'})
                require(type(subject['id']) is str
                    and _SUBJECT_ID.fullmatch(subject['id']))
                require(subject['id'] not in seen,
                    'production_task_split_subject_duplicate')
                seen.add(subject['id'])
                _text(subject['description'], 4000)
                normalized.append(deepcopy(subject))
            result[role] = dict(description=description, subjects=normalized)
        else:
            require(type(requirement) is dict
                and set(requirement) == {'description'})
            _text(requirement['description'], 4000)
            result[role] = deepcopy(requirement)
    return result


def validate_split_request(value):
    require(type(value) is dict and set(value) == {
        'task_prefix', 'workspace_prefix', 'run_id', 'scene_id', 'shot_id',
        'complexity', 'roles', 'input_sha256', 'timeline_sha256', 'art_lock',
        'coordinate_system', 'camera', 'anchors', 'palette', 'occlusion_rules',
        'budget'})
    require(type(value['task_prefix']) is str
        and _PREFIX.fullmatch(value['task_prefix']),
        'production_task_split_prefix_invalid')
    _text(value['run_id'])
    _text(value['scene_id'])
    _text(value['shot_id'])
    require(value['complexity'] in {'simple', 'complex', 'auto'},
        'production_task_split_complexity_invalid')
    _checksum(value['input_sha256'])
    _checksum(value['timeline_sha256'])
    return dict(task_prefix=value['task_prefix'],
        workspace_prefix=_writable_files([value['workspace_prefix']])[0],
        run_id=value['run_id'], scene_id=value['scene_id'], shot_id=value['shot_id'],
        complexity=value['complexity'], roles=_roles(value['roles']),
        input_sha256=value['input_sha256'], timeline_sha256=value['timeline_sha256'],
        art_lock=_art_lock(value['art_lock']),
        coordinate_system=_coordinate_system(value['coordinate_system']),
        camera=_camera(value['camera']), anchors=_anchors(value['anchors']),
        palette=_palette(value['palette']),
        occlusion_rules=_occlusion(value['occlusion_rules']),
        budget=_budget(value['budget']))


def _contributor(task_id, role, files, requirement, checked):
    input_sha = digest(dict(shot_input_sha256=checked['input_sha256'], role=role,
        requirement=requirement, timeline_sha256=checked['timeline_sha256']))
    output_sha = digest(dict(role=role, requirement=requirement,
        writable_files=files))
    return dict(task_id=task_id, role=role, files=files,
        requirement=requirement, input_sha256=input_sha, output_sha256=output_sha)


def build_split_plan(request):
    checked = validate_split_request(request)
    roles = checked['roles']
    prefix, workspace = checked['task_prefix'], checked['workspace_prefix']
    performance = roles.get('performance')
    units = (len(performance['subjects']) if performance else 0) + sum(
        1 for role in ('scene_props', 'effects', 'text') if role in roles)
    if checked['complexity'] == 'auto':
        complexity = 'complex' if units >= 3 else 'simple'
        source = 'auto'
    else:
        complexity = checked['complexity']
        source = 'declared'
    base = {key: deepcopy(checked[key]) for key in (
        'run_id', 'scene_id', 'shot_id', 'timeline_sha256', 'art_lock',
        'coordinate_system', 'camera', 'anchors', 'palette', 'occlusion_rules',
        'budget')}
    contributors = []
    if performance:
        for subject in performance['subjects']:
            requirement = dict(description=performance.get('description'),
                subject=deepcopy(subject))
            files = [f'{workspace}/performance/{subject["id"]}.js']
            contributors.append(_contributor(
                _task_id(prefix, f'performance.{subject["id"]}'), 'performance',
                files, requirement, checked))
    for role, suffix, filename in (
            ('scene_props', 'scene_props', 'scene-props.js'),
            ('effects', 'effects', 'effects.js'),
            ('text', 'text', 'text.js')):
        if role in roles:
            files = [f'{workspace}/{filename}']
            contributors.append(_contributor(_task_id(prefix, suffix), role,
                files, deepcopy(roles[role]), checked))
    final_files = [f'{workspace}/{name}' for name in FINAL_FILES]
    if complexity == 'simple':
        files = []
        for row in contributors:
            files.extend(row['files'])
        files.extend(final_files)
        files = list(dict.fromkeys(files))
        task_id = _task_id(prefix, 'composition')
        input_sha = digest(dict(shot_input_sha256=checked['input_sha256'],
            roles=roles, timeline_sha256=checked['timeline_sha256']))
        output_sha = digest(dict(role='composition', roles=roles,
            writable_files=files))
        task = validate_request(dict(base, task_id=task_id, role='composition',
            input_sha256=input_sha, output_sha256=output_sha,
            writable_files=files, dependencies=[]))
        return _plan(checked, complexity, source, units, roles, [task], [], task_id)
    tasks = []
    for row in contributors:
        tasks.append(validate_request(dict(base, task_id=row['task_id'],
            role=row['role'], input_sha256=row['input_sha256'],
            output_sha256=row['output_sha256'], writable_files=row['files'],
            dependencies=[])))
    references = [dict(task_id=row['task_id'], output_sha256=row['output_sha256'])
        for row in contributors]
    composition_id = _task_id(prefix, 'composition')
    input_sha = digest(dict(shot_input_sha256=checked['input_sha256'], roles=roles,
        contributors=references, timeline_sha256=checked['timeline_sha256']))
    output_sha = digest(dict(role='composition', contributors=references,
        writable_files=final_files))
    tasks.append(validate_request(dict(base, task_id=composition_id,
        role='composition', input_sha256=input_sha, output_sha256=output_sha,
        writable_files=final_files,
        dependencies=[row['task_id'] for row in contributors])))
    return _plan(checked, complexity, source, units, roles, tasks,
        [row['task_id'] for row in contributors], composition_id)


def _plan(checked, complexity, source, units, roles, tasks, contributor_ids,
          composition_id):
    task_ids = [row['task_id'] for row in tasks]
    require(len(set(task_ids)) == len(task_ids),
        'production_task_split_task_id_duplicate')
    plan = dict(schema=SPLIT_SCHEMA, run_id=checked['run_id'],
        scene_id=checked['scene_id'], shot_id=checked['shot_id'],
        task_prefix=checked['task_prefix'], workspace_prefix=checked['workspace_prefix'],
        complexity=complexity, complexity_source=source, role_units=units,
        single_agent=complexity == 'simple', roles=deepcopy(roles),
        task_ids=task_ids, contributor_task_ids=contributor_ids,
        composition_task_id=composition_id, task_requests=tasks)
    plan['sha256'] = digest(plan)
    return plan
