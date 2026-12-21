"""Freeze stopped module handoffs into one complete HyperFrames film input.

Authorization and selection of project/run/targets/releases precede this pure
adapter. It creates no Agent task, per-scene video, execution or user approval.
"""
from copy import deepcopy
import hashlib
import json
import re

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_production_contract import validate_runtime_identity
from .creative_film_module_contract import validate_module_package, predecessor_from_package
from .hyperframes_film_browser import HOST_NAMES, compile_film_browser_bundle
from .hyperframes_film_limits import FPS, LEGACY_MAX_FRAMES, STREAM_MODE
from .hyperframes_film_project import MAX_ASSET_BYTES, compile_film_project, module_identity
from .hyperframes_film_snapshot import _release, freeze_film_execution_snapshot
from .motion_snapshot import _runtime

SCHEMA = 'video.film-production-assembly.v1'
SHOT_PREVIEW_SCHEMA = 'video.film-production-shot-preview.v1'


def _require(value, code='film_production_assembly_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def assemble_film_shot_preview(*, packages, film, film_sha256, recordings, assets,
        runtime_fingerprint, runtime_identity, module_targets, host_files,
        trusted_host_sha256, image, project_revision, production_run_id, preview_release,
        timeout_seconds=600, word_keywords=None, ordinary_capture_policy=None,
        cut_placements=None, production_timeline_sha256=None):
    """Freeze the last stopped shot and its incoming transition for range rendering."""
    _require(type(preview_release) is dict, 'film_shot_preview_release_unavailable', 503)
    return assemble_film_production(packages=packages, film=film, film_sha256=film_sha256,
        recordings=recordings, assets=assets, runtime_fingerprint=runtime_fingerprint,
        runtime_identity=runtime_identity, module_targets=module_targets, host_files=host_files,
        trusted_host_sha256=trusted_host_sha256, image=image, project_revision=project_revision,
        production_run_id=production_run_id, timeout_seconds=timeout_seconds,
        word_keywords=word_keywords, ordinary_capture_policy=ordinary_capture_policy,
        cut_placements=cut_placements, _preview_release=preview_release,
        production_timeline_sha256=production_timeline_sha256)


def _preview_projection(film, film_sha256, modules, boundaries, recordings, count):
    """Project a consecutive prefix onto the same global frame numbers."""
    rows = film['scenes'][:count]
    projection = dict(film, scenes=rows, total_seconds=rows[-1]['end_seconds'])
    projection_sha256 = digest(projection)
    known_recordings = [row['scene_id'] for row in film['scenes']
                        if row.get('clock_source') != 'silent']
    prefix_recordings = [row['scene_id'] for row in rows if row.get('clock_source') != 'silent']
    _require(type(recordings) is list and all(type(row) is dict for row in recordings)
        and [row.get('scene_id') for row in recordings] in (known_recordings, prefix_recordings),
        'hyperframes_film_recordings_invalid')
    window_recordings = recordings[:len(prefix_recordings)]

    incoming = boundaries[-1]['transition'] if boundaries else None
    if projection_sha256 != film_sha256:
        modules, boundaries = _rebind_preview_modules(modules, boundaries, film_sha256, projection_sha256)
    start = round(rows[-1]['start_seconds'] * FPS)
    end = round(rows[-1]['end_seconds'] * FPS)
    window = dict(start_frame=incoming['start_frame'] if incoming else start, end_frame=end)
    return projection, projection_sha256, modules, boundaries, window_recordings, dict(
        scene_id=rows[-1]['scene_id'], shot_start_frame=start, shot_end_frame=end,
        frame_window=window, incoming_transition=deepcopy(incoming), outgoing_transition_available=False)


def _rebind_preview_modules(modules, boundaries, original_hash, projection_hash):
    # The renderer verifies the projection hash. The original author entry
    # receives the original hash through the standard lifecycle callbacks.
    projected, hashes = [], {}
    for original in modules:
        module = deepcopy(original)
        prefix = 'modules/' + module['namespace'] + '/'
        entry = prefix + 'shot-preview-source.mjs'
        occupied = {name.casefold() for name in module['files']}
        if entry.casefold() in occupied:
            entry = prefix + 'shot-preview-source-' + original_hash[:12] + '.mjs'
        _require(entry.casefold() not in occupied,
            'film_shot_preview_entry_conflict', 409)
        source = (
            f'import * as source from {json.dumps("/project/" + module["entry"])};\n'
            f'const originalHash = {json.dumps(original_hash)};\n'
            'const originalContext = context => Object.freeze({...context, film_sha256: originalHash});\n'
            'export function mount(root, context) { return source.mount(root, originalContext(context)); }\n'
            'export function renderAt(context) { return source.renderAt(originalContext(context)); }\n'
            'export function dispose() { return source.dispose(); }\n')
        module['entry'], module['film_sha256'] = entry, projection_hash
        module['files'][entry] = source
        module['files_sha256'][entry] = _sha(source.encode())
        projected.append(module)
        hashes[module_identity(original)] = module_identity(module)
    projected_boundaries = deepcopy(boundaries)
    for boundary in projected_boundaries:
        for key in ('from_module_sha256', 'to_module_sha256'):
            boundary[key] = hashes[boundary[key]]
        if boundary['transition'] is not None:
            transition = boundary['transition']
            transition['module_sha256'] = hashes[transition['module_sha256']]
    return projected, projected_boundaries


