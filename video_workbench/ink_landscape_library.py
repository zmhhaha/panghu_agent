"""Image-owned ink drawing code and unpublished documentation sources.

This module grants neither a new engine nor a knowledge publication.
Renderers separately admit its exact local assets; frozen tasks keep the
descriptor actually supplied to them.
"""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from agent_service.contracts import ServiceError


ROOT = Path(__file__).parent / 'vendor/ink-landscape'
MANIFEST_SHA256 = '12e15f9f7a8d047c31edf057bc8636b6a7c3f0e26bb7bf3ff5fbc5bd637f0ef3'
SOURCE_REVISION = '01ae571184a579289445d11b5436ce68e66b6447'
VERSION = '0.1.0'
ASSETS = {
    'ink-landscape.mjs': 'bce5c47f8c560300ec69189ccfe38b20e8576f3b7719208de158947cdbdc9854',
    'ink-landscape.LICENSE.txt': 'b4c356e924703056db7f4392488d1911d3a532d83b752cfa8af9369d2c543108',
}
LEGACY_REVISION = 'b6c96a5e94124bfad8113aaa136ede2298151b5f'
LEGACY_ASSETS = {
    'ink-landscape.mjs': 'c6bb3f07c09776beddddf04a7e7d9faae38ec8b6f3499abd8e6722d2115d46f6',
    'ink-landscape.LICENSE.txt': 'b4c356e924703056db7f4392488d1911d3a532d83b752cfa8af9369d2c543108',
}
LEGACY_MANIFEST_SHA256 = '6b90080c779dd729b38b317e2652e0b2b3d26e413455585f9cede14b7050685e'


def _bundle(source_revision):
    if source_revision == SOURCE_REVISION:
        return ROOT, ASSETS, MANIFEST_SHA256
    if source_revision == LEGACY_REVISION:
        return ROOT / 'archive' / LEGACY_REVISION, LEGACY_ASSETS, LEGACY_MANIFEST_SHA256
    raise ServiceError('ink_landscape_library_not_admitted', 422)


def descriptor(source_revision=SOURCE_REVISION):
    _, assets, _ = _bundle(source_revision)
    return dict(schema='video.learning-drawing-library.v1', library_id='ink-landscape',
        version=VERSION, source_revision=source_revision, license='MIT', role='drawing',
        engines=['canvas'], entrypoint='./assets/ink-landscape.mjs', assets=deepcopy(assets))


def _read(root, relative, expected, maximum):
    path = root / relative
    if (root.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != root.parent)
            or path.is_symlink() or not path.is_file() or path.stat().st_size > maximum):
        raise ServiceError('ink_landscape_library_bytes_invalid', 422)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ServiceError('ink_landscape_library_bytes_invalid', 422)
    return raw


def manifest(directory=None, *, source_revision=SOURCE_REVISION):
    root, assets, checksum = _bundle(source_revision)
    raw = _read(Path(directory) if directory is not None else root, 'manifest.json', checksum, 64 * 1024)
    value = json.loads(raw)
    if (value.get('schema') != 'video.ink-landscape-vendor.v1'
            or value.get('source_revision') != source_revision or value.get('version') != VERSION
            or value.get('license') != 'MIT' or value.get('assets') != assets):
        raise ServiceError('ink_landscape_library_manifest_invalid', 422)
    return value


def read_assets(directory=None, *, source_revision=SOURCE_REVISION):
    root = Path(directory) if directory is not None else _bundle(source_revision)[0]
    frozen = manifest(root, source_revision=source_revision)
    return {name: _read(root, name, sha, 1024 * 1024) for name, sha in frozen['assets'].items()}


def read_skill_files(directory=None, *, source_revision=SOURCE_REVISION):
    root = Path(directory) if directory is not None else _bundle(source_revision)[0]
    frozen = manifest(root, source_revision=source_revision)
    return {name: _read(root, 'skill/' + name, sha, 128 * 1024).decode('utf-8')
            for name, sha in frozen['skill_files'].items()}


def read_publication_files(directory=None, *, source_revision=SOURCE_REVISION):
    """Exact image-owned reading/API sources, only for manual publication.

    These files are not silently supplied to disabled learning tasks and do
    not modify historical releases. The portable Skill keeps its own inputs.
    """
    root = Path(directory) if directory is not None else _bundle(source_revision)[0]
    frozen = manifest(root, source_revision=source_revision)
    files = read_skill_files(root, source_revision=source_revision)
    documents = frozen.get('publication_files')
    if (type(documents) is not dict or not documents or len(documents) > 64
            or any(type(name) is not str or not name.startswith('docs/')
                or not name.endswith('.md') or name in files for name in documents)):
        raise ServiceError('ink_landscape_library_manifest_invalid', 422)
    files.update({name: _read(root, 'publication/' + name, sha, 128 * 1024).decode('utf-8')
                  for name, sha in documents.items()})
    return files


def validate_descriptor(value, assets):
    if (type(value) is not dict or value != descriptor(value.get('source_revision'))
            or type(assets) is not dict
            or any(assets.get(name) != sha for name, sha in value['assets'].items())):
        raise ServiceError('ink_landscape_library_not_admitted', 422)
    return deepcopy(value)


