"""Verified Python2D frame resources for the offline 24 fps film player."""
from base64 import b64decode, b64encode
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles.video_python2d_contract import FRAME_CHUNK as CHUNK
from .mixed_rendering import validate_core_task
from .resource_plan import content_definition, require, validate_output


HELPER = 'assets/python2d-frame-layer.mjs'
PREFIX = 'assets/python2d/'
SCHEMA = 'video.python2d-film-resource.v1'
ERROR = 'film_prepared_resource_changed'


def _placement(value, descriptor, total=None):
    require(type(value) is dict and type(value.get('global_start_frame')) is int
            and type(value.get('project_frame_count')) is int, 'film_python2d_placement_invalid', 409)
    start, count = value['global_start_frame'], descriptor['frame_count']
    total = value['project_frame_count'] if total is None else total
    require(0 <= start < start + count <= total and value == dict(
        schema='video.python2d-placement.v1', binding=descriptor['binding'],
        global_start_frame=start, frame_count=count, project_frame_count=total),
        'film_python2d_placement_invalid', 409)


def register(store, source, task, output, placement, version, definition):
    """Copy passive PNGs to the film store so replays never need a live producer."""
    from .python2d_resource import _inspect
    owner, project = task['owner'], task['project_id']
    require(source.validate_output(task, output) is True and definition['producer'] == 'python2d'
            and definition['id'] == task['node_id']
            and all(task[k] == v for k, v in content_definition(definition).items()
                    if k not in ('id', 'dependencies'))
            and set(definition['dependencies']) == set(task['dependency_outputs']), ERROR, 409)
    identity = dict(owner=owner, project_id=project, definition=content_definition(definition),
        source_task_id=task['task_id'], producer_revision=task['producer_revision'],
        dependencies={k: v['resource_version_id'] for k, v in task['dependency_outputs'].items()},
        output=validate_output(output, definition))
    require(digest(identity) == version, ERROR, 409)
    desc = output['content']['descriptor']
    _placement(placement, desc)
    chunks = []
    for i, expected in enumerate(desc['hashes']):
        frame = source.frame(task, output, i)
        require(_inspect(frame, desc) == expected, ERROR, 409)
        if i % CHUNK == 0:
            chunks.append([])
        chunks[-1].append(b64encode(frame).decode('ascii'))
    document = canonical_bytes(dict(schema=SCHEMA, identity=identity)).decode()
    envelope = canonical_bytes(chunks)
    require(len(envelope) <= 48 * 1024 * 1024, 'film_python2d_asset_budget_exceeded', 413)
    with store.transaction() as db:
        store._project(db, owner, project)
        row = db.execute('SELECT owner,project_id,document,envelope FROM film_prepared_resources '
                         'WHERE resource_version_id=?', (version,)).fetchone()
        if row is not None:
            require(tuple(row) == (owner, project, document, envelope), ERROR, 409)
        else:
            db.execute('INSERT INTO film_prepared_resources VALUES(?,?,?,?,?)',
                       (version, owner, project, document, envelope))
    return version


def restore(record, chunks, reference, owner, project, frame_count):
    """Recheck content identity, placement and each frame at every handoff."""
    try:
        version = reference['resource_version_id']
        identity = record['identity']
        require(digest(identity) == version and identity['owner'] == owner
                and identity['project_id'] == project and identity['definition']['producer'] == 'python2d',
                ERROR, 409)
        desc = identity['output']['content']['descriptor']
        _placement(reference['placement'], desc, frame_count)
        count = desc['frame_count']
        require(desc['fps'] == 24 and len(desc['hashes']) == count and type(chunks) is list
                and len(chunks) == (count + CHUNK - 1) // CHUNK, ERROR, 409)
        base = PREFIX + version + '/'
        assets = {HELPER: (Path(__file__).parent / 'web' / 'python2d-frame-layer.mjs').read_bytes()}
        size = 0
        for i, encoded in enumerate(chunks):
            require(type(encoded) is list and len(encoded) == min(CHUNK, count - i * CHUNK), ERROR, 409)
            for j, value in enumerate(encoded):
                raw = b64decode(value, validate=True)
                require(sha256(raw).hexdigest() == desc['hashes'][i * CHUNK + j], ERROR, 409)
                size += len(raw)
            assets[base + str(i) + '.json'] = canonical_bytes(encoded)
        require(size == desc['encoded_bytes'], ERROR, 409)
        manifest = base + 'manifest.json'
        assets[manifest] = canonical_bytes(desc)
        return dict(schema=SCHEMA, reference=deepcopy(reference), assets=assets,
                    descriptor=dict(sha256=version, manifest_path=manifest, manifest=desc))
    except (KeyError, TypeError, ValueError, IndexError):
        raise ServiceError(ERROR, 409) from None


def attach(core, resource):
    core = validate_core_task(core)
    reference = resource['reference']
    descriptor = resource['descriptor']
    require(len(resource['assets']) <= 64, 'film_python2d_asset_budget_exceeded', 413)
    for name, raw in resource['assets'].items():
        expected = sha256(raw).hexdigest()
        require(core['assets'].get(name, expected) == expected, 'film_resource_asset_collision', 409)
        core['assets'][name] = expected
    manifest = descriptor['manifest']
    offer = dict(reference, manifest_path=descriptor['manifest_path'], helper=HELPER,
                 width=manifest['width'], height=manifest['height'], assets=sorted(resource['assets']))
    addition = (
        'Compose this frozen transparent Python2D sequence on a dedicated canvas attached to your root. '
        'Import { mountPython2DFrameLayer } from /project/assets/python2d-frame-layer.mjs. '
        'During async mount use const layer = await mountPython2DFrameLayer(canvas, resource_version_id, placement) '
        'with the exact string and object below. Await layer.renderAt(context) on every global frame and call '
        'layer.dispose() during dispose. Size and position via CSS. The helper loads the local PNG batches and '
        'clears outside the assigned window. Declare all listed assets. Do not run Python or retime the layer.\n'
        'APP-FROZEN-PYTHON2D-FILM-RESOURCE\n' + canonical_bytes(offer).decode()
        + '\nEND-APP-FROZEN-PYTHON2D-FILM-RESOURCE')
    core['scene']['instruction'] = '\n\n'.join(filter(None, (core['scene']['instruction'], addition)))
    require(len(core['scene']['instruction']) <= 16000, 'film_resource_instruction_too_large', 413)
    return validate_core_task(core)
