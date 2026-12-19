"""Frozen layer programs and evidence-bound transform revisions."""
from copy import deepcopy
from hashlib import sha256
import json

from agent_service.contracts import digest, ServiceError
from .production_layers import ProductionLayerStore, require
from .production_compositor import render, transform


def prepare(store, run, row, evidence):
    from .production_animatic import ProductionAnimaticStore
    from .production_layer_producers import create_program_layers, planned_layers

    item = run['items'][row['index']]
    owner, pid = row['owner'], row['project_id']
    original = item.get('overlay')
    repair = row.get('layer_repair')
    replacement = None
    if not repair and (original or item.get('layers_disabled') or row.get('baseline_id')):
        return original
    layers = ProductionLayerStore(store)
    if repair:
        require(original and original['sha256'] == repair['base'], 'production_overlay_changed', 409)
        request = deepcopy(original['layer_request'])
        manifest = layers.composition(owner, pid, request['shot'])
        require(digest(manifest['layers']) == original['layers_digest'], 'production_layer_revision_changed', 409)
        if 'slot' in repair:
            from .production_layer_team import redraw
            from .production_layer_producers import produce
            actor,receipt = redraw(store, run, item, repair)
            prefab = produce(ProductionAnimaticStore(store),owner,pid,dict(engine=actor['engine'],
                code=actor['code'],width=1280,height=720,frame_count=manifest['shot_frame_count']))
            name = repair['layer_id']
            replacement = dict(layer_id=name,old=original['reusable'][name]['cache_key'],
                               new=prefab['cache_key'])
            row['redrawn_actor'] = dict(slot=repair['slot'], actor=actor, receipt=receipt)
        else:
            track = request.setdefault('tracks', {}).setdefault(repair['layer_id'], {})
            track['keys'] = repair['keys']
    else:
        program = planned_layers(run, item)
        if not program:
            return None
        count = evidence['shot_end_frame'] - evidence['shot_start_frame']
        shot = dict(run_id=run['id'], scene_id=item['scene_id'], shot_id=item['scene_id'],
                    version_id=row['version_id'], input_sha256=item['module_sha256'])
        records = create_program_layers(layers, ProductionAnimaticStore(store), owner, pid, shot, program, count)
        request = dict(shot=shot, start_frame=0, end_frame=count, revision_id=None)
        manifest = layers.composition(owner, pid, shot)
        require(len(manifest['layers']) == len(records), 'production_layer_revision_changed', 409)
    data = render(layers, owner, pid, request, transparent=True, replacement=replacement)
    require(layers.composition(owner, pid, request['shot'])['layers'] == manifest['layers'],
            'production_layer_revision_changed', 409)
    sha = sha256(data).hexdigest()
    with store.transaction() as db:
        db.execute('CREATE TABLE IF NOT EXISTS production_overlays (owner TEXT, project_id TEXT, sha256 TEXT, '
                   'data BLOB, PRIMARY KEY(owner,project_id,sha256))')
        db.execute('INSERT OR IGNORE INTO production_overlays VALUES(?,?,?,?)', (owner, pid, sha, data))
    reusable = {}
    for layer in manifest['layers']:
        for dep in layer['dependencies']:
            if layer['visible'] and dep['kind'] == 'resource' and dep['id'].startswith('prefab:'):
                name = layer['layer_id']
                reusable[name] = dict(cache_key=dep['id'][7:], track=request.get('tracks', {}).get(name, {}),
                                      frame_range=layer['frame_range'])
    if replacement:
        reusable[replacement['layer_id']]['cache_key'] = replacement['new']
    return dict(sha256=sha, source=digest([request,replacement]), version_id=row['version_id'],
                references={}, reusable=reusable, parameters_sha256=digest(reusable),
                layer_request=None if replacement else request, layers_digest=digest(manifest['layers']),
                start_frame=evidence['shot_start_frame'] + request['start_frame'],
                end_frame=evidence['shot_start_frame'] + request['end_frame'])


def target(overlay, preview, issues, team=None):
    if not overlay or not overlay.get('layer_request') or overlay['sha256'] != preview.get('overlay_sha256'):
        return None
    request = overlay['layer_request']
    start = overlay['start_frame'] - request['start_frame']
    for issue in sorted(issues, key=lambda i: i.get('severity') != 'major'):
        try:
            patch = json.loads(issue.get('change_target', ''))
            if team and type(patch) is dict and set(patch)=={'layer_id','redraw'} and patch['redraw'] is True:
                name = patch['layer_id']
                slot = next((n for n,a in enumerate(team['program'])
                    if name == f"{a['role']}-{a['engine']}-{n}"),None)
                if slot is not None and name in overlay['reusable'] and issue.get('problem'):
                    span = overlay['reusable'][name]['frame_range']
                    frames = [round(f['absolute_seconds']*24)-start for f in issue['frames']
                              if f['frame_id'] in issue['frame_ids']]
                    if frames and all(max(span['start_frame'],request['start_frame']) <= n <
                            min(span['end_frame'],request['end_frame']) for n in frames):
                        return dict(base=overlay['sha256'],layer_id=name,slot=slot,
                                    problem=issue['problem'],frames=frames)
                continue
            if type(patch) is not dict or set(patch) != {'layer_id', 'keys'}:
                continue
            name, keys = patch['layer_id'], patch['keys']
            layer = overlay['reusable'][name]
            transform(keys, 0)
            lo = max(request['start_frame'], layer['frame_range']['start_frame'])
            hi = min(request['end_frame'], layer['frame_range']['end_frame'])
            if not lo <= keys[0][0] <= keys[-1][0] < hi or keys == layer['track'].get('keys'):
                continue
            if any(f['frame_id'] in issue['frame_ids'] and lo <= round(f['absolute_seconds']*24)-start < hi
                   for f in issue['frames']):
                return dict(base=overlay['sha256'], layer_id=name, keys=keys)
        except (ServiceError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            continue
    return None