def process_guidance(source_revision=SOURCE_REVISION):
    if source_revision == LEGACY_REVISION:
        return ('renderInkProcess accepts only {time?,cellSize?}; it clears and paints paper '
                'and does not support clear:false or paperTexture. ')
    _bundle(source_revision)
    return (
        'For ink wash, calligraphy or landscape brushwork, consider this Canvas helper. '
        'Import from the one supplied module, which combines the drawing entrypoints and excludes '
        'the research corpus. getTechnique, getTechniqueReading and getTechniqueStudies are '
        'unavailable here. Use published docs/learning only when knowledge access is enabled. '
        'composeInkScene([{namespace:"line",source:doc}],{width,height}) '
        'combines ordinary scenes and stroke documents with unique namespaces. '
        'Explicit createCunDocument strokes support nine techniques, regional generation only pima/axe. '
        'Keep InkProcess separate. To refine wet ink, pass wetModel:"settling-v1" in the '
        'createInkProcessDocument(layers,options) options and profile:"refined" when rendering '
        '(default profile is classic). renderInkProcess(ctx,process,{time,cellSize,profile,clear:false}) '
        'overlays ink without paper. For mixed layers, prepare once after edits with '
        'const painting=ink.prepareCanvasLayers([scene,process]); then '
        'painting.render(ctx,{time,profile:"refined",paperTexture:0.04,cellSize:2}). '
        'Use same-size results, first layer supplies paper, time in absolute seconds. '
        'Default cache: four frames up to 32 MiB. Cache misses allocate new contexts, '
        'so reuse prepainted layers and bounded time samples within the host context budget. '
    )


def runtime_guidance(source_revision=SOURCE_REVISION, *, required=False):
    """Runtime identity and API shapes, independent of artistic knowledge."""
    return (
        'The host supplies ink-landscape 0.1.0 at the exact source_revision in '
        'constraints.drawing_libraries["ink-landscape"]. In scene.js use '
        'import * as ink from "./assets/ink-landscape.mjs" as an ES module. '
        f'This is {"a required" if required else "an optional"} Canvas 2D drawing library; source.engine remains canvas. '
        'The library is not a global variable, a motion orchestrator or a Shader backend. '
        'Use the existing window.__animationExperiment ready/seek interface. '
        'Provide a real CanvasRenderingContext2D to renderCanvas or renderInkProcess; '
        'pure document creation does not draw pixels. Keep the original recipe and '
        'explicit seed in authored source. Each seek must derive state from the '
        'supplied absolute seconds and clear/redraw deterministically. '
        'The module and MIT license are supplied locally; do not fetch packages or '
        'inline replacement implementations. Use only the declared entrypoint/version. '
        'The following API contract applies equally to reproduction and changed-content '
        'transfer, including when WikiSkill is disabled; it supplies no drawing recipe. '
        'InkPoint is {x,y,pressure?}, with finite coordinates and pressure in 0..1. '
        'createStrokeGroupDocument(groups,options) returns {recipe,result}; result is an InkScene. '
        'Each group accepts only {id,role?,parentId?,strokes}; role is structure or mark. '
        'Each stroke accepts only {id,points,options?}. Put per-stroke width,ink,opacity, '
        'dryness,smoothing,controls and other supported brush settings inside options. '
        'Do not add path,size,color,brush or pressure at the stroke/group top level, '
        'or ink at the group top level; point pressure belongs inside each point. '
        'Group IDs must be unique; stroke IDs must be unique within each group. '
        'Document options are width,height,seed?,background?,ink?,strokeWidth?,dryness?,opacity?. '
        'Document width/height are scene dimensions; strokeWidth is the default contact '
        'width, while per-stroke options.width overrides it. Minimal API shape example:\n'
        '```javascript\n'
        'const sampleDocument = ink.createStrokeGroupDocument([{id:"group",role:"mark",strokes:['
        '{id:"stroke",points:[{x:0,y:0,pressure:0.5},{x:1,y:1,pressure:1}],'
        'options:{width:1,opacity:0.8,dryness:0.4}}]}],'
        '{width:2,height:2,seed:1,background:"#f5f2e9",ink:"#242622"});\n'
        '```\n'
        'Document background/ink and per-stroke ink accept six-digit #RRGGBB colors, '
        'never transparent, rgba(), or color aliases. Native Canvas styles are separate. '
        'renderCanvas(ctx,document.result,{time:10000,paperTexture:0,clear:false}) '
        'draws onto an already cleared transparent offscreen target without filling '
        'document paper. paperTexture is a number in 0..1, not a boolean. Default '
        'clear:true clears the target and paints document paper. Compose separate '
        'results explicitly; do not unintentionally clear earlier layers. '
        'A stroke-group document supports at most 512 groups and 512 total strokes; '
        'each group needs at least one stroke, with 2..4096 points per stroke. '
        'createCunDocument also accepts at most 512 source strokes per document; '
        'its stroke options cannot override ink,seed,gestureModel. These are '
        'per-document limits, not a required reduction of the whole composition. '
        + process_guidance(source_revision) + 'Ink-process programs '
        'support at most 32 layers, 512 total strokes and 4096 points per stroke; '
        'ceil(width/cellSize)*ceil(height/cellSize) must not exceed 262144, with '
        'cellSize defaulting to 2. Preserve output requirements when choosing '
        'bounded offscreen regions or an explicitly recorded sampling resolution. '
        'API availability and loading do not establish actual API use or visual quality.'
    )
