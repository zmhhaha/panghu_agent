"""Bounded authenticated worker transport; no redirects or inherited proxy."""
from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from .contracts import (MAX_ARTIFACT_BYTES, MAX_INPUT_BYTES, MAX_INPUT_METADATA_BYTES, ExecutionControl,
                        ExecutionEnvelope, StagedInputFile, ProfilePolicy, ServiceError, WorkerResult, canonical_bytes)


# One bounded inline payload for source+checkpoint or result, plus metadata.
MAX_WORKER_WIRE_BYTES = ((MAX_ARTIFACT_BYTES + 2) // 3) * 4 + 8 * 1024 * 1024


@dataclass(frozen=True)
class WorkerEndpoint:
    base_url: str
    token: str = field(repr=False)
    receipt_key: bytes = field(repr=False)
    engine: str = 'pi'

    def __post_init__(self):
        p = urlsplit(self.base_url)
        if (p.scheme not in {'http', 'https'} or not p.hostname or p.username or p.password
                or p.path not in {'', '/'} or p.query or p.fragment
                or self.engine not in {'pi', 'hermes'}
                or len(self.token.encode()) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in self.token)
                or len(self.receipt_key) < 32):
            raise ValueError('Invalid trusted Worker endpoint')


class RemoteWorkerAdapter:
    """One assigned Worker capsule. Provisioning capsules belongs to the host.

    start is never automatically retried. inspect may reconcile a lost response
    using the already persisted attempt id; it cannot create a second execution.
    """
    def __init__(self, endpoint: WorkerEndpoint, *, client: httpx.Client | None = None):
        self.endpoint = endpoint
        self.receipt_key = endpoint.receipt_key
        self._client = client or httpx.Client(timeout=5, trust_env=False, follow_redirects=False)

    def _json(self, method: str, path: str, body=None, *, content=None, limit=MAX_WORKER_WIRE_BYTES, timeout=None):
        try:
            with self._client.stream(method, self.endpoint.base_url.rstrip('/') + path,
                                     headers={'Authorization': 'Bearer ' + self.endpoint.token,
                                              'Accept-Encoding': 'identity',
                                              **({'Content-Type': 'application/octet-stream'} if content is not None else {})},
                                     **({'content': content} if content is not None else {'json': body}),
                                     **({'timeout': timeout} if timeout is not None else {}),
                                     follow_redirects=False) as response:
                if response.status_code == 404:
                    raise ServiceError('worker_execution_missing', 404)
                if response.status_code not in {200, 201, 202}:
                    raise ServiceError('worker_request_rejected', 503)
                if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                    raise ServiceError('worker_protocol_invalid', 503)
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise ServiceError('worker_response_too_large', 503)
                    chunks.append(chunk)
            import json
            value = json.loads(b''.join(chunks))
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except ServiceError:
            raise
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError, TypeError):
            raise ServiceError('worker_transport_unavailable', 503) from None

    def ready(self, policy: ProfilePolicy | None = None) -> bool:
        try:
            c = self._json('GET', '/v1/capabilities')
            if c.get('ready') is not True or c.get('engine') != self.endpoint.engine:
                return False
            return policy is None or (policy.matches(c)
                    and (not policy.supports_inputs or c.get('supports_inputs') is True))
        except ServiceError:
            return False

    def close(self):
        self._client.close()

    def start(self, envelope: ExecutionEnvelope):
        if isinstance(envelope, ExecutionControl):
            raise ServiceError('worker_admission_identity_required', 409)
        return self._json('PUT', f'/v1/executions/{envelope.attempt_id}', envelope.model_dump())

    def begin_staging(self, envelope: ExecutionEnvelope):
        if (not isinstance(envelope, ExecutionEnvelope) or not envelope.inputs
                or not all(isinstance(file, StagedInputFile) for file in envelope.inputs)
                or len(canonical_bytes(envelope.model_dump())) > MAX_INPUT_METADATA_BYTES):
            raise ServiceError('invalid_inputs', 422)
        return self._json('PUT', f'/v1/staged-inputs/{envelope.attempt_id}', envelope.model_dump(),
                          limit=1024 * 1024, timeout=60)

    def staging_status(self, envelope):
        return self._json('GET', f'/v1/staged-inputs/{envelope.attempt_id}', limit=1024 * 1024)

    def renew_staging(self, envelope, lease_expires_at):
        return self._json('POST', f'/v1/staged-inputs/{envelope.attempt_id}/lease',
                          dict(fence=envelope.fence, lease_expires_at=lease_expires_at), limit=4096)

    def upload_staged_input(self, envelope, index, content):
        if type(content) is not bytes or len(content) > min(envelope.max_input_bytes, MAX_INPUT_BYTES):
            raise ServiceError('input_size_limit', 413)
        return self._json('PUT', f'/v1/staged-inputs/{envelope.attempt_id}/{index}',
                          content=content, limit=4096, timeout=60)

    def inspect(self, envelope: ExecutionEnvelope):
        return self._json('GET', f'/v1/executions/{envelope.attempt_id}')

    def renew(self, envelope: ExecutionEnvelope, lease_expires_at: float):
        return self._json('POST', f'/v1/executions/{envelope.attempt_id}/lease',
                          dict(fence=envelope.fence, lease_expires_at=lease_expires_at))

    def cancel(self, envelope: ExecutionEnvelope):
        return self._json('POST', f'/v1/executions/{envelope.attempt_id}/cancel', {})

    def events(self, envelope: ExecutionEnvelope, after: int = 0, limit: int = 100):
        if (type(after) is not int or not 0 <= after <= 500
                or type(limit) is not int or not 1 <= limit <= 100):
            raise ValueError('Invalid bounded Worker event cursor')
        return self._json('GET', f'/v1/executions/{envelope.attempt_id}/events?after={after}&limit={limit}')

    def result(self, envelope: ExecutionEnvelope) -> WorkerResult:
        try:
            return WorkerResult.model_validate(self._json('GET', f'/v1/executions/{envelope.attempt_id}/result'))
        except ValueError:
            raise ServiceError('worker_result_invalid', 503) from None
