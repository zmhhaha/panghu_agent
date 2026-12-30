"""Optional producer for the private shot-preview and whole-film queue.

The durable request is recorded before the first POST. An uncertain submission
is reconciled by request id, never submitted a second time. A lease expiring
does not prove that the remote renderer has exited.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time

import httpx

from agent_service.contracts import ServiceError, canonical_bytes, digest
from .speech import _origin_prefix

DEVICE = 'gpu2070super'
MAX_BYTES = 192 * 1024 * 1024
_INTERNAL = 'http://panghu-gpu-worker.video-workbench.svc.cluster.local:8756'
_PENDING = 'gpu_render_stop_unconfirmed'
_GPU_ERRORS = ('render_timeout', 'render_failed', 'input_invalid', 'result_invalid', 'render_transport_failed',
               'deadline_exceeded', 'claim_timeout', 'lease_expired')


def _failure_diagnostic(value):
    """Whitelist bounded metadata only. Evidence images remain on the device."""
    if (type(value) is not dict or value.get('schema') != 'video.render-failure.v1'
            or type(value.get('code')) is not str or not re.fullmatch('[a-z][a-z0-9_]{0,95}', value['code'])
            or value.get('stage') not in ('capture', 'encode', 'verify', 'input', 'startup', 'audio', 'export')
            or value.get('comparison') not in ('repeat', 'idle', None)):
        return None
    result = {k: value.get(k) for k in ('schema', 'code', 'stage', 'comparison', 'frame')}
    for field, limit in (('frame', 14399), ('changed_pixels', 2073600), ('max_delta', 255)):
        if field == 'frame' and value.get(field) is None:
            continue
        if field in value:
            if type(value[field]) is not int or not 0 <= value[field] <= limit:
                return None
            result[field] = value[field]
    return result


def public_failure(row):
    """A previous GPU failure is independent of the final ARM outcome."""
    route = row.get('gpu_render')
    if (type(route) is not dict or route.get('fallback') != 'failed'
            or route.get('device_id') != DEVICE or type(route.get('job_id')) is not str
            or not re.fullmatch('[a-f0-9]{32}', route['job_id'])):
        return {}
    error = route.get('error')
    failure = dict(job_id=route['job_id'], error=error if error in _GPU_ERRORS else 'render_failed')
    if detail := _failure_diagnostic(route.get('diagnostic')):
        failure['diagnostic'] = detail
    return dict(gpu_failure=failure)


def _settings():
    try:
        url = _origin_prefix(os.environ['GPU_WORKER_URL'])
        if url != _INTERNAL and not url.startswith('https://'):
            return None
        with Path(os.environ['GPU_RENDER_PRODUCER_TOKEN_FILE']).open('rb') as stream:
            raw = stream.read(512)
        token = raw.decode('ascii').strip()
        if len(raw) < 512 and re.fullmatch('[!-~]{32,256}', token):
            return url, token
    except (KeyError, OSError, ValueError, ServiceError):
        pass
    return None


def _request_id(row, snapshot):
    if 'frame_window' not in snapshot:
        return 'film-' + digest(dict(render_id=row['id'], snapshot_sha256=snapshot['sha256']))
    return 'preview-' + digest(dict(preview_id=row['id'], snapshot_sha256=snapshot['sha256']))


def validation_options(operation, snapshot, result):
    """Only a durable, verified full-film route can authorize GPU metadata."""
    route = operation.get('gpu_render')
    if not route or route.get('fallback'):
        return {}
    if ('execution_mode' in operation['request'] or 'frame_window' in snapshot
            or route.get('device_id') != DEVICE or route.get('request_id') != _request_id(operation, snapshot)
            or not re.fullmatch('[a-f0-9]{32}', route.get('job_id') or '')
            or not re.fullmatch('[a-f0-9]{64}', route.get('result_sha256') or '')
            or route.get('metadata_sha256') != digest(result)):
        raise ServiceError('gpu_render_receipt_mismatch', 409)
    return {'gpu_device_id': DEVICE}


def validate_saved_result(film, owner, child, snapshot, *, operator_receipt_sha256=None):
    """Recheck the original receipt when registering or refining a stored video."""
    from .film_render_adapter import validate_film_render_result
    runtime = snapshot['runtime_fingerprint']
    if 'gpu_provenance' not in child['result']:
        return validate_film_render_result(child['result'], snapshot, runtime_fingerprint=runtime,
                                           operator_receipt_sha256=operator_receipt_sha256)
    operation = film.operation('render', child['id'], owner)
    result = operation['result']
    base = operation.get('base_render_result', result)
    # Local overlays replace just the MP4 checksum and length after acceptance.
    if (operation['status'] != 'completed' or not operation.get('stop_proven')
            or ('base_render_result' in operation and not operation.get('overlays'))
            or result != child['result'] or result != dict(base, sha256=result['sha256'], bytes=result['bytes'])):
        raise ServiceError('gpu_render_receipt_mismatch', 409)
    checked = validate_film_render_result(base, snapshot, runtime_fingerprint=runtime,
        operator_receipt_sha256=operator_receipt_sha256, **validation_options(operation, snapshot, base))
    return dict(checked, sha256=result['sha256'], bytes=result['bytes'])


def plan(row, snapshot):
    """Called once inside the transaction that marks dispatch_started."""
    projects = os.getenv('GPU_RENDER_PROJECT_IDS', '').strip()
    if os.getenv('GPU_RENDER_DEVICE_ID') != DEVICE or not projects:
        return
    if 'frame_window' not in snapshot and (row.get('kind') != 'render'
            or 'execution_mode' in row.get('request', {}) or os.getenv('GPU_RENDER_FULL_FILM') != '1'):
        return
    try:
        allowed = json.loads(projects) if projects.startswith('[') else projects.split(',')
    except ValueError:
        return
    if projects != '*' and not any(isinstance(value, str) and value.strip() == row['project_id'] for value in allowed):
        return
    settings = _settings()
    if settings and time.time() < row['deadline_at']:
        row['gpu_render'] = dict(request_id=_request_id(row, snapshot), device_id=DEVICE,
                                 endpoint_sha256=sha256(settings[0].encode()).hexdigest())


def _status(response, route, checksum):
    if response.status_code not in (200, 202):
        raise ServiceError(_PENDING, 503)
    data = response.json()
    if (type(data) is not dict or data.get('request_id') != route['request_id']
            or data.get('device_id') != DEVICE or type(data.get('job_id')) is not str
            or not re.fullmatch('[a-f0-9]{32}', data['job_id'])
            or data.get('job_id') != route.get('job_id', data['job_id'])
            or (data.get('input_sha256') != checksum and not (
                data.get('state') == 'cancelled' and not data.get('input_sha256')))):
        raise ServiceError(_PENDING, 503)
    return data


def _download(client, job, snapshot):
    from .gpu_render_protocol import verify_result
    with client.stream('GET', 'jobs/' + job['job_id'] + '/result', timeout=60) as response:
        if response.status_code != 200:
            raise ServiceError('gpu_render_result_unavailable', 503)
        if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
            raise ServiceError('gpu_render_result_invalid', 409)
        packet = bytearray()
        for block in response.iter_bytes(65536):
            if len(packet) + len(block) > MAX_BYTES:
                raise ServiceError('gpu_render_result_invalid', 409)
            packet.extend(block)
        if not (sha256(packet).hexdigest() == response.headers.get('X-Content-SHA256')
                == job.get('result_sha256')):
            raise ServiceError('gpu_render_result_invalid', 409)
    result, raw = verify_result(snapshot, bytes(packet), DEVICE)
    if (type(result) is not dict or type(result.get('gpu_provenance')) is not dict
            or result['gpu_provenance'].get('device_id') != DEVICE
            or type(raw) is not bytes or not raw or result.get('bytes') != len(raw)
            or result.get('sha256') != sha256(raw).hexdigest()):
        raise ServiceError('gpu_render_result_invalid', 409)
    return result, raw


def render(row, snapshot, *, first, cancel, stopping, save):
    """Return verified media, or None only once ARM can own the operation."""
    route = row.get('gpu_render')
    if not route or route.get('fallback'):
        return None
    settings = _settings()
    if (not settings or route['endpoint_sha256'] != sha256(settings[0].encode()).hexdigest()
            or route['request_id'] != _request_id(row, snapshot) or route['device_id'] != DEVICE):
        raise ServiceError(_PENDING, 503)
    data = canonical_bytes(snapshot)
    checksum = sha256(data).hexdigest()
    path = 'requests/' + route['request_id']

    def fallback(reason):
        route['fallback'] = reason
        save()
        return None

    def cancelled():
        return cancel.is_set() or time.time() >= row['deadline_at']

    def check_cancelled():
        if not cancelled():
            return
        expired = time.time() >= row['deadline_at']
        if 'frame_window' in snapshot:
            code = 'production_shot_preview_timed_out' if expired else 'production_shot_preview_cancelled'
        else:
            code = 'film_render_after_deadline' if expired else 'media_render_cancelled'
        error = ServiceError(code, 409)
        error.stop_proven = True
        error.remote_state = 'timed_out' if expired else 'cancelled'
        raise error

    try:
        with httpx.Client(base_url=settings[0] + '/v1/render/', trust_env=False, timeout=10,
                headers={'Authorization': 'Bearer ' + settings[1], 'X-Device-ID': DEVICE,
                         'Accept-Encoding': 'identity'}) as client:
            if first and not cancelled():
                if len(data) > MAX_BYTES:
                    return fallback('input_too_large')
                try:
                    response = client.post('jobs', content=data, headers={
                        'Content-Type': 'application/octet-stream', 'X-Content-SHA256': checksum,
                        'X-Request-ID': route['request_id'], 'X-Timeout-Seconds': str(snapshot['timeout_seconds'])})
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    return fallback('not_connected')
                if response.status_code in (409, 429):
                    detail = response.json()
                    if type(detail) is dict and detail.get('detail') in ('device_unavailable', 'queue_full'):
                        return fallback('unavailable')
            elif cancelled():
                response = client.post(path + '/cancel')
            else:
                response = client.get(path)
                if response.status_code == 404:
                    # Fence a delayed POST before handing ownership to ARM.
                    response = client.post(path + '/cancel')
            while True:
                job = _status(response, route, checksum)
                if 'job_id' not in route:
                    route['job_id'] = job['job_id']
                    save()
                state = job.get('state')
                if job.get('stop_proven') is True and state in ('completed', 'failed', 'cancelled'):
                    check_cancelled()
                    if state != 'completed':
                        if state == 'failed':
                            if job.get('error') in _GPU_ERRORS:
                                route['error'] = job['error']
                            if detail := _failure_diagnostic(job.get('diagnostic')):
                                route['diagnostic'] = detail
                        return fallback(state)
                    try:
                        result, raw = _download(client, job, snapshot)
                    except ServiceError as error:
                        # Retry transient reads by request id. A mismatched result
                        # is terminal and must never silently rerender on ARM.
                        if error.status < 500:
                            error.stop_proven = True
                        raise
                    check_cancelled()
                    route['result_sha256'] = job['result_sha256']
                    route['metadata_sha256'] = digest(result)
                    row['gpu_provenance'] = result['gpu_provenance']
                    save()
                    return result, raw
                if stopping.wait(2):
                    raise ServiceError(_PENDING, 503)
                response = (client.post(path + '/cancel') if cancelled()
                            else client.get('jobs/' + job['job_id']))
    except (httpx.HTTPError, ValueError):
        raise ServiceError(_PENDING, 503) from None
