"""Application-side dependency eligibility before freezing a Skill directory.

No worker/Pi protocol changes: excluded packages never enter the ordinary
immutable catalog/bundle. The versioned context is saved only in new ledger
intents, so an older pending intent or completed delivery retains its meaning.
"""
from copy import deepcopy
import re

from agent_service.animation_skills_contract import valid_resource_requirement
from agent_service.contracts import ServiceError, digest, safe_relative_path

SCHEMA = 'video.animation-skill-compatibility.v1'
PRODUCER_SCHEMA = 'video.animation-skill-compatibility.v2'
DRAWING_SCHEMA = 'video.animation-skill-compatibility.v3'
_SHA = re.compile(r'[0-9a-f]{64}\Z')


def _require(value):
    if not value:
        raise ServiceError('animation_skill_dependency_invalid', 422)


def _assets(value, *, normalize=True):
    _require(type(value) is dict and len(value) <= 128)
    normalized = {}
    for path, sha in value.items():
        try:
            safe_relative_path(path)
        except (ValueError, TypeError):
            raise ServiceError('animation_skill_dependency_invalid', 422) from None
        _require(type(sha) is str and _SHA.fullmatch(sha))
        name = path.removeprefix('assets/') if normalize else path
        _require(name not in normalized)
        normalized[name] = sha
    return normalized


def _known_libraries():
    from .animejs_library import descriptor
    return {'animejs': descriptor()}


def _admitted(assets, declarations=None):
    if declarations is not None:
        _require(type(declarations) is dict)
    return {name: spec for name, spec in _known_libraries().items()
        if (declarations is None or declarations.get(name) == spec)
        and all(assets.get(asset) == sha for asset, sha in spec['assets'].items())}


def _matches_producer(required, admitted):
    if not required:
        return True
    if not valid_resource_requirement(required) or required.keys() != admitted.keys():
        return False
    if 'manim' in required:
        return required == admitted
    need, available = required['python2d'], admitted['python2d']
    return (need['version'] == available['version']
            and all(available['libraries'].get(k) == v for k, v in need['libraries'].items()))


def _check_producer(value):
    _require(valid_resource_requirement(value))
    if 'manim' in value:
        from .manim_method_resources import PRODUCER_REQUIREMENT
    else:
        from .python2d_renderer import PRODUCER_REQUIREMENT
    _require(_matches_producer(value, PRODUCER_REQUIREMENT))


def freeze_compatibility(task, *, resource_authoring=None, drawing_libraries=None):
    _require(type(task) is dict)
    assets = _assets(task.get('assets', {}))
    # Frozen source-based production roles hard-code their earlier assets.
    # Even a misleading metadata field must not give them a new dependency.
    legacy = 'base_source' in task
    producer = {}
    if resource_authoring is not None:
        # This is a server-owned capability argument, never task metadata or
        # evidence inferred from PNGs left over from a previous experiment.
        _require(not legacy)
        _check_producer(resource_authoring)
        producer = deepcopy(resource_authoring)
    drawing = None
    if drawing_libraries is not None:
        # This argument comes from the validated formal release, never from
        # task metadata. A matching filename alone cannot grant a new runtime.
        from .formal_drawing_libraries import validate_libraries
        _require(not legacy)
        drawing = validate_libraries(drawing_libraries, assets)
    result = dict(schema=DRAWING_SCHEMA if drawing is not None else PRODUCER_SCHEMA if producer else SCHEMA,
        task_sha256=digest(task), assets=assets,
        source_contract='legacy-source' if legacy else 'asset-bound',
        authoring_libraries={} if legacy else _admitted(assets), resource_authoring=producer)
    if drawing is not None:
        result['drawing_libraries'] = drawing
    return result


