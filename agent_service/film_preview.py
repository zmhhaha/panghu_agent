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
    OUTPUT_MAX_BYTES, art_paths, art_sources, character_study, scene_draft,
)
from .runtime.adapter import PiRuntime
from .film_pose import POSE_ASSET, POSE_SCHEMA, pose_required, validate_pose_report


RENDERS = 4
RENDER_SECONDS = 30
POSE_RENDER_SECONDS = 120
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
        self.remaining = 2 if context['constraints'].get('canvas_candidate') == 'draft' else RENDERS
        self.pending, self.unavailable = [], set()
        self.render_errors = {}
        self.character_draws = {}
        self.unreachable_drafts = set()
        self.studies = set()
        self.scene_draws = {}
        self.character_views = []
        self.character_receipt = None
        self.pose_reports = {}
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
        if type(request) is not dict or set(request) - {'components'} != {'output_sha256', 'frames'}:
            return dict(error='preview_invalid_request')
        paths = art_paths(self.context)
        study = 'components' in request
        if study:
            ids = request['components']
            if (type(ids) is not list or not 1 <= len(ids) <= len(paths)
                    or any(type(key) is not str or key not in paths for key in ids)
                    or len(set(ids)) != len(ids)):
                return dict(error='preview_invalid_request')
            paths = {key: paths[key] for key in ids}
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
            draft = decode_video_json(raw)['module']
            control = self.context['constraints'].get('canvas_revision')
            if control and study:
                from .canvas_revision import merge_sources
                draft = dict(draft, files=merge_sources(control, self.context['base_module'], draft['files']))
            if study:
                # A first sketch needs neither a working scene nor its dependencies.
                # Supply only the requested sources and the controller's own entry.
                pinned = self.context['art_direction']['components']
                files = {path: pinned[key]['source'] for key, path in paths.items() if key in pinned}
                if type(draft['files']) is not dict:
                    raise ValueError()
                files.update(draft['files'])
                files = art_sources(self.context, files, paths)
                target = self.context['target']
                module = dict(namespace=target['namespace'], module_id=target['module_id'],
                    scene_id=self.context['scene']['scene_id'], role='scene', engine='canvas',
                    film_sha256=self.context['film_context']['film_sha256'], states=dict(entry={}, exit={}),
                    entry='modules/' + target['namespace'] + '/study.mjs', assets=[], files=files)
            else:
                module = scene_draft(draft, self.context)
                del module['files_sha256']
        except (ValueError, KeyError, TypeError, RecursionError, ServiceError):
            return dict(error='preview_invalid_draft')
        self.remaining -= 1
        try:
            payload = dict(module=module, frames=frames,
                start_frame=self.start_frame, end_frame=self.end_frame, assets=self.context['assets'])
            if paths:
                payload['art'] = dict(paths=list(paths.values()), study=study)
                if study and character_study(self.context):
                    payload['art']['character_study'] = True
            characters = None if study else self.context['constraints'].get('online_characters')
            if characters:
                payload['online_characters'] = characters
            pose = not study and pose_required(self.context, module['engine'])
            if pose:
                cached = self.pose_reports.get(checksum)
                if cached and cached['errors']:
                    return self._pose_error(cached)
                payload['pose_scan'] = cached is None
            encoded = canonical_bytes(payload)
            result = self._render(encoded, pose=True) if pose else self._render(encoded)
            if 'error' in result:
                code = result['error']
                if code == 'preview_asset_unavailable':
                    # An explicitly declared dynamic resource is available only
                    # to the production renderer. Never waive broken image pins.
                    from .film_preview_renderer import LIBRARIES
                    supplied = characters['sources'] if characters else {}
                    if (not paths and not (characters and characters['required'])
                            and set(module['assets']) - LIBRARIES.keys() - supplied.keys()):
                        self.unavailable.add(checksum)
                    else:
                        code = 'preview_renderer_unavailable'
                code = code if type(code) is str and code in ERRORS else 'preview_renderer_unavailable'
                if not study:
                    self.render_errors[checksum] = code
                return dict(error=code)
            images = result['images']
            if type(images) is not list or len(images) != len(frames):
                raise ValueError()
            report = None
            if pose:
                if cached is None:
                    try:
                        report = validate_pose_report(result.get('pose_report'), self.end_frame - self.start_frame)
                    except ValueError:
                        return dict(error='preview_pose_incomplete_recheck_all_frames')
                    self.pose_reports[checksum] = report
                else:
                    report = cached
                if report['errors']:
                    return self._pose_error(report)
            drawn = result.get('character_draws', {})
            if type(drawn) is not dict or any(
                    not characters or name not in characters['sources']
                    or type(seen) is not list or not seen
                    or any(type(n) is not int or n not in frames for n in seen)
                    for name, seen in drawn.items()):
                raise ValueError()
            if 'character_reach_errors' in result:
                missed = result['character_reach_errors']
                if (not characters or not characters['required']
                        or type(missed) is not list or not 1 <= len(missed) <= len(frames)
                        or any(type(n) is not int or n not in frames for n in missed)
                        or missed != sorted(set(missed))):
                    raise ValueError()
                # Remember observed failures even if the agent previews a different
                # window of the same draft. The Pi error channel accepts 70 suffix
                # characters, enough for all six local frame numbers.
                self.unreachable_drafts.add(checksum)
                return dict(error='preview_hand_target_miss_adjust_pose_frames_' + '_'.join(map(str, missed)))
            row = dict(output_sha256=checksum, frames=frames, image_sha256s=_image_hashes(images))
            art_draws = result.get('art_draws', {})
            if type(art_draws) is not dict or any(
                    path not in paths.values() or type(seen) is not list or not seen
                    or any(type(n) is not int or n not in frames for n in seen)
                    for path, seen in art_draws.items()):
                raise ValueError()
            if study:
                row['components'] = ids
            art = {path: sha256(module['files'][path].encode()).hexdigest() for path in art_draws}
            view = None
            if character_study(self.context):
                path = paths['character']
                view = dict(view='study' if study else 'scene',
                    source_sha256=sha256(module['files'][path].encode()).hexdigest(),
                    painted_frames=art_draws.get(path, []))
            if not study:
                self.render_errors.pop(checksum, None)
            self.pending.append((row, drawn, art, view))
            reply = dict(images=images, remaining=self.remaining)
            if report is not None:
                reply['pose_report'] = report
            if paths:
                reply['painted'] = [key for key, path in paths.items() if path in art]
                if not study:
                    pinned = self.context['art_direction']['components']
                    reply['needs_study'] = [key for key, path in paths.items() if key not in pinned
                        and (path, sha256(module['files'][path].encode()).hexdigest()) not in self.studies]
            return reply
        except (OSError, ValueError, KeyError, TypeError, RecursionError, ServiceError):
            return dict(error='preview_renderer_unavailable')

    @staticmethod
    def _pose_error(report):
        first = report['errors'][0]
        return dict(error='preview_pose_' + first['code'] + '_frame_' + str(first['frame']))

    def _render(self, payload, *, pose=False):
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
            output, _ = process.communicate(payload, timeout=min(
                POSE_RENDER_SECONDS if pose else RENDER_SECONDS, max(.001, self.deadline-time.time())))
            if process.returncode != 0 or len(output) > 1024 * 1024 + 16384:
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
            if 'components' in details:
                row['components'] = details['components']
            pos = next(i for i, (candidate, *_) in enumerate(self.pending) if candidate == row)
            _, drawn, art, view = self.pending.pop(pos)
        except (KeyError, TypeError, ValueError, StopIteration):
            raise ServiceError('film_preview_receipt_mismatch', 409) from None
        if view is not None:
            self.character_views.append(dict(view, output_sha256=row['output_sha256'],
                frames=row['frames'], image_sha256s=row['image_sha256s'], images=images))
        if 'components' in row:
            self.studies.update(art.items())
        elif art:
            self.scene_draws.setdefault(row['output_sha256'], {}).update(art)
        if drawn:
            # Never trust author-supplied counters. Only credit the browser's
            # own observations after the exact preview has reached the tool.
            confirmed = self.character_draws.setdefault(row['output_sha256'], {})
            for name, frames in drawn.items():
                confirmed.setdefault(name, set()).update(frames)
        self.profile.film_preview_receipts.append(row)

    def verify_final(self):
        self.character_receipt = None
        checksum = sha256(_read(self.workspace, 'output.json', OUTPUT_MAX_BYTES)).hexdigest()
        if checksum in self.unreachable_drafts:
            raise ServiceError('film_preview_hand_target_miss', 409)
        if checksum not in self.unavailable and not any(
                row['output_sha256'] == checksum and 'components' not in row
                for row in self.profile.film_preview_receipts):
            error = ServiceError('film_preview_final_draft_unseen', 409)
            if checksum in self.render_errors:
                error.details = {'preview_error': self.render_errors[checksum]}
            raise error
        characters = self.context['constraints'].get('online_characters')
        pose = pose_required(self.context)
        if pose:
            try:
                report = validate_pose_report(self.pose_reports[checksum], self.end_frame - self.start_frame)
            except (KeyError, ValueError, TypeError):
                raise ServiceError('film_preview_pose_report_missing', 409) from None
            if report['errors']:
                raise ServiceError('film_preview_pose_errors', 409)
        if (characters and characters['required']
                and not characters['sources'].keys() <= self.character_draws.get(checksum, {}).keys()):
            raise ServiceError('film_preview_character_not_drawn', 409)
        if characters and not character_study(self.context):
            from .contracts import digest
            self.character_receipt = dict(output_sha256=checksum,
                module_sha256=digest(scene_draft(decode_video_json(
                    _read(self.workspace, 'output.json', OUTPUT_MAX_BYTES))['module'], self.context)),
                calls=[dict(path=path, source_sha256=sha256(source.encode()).hexdigest(),
                            frames=sorted(self.character_draws.get(checksum, {}).get(path, ())))
                       for path, source in sorted(characters['sources'].items())],
                previews=[row for row in self.profile.film_preview_receipts
                          if row['output_sha256'] == checksum and 'components' not in row])
            if pose:
                self.character_receipt['pose_report'] = dict(report, schema=POSE_SCHEMA,
                    output_sha256=checksum, module_sha256=self.character_receipt['module_sha256'],
                    asset_sha256=self.context['assets'][POSE_ASSET], fps=24,
                    start_frame=self.start_frame, end_frame=self.end_frame)
        painted = self.scene_draws.get(checksum, {})
        for key, path in art_paths(self.context).items():
            if path not in painted:
                raise ServiceError('film_preview_art_not_drawn', 409)
            if (key not in self.context['art_direction']['components']
                    and (path, painted[path]) not in self.studies):
                raise ServiceError('film_preview_art_unseen', 409)
        if character_study(self.context):
            path = art_paths(self.context)['character']
            windows = self.context['art_direction'].get('character_windows', {})
            selected, seen = [], set()
            for view in self.character_views:
                matching = (windows and view['source_sha256'] == painted[path] and view['painted_frames']
                            and (view['view'] == 'study' or view['output_sha256'] == checksum))
                if matching and view['view'] == 'scene':
                    seen.update(view['painted_frames'])
                # Superseded drafts keep their hashes for transport verification only.
                selected.append({k:v for k,v in view.items() if k != 'images' or matching})
            for name, frames in windows.items():
                if not seen.issuperset(frames):
                    raise ServiceError('film_character_' + name + '_unseen', 409)
            self.character_receipt = dict(output_sha256=checksum, views=selected)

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
