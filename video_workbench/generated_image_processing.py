"""One durable proxy operation at a time, with no PNG bytes in the resource ledger."""
import base64
from copy import deepcopy
import hashlib
from io import BytesIO
import re

import httpx
from PIL import Image
from agent_service.contracts import ServiceError, digest
from .generated_image_store import inspect_png
from .resource_plan import require

OPERATIONS = ('cutout', 'upscale', 'depth')
REVISION = 'isnet-realesrgan2-depthanything-v2-small-1'
_JOB = re.compile(r'[0-9a-f]{32}')


def validate_actions(values):
    ops = values['postprocess']
    require(type(ops) is list and ops and ops == [op for op in OPERATIONS if op in ops]
            and max(values['width'], values['height']) <= 768, 'image_postprocess_invalid')


def dimensions(info, values):
    factor = 2 if 'upscale' in values.get('postprocess', ()) else 1
    return all(info[k] == factor * values[k] for k in ('width', 'height'))


def _request(task, operation, source):
    return 'video-fx-' + digest([REVISION, task['request_sha256'], operation, source['sha256']])


def _verify(data, op, source, transparent):
    info = inspect_png(data)
    factor = 2 if op == 'upscale' else 1
    require(all(info[k] == factor * source[k] for k in ('width', 'height')), 'image_dimensions_invalid')
    with Image.open(BytesIO(data)) as im:
        if op == 'depth':
            require(im.mode == 'L' and 'transparency' not in im.info and im.getextrema()[0] < im.getextrema()[1],
                    'image_depth_invalid')
        elif op == 'cutout' or transparent:
            require(im.mode == 'RGBA' and im.getchannel('A').getextrema()[1] > 0, 'image_alpha_invalid')
        else:
            require(im.mode in ('RGB', 'RGBA'), 'image_upscale_invalid')
    return info


def _read(adapter, task, info):
    data = adapter.images.read(task['owner'], task['project_id'], info['sha256'])
    require(inspect_png(data) == info, 'image_source_changed', 409)
    return data


def resolved(adapter, task, previous):
    """Rebuild the exact final and auxiliary assets from persisted operation receipts."""
    chain = previous['processing']
    actions = task['inputs']['postprocess']
    require(len(chain['steps']) == len(actions) and 'pending' not in chain
            and chain['original']['sha256'] == previous['image_sha256'], 'image_processing_incomplete')
    primary = chain['original']
    extras = dict(postprocess=actions)
    for op, step in zip(actions, chain['steps']):
        source = chain['original'] if op == 'depth' else primary
        require(step['operation'] == op and step['request_id'] == _request(task, op, source)
                and step['source_sha256'] == source['sha256'] and _JOB.fullmatch(step['job_id']),
                'image_processing_mismatch')
        if op == 'depth':
            extras['depth_png'] = step['png']
            _read(adapter, task, step['png'])
        else:
            primary = step['png']
    _read(adapter, task, primary)
    return primary, extras


def advance(adapter, task, previous, cancel, finish):
    """Poll only known jobs on cancellation. Replay a lost POST using its original input digest."""
    receipt = dict(previous, status='cancelling' if cancel else 'running', stop_proven=False)
    receipt.pop('error', None)
    chain = receipt['processing'] = deepcopy(previous['processing'])
    steps = chain['steps']
    actions = task['inputs']['postprocess']
    pending = chain.get('pending')
    if cancel and pending is None:
        return dict(receipt, status='cancelled', stop_proven=True)
    if len(steps) == len(actions):
        try:
            primary, extras = resolved(adapter, task, previous)
            return dict(receipt, status='completed', stop_proven=True, output=finish(primary, extras))
        except (ServiceError, ValueError, OSError):
            return dict(receipt, status='failed', stop_proven=True, error='image_processing_mismatch')
    if pending is None and not adapter.postprocess:
        return dict(receipt, status='failed', stop_proven=True, error='image_postprocess_disabled')
    op = actions[len(steps)]
    source = chain['original'] if op == 'depth' or not steps else steps[-1]['png']
    request = _request(task, op, source)
    if pending is None:
        pending = chain['pending'] = dict(operation=op, request_id=request, source_sha256=source['sha256'])
    key = pending.get('job_id')
    if cancel and not key:
        return dict(receipt, error='image_stop_unproven')
    try:
        require(pending['operation'] == op and pending['request_id'] == request
                and pending['source_sha256'] == source['sha256'], 'image_processing_mismatch')
        if key:
            require(_JOB.fullmatch(key), 'image_job_binding_mismatch')
            job = adapter._fetch('/' + key)
        else:
            try:
                data = _read(adapter, task, source)
                require(len(data) <= 4 * 1024 * 1024, 'image_source_too_large')
            except (ServiceError, ValueError, OSError):
                if 'pending' in previous['processing']:
                    return dict(receipt, error='image_stop_unproven')
                return dict(receipt, status='failed', stop_proven=True, error='image_source_invalid')
            if adapter._context(task)[1]:
                if 'pending' not in previous['processing']:
                    chain.pop('pending')
                    return dict(receipt, status='cancelled', stop_proven=True)
                return dict(receipt, status='cancelling', error='image_stop_unproven')
            job = adapter._fetch(body=dict(operation=op, request_id=request,
                                           image_base64=base64.b64encode(data).decode('ascii')))
        require(type(job) is dict and job.get('request_id') == request and job.get('operation') == op
                and type(job.get('job_id')) is str and _JOB.fullmatch(job['job_id'])
                and (not key or job['job_id'] == key), 'image_job_binding_mismatch', 502)
        pending['job_id'] = job['job_id']
        if not key or job.get('state') in ('queued', 'running'):
            return receipt
        if type(job.get('attempts')) is not int or job['attempts'] != 1 or job.get('error') == 'lease_expired':
            return dict(receipt, error='image_stop_unproven')
        if job.get('state') == 'failed':
            return dict(receipt, status='cancelled' if cancel else 'failed',
                        stop_proven=True, error='image_postprocess_failed')
        require(job.get('state') == 'completed', 'image_stop_unproven')
        if cancel or adapter._context(task)[1]:
            return dict(receipt, status='cancelled', stop_proven=True)
        sha = job.get('image_sha256')
        require(type(sha) is str and re.fullmatch('[a-f0-9]{64}', sha) and pending.get('sha256', sha) == sha,
                'image_digest_invalid')
        pending['sha256'] = sha
        data = adapter._fetch('/' + key + '/image', png=True)
        require(hashlib.sha256(data).hexdigest() == sha, 'image_download_digest_mismatch')
        try:
            info = _verify(data, op, source, 'cutout' in actions)
        except (ServiceError, ValueError, OSError):
            return dict(receipt, status='failed', stop_proven=True, error='image_postprocess_invalid')
        if adapter._context(task)[1]:
            return dict(receipt, status='cancelled', stop_proven=True)
        saved = adapter.images.put(task['owner'], task['project_id'], data)
        require(all(saved[k] == info[k] for k in info), 'image_store_mismatch')
        steps.append(dict(chain.pop('pending'), png=info))
        return receipt
    except (ServiceError, httpx.HTTPError, ValueError, OSError, RecursionError):
        return dict(receipt, error='image_postprocess_unconfirmed')
