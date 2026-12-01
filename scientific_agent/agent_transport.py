"""HTTP transport for the Scientific workbench's shared Agent Jobs service."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit

from .pi_client import WorkerError
from .pi_contracts import validate_task_id


MIB = 1024 * 1024


def _require(condition, code='agent_protocol_invalid', status=502):
    if not condition:
        raise WorkerError(status, code, 'Agent execution could not be verified', status >= 500)


def _json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            _require(key not in result)
            result[key] = value
        return result
    try:
        return json.loads(raw, object_pairs_hook=pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise WorkerError(502, 'agent_protocol_invalid', 'Invalid Agent service response', True) from None


def _wire(value):
    # Neutral Jobs include a finite epoch deadline; the older scientific
    # CanonicalJSON dialect deliberately excludes all floating-point values.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class WorkspaceAgentClient:
    backend = 'agent-service'

    def __init__(self, base_url='', token='', *, timeout=15, transport=None,
                 providers=('crossref', 'pubmed', 'arxiv'), max_results=10):
        if base_url:
            parsed = urlsplit(base_url)
            _require(parsed.scheme in {'http', 'https'} and bool(parsed.hostname)
                and not parsed.username and not parsed.password and not parsed.query
                and not parsed.fragment and parsed.path in {'', '/'}
                and not any(ord(c) <= 32 for c in base_url), 'configuration_missing', 503)
        _require(type(timeout) in (int, float) and 0 < timeout <= 60, 'configuration_missing', 503)
        self.base_url, self.token = base_url.rstrip('/'), token
        self.timeout, self.transport = timeout, transport
        self.providers, self.max_results = tuple(providers), max_results
        _require(self.providers and len(set(self.providers)) == len(self.providers)
            and set(self.providers) <= {'crossref', 'pubmed', 'arxiv', 'openalex', 'semantic_scholar'}
            and type(max_results) is int and 1 <= max_results <= 50, 'configuration_missing', 503)

    def _request(self, method, path, payload=None, *, raw=False, limit=MIB, headers=None):
        _require(self.base_url and type(self.token) is str and 32 <= len(self.token) <= 512
            and all(33 <= ord(c) <= 126 for c in self.token), 'configuration_missing', 503)
        request_headers = {'Authorization': 'Bearer ' + self.token, 'Accept-Encoding': 'identity',
                           'Content-Type': 'application/json'}
        request_headers.update(headers or {})
        data = payload if isinstance(payload, bytes) else (
            None if payload is None else _wire(payload).encode('utf-8'))
        try:
            if self.transport is not None:
                status, response_headers, body = self.transport(method, self.base_url + path,
                    request_headers, data, self.timeout, limit)
            else:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
                request = urllib.request.Request(self.base_url + path, data=data,
                                                  headers=request_headers, method=method)
                try:
                    response = opener.open(request, timeout=self.timeout)
                except urllib.error.HTTPError as error:
                    response = error
                with response:
                    status, response_headers = response.code, dict(response.headers)
                    body = response.read((65536 if status >= 300 else limit) + 1)
        except (OSError, urllib.error.URLError, TimeoutError):
            raise WorkerError(503, 'agent_unavailable', 'Agent service is temporarily unreachable', True) from None
        _require(type(body) is bytes and len(body) <= (65536 if status >= 300 else limit),
                 'agent_response_too_large')
        normalized_headers = {str(k).lower(): str(v) for k, v in response_headers.items()}
        _require(normalized_headers.get('content-encoding', 'identity').lower() == 'identity')
        _require(not 300 <= status < 400, 'agent_redirect_rejected')
        if not 200 <= status < 300:
            error = _json(body)
            detail = error.get('detail', {}) if isinstance(error, dict) else {}
            code = detail.get('code') if isinstance(detail, dict) else None
            if not isinstance(code, str) or re.fullmatch('[a-z][a-z0-9_]{0,79}', code) is None:
                code = 'agent_request_failed'
            raise WorkerError(status, code, 'Agent service request failed', status >= 500)
        if raw:
            return body, normalized_headers
        value = _json(body)
        _require(type(value) is dict)
        return value

    def _upload(self, name, raw):
        _require(type(raw) is bytes and len(raw) <= 16 * MIB, 'revision_input_too_large', 413)
        value = self._request('POST', '/v1/inputs?' + urlencode({'name': name}), raw,
                              headers={'Content-Type': 'application/octet-stream'})
        validate_task_id(value.get('input_id'))
        digest = hashlib.sha256(raw).hexdigest()
        _require(value.get('name') == name and value.get('size') == len(raw) and value.get('sha256') == digest)
        return {'input_id': value['input_id'], 'sha256': digest}
