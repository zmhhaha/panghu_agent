"""Worker and controller share the same bounded, immutable character edit contract."""
from copy import deepcopy
from difflib import SequenceMatcher
from hashlib import sha256
import re

from .contracts import ServiceError, digest, safe_relative_path

SCHEMA = 'canvas-character-revision.v1'


def require(value, code='canvas_revision_invalid'):
    if not value:
        raise ServiceError(code, 409)


def validate_control(control, base):
    required = {'schema', 'parent_version_id', 'parent_package_sha256', 'expected_files_sha256',
                'actor', 'motivation', 'scope', 'kind', 'source_ranges', 'parent_observations_sha256'}
    require(type(control) is dict and set(control) == required and control['schema'] == SCHEMA)
    require(type(base) is dict and base.get('engine') == 'canvas')
    require(type(base.get('files')) is dict and type(base.get('files_sha256')) is dict
            and set(base['files']) == set(base['files_sha256'])
            and all(type(source) is str and sha256(source.encode('utf8')).hexdigest() == base['files_sha256'][path]
                    for path, source in base['files'].items()), 'canvas_revision_parent_changed')
    require(type(control['parent_version_id']) is str and 1 <= len(control['parent_version_id']) <= 100)
    require(type(control['parent_package_sha256']) is str
            and re.fullmatch('[0-9a-f]{64}', control['parent_package_sha256']))
    require(type(control['parent_observations_sha256']) is str
            and re.fullmatch('[0-9a-f]{64}', control['parent_observations_sha256']))
    require(control['actor'] in ('author', 'director') and control['kind'] in ('redraw', 'format'))
    require(type(control['motivation']) is str and 1 <= len(control['motivation'].strip()) <= 4000)
    scope = control['scope']
    require(type(scope) is list and bool(scope) and all(type(s) is str for s in scope) and len(scope) == len(set(scope))
            and all(s in ('expression', 'body', 'contact', 'whole') for s in scope)
            and ('whole' not in scope or scope == ['whole']))
    expected, ranges = control['expected_files_sha256'], control['source_ranges']
    require(type(expected) is dict and bool(expected) and set(expected) <= set(base['files']))
    require(type(ranges) is dict and set(ranges) == set(expected))
    for path, checksum in expected.items():
        try:
            safe_relative_path(path)
        except (ValueError, TypeError):
            raise ServiceError('canvas_revision_path_invalid', 409) from None
        require(path == 'modules/' + base['namespace'] + '/art/character.mjs',
                'canvas_revision_scope_violation')
        source = base['files'][path]
        require(checksum == base['files_sha256'][path] == sha256(source.encode('utf8')).hexdigest(),
                'canvas_revision_parent_changed')
        spans = ranges[path]
        require(type(spans) is list and 1 <= len(spans) <= 64)
        previous = -1
        for span in spans:
            require(type(span) is dict and set(span) == {'start', 'end'}
                    and type(span['start']) is int and type(span['end']) is int
                    and 0 <= span['start'] < span['end'] <= len(source) and previous < span['start'])
            require(scope == ['whole'] or span != dict(start=0, end=len(source)),
                    'canvas_revision_scope_violation')
            previous = span['end']
    return deepcopy(control)


def _format_source(value):
    # Conservative proof: never strip JS whitespace, comments, strings or ASI newlines.
    return value.removeprefix('\ufeff').replace('\r\n', '\n')


def _replacement(old, new):
    start, limit = 0, min(len(old), len(new))
    while start < limit and old[start] == new[start]:
        start += 1
    before, after = len(old), len(new)
    while before > start and after > start and old[before-1] == new[after-1]:
        before -= 1
        after -= 1
    return start, before, start, after


def validate_change(control, base, child, *, final=True):
    """Validate a complete private merged module, not just the submitted patch."""
    validate_control(control, base)
    require(set(child) == set(base), 'canvas_revision_scope_violation')
    require({k: v for k, v in child.items() if k not in ('files', 'files_sha256')}
            == {k: v for k, v in base.items() if k not in ('files', 'files_sha256')},
            'canvas_revision_scope_violation')
    require(set(child['files']) == set(base['files']) == set(child['files_sha256']),
            'canvas_revision_scope_violation')
    changes, format_only = [], True
    for path, old in base['files'].items():
        new = child['files'][path]
        require(type(new) is str and child['files_sha256'][path] == sha256(new.encode('utf8')).hexdigest(),
                'canvas_revision_source_changed')
        if old == new:
            continue
        require(path in control['expected_files_sha256'], 'canvas_revision_scope_violation')
        spans = control['source_ranges'][path]
        a, b, c, d = _replacement(old, new)
        if len(spans) == 1:
            # A single selected region needs only immutable prefix/suffix checks.
            # This stays linear even for a large repetitive pixel drawing.
            start, end = spans[0]['start'], spans[0]['end']
            suffix = len(old)-end
            require(len(new) >= start+suffix and new.startswith(old[:start])
                    and (not suffix or new.endswith(old[end:])), 'canvas_revision_range_violation')
            x,y,u,v = _replacement(old[start:end], new[start:len(new)-suffix if suffix else len(new)])
            operations = [('replace', start+x, start+y, start+u, start+v)]
        else:
            # Compare only the changed envelope, with a strict work bound.
            require(max(b-a, d-c) <= 8192, 'canvas_revision_comparison_too_large')
            operations = [(tag, a+x, a+y, c+u, c+v) for tag,x,y,u,v in
                          SequenceMatcher(None, old[a:b], new[c:d], autojunk=False).get_opcodes()]
        hunks = []
        for tag, a, b, c, d in operations:
            if tag == 'equal':
                continue
            require(any(s['start'] <= a and b <= s['end'] for s in control['source_ranges'][path]),
                    'canvas_revision_range_violation')
            hunks.append(dict(before=dict(start=a, end=b), after=dict(start=c, end=d)))
        format_only &= _format_source(old) == _format_source(new)
        changes.append(dict(path=path, before_sha256=base['files_sha256'][path],
                            after_sha256=child['files_sha256'][path], hunks=hunks))
    require(not final or bool(changes), 'canvas_revision_no_change')
    actual_kind = ('format' if format_only else 'redraw') if changes else 'unchanged'
    require(not final or control['kind'] == actual_kind, 'canvas_revision_kind_mismatch')
    return dict(schema='canvas-character-revision-diff.v1', control_sha256=digest(control),
                parent_version_id=control['parent_version_id'], actor=control['actor'],
                motivation=control['motivation'], scope=control['scope'], kind=actual_kind,
                changes=changes, redraw_count=int(actual_kind == 'redraw'),
                format_repair_count=int(actual_kind == 'format'))


def merge_sources(control, base, files):
    """Private copy only. Validate source boundaries before a preview can execute."""
    require(type(files) is dict and set(files) <= set(base['files']), 'canvas_revision_scope_violation')
    child = deepcopy(base)
    child['files'].update(files)
    require(all(type(source) is str for source in child['files'].values()))
    child['files_sha256'] = {path: sha256(source.encode('utf8')).hexdigest()
                             for path, source in child['files'].items()}
    validate_change(control, base, child, final=False)
    return child['files']
