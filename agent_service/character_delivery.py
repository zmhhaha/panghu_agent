"""Join signed, attempt-local drawing observations to completed transport records.

Only the trusted Worker sees the preview socket; only control has the proxy
ledger. No scene code, image bytes, artist statements or credentials are copied.
"""
from collections import defaultdict
from hashlib import sha256
import json
import re

from .contracts import ServiceError


KEY = '_canvas_character_views_v1'
SHA = re.compile(r'[a-f0-9]{64}')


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
    _require(envelope.profile_revision == '2' and character_study(preview.context))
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


def _check_views(manifest, source, receipt, envelope):
    batches = _observations(receipt, envelope)
    final = manifest['output_sha256']
    views = manifest['views']
    _require(SHA.fullmatch(final) and type(views) is list and 2 <= len(views) <= 4)
    seen = set()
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
    _require(seen == {'study', 'scene'})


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
        if not character_study(context):
            _require(KEY not in (usage or {}))
            return
        manifest = (usage or {})[KEY]
        _require(manifest['input_sha256'] == checksum)
        artifact = next(f for f in files if f['name'] == RESULT_NAME)
        result = json.loads(artifact['content'])
        _require(result['input_sha256'] == checksum)
        path = art_paths(context)['character']
        source = sha256(result['module']['files'][path].encode()).hexdigest()
        _check_views(manifest, source, image_evidence_for_job(store, job), envelope)
    except (KeyError, ValueError, TypeError, StopIteration, AttributeError, RecursionError):
        raise ServiceError('film_character_delivery_unverified', 409) from None
