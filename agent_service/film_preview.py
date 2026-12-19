"""Attempt-local scene preview broker. Only the controller chooses code, clock and UID."""
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

from .contracts import ServiceError, canonical_bytes
from .profiles.video import _read, decode_video_json
from .profiles.video_animation_film_module_mixed_contract import (
    OUTPUT_MAX_BYTES, _normalize_module, validate_module,
)
from .runtime.adapter import PiRuntime


RENDERS = 4
RENDER_SECONDS = 30
RENDER_TOOLS = {'render_preview', 'inspect_frames', 'inspect_motion'}
ERRORS = {'preview_invalid_request', 'preview_asset_unavailable', 'preview_renderer_unavailable',
          'preview_load_failed', 'preview_mount_failed', 'preview_render_failed',
          'preview_dispose_failed', 'preview_policy_blocked', 'preview_image_too_large',
          'preview_timeout'}


def _image_hashes(images):
    hashes = []
    for image in images:
        if type(image) is not str or len(image) > 174764:
            raise ValueError()
        raw = base64.b64decode(image, validate=True)
        if not (raw.startswith(b'\xff\xd8\xff') and raw.endswith(b'\xff\xd9') and len(raw) <= 128 * 1024):
            raise ValueError()
        hashes.append(sha256(raw).hexdigest())
    return hashes


