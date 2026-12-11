"""Place a verified final scene module under a new film's hard cut."""

from copy import deepcopy
import hashlib
import json

from agent_service.contracts import ServiceError, digest

from .hyperframes_film_project import BOUNDARY_SCHEMA, module_identity
from .staged_production_reuse import _mapping


SCHEMA = 'video.film-final-cut-placement.v1'
ERROR = 'film_final_cut_placement_invalid'


def require(condition):
    if not condition:
        raise ServiceError(ERROR, 409)


def comparable_film(film):
    """Preserve global creative context, the frame grid, and the final scene."""
    result = {key: value for key, value in film.items()
              if key not in {'joint_plan_version_id', 'content_binding_sha256', 'scenes'}}
    result['clock'] = [(scene['start_seconds'], scene['end_seconds']) for scene in film['scenes']]
    result['final_scene'] = {key: value for key, value in film['scenes'][-1].items()
                             if key not in {'scene_id', 'audio_version_id'}}
    return result


def _run(db, run_id, owner, project_id):
    row = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
                     (run_id, owner, project_id)).fetchone()
    require(row is not None)
    return json.loads(row[0])


def _checked_module(creation, db, run, index):
    """Resolve the original Worker operation and version owned by this run."""
    item = run['items'][index]
    version, package = creation._version(db, run['owner'], item['module_version_id'])
    operation = creation._read(db, 'module', version['operation_id'], run['owner'])
    request = operation['request']
    require(version['owner'] == operation['owner'] == run['owner']
        and version['project_id'] == operation['project_id'] == run['project_id']
        and version['scene_id'] == operation['scene_id'] == item['scene_id']
        and version['film_sha256'] == operation['film_sha256'] == run['film_sha256']
        and version['operation_id'] == item['module_operation_id']
        and operation['version_id'] == version['id'] == item['module_version_id']
        and item['module_status'] == operation['status'] == 'completed'
        and operation['stop_proven'] is True and not operation['cancel_requested']
        and operation['request_sha256'] == digest(request)
        and request['film'] == run['film'] and request['current_scene_index'] == index
        and request['target'] == package['input_document']['target'] == run['module_targets'][index]
        and operation['configuration_sha256'] == run['film_creation_configuration']['configuration_sha256']
        and version['package_sha256'] == item['module_package_sha256'] == digest(package)
        and item['module_sha256'] == module_identity(package['result']['module']))
    return version, package, operation


def _bound_scene(run, index):
    """Match final-shot plan content even when adoption allocates new scene IDs."""
    _, mapping, scene, _ = next(row for row in _mapping(run).values() if row[0] == index)
    project_plan = run['frozen']['joint_plan']
    storyboard = project_plan['scene_adaptation'].get('storyboard_shots', ())
    return dict(
        mapping={key: value for key, value in mapping.items() if key != 'project_scene_id'},
        joint_plan={key: value for key, value in scene['joint_plan'].items()
                    if key not in {'version_id', 'visual_binding_sha256'}},
        storyboard=[shot for shot in storyboard if shot['shot_id'] in mapping['shot_ids']],
        audio_input=scene['audio_input'])


