"""Private creation executor transport; the developer lab never owns a runtime.

The browser uses the lab's existing authenticated/CSRF-protected endpoints. The
lab forwards its trusted principal over this separately authenticated internal
connection. GET requests only read; one bounded background pump owns advances.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler


LIMITS = dict(initial_creations=1, reviews=1, creator_revisions=1, renders=2)
PREFIX = '/api/creation-runs'
MAX_JSON = 2 * 1024 * 1024
MAX_ARTIFACT = 32 * 1024 * 1024
OWNER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._@:/+-]{0,199}\Z')
RUN = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}\Z')


class CreationTransportError(ValueError):
    def __init__(self, code, status=503):
        super().__init__(code)
        self.code, self.status = code, status


def _require(value, code='animation_creation_request_invalid', status=422):
    if not value:
        raise CreationTransportError(code, status)


def _json(raw):
    def pairs(rows):
        result = {}
        for key, value in rows:
            _require(key not in result, 'animation_creation_duplicate_field', 400)
            result[key] = value
        return result
    def constant(_):
        raise CreationTransportError('animation_creation_json_invalid', 400)
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)


def _token(value):
    _require(type(value) is str and 32 <= len(value) <= 512
             and all(33 <= ord(c) <= 126 for c in value), 'animation_creation_token_invalid')
    return value


def _owner(value):
    _require(type(value) is str and OWNER.fullmatch(value), 'animation_creation_owner_invalid', 403)
    return value


def _run(value):
    _require(type(value) is str and RUN.fullmatch(value), 'animation_creation_run_invalid')
    return value


def media_byte_range(range_header, length):
    """Inclusive interval; None means ignore, (None, None) means HTTP 416."""
    match = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', range_header.strip(), re.IGNORECASE)
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()

    def bounded(value):
        digits = value.lstrip('0') or '0'
        return int(digits) if len(digits) <= len(str(length)) else length + 1

    start = bounded(first) if first else max(0, length - bounded(last))
    end = bounded(last) if first and last else length - 1
    if first and last and end < start:
        return None
    if start >= length:
        return None, None
    return start, min(end, length - 1)


def media_range_header(headers):
    # A validator requires the complete content hash. Never forward arbitrary
    # browser headers, unsupported units, duplicate or multipart ranges.
    ranges = headers.get_all('Range', [])
    if len(ranges) == 1 and not headers.get_all('If-Range', []):
        value = ranges[0].strip()
        if len(value) <= 128 and media_byte_range(value, MAX_ARTIFACT) is not None:
            return value
    return None


def _media_response(raw, range_header, status, headers):
    _require(headers.get_content_type() == 'video/mp4', 'animation_method_media_invalid', 502)
    if status == 200:
        # A rolling upgrade may still reach a server that ignores Range.
        length = len(raw)
    else:
        values = headers.get_all('Content-Range', [])
        match = re.fullmatch(r'bytes (?:[0-9]{1,8}-[0-9]{1,8}|\*)/([0-9]{1,8})', values[0]) if len(values) == 1 else None
        _require(match and int(match[1]) <= MAX_ARTIFACT, 'animation_method_range_invalid', 502)
        length = int(match[1])
    interval = media_byte_range(range_header, length)
    _require(interval is not None, 'animation_method_range_invalid', 502)
    start, end = interval
    if status == 200:
        raw = b'' if start is None else raw[start:end + 1]
    elif start is None:
        _require(status == 416 and values[0] == f'bytes */{length}' and not raw,
                 'animation_method_range_invalid', 502)
    else:
        _require(status == 206 and values[0] == f'bytes {start}-{end}/{length}' and len(raw) == end - start + 1,
                 'animation_method_range_invalid', 502)
    return raw, length, start, end


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise CreationTransportError('animation_creation_redirect_rejected', 502)


class CreationAPIClient:
    """Single-attempt fixed-origin requests; never retries a creation POST."""
    def __init__(self, base_url, token, *, timeout=30):
        parsed = urlsplit(base_url)
        _require(type(base_url) is str and parsed.scheme in {'http', 'https'} and parsed.hostname
                 and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
                 and parsed.path in ('', '/') and '\\' not in base_url
                 and not any(ord(c) <= 32 for c in base_url), 'animation_creation_origin_invalid')
        self.base_url, self._token, self.timeout = base_url.rstrip('/'), _token(token), timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _request(self, owner, method, path, body=None, *, artifact=False, response_limit=None, range_header=None):
        _require(response_limit is None or artifact and type(response_limit) is int
            and 0 < response_limit <= MAX_ARTIFACT + 2 * 1024 * 1024,
            'animation_creation_response_limit_invalid')
        headers = {'Authorization': 'Bearer ' + self._token, 'X-Animation-Creation-Owner': _owner(owner),
                   'Accept': 'application/octet-stream' if artifact else 'application/json'}
        if range_header is not None:
            _require(artifact and method == 'GET' and len(range_header) <= 128
                     and range_header == range_header.strip()
                     and media_byte_range(range_header, MAX_ARTIFACT) is not None)
            headers['Range'] = range_header
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=True, allow_nan=False).encode()
            headers['Content-Type'] = 'application/json'
        request = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                limit = response_limit if response_limit is not None else (MAX_ARTIFACT if artifact else MAX_JSON)
                raw = response.read(limit + 1)
                _require(len(raw) <= limit, 'animation_creation_response_too_large', 502)
                if range_header is not None:
                    return _media_response(raw, range_header, response.status, response.headers)
                if artifact:
                    return raw, response.headers.get_content_type()
                return _json(raw)
        except HTTPError as error:
            if range_header is not None and error.code == 416:
                with error:
                    return _media_response(error.read(1), range_header, 416, error.headers)
            # Private responses can carry task content; never forward their raw
            # body, exception text, URLs or authentication headers to a browser.
            code = 'animation_creation_request_rejected'
            try:
                value = _json(error.read(4096))
                if type(value) is dict and re.fullmatch(r'[a-z][a-z0-9_]{0,99}', str(value.get('error', ''))):
                    code = value['error']
            except (ValueError, TypeError):
                pass
            status = error.code if error.code in (400, 403, 404, 409, 410, 413, 422, 429, 503) else 502
            raise CreationTransportError(code, status) from None
        except (URLError, TimeoutError, OSError):
            raise CreationTransportError('animation_creation_executor_unavailable', 503) from None
        except (UnicodeError, json.JSONDecodeError):
            raise CreationTransportError('animation_creation_response_invalid', 502) from None

    def list(self, owner, experiment_id=None):
        query = '' if experiment_id is None else '?' + urlencode({'experiment_id': experiment_id})
        return self._request(owner, 'GET', PREFIX + query)

    def get(self, owner, run_id):
        return self._request(owner, 'GET', PREFIX + '/' + _run(run_id))

    def start(self, owner, body):
        return self._request(owner, 'POST', PREFIX, body)

    def cancel(self, owner, run_id):
        return self._request(owner, 'POST', PREFIX + '/' + _run(run_id) + '/cancel', {})

    def artifact(self, owner, run_id, version_id, kind):
        _require(version_id in {'original', 'revised'} and kind in {'media', 'source'})
        return self._request(owner, 'GET', PREFIX + '/' + _run(run_id) + '/versions/'
                             + quote(version_id) + '/' + kind, artifact=True)


class CreationPump:
    """One finite advance per active run per tick, with durable startup recovery."""
    def __init__(self, service, *, interval=1, pending=None, advance=None):
        self.interval = interval
        self.pending = pending or service.pending
        self.advance = advance or service.advance
        self.stopping, self.wake = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name='animation-creation')

    def start(self):
        self.thread.start()

    def notify(self):
        self.wake.set()

    def _run(self):
        while not self.stopping.is_set():
            try:
                pending = self.pending(limit=100)
            except Exception:
                pending = []
            for row in pending:
                if self.stopping.is_set():
                    break
                try:
                    self.advance(row['owner'], row['id'])
                except Exception:
                    # A transport exception never authorizes another key or
                    # render. The durable service reconciles the same claim.
                    pass
            self.wake.wait(self.interval)
            self.wake.clear()

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join(timeout=5)


class CreationHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, service, token, *, host='127.0.0.1', port=0, pump=True, method_service=None,
                 film_resource_service=None, film_review_service=None, picture_service=None, video_learning_service=None,
                 scene_space_service=None, sampling_transport=None, close_callbacks=()):
        self.service, self._token = service, _token(token)
        self.pump = CreationPump(service) if pump else None
        self.method_service = method_service
        self.method_pump = CreationPump(method_service) if pump and method_service is not None else None
        self.scene_space_service=scene_space_service
        self.scene_space_pump=CreationPump(scene_space_service) if pump and scene_space_service is not None else None
        self.sampling_transport=sampling_transport
        self.sampling_pump=CreationPump(sampling_transport) if pump and sampling_transport is not None else None
        self.video_learning_service = video_learning_service
        self.video_learning_pump = CreationPump(video_learning_service) if pump and video_learning_service is not None else None
        self.video_render_pump = None
        if self.video_learning_pump is not None:
            video_learning_service.background_render = True
            self.video_render_pump = CreationPump(video_learning_service, pending=video_learning_service.pending_renders,
                advance=video_learning_service.execute_queued_render)
        self.picture_service = picture_service
        self.picture_pump = CreationPump(picture_service) if pump and picture_service is not None else None
        wiki = getattr(method_service, 'wikiskill', None)
        self.wikiskill_pump = CreationPump(wiki) if pump and wiki is not None else None
        self.film_resource_service = film_resource_service
        self.film_resource_pump = CreationPump(film_resource_service) if pump and film_resource_service is not None else None
        self.film_review_service = film_review_service
        self.film_review_pump = CreationPump(film_review_service) if pump and film_review_service is not None else None
        self.close_callbacks = tuple(close_callbacks)
        super().__init__((host, port), CreationHandler)
        if self.pump:
            self.pump.start()
        if self.method_pump:
            self.method_pump.start()
        if self.scene_space_pump:
            self.scene_space_pump.start()
        if self.sampling_pump:
            self.sampling_pump.start()
        if self.video_learning_pump:
            self.video_learning_pump.start()
            self.video_render_pump.start()
        if self.picture_pump:
            self.picture_pump.start()
        if self.wikiskill_pump:
            self.wikiskill_pump.start()
        if self.film_resource_pump:
            self.film_resource_pump.start()
        if self.film_review_pump:
            self.film_review_pump.start()

    def server_close(self):
        if self.pump:
            self.pump.close()
        if self.method_pump:
            self.method_pump.close()
        if self.scene_space_pump:
            self.scene_space_pump.close()
        if self.sampling_pump:
            self.sampling_pump.close()
        if self.video_learning_pump:
            self.video_learning_pump.close()
            self.video_render_pump.close()
        if self.picture_pump:
            self.picture_pump.close()
        if self.wikiskill_pump:
            self.wikiskill_pump.close()
        if self.film_resource_pump:
            self.film_resource_pump.close()
        if self.film_review_pump:
            self.film_review_pump.close()
        callbacks, self.close_callbacks = self.close_callbacks, ()
        for callback in callbacks:
            callback()
        super().server_close()


class CreationHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _send(self, value, status=200, *, raw=False, mime='application/json', content_range=None):
        content = value if raw else json.dumps(value, ensure_ascii=True, allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(content)))
        if content_range is not None:
            self.send_header('Content-Range', content_range)
            self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; sandbox")
        self.end_headers()
        self.wfile.write(content)

    def _auth(self):
        auth = self.headers.get_all('Authorization', [])
        _require(len(auth) == 1 and auth[0].isascii()
                 and secrets.compare_digest(auth[0], 'Bearer ' + self.server._token),
                 'animation_creation_unauthorized', 403)
        owners = self.headers.get_all('X-Animation-Creation-Owner', [])
        _require(len(owners) == 1, 'animation_creation_owner_invalid', 403)
        return _owner(owners[0])

    def _route(self, method):
        parsed = urlsplit(self.path)
        if method == 'GET' and parsed.path == '/healthz' and not parsed.query:
            return self._send(dict(status='ok'))
        owner = self._auth()
        pieces = parsed.path.strip('/').split('/')
        service = self.server.service
        if method=='GET' and parsed.path.startswith('/api/visual-sampling'):
            from .visual_sampling_http import route_private
            _require(not parsed.query)
            if route_private(self,owner,method,parsed.path):return
        if method=='GET' and parsed.path.startswith('/api/scene-space-renders'):
            from .scene_space_render_http import route_private
            _require(not parsed.query)
            if route_private(self,owner,method,parsed.path):return
        if method == 'GET' and parsed.path.startswith('/api/video-lab/'):
            from .video_learning_http import route_private
            if route_private(self, owner, method, parsed.path, query=parsed.query):
                return
        if method == 'GET' and parsed.path.startswith('/api/picture-lab/'):
            from .picture_learning_http import route_private
            if route_private(self, owner, method, parsed.path, query=parsed.query):
                return
        if method == 'GET' and parsed.path.startswith('/api/film-reviews/'):
            from .film_review_proxy_http import route_private
            _require(not parsed.query)
            if route_private(self, owner, method, parsed.path):
                return
        if method == 'GET' and parsed.path.startswith('/api/film-manim/'):
            from .manim_film_resource_http import route_private
            _require(not parsed.query)
            if route_private(self, owner, method, parsed.path):
                return
        if method == 'GET' and parsed.path.startswith('/api/method-lab/'):
            from .animation_method_http import route_private
            _require(not parsed.query)
            if route_private(self, owner, method, parsed.path):
                return
        if method == 'GET':
            if parsed.path == PREFIX:
                query = parse_qs(parsed.query, keep_blank_values=True)
                _require(set(query) <= {'experiment_id'} and all(len(v) == 1 for v in query.values()))
                experiment = query.get('experiment_id', [None])[0]
                return self._send(dict(schema='video.animation-creation-runs.v1', enabled=True,
                    disabled_reason=None, limits=LIMITS, runs=service.list(owner, experiment)))
            _require(not parsed.query)
            if len(pieces) == 3 and pieces[:2] == ['api', 'creation-runs']:
                return self._send(service.get(owner, _run(pieces[2])))
            if len(pieces) == 6 and pieces[:2] == ['api', 'creation-runs'] and pieces[3] == 'versions':
                _require(pieces[4] in {'original', 'revised'} and pieces[5] in {'media', 'source'})
                path = Path(service.artifact(owner, _run(pieces[2]), pieces[4], pieces[5]))
                _require(path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_ARTIFACT,
                         'animation_creation_artifact_unavailable', 409)
                return self._send(path.read_bytes(), raw=True,
                    mime='video/mp4' if pieces[5] == 'media' else 'application/json')
        else:
            _require(not parsed.query)
            lengths = self.headers.get_all('Content-Length', [])
            from .film_review_proxy import MAX_BODY as FILM_REVIEW_MAX_BODY
            from .picture_learning_http import MAX_BODY as PICTURE_MAX_BODY
            from .video_learning_http import MAX_BODY as VIDEO_MAX_BODY
            from .scene_space_render_http import MAX_BODY as SCENE_SPACE_MAX_BODY
            from .visual_sampling_http import MAX_BODY as SAMPLING_MAX_BODY
            body_limit = (SAMPLING_MAX_BODY if parsed.path.startswith('/api/visual-sampling') else
                SCENE_SPACE_MAX_BODY if parsed.path=='/api/scene-space-renders' else VIDEO_MAX_BODY if parsed.path.startswith('/api/video-lab/') else PICTURE_MAX_BODY if parsed.path.startswith('/api/picture-lab/') else
                FILM_REVIEW_MAX_BODY if parsed.path.startswith('/api/film-reviews/')
                else 1024 * 1024 if parsed.path.startswith('/api/method-lab/')
                else 128 * 1024 if parsed.path.startswith('/api/film-manim/') else 32768)
            _require(len(lengths) == 1 and lengths[0].isdigit() and 0 < int(lengths[0]) <= body_limit
                     and not self.headers.get_all('Transfer-Encoding'), 'animation_creation_body_size', 413)
            _require(self.headers.get_content_type() == 'application/json', 'animation_creation_json_required', 415)
            body = _json(self.rfile.read(int(lengths[0])))
            if parsed.path.startswith('/api/visual-sampling'):
                from .visual_sampling_http import route_private
                if route_private(self,owner,method,parsed.path,body):return
            if parsed.path.startswith('/api/scene-space-renders'):
                from .scene_space_render_http import route_private
                if route_private(self,owner,method,parsed.path,body):return
            if parsed.path.startswith('/api/video-lab/'):
                from .video_learning_http import route_private
                if route_private(self, owner, method, parsed.path, body):
                    return
            if parsed.path.startswith('/api/picture-lab/'):
                from .picture_learning_http import route_private
                if route_private(self, owner, method, parsed.path, body):
                    return
            if parsed.path.startswith('/api/film-reviews/'):
                from .film_review_proxy_http import route_private
                if route_private(self, owner, method, parsed.path, body):
                    return
            if parsed.path.startswith('/api/film-manim/'):
                from .manim_film_resource_http import route_private
                if route_private(self, owner, method, parsed.path, body):
                    return
            if parsed.path.startswith('/api/method-lab/'):
                from .animation_method_http import route_private
                if route_private(self, owner, method, parsed.path, body):
                    return
            if parsed.path == PREFIX:
                result = service.start(owner, body)
                if self.server.pump:
                    self.server.pump.notify()
                return self._send(result, 202)
            if len(pieces) == 4 and pieces[:2] == ['api', 'creation-runs'] and pieces[3] == 'cancel':
                _require(body == {})
                result = service.cancel(owner, _run(pieces[2]))
                if self.server.pump:
                    self.server.pump.notify()
                return self._send(result)
        raise CreationTransportError('animation_creation_not_found', 404)

    def _handle(self, method):
        try:
            self._route(method)
        except Exception as error:
            code, status = getattr(error, 'code', None), getattr(error, 'status', 503)
            if not isinstance(code, str) or re.fullmatch(r'[a-z][a-z0-9_]{0,99}', code) is None:
                code, status = 'animation_creation_executor_error', 503
            self._send(dict(error=code), status if status in (400, 403, 404, 409, 410, 413, 415, 422, 429, 503) else 502)

    def do_GET(self):
        self._handle('GET')

    def do_POST(self):
        self._handle('POST')