class FilmPreview:
    def __init__(self, workspace, context, profile, deadline):
        self.workspace = Path(workspace)
        self.address = self.workspace / '.film-preview.sock'
        self.context, self.profile, self.deadline = context, profile, deadline
        film = context['film_context']
        scene = film['film']['scenes'][film['current_scene_index']]
        start, end = scene['start_seconds'] * 24, scene['end_seconds'] * 24
        self.start_frame, self.end_frame = round(start), round(end)
        if (abs(start - self.start_frame) > 1e-5 or abs(end - self.end_frame) > 1e-5
                or not 0 <= self.start_frame < self.end_frame <= 14400
                or self.end_frame - self.start_frame > 1440):
            raise ServiceError('film_preview_clock_invalid', 422)
        self.remaining = RENDERS
        self.pending, self.unavailable = [], set()
        self.character_draws = {}
        self.closed = threading.Event()
        self.thread = self.listener = self.process = self.home = self.launch = None
        self.lock = threading.Lock()

    def start(self):
        p = self.profile
        if (os.geteuid() != 0 or type(p.agent_uid) is not int or p.agent_uid < 1
                or type(p.preview_uid) is not int or p.preview_uid != p.agent_uid + 1
                or not p.control_root or not p.preview_denied_paths):
            raise ServiceError('film_preview_scope_invalid', 503)
        # The author workspace will be handed to the author UID at launch. Keep
        # all browser storage outside it, with no access to inputs or secrets.
        self.home = Path(tempfile.mkdtemp(prefix='.film-browser-', dir=self.workspace.parent))
        os.chown(self.home, p.preview_uid, p.preview_uid)
        self.launch = Path(p.control_root) / 'film-preview-launch.json'
        config = dict(controller_pid=os.getpid(), max_processes=192, cgroup=None,
            uid=p.preview_uid, gid=p.preview_uid, cwd=str(self.home),
            denied_paths=[str(path) for path in (p.control_root, self.workspace, *p.preview_denied_paths)],
            command=['/opt/hermes/.venv/bin/python', '-I', '-B', str(Path(__file__).with_name('film_preview_renderer.py'))])
        PiRuntime._atomic(self.launch, json.dumps(config))
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(self.address))
        self.address.chmod(0o600)
        os.chown(self.address, p.agent_uid, p.agent_uid)
        self.listener.settimeout(.2)
        self.listener.listen(1)
        self.thread = threading.Thread(target=self._serve, name='film-preview', daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.closed.is_set() and time.time() < self.deadline:
            try:
                client, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with client:
                try:
                    # Linux workers reserve different UIDs for author and browser.
                    _, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                    if uid != self.profile.agent_uid or self.closed.is_set():
                        continue
                    client.settimeout(2)
                    with client.makefile('rb') as stream:
                        line = stream.readline(1025)
                    if len(line) > 1024 or not line.endswith(b'\n'):
                        continue
                    response = self.request(decode_video_json(line))
                    client.sendall(canonical_bytes(response) + b'\n')
                except (OSError, ServiceError, ValueError, RecursionError):
                    continue

    def request(self, request):
        if self.closed.is_set() or time.time() >= self.deadline:
            return dict(error='preview_timeout')
        if self.remaining <= 0:
            return dict(error='preview_budget_exhausted')
        if type(request) is not dict or set(request) != {'output_sha256', 'frames'}:
            return dict(error='preview_invalid_request')
        frames = request['frames']
        if (type(frames) is not list or not 1 <= len(frames) <= 6
                or any(type(i) is not int or not 0 <= i < self.end_frame - self.start_frame for i in frames)
                or sorted(set(frames)) != frames):
            return dict(error='preview_invalid_request')
        try:
            raw = _read(self.workspace, 'output.json', OUTPUT_MAX_BYTES)
            checksum = sha256(raw).hexdigest()
            if request['output_sha256'] != checksum:
                return dict(error='preview_file_changed')
            module = decode_video_json(raw)['module']
            validate_module(_normalize_module(module), context=self.context)
        except (ValueError, KeyError, TypeError, RecursionError, ServiceError):
            return dict(error='preview_invalid_draft')
        self.remaining -= 1
        try:
            payload = dict(module=module, frames=frames,
                start_frame=self.start_frame, end_frame=self.end_frame, assets=self.context['assets'])
            characters = self.context['constraints'].get('online_characters')
            if characters:
                payload['online_characters'] = characters
            result = self._render(canonical_bytes(payload))
            if 'error' in result:
                code = result['error']
                if code == 'preview_asset_unavailable':
                    # An explicitly declared dynamic resource is available only
                    # to the production renderer. Never waive broken image pins.
                    from .film_preview_renderer import LIBRARIES
                    supplied = characters['sources'] if characters else {}
                    if (not (characters and characters['required'])
                            and set(module['assets']) - LIBRARIES.keys() - supplied.keys()):
                        self.unavailable.add(checksum)
                    else:
                        code = 'preview_renderer_unavailable'
                return dict(error=code if code in ERRORS else 'preview_renderer_unavailable')
            images = result['images']
            if type(images) is not list or len(images) != len(frames):
                raise ValueError()
            drawn = result.get('character_draws', {})
            if type(drawn) is not dict or any(
                    not characters or name not in characters['sources']
                    or type(seen) is not list or not seen
                    or any(type(n) is not int or n not in frames for n in seen)
                    for name, seen in drawn.items()):
                raise ValueError()
            row = dict(output_sha256=checksum, frames=frames, image_sha256s=_image_hashes(images))
            self.pending.append((row, drawn))
            return dict(images=images, remaining=self.remaining)
        except (OSError, ValueError, KeyError, TypeError, RecursionError, ServiceError):
            return dict(error='preview_renderer_unavailable')

    def _render(self, payload):
        env = dict(HOME=str(self.home), TMPDIR=str(self.home), PATH='/usr/local/bin:/usr/bin:/bin',
                   LANG='C.UTF-8', PLAYWRIGHT_BROWSERS_PATH='/opt/ms-playwright')
        with self.lock:
            if self.closed.is_set() or time.time() >= self.deadline:
                return dict(error='preview_timeout')
            self.process = process = subprocess.Popen([sys.executable,
                str(Path(__file__).with_name('runtime') / 'launcher.py'), str(self.launch)],
                env=env, cwd=self.home, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True)
        try:
            output, _ = process.communicate(payload, timeout=min(RENDER_SECONDS, max(.001, self.deadline-time.time())))
            if process.returncode != 0 or len(output) > 1024 * 1024 + 4096:
                return dict(error='preview_renderer_unavailable')
            return decode_video_json(output)
        except subprocess.TimeoutExpired:
            self._kill(process)
            process.wait(timeout=1)
            return dict(error='preview_timeout')
        finally:
            with self.lock:
                self.process = None

    @staticmethod
    def _kill(process):
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def observe(self, event):
        if (event.get('toolName') not in RENDER_TOOLS or event.get('type') != 'tool_execution_end'
                or event.get('isError')):
            return
        try:
            result = event['result']
            details = result['details']
            images = [part['data'] for part in result['content'] if part['type'] == 'image'
                      and part['mimeType'] == 'image/jpeg']
            row = dict(output_sha256=details['output_sha256'], frames=details['frames'],
                       image_sha256s=_image_hashes(images))
            pos = next(i for i, (candidate, _) in enumerate(self.pending) if candidate == row)
            _, drawn = self.pending.pop(pos)
        except (KeyError, TypeError, ValueError, StopIteration):
            raise ServiceError('film_preview_receipt_mismatch', 409) from None
        if drawn:
            # Never trust author-supplied counters. Only credit the browser's
            # own observations after the exact preview has reached the tool.
            confirmed = self.character_draws.setdefault(row['output_sha256'], {})
            for name, frames in drawn.items():
                confirmed.setdefault(name, set()).update(frames)
        self.profile.film_preview_receipts.append(row)

    def verify_final(self):
        checksum = sha256(_read(self.workspace, 'output.json', OUTPUT_MAX_BYTES)).hexdigest()
        if checksum not in self.unavailable and not any(
                row['output_sha256'] == checksum for row in self.profile.film_preview_receipts):
            raise ServiceError('film_preview_final_draft_unseen', 409)
        characters = self.context['constraints'].get('online_characters')
        if (characters and characters['required']
                and not characters['sources'].keys() <= self.character_draws.get(checksum, {}).keys()):
            raise ServiceError('film_preview_character_not_drawn', 409)

    def stop(self):
        # Close admission *before* the worker's independent two-UID stop proof.
        self.closed.set()
        if self.listener:
            self.listener.close()
        with self.lock:
            if self.process:
                self._kill(self.process)
        if self.thread and self.thread.ident is not None:
            self.thread.join(timeout=3)
            if self.thread.is_alive():
                raise ServiceError('film_preview_stop_unverified', 503)

    def cleanup_after_stop(self):
        self.stop()
        if self.launch:
            self.launch.unlink(missing_ok=True)
        self.address.unlink(missing_ok=True)
        if self.home:
            # Only remove the known private directory if already empty. The
            # attempt's ephemeral Pod volume owns any leftover browser caches.
            try:
                self.home.rmdir()
            except OSError:
                pass