def resolve_final_cut(creation, db, run, *, source_run_id, author_request):
    """Check both production journals and derive one final cut placement."""
    source = _run(db, source_run_id, run['owner'], run['project_id'])
    index = len(run['items']) - 1
    require(index >= 1 and index == author_request['current_scene_index']
        and source['id'] != run['id'] and source['joint_plan_version_id'] != run['joint_plan_version_id']
        and source['status'] == 'completed' and not source['draining'] and not source['cancel_requested']
        and not source.get('blocked_reason') and source.get('draft_render_id')
        and len(source['items']) == len(run['items'])
        and source.get('renderer_mode') == run.get('renderer_mode') == 'hyperframes-film'
        and source['film_creation_configuration'] == run['film_creation_configuration']
        and source.get('library_binding') == run.get('library_binding')
        and run['film_sha256'] == digest(run['film']) and source['film_sha256'] == digest(source['film'])
        and author_request['film'] == run['film'] and author_request['film_sha256'] == run['film_sha256']
        and not run['frozen']['scenes'][index].get('spatial_review')
        and index not in run.get('shot_preview_indices', ())
        and not any(key in author_request for key in ('resource_authoring', 'resource_references'))
        and _bound_scene(source, index) == _bound_scene(run, index))
    version, package, operation = _checked_module(creation, db, source, index)
    previous_version, previous, previous_op = _checked_module(creation, db, run, index - 1)
    original = operation['request']
    scope = ('instruction', 'rendering_choices', 'rendering_qualities', 'library_binding')
    require(all(original.get(key) == author_request.get(key) for key in scope)
        and not any(original.get(key) for key in ('resource_authoring', 'resource_references', 'base_module_version_id'))
        and author_request['predecessor_version_id'] == previous_version['id']
        and not creation._resource_records(db, run['owner'], [operation['id'], previous_op['id']]))
    source_draft = creation._read(db, 'render', source['draft_render_id'], source['owner'])
    assembly = source_draft.get('assembly_manifest') or {}
    sources = assembly.get('sources', ())
    require(source_draft['project_id'] == run['project_id']
        and source_draft['status'] == 'completed' and source_draft['stop_proven'] is True
        and not source_draft['cancel_requested']
        and source_draft['snapshot_sha256'] == source['render_snapshot_sha256']
        and source_draft['request']['production_run_id'] == source_run_id
        and source_draft['request_sha256'] == digest(source_draft['request'])
        and source_draft['request']['module_version_ids'] == [item['module_version_id'] for item in source['items']]
        and assembly.get('sha256') == digest({key: value for key, value in assembly.items() if key != 'sha256'})
        and assembly.get('snapshot_sha256') == source_draft['snapshot_sha256']
        and len(sources) == index + 1)
    rendered_source = sources[index]
    require(
        assembly.get('module_sha256', {}).get(package['result']['module']['module_id'])
                == source['items'][index]['module_sha256']
        and rendered_source['package_sha256'] == version['package_sha256']
        and rendered_source['scene_id'] == version['scene_id']
        and 'cut_placement' not in rendered_source)
    offer = creation._spatial_offer(author_request, creation.runtime_capabilities)
    document = package['input_document']
    assets = creation._assets_for_operations(db, run['owner'], [operation['id'], previous_op['id']])
    require(document['constraints']['spatial_rendering'] == offer
        and all(name in assets and hashlib.sha256(assets[name]).hexdigest() == checksum
                for name, checksum in document['assets'].items()))
    target = author_request['target']
    receipt = dict(schema=SCHEMA, source_run_id=source_run_id, source_candidate_id=source['joint_plan_version_id'],
        source_render_id=source_draft['id'], source_snapshot_sha256=source_draft['snapshot_sha256'],
        source_operation_id=operation['id'], source_version_id=version['id'], source_scene_id=version['scene_id'],
        source_package_sha256=version['package_sha256'], source_film_sha256=source['film_sha256'],
        target_run_id=run['id'], target_candidate_id=run['joint_plan_version_id'], target_index=index,
        target_scene_id=run['items'][index]['scene_id'], target_film_sha256=run['film_sha256'],
        target_predecessor_version_id=previous_version['id'],
        target_predecessor_package_sha256=previous_version['package_sha256'], target=deepcopy(target),
        target_author_request_sha256=digest(author_request), target_author_revision=author_request['expected_revision'])
    receipt['sha256'] = digest(receipt)
    module, _ = place_final_cut(package, previous, film=run['film'], film_sha256=run['film_sha256'],
                                target=target, run_id=run['id'], receipt=receipt)
    return receipt, version, package, module


def admit_final_cut(creation, db, owner, project_id, render_request):
    """Recheck a placement against the journal before using it in a renderer."""
    from .production_run_store import ProductionRunStore

    receipt = render_request['final_cut_placement']
    require(type(receipt) is dict)
    run = _run(db, render_request['production_run_id'], owner, project_id)
    index = len(run['items']) - 1
    require(index >= 1 and run['items'][index].get('cut_placement') == receipt
        and run.get('reuse_staged_final_cut_from_run_id') == receipt.get('source_run_id')
        and render_request['film'] == run['film'] and render_request['film_sha256'] == run['film_sha256']
        and render_request['module_targets'] == run['module_targets']
        and render_request['module_version_ids'] == [item['module_version_id'] for item in run['items']])
    request = ProductionRunStore._film_module_request(run, index, receipt['target_author_revision'])
    verified, version, package, module = resolve_final_cut(
        creation, db, run, source_run_id=receipt['source_run_id'], author_request=request)
    require(verified == receipt and run['items'][index]['module_version_id'] == version['id']
        and run['items'][index]['module_package_sha256'] == version['package_sha256']
        and run['items'][index]['module_sha256'] == module_identity(module))
    return version, package


