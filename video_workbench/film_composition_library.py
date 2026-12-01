"""Pinned, context-free composition and projection helpers for film modules."""
from copy import deepcopy
import hashlib
from pathlib import Path
import re

from agent_service.contracts import ServiceError, canonical_bytes

ASSET = 'film_composition.mjs'
SCHEMA = 'video.film-composition-library.v1'
CAPABILITY_SCHEMA = 'video.animation-runtime-capabilities.v5'


def require(value):
    if not value:
        raise ServiceError('film_composition_library_not_admitted', 422)


def read_assets():
    path = Path(__file__).parent / 'motion_renderer' / ASSET
    require(path.is_file() and not path.is_symlink())
    raw = path.read_bytes()
    require(0 < len(raw) <= 1024 * 1024)
    raw.decode('utf-8')
    return {ASSET: raw}


def _descriptor(pins):
    return dict(schema=SCHEMA, revision=1, entrypoint='./assets/' + ASSET,
        functions=['projectWorldPoint', 'resolveAnnotation', 'createComposition'],
        scope='same_module_projection_ordered_layers_owned_cleanup_no_context_or_clock',
        assets=deepcopy(pins))


def descriptor():
    return _descriptor({name: hashlib.sha256(raw).hexdigest() for name, raw in read_assets().items()})


def validate_libraries(value, assets, *, frozen=False):
    require(type(value) is dict and set(value) == {'film-composition'})
    spec = value['film-composition']
    require(type(spec) is dict and type(spec.get('assets')) is dict
        and spec == _descriptor(spec['assets'])
        and type(spec['revision']) is int
        and type(spec['assets']) is dict and set(spec['assets']) == {ASSET}
        and type(spec['assets'][ASSET]) is str and re.fullmatch('[0-9a-f]{64}', spec['assets'][ASSET])
        and assets.get(ASSET) == spec['assets'][ASSET])
    require(frozen or spec == descriptor())
    return deepcopy(value)


def enable_in_capabilities(capabilities):
    from .animation_runtime_capabilities import validate_runtime_capabilities
    value = validate_runtime_capabilities(capabilities)
    value.update(schema=CAPABILITY_SCHEMA, composition_libraries={'film-composition': descriptor()})
    for key in ('authoring_libraries', 'drawing_libraries', 'spatial_libraries'):
        value.setdefault(key, {})
    value['assets'].update(descriptor()['assets'])
    return validate_runtime_capabilities(value)


def attach_composition_library(core, capabilities):
    from .mixed_rendering import validate_core_task
    core = validate_core_task(core)
    libraries = capabilities.get('composition_libraries')
    if not libraries:
        return core
    validate_libraries(libraries, capabilities['assets'])
    require(core['assets'].get('assets/' + ASSET) == libraries['film-composition']['assets'][ASSET])
    guidance = (
        'Optional pinned same-module composition helper: import projectWorldPoint, resolveAnnotation, '
        'createComposition from /project/assets/film_composition.mjs and declare that asset if used. '
        'Use one absolute frame/viewport. World projection accepts point:[x,y,z], '
        'world_to_clip:[16 column-major numbers], viewport:{width,height,x?,y?}. '
        'resolveAnnotation accepts anchor:{space:"screen"|"world",point:[2|3]} and visibility '
        '{policy:"overlay"} or {policy:"geometry-owner",visible:boolean}; the owning geometry '
        'renderer must calculate visibility. This helper does not share depth between iframes. '
        'createComposition(root,{layers:[{id,order}]}) gives layer(id), own(cleanup), async dispose(). '
        'Own and dispose each geometry, texture, renderer and detached buffer; register cleanup and '
        'await disposal. The helper creates no contexts or clocks and grants no engine permission. '
        'Primary three may compose Canvas2D textures and SVG annotations; primary canvas may compose '
        'SVG; html-svg may use only DOM/SVG. Separate assets retain their declared backend limits.\n'
        'APP-FROZEN-COMPOSITION-LIBRARIES\n' + canonical_bytes(libraries).decode('utf-8')
        + '\nEND-APP-FROZEN-COMPOSITION-LIBRARIES')
    current = core['scene']['instruction']
    core['scene']['instruction'] = current + ('\n\n' if current else '') + guidance
    require(len(core['scene']['instruction']) <= 16000)
    return validate_core_task(core)