def assemble_film_production(*, packages, film, film_sha256, recordings, assets,
        runtime_fingerprint, runtime_identity, module_targets, host_files,
        trusted_host_sha256, image, project_revision, production_run_id, timeout_seconds=600,
        source_runtime_admission=None, source_runtime_admission_receipt=None,
        target_configuration_sha256=None, execution_mode=None, word_keywords=None, ordinary_capture_policy=None,
        cut_placements=None, _preview_release=None, production_timeline_sha256=None, character_upgrade=None):
    """Return a snapshot and provenance manifest for the exact ordered handoffs.

    ``module_targets`` and ``runtime_identity`` are externally frozen author
    inputs; they must not be recovered from the packages to authorize themselves.
    ``assets`` are the available immutable bytes. All admitted asset hashes are
    checked, while only module-declared assets enter the compiled project.
    """
    _require(type(film) is dict and type(film.get('scenes')) is list
        and digest(film) == film_sha256, 'film_production_film_binding_mismatch', 409)
    rows = film['scenes']
    preview = _preview_release is not None
    _require(type(packages) is list and 1 <= len(packages) <= len(rows) <= 24
        and (preview or len(packages) == len(rows))
        and type(module_targets) is list and len(module_targets) == len(packages),
        'film_production_package_inventory_invalid')
    runtime = _runtime(runtime_fingerprint)
    identity = validate_runtime_identity(runtime_identity)
    _require(identity['image_digest'] == runtime['image_digest']
        and identity['engine_runtime_sha256'] == runtime['engine_runtime_sha256'],
        'film_production_runtime_binding_mismatch', 409)
    _require(type(host_files) is dict and set(host_files) == HOST_NAMES
        and type(trusted_host_sha256) is dict and set(trusted_host_sha256) == HOST_NAMES
        and all(type(raw) is bytes and _sha(raw) == trusted_host_sha256[name]
                for name, raw in host_files.items()), 'film_production_host_binding_mismatch', 409)
    author_identity = identity
    bridge = source_runtime_admission_receipt is not None or source_runtime_admission is not None
    recorded_bridge = execution_mode is not None
    _require(cut_placements is None or (type(cut_placements) is dict and not bridge
             and all(type(index) is int and 0 <= index < len(packages) for index in cut_placements)),
             'film_final_cut_placement_invalid', 409)
    _require(not recorded_bridge or bridge, 'film_recorded_export_admission_required', 409)
    if preview:
        _require(not bridge and set(_preview_release) == {'image',
            'runtime_fingerprint', 'trusted_host_sha256'}, 'film_shot_preview_release_unavailable', 503)
        preview_image = _preview_release['image']
        preview_runtime, preview_hosts = _release(_preview_release['runtime_fingerprint'],
            preview_image, _preview_release['trusted_host_sha256'])
        _require(preview_image != image and preview_hosts == trusted_host_sha256
            and preview_runtime == dict(runtime, image_digest=preview_runtime['image_digest']),
            'film_shot_preview_release_unavailable', 503)
    if bridge:
        if recorded_bridge:
            from .film_source_runtime_admission_recorded import exact, validate_policy, validate_receipt
        else:
            from .film_source_runtime_admission import exact, validate_policy, validate_receipt
        policy = validate_policy(source_runtime_admission)
        validate_receipt(policy, source_runtime_admission_receipt,
            target_run_id=production_run_id, target_configuration_sha256=target_configuration_sha256,
            film_sha256=film_sha256)
        _require(exact(policy['target']['runtime_identity'], identity)
            and exact(policy['target']['runtime_fingerprint'], runtime)
            and exact(policy['target']['trusted_host_sha256'], trusted_host_sha256)
            and policy['target']['image'] == image and (recorded_bridge or recordings == []),
            'film_production_runtime_binding_mismatch', 409)
        if recorded_bridge:
            from .film_source_runtime_admission_recorded import validate_recordings
            _require(execution_mode == policy['capture_mode']
                and type(timeout_seconds) is int and 1 <= timeout_seconds <= policy['budget']['max_timeout_seconds'],
                'film_recorded_export_budget_invalid', 409)
            validate_recordings(policy, recordings)
        author_identity = policy['source']['runtime_identity']
    _require(type(assets) is dict and len(assets) <= 128
        and all(type(name) is str and re.fullmatch(r'assets/[A-Za-z0-9_./-]+', name)
                and not any(part in {'.', '..', ''} for part in name.split('/'))
                and len(name) <= 200 and type(raw) is bytes and 0 < len(raw) <= 32 * 1024 * 1024
                for name, raw in assets.items())
        and sum(map(len, assets.values())) <= MAX_ASSET_BYTES,
        'film_production_asset_inventory_invalid')
    asset_sha = {name: _sha(raw) for name, raw in assets.items()}
    frozen, modules, boundaries, sources = [], [], [], []
    dimensions = predecessor = previous_module = None
    for index, package in enumerate(packages):
        package = validate_module_package(package)
        document, result = package['input_document'], package['result']
        context, bounds = document['film_context'], document['constraints']
        placement = (cut_placements or {}).get(index)
        if placement is None:
            _require(context['film'] == film and context['film_sha256'] == film_sha256
                and context['current_scene_index'] == index
                and document['scene']['scene_id'] == rows[index]['scene_id'],
                'film_production_package_order_mismatch', 409)
            seam_reuse = bool(character_upgrade and index in character_upgrade['retained_seams'])
            if seam_reuse:
                _require(character_upgrade['run_id'] == production_run_id
                    and character_upgrade['film_sha256'] == film_sha256
                    and character_upgrade['timeline_sha256'] == production_timeline_sha256
                    and character_upgrade['package_sha256s'] == [digest(p) for p in packages]
                    and type(context.get('predecessor')) is dict and type(predecessor) is dict
                    and context['predecessor']['module']['states'] == predecessor['module']['states']
                    and type(result.get('incoming_boundary')) is dict
                    and result['incoming_boundary']['transition_module'] is None,
                    'character_continuity_seam_reuse_changed', 409)
            _require(context['predecessor'] == predecessor or seam_reuse,
                'film_production_exact_predecessor_mismatch', 409)
            _require(document['target'] == module_targets[index], 'film_production_target_mismatch', 409)
        _require(bounds['runtime_identity'] == author_identity, 'film_production_runtime_binding_mismatch', 409)
        current_dimensions = (bounds['width'], bounds['height'], bounds['fps'])
        if dimensions is None:
            dimensions = current_dimensions
        _require(current_dimensions == dimensions, 'film_production_dimensions_mismatch', 409)
        _require(all(asset_sha.get(name) == checksum for name, checksum in document['assets'].items()),
            'film_production_asset_binding_mismatch', 409)
        seam_from_sha = module_identity(previous_module) if previous_module is not None else None
        if placement:
            from .film_cut_placement import place_shot_cut, placed_predecessor
            module, boundary = place_shot_cut(package, frozen[-1] if index else None, previous_module,
                film=film, film_sha256=film_sha256,
                target=module_targets[index], run_id=production_run_id, receipt=placement)
            modules.append(module)
            if boundary is not None:
                boundaries.append(boundary)
            predecessor = placed_predecessor(package, module)
            previous_module = module
        else:
            modules.append(result['module'])
            previous_module = result['module']
            predecessor = predecessor_from_package(package)
            incoming = result['incoming_boundary']
            if incoming is not None:
                boundary = deepcopy(incoming['boundary'])
                if character_upgrade and index in character_upgrade['retained_seams']:
                    boundary['from_module_sha256'] = seam_from_sha
                boundaries.append(boundary)
                if incoming['transition_module'] is not None:
                    modules.append(incoming['transition_module'])
        source = dict(scene_id=rows[index]['scene_id'], package_sha256=digest(package),
            input_sha256=package['input_sha256'], result_sha256=package['result_sha256'],
            target=deepcopy(module_targets[index]), skill_catalog_sha256=package['skill_catalog_sha256'],
            skill_delivery_sha256=package['skill_delivery_sha256'],
            skill_tool_evidence_sha256=package['skill_tool_evidence_sha256'])
        if placement:
            source['cut_placement'] = deepcopy(placement)
        sources.append(source)
        frozen.append(package)
    if bridge:
        if recorded_bridge:
            from .film_source_runtime_admission_recorded import validate_packages
        else:
            from .film_source_runtime_admission import validate_packages
        validate_packages(policy, source_runtime_admission_receipt, frozen, film=film,
            module_targets=module_targets, target_run_id=production_run_id,
            target_configuration_sha256=target_configuration_sha256)
    used = {name for module in modules for name in module['assets']}
    _require(used <= set(assets), 'film_production_asset_binding_mismatch', 409)
    project_film, project_film_sha256 = film, film_sha256
    window = None
    if word_keywords:
        from .production_word_keywords import compile_keyword_modules
        if preview:
            _require({cue['scene_id'] for cue in word_keywords} <= {row['scene_id'] for row in rows},
                'production_word_keywords_changed', 409)
            preview_scene_ids = {row['scene_id'] for row in rows[:len(packages)]}
            word_keywords = [cue for cue in word_keywords if cue['scene_id'] in preview_scene_ids]
        modules, boundaries = compile_keyword_modules(modules, boundaries, film, word_keywords)
    if preview:
        project_film, project_film_sha256, modules, boundaries, recordings, window = _preview_projection(
            film, film_sha256, modules, boundaries, recordings, len(packages))
        runtime, image = preview_runtime, preview_image
    project = compile_film_project(film=project_film, film_sha256=project_film_sha256, modules=modules,
        recordings=recordings, boundaries=boundaries,
        assets={name: assets[name] for name in used}, runtime_fingerprint=runtime)
    project_sha = _sha(project['manifest.json'])
    _require(execution_mode is None or ordinary_capture_policy is None,
        'film_production_capture_policy_conflict', 409)
    if ordinary_capture_policy is not None:
        from .hyperframes_film_limits import validate_ordinary_capture_policy
        ordinary_capture_policy = validate_ordinary_capture_policy(ordinary_capture_policy)
    mode = execution_mode if execution_mode is not None else (ordinary_capture_policy or {}).get('capture_mode')
    if preview and mode is None and round(film['total_seconds'] * FPS) > LEGACY_MAX_FRAMES:
        mode = STREAM_MODE
    capture = {} if mode is None else dict(capture_mode=mode)
    bundle = compile_film_browser_bundle(project, expected_project_manifest_sha256=project_sha,
        width=dimensions[0], height=dimensions[1], host_files=host_files, **capture)
    # The qualified preview image predates the optional transport field. Keep
    # the production clock bound to the preview manifest for that image.
    manifest_only = preview and image.endswith(
        '@sha256:ebd71a9d332f27f9b78e58738b0b31cad29076336614f7db2eedd22642449772')
    snapshot = freeze_film_execution_snapshot(bundle,
        expected_bundle_sha256=_sha(bundle['browser-manifest.json']), runtime_fingerprint=runtime,
        trusted_host_sha256=trusted_host_sha256, image=image, project_revision=project_revision,
        production_run_id=production_run_id, timeout_seconds=timeout_seconds,
        frame_window=window['frame_window'] if window is not None else None,
        production_timeline_sha256=None if manifest_only else production_timeline_sha256)
    manifest = dict(schema=SCHEMA, project_id=film['project_id'], project_revision=project_revision,
        production_run_id=production_run_id, film_sha256=film_sha256,
        snapshot_sha256=snapshot['sha256'], bundle_sha256=snapshot['bundle_sha256'],
        project_manifest_sha256=project_sha, runtime_identity=identity,
        runtime_fingerprint=runtime, image=image, trusted_host_sha256=deepcopy(trusted_host_sha256),
        sources=sources, available_asset_sha256=dict(sorted(asset_sha.items())),
        project_asset_sha256={name: asset_sha[name] for name in sorted(used)},
        module_sha256=deepcopy(snapshot['module_sha256']),
        recording_sha256=deepcopy(snapshot['recording_sha256']), clock=deepcopy(snapshot['clock']),
        execution=dict(status='not_submitted', concatenated_scene_videos=False,
            evidence_scope='verified_stopped_modules_and_frozen_whole_project_not_render_or_adoption'))
    if production_timeline_sha256 is not None:
        manifest['production_timeline_sha256'] = production_timeline_sha256
    if preview:
        manifest.update(window, schema=SHOT_PREVIEW_SCHEMA,
            projection_film_sha256=project_film_sha256,
            source_clock=dict(fps=FPS, frame_count=round(film['total_seconds'] * FPS)))
        manifest['execution']['evidence_scope'] = 'verified_stopped_module_prefix_and_frozen_preview_window'
    if bridge:
        manifest['source_runtime_admission'] = dict(policy_sha256=policy['sha256'],
            receipt_sha256=source_runtime_admission_receipt['sha256'],
            source_runtime_identity=deepcopy(author_identity), execution_runtime_identity=deepcopy(identity),
            source_configuration_sha256=policy['source']['configuration']['sha256'],
            target_configuration_sha256=target_configuration_sha256,
            source_run_id=policy['source']['run_id'], source_run_sha256=policy['source']['run_sha256'],
            source_snapshot_sha256=policy['source']['snapshot_sha256'],
            module_package_sha256s=[digest(package) for package in frozen])
    if word_keywords:
        manifest['word_keywords'] = deepcopy(word_keywords)
    if ordinary_capture_policy is not None:
        manifest['capture_policy'] = deepcopy(ordinary_capture_policy)
    manifest['sha256'] = digest(manifest)
    return dict(snapshot=snapshot, manifest=manifest)
