"""Producer for the private speech queue. No secrets or upstream bodies in errors."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re

import httpx

from agent_service.contracts import ServiceError
from .speech import inspect_wav, _origin_prefix

MODEL = 'Qwen3-TTS-12Hz-1.7B-CustomVoice'
VOICES = ['Serena', 'Vivian', 'Dylan', 'Uncle_Fu', 'Eric', 'Ryan', 'Aiden', 'Ono_Anna', 'Sohee']
_INTERNAL = 'http://panghu-gpu-worker.video-workbench.svc.cluster.local:8756'
_AUDIO_LIMIT = 44 + 60 * 24000 * 2
_JOB = re.compile('[0-9a-f]{32}')


def _settings():
    try:
        url = _origin_prefix(os.environ['GPU_WORKER_URL'])
        if url != _INTERNAL and not url.startswith('https://'):
            raise ValueError()
        with Path(os.environ['GPU_PRODUCER_TOKEN_FILE']).open('rb') as source:
            raw = source.read(512)
        token = raw.decode('ascii').strip()
        if len(raw) == 512 or not re.fullmatch('[!-~]{32,256}', token):
            raise ValueError()
    except (KeyError, OSError, ValueError):
        raise ServiceError('gpu_queue_unconfigured', 503) from None
    return url, token


def configured() -> bool:
    try:
        _settings()
    except ServiceError:
        return False
    return True


def _fetch(client, path, *, payload=None, audio=False):
    limit = _AUDIO_LIMIT if audio else 8192
    with client.stream('POST' if payload else 'GET', path, json=payload) as response:
        status = response.status_code
        if status in (408, 429) or status >= 500:
            raise ServiceError('gpu_queue_unavailable', 503)
        if status == 409:
            raise ServiceError('gpu_queue_request_conflict', 409)
        if status in (401, 403):
            raise ServiceError('gpu_queue_unauthorized', 502)
        if status == 404:
            raise ServiceError('gpu_queue_job_missing', 409)
        if status == 422:
            raise ServiceError('gpu_queue_input_rejected', 422)
        if (status != (202 if payload else 200)
                or response.headers.get('content-encoding', 'identity') != 'identity'
                or response.headers.get('content-type', '').split(';')[0] !=
                ('audio/wav' if audio else 'application/json')):
            raise ValueError()
        buf = bytearray()
        for part in response.iter_bytes(chunk_size=16384):
            if len(buf) + len(part) > limit:
                raise ValueError()
            buf.extend(part)
        return bytes(buf) if audio else json.loads(buf)


def exchange(*, request_id: str, text: str, speaker: str, job_id: str | None,
             instruction: str = '', seed: int = 42) -> dict:
    """Submit exactly the frozen inputs, or poll a previously bound job once."""
    if job_id is not None and not _JOB.fullmatch(job_id):
        raise ServiceError('gpu_queue_job_invalid', 409)
    url, token = _settings()
    try:
        with httpx.Client(base_url=url + '/v1/', timeout=6, follow_redirects=False, trust_env=False,
                          headers={'Authorization': 'Bearer ' + token, 'Accept-Encoding': 'identity'}) as client:
            if job_id is None:
                task = dict(model=MODEL, speaker=speaker, text=text, instruction=instruction, seed=seed)
                job = _fetch(client, 'jobs', payload=dict(request_id=request_id, task=task))
            else:
                job = _fetch(client, 'jobs/' + job_id)
            key, state = job['job_id'], job['state']
            if (not _JOB.fullmatch(key) or job['request_id'] != request_id or (job_id and key != job_id)
                    or state not in ('queued', 'running', 'completed', 'failed')):
                raise ValueError()
            result = {'job_id': key, 'state': state}
            if state == 'failed':
                errors = ('lease_expired', 'audio_invalid', 'gpu_error', 'gpu_not_ready', 'synthesis_failed')
                result['error'] = job['error'] if job.get('error') in errors else 'synthesis_failed'
            if state == 'completed':
                data = _fetch(client, 'jobs/' + key + '/audio', audio=True)
                if hashlib.sha256(data).hexdigest() != job['audio_sha256']:
                    raise ServiceError('gpu_queue_audio_mismatch', 502)
                info = inspect_wav(data, max_bytes=_AUDIO_LIMIT, max_duration_seconds=60)
                if ((info.sample_rate, info.channels, info.sample_width) != (24000, 1, 2)
                        or info.duration_seconds != job['duration_seconds']
                        or len(data) != 44 + 2 * info.frame_count):
                    raise ServiceError('gpu_queue_audio_mismatch', 502)
                result['data'] = data
            return result
    except httpx.HTTPError:
        raise ServiceError('gpu_queue_unavailable', 503) from None
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ServiceError('gpu_queue_invalid_response', 502) from None