def place_final_cut(package, previous, *, film, film_sha256, target, run_id, receipt):
    """Project verified source bytes for assembly, preserving their original Worker receipt."""
    document, result = package['input_document'], package['result']
    source_film = document['film_context']['film']
    source_module = result['module']
    incoming = result['incoming_boundary']
    source_boundary = incoming['boundary'] if incoming else None
    source_previous = document['film_context']['predecessor']
    target_previous = previous['result']['module']
    require(len(film['scenes']) >= 2 and len(source_film['scenes']) == len(film['scenes']))
    from_scene, to_scene = film['scenes'][-2:]
    require(receipt.get('schema') == SCHEMA
        and receipt.get('sha256') == digest({key: value for key, value in receipt.items() if key != 'sha256'})
        and receipt.get('target_run_id') == run_id and receipt.get('target_film_sha256') == film_sha256
        and receipt.get('target_scene_id') == to_scene['scene_id']
        and receipt.get('target_index') == document['film_context']['current_scene_index'] == len(film['scenes']) - 1
        and receipt.get('source_film_sha256') == document['film_context']['film_sha256'] != film_sha256
        and receipt.get('source_scene_id') == source_module['scene_id']
        and receipt.get('source_package_sha256') == digest(package)
        and receipt.get('target_predecessor_package_sha256') == digest(previous)
        and receipt.get('target') == target
        and previous['input_document']['film_context']['film'] == film
        and previous['input_document']['film_context']['film_sha256'] == film_sha256
        and previous['input_document']['film_context']['current_scene_index'] == len(film['scenes']) - 2
        and comparable_film(source_film) == comparable_film(film))
    require(source_previous is not None and source_boundary is not None and source_boundary['objects'] == []
        and source_boundary['transition'] is None and incoming['transition_module'] is None
        and source_boundary['at_frame'] == round(to_scene['start_seconds'] * document['constraints']['fps'])
        and source_previous['module']['states']['exit'] == target_previous['states']['exit']
        and not (set(target_previous['states']['exit']) & set(source_module['states']['entry'])))

    module = deepcopy(source_module)
    # Original paths and namespace remain available inside the same isolated realm.
    # Restore source identities for the three lifecycle exports on the same frame grid.
    source_context = {key: source_module[key] for key in ('module_id', 'scene_id', 'film_sha256')}
    entry = f'modules/{module["namespace"]}/placed-source-{receipt["sha256"][:16]}.mjs'
    require(entry.casefold() not in {key.casefold() for key in module['files']})
    wrapper = (
        f'import * as source from {json.dumps("/project/" + source_module["entry"])};\n'
        f'const original = Object.freeze({json.dumps(source_context, sort_keys=True)});\n'
        'const restore = context => Object.freeze({...context, ...original});\n'
        'export function mount(root, context) { return source.mount(root, restore(context)); }\n'
        'export function renderAt(context) { return source.renderAt(restore(context)); }\n'
        'export function dispose() { return source.dispose(); }\n')
    module.update(entry=entry, module_id=target['module_id'], scene_id=to_scene['scene_id'], film_sha256=film_sha256)
    module['files'][entry] = wrapper
    module['files_sha256'][entry] = hashlib.sha256(wrapper.encode()).hexdigest()
    boundary = dict(schema=BOUNDARY_SCHEMA, from_scene_id=from_scene['scene_id'], to_scene_id=to_scene['scene_id'],
        from_module_sha256=module_identity(target_previous), to_module_sha256=module_identity(module),
        at_frame=source_boundary['at_frame'], objects=[], transition=None)
    return module, boundary
