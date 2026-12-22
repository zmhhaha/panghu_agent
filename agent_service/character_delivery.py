"""Join signed, attempt-local drawing observations to completed transport records.

Only the trusted Worker sees the preview socket. Control joins signed image
batches to the proxy ledger before retaining final views in private storage.
"""
from collections import defaultdict
import base64
from hashlib import sha256
import json
import math
import re

from .contracts import ServiceError
from .film_pose import POSE_ASSET, pose_required, validate_pose_report


KEY = '_canvas_character_views_v1'
SHA = re.compile(r'[a-f0-9]{64}')


def without_views(usage):
    """The signed transport can carry pixels. The ordinary job journal never does."""
    if isinstance(usage, dict) and KEY in usage:
        return {k:v for k,v in usage.items() if k != KEY}
    return usage


def _require(condition):
    if not condition:
        raise ServiceError('film_character_delivery_unverified', 409)


def host_usage(driver, envelope, usage):
    """Called after verify_final, before the Worker signs and releases the context."""
    _require(KEY not in (usage or {}))
    profile = getattr(getattr(driver, 'runtime', None), 'profile', None)
    preview = getattr(profile, '_film_preview', None)
    manifest = getattr(preview, 'character_receipt', None)
    if manifest is None:
        return usage
    from .profiles.video_animation_film_module_mixed_contract import character_study
    from .profiles.video_animation_film_module_mixed import FILM_PREVIEW_REVISIONS
    _require(envelope.profile_revision in FILM_PREVIEW_REVISIONS
             and (character_study(preview.context) or preview.context['constraints'].get('online_characters')))
    return {**(usage or {}), KEY: dict(manifest, input_sha256=envelope.task['input_sha256'])}


def _observations(receipt, envelope):
    _require(receipt['schema'] == 'agent-model-image-evidence.v1'
             and receipt['evidence_scope'] == 'completed_upstream_transport'
             and receipt['job_id'] == envelope.job_id and receipt['attempt_id'] == envelope.attempt_id
             and receipt['request_sha256'] == envelope.request_sha256)
    groups = defaultdict(dict)
    for image in receipt['images']:
        call, item, part = (image[k] for k in ('model_request_sha256', 'input_item_index', 'part_index'))
        _require(image['model_request_completed'] is True and SHA.fullmatch(call)
                 and type(item) is int and item >= 0 and type(part) is int and part >= 0
                 and part not in groups[call, item])
        groups[call, item][part] = image['sha256'] if image['media_type'] == 'image/jpeg' else None
    # History replay in a later model turn must not multiply one tool result.
    # Require each complete ordered JPEG batch in its own input item. Identical
    # frames within a batch still consume distinct image parts.
    return {(item, tuple(parts[k] for k in sorted(parts))) for (_, item), parts in groups.items()}


def _check_views(manifest, source, receipt, envelope, windows):
    batches = _observations(receipt, envelope)
    final = manifest['output_sha256']
    views = manifest['views']
    _require(SHA.fullmatch(final) and type(views) is list and 2 <= len(views) <= 4)
    seen, painted, selected = set(), set(), []
    remaining = 3 * 1024 * 1024
    for row in views:
        frames, images = row['frames'], row['image_sha256s']
        _require(row['view'] in ('study', 'scene') and SHA.fullmatch(row['source_sha256'])
                 and SHA.fullmatch(row['output_sha256'])
                 and type(frames) is list and type(images) is list
                 and 1 <= len(frames) == len(images) <= 6
                 and all(type(n) is int and 0 <= n < 1440 for n in frames)
                 and frames == sorted(set(frames)) and all(SHA.fullmatch(s) for s in images)
                 and type(row['painted_frames']) is list
                 and all(type(n) is int and n in frames for n in row['painted_frames']))
        batch = next((b for b in batches if b[1] == tuple(images)), None)
        _require(batch is not None)
        batches.remove(batch)
        if row['source_sha256'] == source and row['painted_frames']:
            if row['view'] == 'study' or row['output_sha256'] == final:
                seen.add(row['view'])
                if row['view'] == 'scene':
                    painted.update(row['painted_frames'])
                if not windows:
                    continue  # Existing hashes-only commissions remain replayable.
                pixels = row['images']
                _require(type(pixels) is list and len(pixels) == len(images))
                for data, expected in zip(pixels, images):
                    _require(type(data) is str and len(data) <= min(174764, remaining))
                    remaining -= len(data)
                    jpeg = base64.b64decode(data, validate=True)
                    _require(len(jpeg) <= 128 * 1024 and jpeg.startswith(b'\xff\xd8\xff')
                             and jpeg.endswith(b'\xff\xd9') and sha256(jpeg).hexdigest() == expected)
                selected.append({key:row[key] for key in (
                    'view','frames','painted_frames','images','image_sha256s','output_sha256','source_sha256')})
    _require(seen == {'study', 'scene'})
    if windows:
        _require(all(painted.issuperset(required) for required in windows.values()))
        return dict(schema='canvas-character-views.v1', job_id=envelope.job_id, attempt_id=envelope.attempt_id,
            request_sha256=envelope.request_sha256, input_sha256=manifest['input_sha256'],
            output_sha256=final, source_sha256=source, windows=windows, views=selected)


