"""Compile a Git-edited scene against an immutable formal render."""

from copy import deepcopy
from hashlib import sha256
import json

from agent_service.contracts import ServiceError
from .hyperframes_film_browser import HOST_NAMES, compile_film_browser_bundle
from .hyperframes_film_project import (
    MAX_SOURCE_FILE_BYTES, compile_film_project, module_identity,
)
from .hyperframes_film_snapshot import (
    decode_film_execution_snapshot, freeze_film_execution_snapshot,
)


def _require(condition, code='production_git_preview_source_invalid', status=422):
    if not condition:
        raise ServiceError(code, status)


def supports_git_base(creation, operation):
    # Authoring policy can change independently of the admitted renderer.
    configuration = operation['configuration']
    return (operation['status'] == 'completed' and operation.get('stop_proven') is True
            and operation.get('result') is not None
            and 'execution_mode' not in operation['request']
            and not operation['request'].get('source_runtime_admission_receipt')
            and configuration['image'] == creation.image
            and configuration['runtime_fingerprint'] == creation.runtime
            and configuration['trusted_host_sha256'] == creation.hosts)


def _snapshot_release(snapshot):
    return {key: snapshot[key] for key in ('image', 'runtime_fingerprint', 'trusted_host_sha256')}


def _snapshot_inputs(snapshot):
    return decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'],
                                          **_snapshot_release(snapshot))


def _modules(manifest, files):
    for frozen in manifest['modules']:
        module = {key: deepcopy(value) for key, value in frozen.items() if key != 'module_sha256'}
        module['files'] = {name: files['project/' + name].decode('utf-8')
                           for name in module['files_sha256']}
        yield module


def _compile(snapshot, files, manifest, modules, boundaries, revision, release, *, frame_window=None):
    recordings = [dict(scene_id=track['scene_id'], audio_version_id=track['audio_version_id'],
        sha256=track['sha256'], spoken_text=track['spoken_text'], data=files['project/' + track['path']])
        for track in manifest['narration_tracks']]
    project = compile_film_project(film=manifest['film'], film_sha256=manifest['film_sha256'],
        modules=modules, recordings=recordings, boundaries=boundaries,
        assets={name: files['project/' + name] for name in manifest['resources'] if name.startswith('assets/')},
        runtime_fingerprint=release['runtime_fingerprint'])
    browser = json.loads(files['browser-manifest.json'])
    bundle = compile_film_browser_bundle(project,
        expected_project_manifest_sha256=sha256(project['manifest.json']).hexdigest(),
        width=snapshot['width'], height=snapshot['height'],
        host_files={name: files['host/' + name] for name in HOST_NAMES},
        capture_mode=browser['root_config'].get('capture_mode'))
    return freeze_film_execution_snapshot(bundle,
        expected_bundle_sha256=sha256(bundle['browser-manifest.json']).hexdigest(),
        project_revision=revision, production_run_id=snapshot['production_run_id'],
        timeout_seconds=snapshot['timeout_seconds'], **release,
        **({'frame_window': frame_window} if frame_window is not None else {}),
        production_timeline_sha256=snapshot.get('production_timeline_sha256'))


def overlay_git_source(snapshot, files, scene_index, source_path, candidate_bytes, project_revision):
    """Keep the film clock, media, declared states and trusted browser host."""
    manifest = json.loads(files['project/manifest.json'])
    scenes = manifest['scenes']
    _require(type(scene_index) is int and 0 <= scene_index < len(scenes))
    scene = scenes[scene_index]
    _require(type(source_path) is str and source_path.startswith('project/'))
    path = source_path.removeprefix('project/')
    _require(type(candidate_bytes) is bytes and 0 < len(candidate_bytes) <= MAX_SOURCE_FILE_BYTES,
             'production_git_preview_source_too_large', 413)
    try:
        text = candidate_bytes.decode('utf-8')
    except UnicodeError:
        raise ServiceError('production_git_preview_source_invalid', 422) from None
    modules = []
    changed = None
    for frozen, module in zip(manifest['modules'], _modules(manifest, files), strict=True):
        if frozen['module_id'] == scene['module_id']:
            _require(module['role'] == 'scene' and module['scene_id'] == scene['scene_id']
                     and path == module['entry'])
            _require(candidate_bytes != files[source_path], 'production_git_preview_source_unchanged', 409)
            module['files'][path] = text
            module['files_sha256'][path] = sha256(candidate_bytes).hexdigest()
            changed = frozen['module_sha256'], module_identity(module)
        modules.append(module)
    _require(changed is not None)
    previous, updated = changed
    boundaries = deepcopy(manifest['boundaries'])
    for boundary in boundaries:
        for key in ('from_module_sha256', 'to_module_sha256'):
            if boundary[key] == previous:
                boundary[key] = updated
    return _compile(snapshot, files, manifest, modules, boundaries, project_revision, _snapshot_release(snapshot))


def build_git_preview_snapshot(full_snapshot, *, frame_window, preview_release):
    """Rebind an entire frozen edit to the independently admitted range renderer."""
    preview_runtime = preview_release['runtime_fingerprint']
    _require('frame_window' not in full_snapshot
             and preview_runtime == dict(full_snapshot['runtime_fingerprint'],
                                         image_digest=preview_runtime['image_digest'])
             and preview_release['trusted_host_sha256'] == full_snapshot['trusted_host_sha256'],
             'production_git_preview_release_unavailable', 409)
    files = _snapshot_inputs(full_snapshot)
    manifest = json.loads(files['project/manifest.json'])
    return _compile(full_snapshot, files, manifest, list(_modules(manifest, files)), manifest['boundaries'],
                    full_snapshot['project_revision'], preview_release, frame_window=frame_window)


def build_git_snapshot(creation, db, owner, base_render, scene_index, source_path,
                       candidate_bytes, project_revision):
    """Freeze the edited full timeline for formal export after review."""
    sealed = creation._read(db, 'render', base_render['id'], owner)
    _require(supports_git_base(creation, sealed), 'production_git_preview_release_unavailable', 409)
    row = db.execute('SELECT snapshot FROM film_render_operations WHERE id=?', (sealed['id'],)).fetchone()
    _require(row is not None, 'production_git_preview_base_not_ready', 409)
    snapshot = json.loads(row[0])
    configuration = sealed['configuration']
    files = decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=sealed['snapshot_sha256'],
        image=configuration['image'], runtime_fingerprint=configuration['runtime_fingerprint'],
        trusted_host_sha256=configuration['trusted_host_sha256'])
    return overlay_git_source(snapshot, files, scene_index, source_path, candidate_bytes, project_revision)