def validate_compatibility(value, *, task_sha256=None):
    drawing = type(value) is dict and value.get('schema') == DRAWING_SCHEMA
    _require(type(value) is dict and set(value) == ({'schema', 'task_sha256', 'assets',
        'source_contract', 'authoring_libraries', 'resource_authoring'} | ({'drawing_libraries'} if drawing else set()))
        and type(value['schema']) is str
        and value['schema'] in {SCHEMA, PRODUCER_SCHEMA, DRAWING_SCHEMA}
        and type(value['task_sha256']) is str and _SHA.fullmatch(value['task_sha256'])
        and (task_sha256 is None or value['task_sha256'] == task_sha256)
        and type(value['source_contract']) is str and value['source_contract'] in {'legacy-source', 'asset-bound'}
        and type(value['authoring_libraries']) is dict and type(value['resource_authoring']) is dict)
    producer = value['resource_authoring']
    if value['schema'] == SCHEMA or drawing and not producer:
        _require(producer == {})
    else:
        # Validate the original frozen pins without comparing them to today's
        # producer version: an interrupted old operation retains its meaning.
        _require(value['source_contract'] == 'asset-bound' and valid_resource_requirement(producer))
    assets = _assets(value['assets'], normalize=False)
    _require(assets == value['assets'])
    if drawing:
        from .formal_drawing_libraries import validate_libraries
        _require(value['source_contract'] == 'asset-bound')
        validate_libraries(value['drawing_libraries'], assets, frozen=True)
    for name, spec in value['authoring_libraries'].items():
        # This is an authenticated, hash-frozen ledger context. Do not compare
        # it to today's pins: recovering an old intent uses its original pins.
        _require(type(name) is str and type(spec) is dict and spec.get('library_id') == name
            and spec.get('schema') == 'video.animation-authoring-library.v1'
            and type(spec.get('assets')) is dict and bool(spec['assets'])
            and all(assets.get(asset) == sha for asset, sha in _assets(spec['assets'], normalize=False).items()))
    _require(value['source_contract'] != 'legacy-source' or not value['authoring_libraries'])
    return deepcopy(value)


def requirements_compatible(requirements, context):
    context = validate_compatibility(context)
    _require(type(requirements) is dict)
    libraries = requirements.get('authoring_libraries', {})
    resources = requirements.get('resource_authoring', {})
    drawing = requirements.get('drawing_libraries', {})
    _require(type(libraries) is dict and type(resources) is dict and type(drawing) is dict)
    _require(all(type(name) is str and type(spec) is dict for name, spec in libraries.items())
        and all(type(name) is str and type(spec) is dict for name, spec in resources.items())
        and all(type(name) is str and type(spec) is dict for name, spec in drawing.items()))
    # Only an explicitly frozen producer context can satisfy these methods.
    # Ordinary consumers keep {}, even if their task contains generated PNGs.
    # Only v3 records have an explicitly admitted drawing-library slot. Earlier
    # frozen consumers remain unable to load it even if metadata names assets.
    return (all(context.get('drawing_libraries', {}).get(name) == spec for name, spec in drawing.items())
        and _matches_producer(resources, context['resource_authoring'])
        and all(context['authoring_libraries'].get(name) == spec for name, spec in libraries.items()))


def method_compatible(method, context):
    _require(type(method) is dict and type(method.get('runtime_requirements', {})) is dict)
    requirements = [method.get('runtime_requirements', {})]
    if 'skill_package' in method:
        _require(type(method['skill_package']) is dict
            and type(method['skill_package'].get('runtime_requirements')) is dict)
        requirements.append(method['skill_package']['runtime_requirements'])
    return all(requirements_compatible(row, context) for row in requirements)


def require_method_compatible(method, *, assets, authoring_libraries, resource_authoring=None):
    _require(type(authoring_libraries) is dict)
    # Only the private lab passes producer capability after its preflight.
    # Ordinary production freezes keep the empty producer context below.
    if resource_authoring is not None and resource_authoring != {}:
        _check_producer(resource_authoring)
    checked = deepcopy(method)
    _require(type(checked) is dict)
    requirements = [checked.get('runtime_requirements', {})]
    if 'skill_package' in checked:
        _require(type(checked['skill_package']) is dict)
        requirements.append(checked['skill_package'].get('runtime_requirements', {}))
    for requirements_item in requirements:
        _require(type(requirements_item) is dict)
        producer = requirements_item.get('resource_authoring', {})
        _require(type(producer) is dict)
        if producer:
            if not _matches_producer(producer, resource_authoring or {}):
                raise ServiceError('animation_method_dependency_not_admitted', 409)
            requirements_item.pop('resource_authoring')
    normalized = _assets(assets)
    context = dict(schema=SCHEMA, task_sha256='0' * 64, assets=normalized,
        source_contract='asset-bound', authoring_libraries=_admitted(normalized, authoring_libraries),
        resource_authoring={})
    if not method_compatible(checked, context):
        raise ServiceError('animation_method_dependency_not_admitted', 409)


def legacy_method_compatible(method):
    return method_compatible(method, freeze_compatibility({'base_source': None, 'assets': {}}))