def verify_delivery(store, job, envelope, usage, files):
    """Dispatcher only, after verifying the exact signed worker result and fence."""
    from .profiles.video_animation_film_module_mixed import RESULT_NAME
    from .profiles.video_animation_film_module_mixed_contract import character_study, art_paths
    from .model_proxy import image_evidence_for_job
    try:
        _require(job['job_id'] == envelope.job_id and job['attempt_id'] == envelope.attempt_id
                 and job['fence'] == envelope.fence)
        # The compact poll envelope deliberately omits inputs. Resolve only the
        # signed task, never the entire skill bundle or a worker-selected path.
        request = job['request']
        checksum = request['task']['input_sha256']
        ref = next(r for r in request['inputs'] if r['sha256'] == checksum)
        raw = store.get_input(job['tenant'], job['caller'], ref['input_id'])['content']
        _require(sha256(raw).hexdigest() == checksum)
        context = json.loads(raw)
        if not character_study(context) and not context.get('constraints', {}).get('online_characters'):
            _require(KEY not in (usage or {}))
            return
        needs_pose = pose_required(context)
        if not character_study(context) and KEY not in (usage or {}):
            _require(not needs_pose and not context.get('constraints', {}).get(
                'observed_character_calls_required'))
            return  # Frozen workers remain replayable; consumers mark the reference unknown.
        manifest = (usage or {})[KEY]
        _require(manifest['input_sha256'] == checksum)
        artifact = next(f for f in files if f['name'] == RESULT_NAME)
        result = json.loads(artifact['content'])
        _require(result['input_sha256'] == checksum)
        if not character_study(context):
            from .contracts import digest
            _require(manifest['module_sha256'] == digest(result['module']))
            if needs_pose:
                pose = manifest['pose_report']
                film = context['film_context']
                scene = film['film']['scenes'][film['current_scene_index']]
                start, end = scene['start_seconds'] * 24, scene['end_seconds'] * 24
                _require(math.isfinite(start) and math.isfinite(end)
                         and abs(start - round(start)) <= 1e-5 and abs(end - round(end)) <= 1e-5
                         and 0 <= round(start) < round(end) <= 14400
                         and round(end) - round(start) <= 1440)
                validate_pose_report(pose, round(end) - round(start), bound=True)
                _require(not pose['errors']
                         and pose['output_sha256'] == manifest['output_sha256']
                         and pose['module_sha256'] == manifest['module_sha256']
                         and pose['asset_sha256'] == context['assets'][POSE_ASSET]
                         and pose['start_frame'] == round(start) and pose['end_frame'] == round(end)
                         and result['module']['engine'] == 'canvas'
                         and POSE_ASSET in result['module']['assets'])
            sources = context['constraints']['online_characters']['sources']
            calls = manifest['calls']
            _require(len(calls) == len(sources) and {row['path'] for row in calls} == set(sources))
            batches = _observations(image_evidence_for_job(store, job), envelope)
            frames = set()
            _require(SHA.fullmatch(manifest['output_sha256']) and manifest['previews'])
            for row in manifest['previews']:
                _require(row['output_sha256'] == manifest['output_sha256']
                         and len(row['frames']) == len(row['image_sha256s'])
                         and any(batch[1] == tuple(row['image_sha256s']) for batch in batches))
                frames.update(row['frames'])
            for row in calls:
                _require(row['source_sha256'] == sha256(sources[row['path']].encode()).hexdigest()
                         and type(row['frames']) is list and row['frames'] == sorted(set(row['frames']))
                         and all(type(n) is int and n in frames for n in row['frames']))
            if context['constraints']['online_characters']['required']:
                _require(all(row['frames'] for row in calls))
            return dict(schema='canvas-character-calls.v1', job_id=envelope.job_id,
                attempt_id=envelope.attempt_id, request_sha256=envelope.request_sha256,
                **manifest)
        path = art_paths(context)['character']
        source = sha256(result['module']['files'][path].encode()).hexdigest()
        return _check_views(manifest, source, image_evidence_for_job(store, job), envelope,
                            context['art_direction'].get('character_windows'))
    except (KeyError, ValueError, TypeError, StopIteration, AttributeError, RecursionError):
        raise ServiceError('film_character_delivery_unverified', 409) from None
