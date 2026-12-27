"""One-attempt isolated method rendering with deterministic offline sound.

The existing Docker ownership, bounded CLI, and exact cleanup primitives are
shared with the old renderer. Its contracts, limits and host stay unchanged.
New native engines bind their trusted runtime and measured seek evidence.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
from uuid import uuid4
import wave

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_animation_method as contract
from agent_service.profiles.video_animation_create import source_sha256
from agent_service.profiles.video_animation_experiment import _validate_source_output
from . import animation_lab_capture as docker
from . import animation_render_stage as staging
from .animation_creation_renderer import _plain, _read, _write
from .animation_experiment_render import _IMAGE
from .animation_runtime_capabilities import MAX_CANVAS_CONTEXTS


HOST = Path(__file__).with_name('animation_method_host.mjs')
ENGINE_RUNTIME = Path(__file__).with_name('motion_renderer') / 'engine_runtime.mjs'
PROJECT_RUNTIME = Path(__file__).with_name('motion_renderer') / 'hyperframes_project.mjs'
HYPERFRAMES_CORE_SHA256 = '675e02ee21f31540e3a6abaec061f86cea92a0178ae67a390700acb4f801dbbc'
MAX_FRAMES = 1440
MAX_MEDIA_BYTES = 32 * 1024 * 1024
MAX_EVIDENCE_BYTES = 192 * 1024 * 1024
MAX_AUDIO_BYTES = 6 * 1024 * 1024
DEFAULT_RENDER_TIMEOUT_SECONDS = 900
MAX_TIMEOUT = 3600
_OP = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z')
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_TABLE = 'animation_method_render_operations'
ASSET_SHA256 = {
    'gsap.min.js': 'c174bfce53a729418d57a8ad8625e7247c793a22fef8e2851e3cfa3de9cd8280',
    'NotoSansCJK-Regular.ttc': 'b76b0433203017ca80401b2ee0dd69350349871c4b19d504c34dbdd80541690a',
    'three.module.min.js': '08fd7545d13d2c7fb65ab691530a802dafefd638596501854f267d0fb13c39e7',
    'three.LICENSE.txt': '4c40a1ef62450b857c3b2aaf294936304cd552d965fbcd9d32d4c5bcf4ba4454',
}
_ASSETS = frozenset(ASSET_SHA256)
_FONT_NAME = 'NotoSansCJK-Regular.ttc'
_FONT_SHA = ASSET_SHA256[_FONT_NAME]
_SHARED_FONT = Path('/root/armbianbegin/static_resource/fonts') / _FONT_SHA / _FONT_NAME
_FONT_REF = f'video.shared-font.v1:sha256:{_FONT_SHA}\n'.encode('ascii')
PUBLIC_RENDER_FAILURE_CODES = frozenset({
    'animation_method_render_failed', 'animation_method_render_container_failed',
    'animation_method_render_deadline_insufficient', 'animation_method_render_exit_invalid',
    'animation_method_render_image_changed',
    'method_absolute_seek_mismatch', 'method_reverse_seek_mismatch',
    'method_frame_capture_timeout', 'method_scene_prepare_failed', 'method_scene_prepare_timeout',
    'method_render_deadline_exceeded', 'creative_native_context_missing',
})


def public_render_failure_code(value):
    """Project a diagnostic onto fixed codes, never exception/log text."""
    if value == 'animation_lab_executor_capture_timeout':
        return 'method_render_deadline_exceeded'
    return value if type(value) is str and value in PUBLIC_RENDER_FAILURE_CODES else 'animation_method_render_failed'


def _bound_failed_receipt(root, binding, outcome):
    """Read a bounded host report only after checking its frozen identity.

    Failed receipts are an additional diagnostic projection. Their bytes were
    not included in historical stop proofs; do not rewrite those proofs.
    """
    if outcome.get('error') != 'animation_method_render_container_failed':
        return None
    try:
        receipt, raw = _json(root / 'work/render-receipt.json', 65536)
        request = binding['request']
        if (receipt.get('status') != 'failed'
                or receipt.get('schema') != request['schema'].replace('-request.', '-receipt.')
                or any(receipt.get(key) != expected for key, expected in {
                    'request_identity': request['identity'],
                    'request_sha256': binding['request_sha256'],
                    'image_digest': binding['image_digest'],
                    'host_sha256': request['host_sha256'],
                    **{key: request[key] for key in ('engine', 'engine_runtime_sha256', 'project_runtime_sha256')
                       if key in request},
                }.items())):
            return None
        return receipt, raw
    except (OSError, ServiceError, KeyError, TypeError, ValueError):
        return None


def _failed_receipt_observation(root, binding, outcome):
    bound = _bound_failed_receipt(root, binding, outcome)
    if bound is None:
        return None
    receipt, raw = bound
    error = receipt.get('error')
    if type(error) is not str:
        return None
    exact = {'Error: method_absolute_seek_mismatch': 'method_absolute_seek_mismatch',
             'Error: creative_native_context_missing': 'creative_native_context_missing',
             'Error: method_reverse_seek_mismatch': 'method_reverse_seek_mismatch'}
    if error in exact:
        return dict(code=exact[error],
                    phase='prepare' if exact[error] == 'creative_native_context_missing' else 'seek_check',
                    origin='legacy_host_report',
                    receipt_sha256=hashlib.sha256(raw).hexdigest())
    diagnostics = receipt.get('diagnostics')
    if type(diagnostics) is dict and diagnostics.get('schema') == 'video.method-render-diagnostics.v1':
        stage = diagnostics.get('stage')
        codes = {
            ('Error: method_screenshot_timeout', 'screenshot'): ('method_frame_capture_timeout', 'capture'),
            ('Error: method_project_ready_timeout', 'project_ready'): ('method_scene_prepare_timeout', 'prepare'),
            ('Error: hyperframes_project_ready_timeout', 'project_ready'): ('method_scene_prepare_timeout', 'prepare'),
            ('Error: method_navigation_timeout', 'navigation'): ('method_scene_prepare_timeout', 'prepare'),
        }
        observed = codes.get((error, stage)) if type(stage) is str else None
        if observed is not None:
            return dict(code=observed[0], phase=observed[1], origin='host_stage_report',
                        receipt_sha256=hashlib.sha256(raw).hexdigest())
        if error == 'Error: method_render_deadline_exceeded':
            return dict(code='method_render_deadline_exceeded', phase='deadline', origin='host_stage_report',
                        receipt_sha256=hashlib.sha256(raw).hexdigest())
    # Older hosts recorded only String(error). Match the complete known host
    # shape, never a substring in an authored stack/log, and report the symptom
    # only. A timeout does not establish hardware failure or excessive shader cost.
    if re.fullmatch(r'TimeoutError: page\.screenshot: Timeout [1-9][0-9]{0,5}ms exceeded\.\n'
                    r'Call log:\n(?:  - (?:taking page screenshot|waiting for fonts to load\.\.\.|fonts loaded)\n){1,6}',
                    error):
        return dict(code='method_frame_capture_timeout', phase='capture', origin='legacy_host_report',
                    receipt_sha256=hashlib.sha256(raw).hexdigest())
    if re.fullmatch(r'Error: page\.evaluate: Error: (?:hyperframes_legacy_seek_missing|method_seek_missing)\n'
                    r'(?:    at [^\r\n]{1,250}\n?){1,8}', error):
        return dict(code='method_scene_prepare_failed', phase='prepare', origin='legacy_host_report',
                    receipt_sha256=hashlib.sha256(raw).hexdigest())
    return None


def _failed_receipt_code(root, binding, outcome):
    observed = _failed_receipt_observation(root, binding, outcome)
    return observed['code'] if observed else public_render_failure_code(outcome.get('error'))


def _failure_diagnostic(root, binding, outcome, operation_id, proof):
    """Bounded fixed guidance, never raw exception, scene text, stack or path."""
    observed = _failed_receipt_observation(root, binding, outcome)
    code = observed['code'] if observed else public_render_failure_code(outcome.get('error'))
    categories = {
        'method_scene_prepare_timeout': ('scene_prepare_timeout',
            'The render host reached a finite scene preparation deadline.',
            ['Preserve the source and inspect the recorded preparation substage and browser errors.',
             'A readiness timeout does not establish a source defect or resource exhaustion.']),
        'method_render_deadline_exceeded': ('render_deadline_exceeded',
            'The render host exhausted the remaining total execution deadline.',
            ['Preserve the original source and inspect recorded stage timings before choosing recovery.']),
        'method_frame_capture_timeout': ('frame_capture_timeout',
            'The render host reported a timeout while capturing a frame.',
            ['Preserve the original source and failure evidence; this timeout alone does not authorize source repair or visual simplification.',
             'The developer can increase finite render resources or time and rerun unchanged source. The current retry does not itself increase those limits.',
             'This report does not establish the visual result, exact frame duration or a specific hardware cause.']),
        'method_scene_prepare_failed': ('scene_interface_unavailable',
            'The render host could not complete scene preparation.',
            ['Check browser initialization, script execution and the required absolute-time scene interface.',
             'The host report does not identify the original script exception.']),
        'creative_native_context_missing': ('scene_interface_unavailable',
            'The required native rendering context was not observed.',
            ['Match the declared engine to the actual context. Three.js math on a 2D canvas is not WebGL.']),
        'method_absolute_seek_mismatch': ('non_deterministic_seek',
            'The render host reported different pixels for equivalent absolute-time states.',
            ['Reconstruct each frame from absolute time; preserve stable initialization and seeded randomness.']),
        'method_reverse_seek_mismatch': ('non_deterministic_seek',
            'The render host reported a reverse-seek frame mismatch.',
            ['Rebuild transforms from immutable initial values at every seek. Tween progress instead of rounding angles.']),
    }
    category, summary, guidance = categories.get(code, ('runtime_failure_unknown',
        'The rendering attempt failed without a classified scene diagnostic.',
        ['Preserve the original attempt and investigate runtime evidence before selecting a recovery action.']))
    cleanup, identity = outcome.get('cleanup', {}), outcome.get('container_id')
    stopped = ((identity is None and cleanup.get('status') == 'not_created'
                and cleanup.get('container_id') is None) or
               (type(identity) is str and _SHA.fullmatch(identity) is not None
                and cleanup.get('container_id') == identity
                and cleanup.get('status') in {'confirmed_absent', 'removed_and_confirmed_absent'}))
    return dict(schema='video.animation-render-failure.v1', category=category, code=code,
        phase=observed['phase'] if observed else 'unknown', summary=summary, guidance=guidance,
        source_repair_recommended=bool(observed and code in categories
            and code not in {'method_frame_capture_timeout', 'method_scene_prepare_timeout',
                             'method_render_deadline_exceeded'} and stopped),
        operation_id=operation_id, source_sha256=binding['source_sha256'],
        input_sha256=binding['input_sha256'], evidence_sha256=proof,
        receipt_sha256=observed['receipt_sha256'] if observed else None,
        receipt_bound=observed is not None, origin=observed['origin'] if observed else 'unknown',
        evidence_scope='host_report_not_visual_or_root_cause_validation')


def _require(condition, code='animation_method_render_invalid', status=409):
    if not condition:
        raise ServiceError(code, status)


def _json(path, maximum=4 * 1024 * 1024):
    raw = _read(path, maximum)
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise ServiceError('animation_method_render_evidence_invalid', 409) from None
    _require(type(result) is dict)
    return result, raw


def validate_sound_events(events, duration):
    _require(type(events) is list and len(events) <= 128,
             'animation_method_sound_budget_invalid', 422)
    for event in events:
        _require(type(event) is dict and set(event) == {
            'time', 'duration', 'frequency', 'gain', 'waveform'},
            'animation_method_sound_event_invalid', 422)
        for key, low, high in (('time', 0, duration), ('duration', .01, 5),
                               ('frequency', 40, 16000), ('gain', 0, .8)):
            number = event[key]
            _require(type(number) in (int, float) and math.isfinite(number)
                     and low <= number <= high,
                     'animation_method_sound_event_invalid', 422)
        _require(type(event['waveform']) is str and event['waveform'] in {'sine', 'triangle', 'noise'}
                 and event['time'] + event['duration'] <= duration,
                 'animation_method_sound_event_invalid', 422)
    return json.loads(canonical_bytes(events))


def _shared_font_enabled():
    return os.environ.get('VIDEO_ANIMATION_SHARED_FONT') == '1'


def _write_render_asset(target, raw):
    # Keep a regular mount point in the frozen input, never a link or a path from a task.
    if target.name == _FONT_NAME and _shared_font_enabled():
        _require(hashlib.sha256(raw).hexdigest() == _FONT_SHA, 'animation_method_render_assets_changed')
        raw = _FONT_REF
    _write(target, raw)


def _render_asset_sha256(target):
    raw = _read(target, 32 * 1024 * 1024)
    if target.name == _FONT_NAME and raw == _FONT_REF:
        return _shared_font_sha256()
    return hashlib.sha256(raw).hexdigest()


def _shared_font_sha256():
    _require(_shared_font_enabled(), 'animation_method_render_shared_font_missing')
    sha = hashlib.sha256(_read(_SHARED_FONT, 32 * 1024 * 1024)).hexdigest()
    _require(sha == _FONT_SHA, 'animation_method_render_assets_changed')
    return sha


def _font_mount(input_root, request):
    if request.get('assets_sha256', {}).get(_FONT_NAME) != _FONT_SHA or not _shared_font_enabled():
        return []
    target = input_root / 'scene/assets' / _FONT_NAME
    raw = _read(target, 32 * 1024 * 1024)
    if raw != _FONT_REF:
        _require(hashlib.sha256(raw).hexdigest() == _FONT_SHA, 'animation_method_render_assets_changed')
        return []  # A full copy frozen before the switch.
    _shared_font_sha256()
    return ['--mount', f'type=bind,source={_SHARED_FONT},target=/input/scene/assets/{_FONT_NAME},readonly']


def execute_method_render(directory):
    """Execute one frozen plan; use shared owner-verified Docker primitives."""
    _require(sys.platform == 'linux', 'animation_method_render_linux_required', 422)
    root = _plain(directory)
    plan, _ = _json(root / 'render-plan.json', 65536)
    request, request_raw = _json(root / 'input/request.json', 256 * 1024)
    _require(plan['directory'] == str(root) and digest(request) == plan['request_sha256']
             and not (root / 'render-start.json').exists())
    token = uuid4().hex
    name = 'animation-method-' + request['identity'][:12] + '-' + token[:12]
    now = lambda: datetime.now(timezone.utc).isoformat()
    start = dict(schema='video.animation-method-render-start.v1',
                 owner_token=token, container_name=name, started_at=now(), plan=plan)
    _write(root / 'render-start.json', canonical_bytes(start))
    began = time.monotonic()
    execution_seconds = plan['timeout_seconds']
    if plan.get('deadline_at') is not None:
        execution_seconds = min(execution_seconds, plan['deadline_at'] - time.time())
    deadline = began + max(0, execution_seconds)
    # Preserve the existing fifteen-second cleanup reserve plus a separate
    # bounded final-state inspection before removing the container.
    run_deadline = deadline - 18
    image_id = container_id = None
    created, error = False, None
    command_exit_code, container_state = None, None
    cleanup = dict(status='not_created', container_id=None)
    stage = None
    try:
        _require(execution_seconds >= 30, 'animation_method_render_deadline_insufficient')
        # _write creates private host files. The isolated renderer runs as a
        # different UID and needs explicit read access to the frozen inputs;
        # bind mounts remain read-only inside the container.
        runtime_names = ['engine_runtime.mjs'] if request.get('engine_runtime_sha256') else []
        if request.get('project_runtime_sha256'):
            runtime_names.append('hyperframes_project.mjs')
        if staging.enabled(root):
            stage = staging.prepare(root, token, runtime_names)
        mounts = stage or root
        input_root = mounts / 'input'
        runtime_files = [mounts / name for name in runtime_names]
        if stage is None:
            for path in (input_root, *input_root.rglob('*'), root / 'host.mjs', *runtime_files):
                docker._ownership(_plain(path), directory=path.is_dir())
        inspected = json.loads(docker._checked(
            ['image', 'inspect', '--format', docker._IMAGE_FORMAT, plan['image']], run_deadline))
        _require(re.fullmatch(r'sha256:[0-9a-f]{64}', inspected.get('image_id', ''))
                 and plan['repository'] + '@' + plan['image_digest'] in inspected.get('repo_digests', []),
                 'animation_method_render_image_changed')
        image_id = inspected['image_id']
        work = mounts / 'work'
        work.mkdir()
        docker._ownership(work, directory=True)
        runtime_mount = [argument for path in runtime_files for argument in
                         ('--mount', 'type=bind,source=' + str(path)
                          + ',target=/opt/renderer/' + path.name + ',readonly')]
        host_deadline_ms = math.floor((time.time() + max(0, run_deadline - time.monotonic())) * 1000)
        arguments = ['container', 'create', '--name', name,
            '--label', docker._OWNER + '=' + token, '--label', docker._CAPTURE + '=' + request['identity'],
            '--pull=never', '--network=none', '--read-only', '--user=10001:10001',
            '--cap-drop=ALL', '--security-opt=no-new-privileges', '--cpus=2', '--memory=1g',
            '--pids-limit=256', '--shm-size=128m', '--tmpfs=/tmp:rw,nosuid,nodev,size=256m',
            '--restart=no', '--log-driver=none', '--stop-timeout=3', '--init', '--workdir=/work',
            '--env', 'ANIMATION_METHOD_IMAGE_DIGEST=' + plan['image_digest'],
            '--env', 'ANIMATION_METHOD_REQUEST_SHA256=' + hashlib.sha256(request_raw).hexdigest(),
            '--env', 'ANIMATION_METHOD_DEADLINE_AT_MS=' + str(host_deadline_ms),
            '--mount', 'type=bind,source=' + str(input_root) + ',target=/input,readonly',
            *_font_mount(input_root, request),
            '--mount', 'type=bind,source=' + str(mounts / 'host.mjs')
                + ',target=/opt/renderer/animation_method_host.mjs,readonly',
            '--mount', 'type=bind,source=' + str(work) + ',target=/work',
            *runtime_mount, '--entrypoint=node', image_id, '/opt/renderer/animation_method_host.mjs']
        created = True
        container_id = docker._checked(arguments, run_deadline)
        _require(_SHA.fullmatch(container_id), 'animation_method_render_container_id_invalid')
        _require(docker._owned(docker._container(container_id, run_deadline), name=name,
            token=token, capture=request['identity'], image_id=image_id, container_id=container_id),
            'animation_method_render_container_identity_invalid')
        completed = docker._command(['container', 'start', '--attach', container_id],
            docker._remaining(run_deadline, plan['timeout_seconds']), log_path=root / 'render.log')
        if type(completed.get('code')) is int:
            command_exit_code = completed['code']
        _require(completed['code'] == 0, 'animation_method_render_container_failed')
        final = docker._container(container_id, run_deadline)
        _require(docker._owned(final, name=name, token=token, capture=request['identity'],
            image_id=image_id, container_id=container_id)
            and final['running'] is False and final['exit_code'] == 0
            and final['oom_killed'] is False, 'animation_method_render_exit_invalid')
    except BaseException as exc:
        error = str(exc) if isinstance(exc, (ServiceError, ValueError, TimeoutError)) else type(exc).__name__
    finally:
        if created:
            # Keep only owner-verified exit fields. Never retain inspect's env,
            # command, labels, ownership token or other container configuration.
            try:
                observed = docker._container(container_id or name, min(deadline, time.monotonic() + 3))
                if observed is None:
                    container_state = dict(status='absent')
                elif docker._owned(observed, name=name, token=token, capture=request['identity'],
                        image_id=image_id, container_id=container_id):
                    container_state = dict(status='observed', **{key: observed[key]
                        for key, kind in (('running', bool), ('exit_code', int), ('oom_killed', bool))
                        if type(observed.get(key)) is kind})
                else:
                    container_state = dict(status='identity_mismatch')
            except BaseException:
                container_state = dict(status='unavailable')
            try:
                cleanup = docker._cleanup(name=name, token=token, capture=request['identity'],
                    image_id=image_id, container_id=container_id, deadline=deadline)
            except BaseException as exc:
                cleanup = dict(status='unconfirmed', container_id=container_id,
                               error=type(exc).__name__)
                error = error or 'animation_method_render_cleanup_unconfirmed'
    published = False
    if stage is not None:
        if created and cleanup.get('status') not in ('confirmed_absent', 'removed_and_confirmed_absent'):
            error = error or 'animation_method_render_cleanup_unconfirmed'
        else:
            try:
                if created or os.path.lexists(stage / 'work'):
                    staging.publish_work(root, stage)
                published = True
            except (OSError, ServiceError, ValueError):
                error = 'animation_method_render_publish_failed'
    outcome = dict(schema='video.animation-method-render-outcome.v1',
        request_identity=request['identity'], request_sha256=plan['request_sha256'],
        image=plan['image'], actual_image_id=image_id, container_id=container_id,
        container_name=name, owner_token=token, cleanup=cleanup,
        status='failed' if error else 'rendered', error=error,
        execution_timeout_seconds=max(0, execution_seconds),
        command_exit_code=command_exit_code, container_state=container_state,
        started_at=start['started_at'], ended_at=now(), automatic_retry=False)
    _write(root / 'render-outcome.json', canonical_bytes(outcome))
    if published:
        staging.discard(stage)
    return outcome


def _gallery_file_key(path):
    info = _plain(path).lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= MAX_MEDIA_BYTES,
             'animation_method_render_media_changed')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=128)
def _verify_gallery_file(path, key, expected):
    # Cache only successful checks, never media bytes or user access decisions.
    raw = _read(path, MAX_MEDIA_BYTES)
    _require(hashlib.sha256(raw).hexdigest() == expected and _gallery_file_key(path) == key,
             'animation_method_render_media_changed')


class MethodAnimationRenderer:
    def __init__(self, root, image, assets_dir=None, enabled=False, *, timeout=DEFAULT_RENDER_TIMEOUT_SECONDS,
                 engine_admission_file=None, candidate_engines=(), hyperframes=False,
                 legacy_bridge=False, authoring_library_admission_file=None,
                 candidate_authoring_libraries=(), generated_resource_resolver=None,
                 sampling_service=None):
        match = _IMAGE.fullmatch(image) if type(image) is str else None
        _require(match is not None, 'animation_method_render_image_pin_required', 422)
        _require(type(enabled) is bool and type(timeout) in (int, float)
                 and math.isfinite(timeout) and 30 <= timeout <= MAX_TIMEOUT,
                 'animation_method_render_config_invalid', 422)
        self.root = _plain(root)
        self.image, self.image_digest, self.repository = image, match[2], match[1]
        self.assets_dir = _plain(assets_dir) if assets_dir is not None else None
        self.enabled, self.timeout = enabled, timeout
        _require(generated_resource_resolver is None or callable(generated_resource_resolver),
                 'animation_method_resource_resolver_invalid', 422)
        self.generated_resource_resolver = generated_resource_resolver
        self.sampling_service = sampling_service
        _require(type(hyperframes) is bool and type(legacy_bridge) is bool
                 and (hyperframes or not legacy_bridge),
                 'animation_method_render_config_invalid', 422)
        self.hyperframes, self.legacy_bridge = hyperframes, legacy_bridge
        self.ledger = self.root / 'method-render-ledger.sqlite3'
        self.engine_admission_file = (_plain(engine_admission_file)
                                      if engine_admission_file is not None else None)
        # Only offline acceptance code can opt into candidates. The HTTP server
        # never exposes this switch or advertises these unproven engines.
        _require(type(candidate_engines) in (tuple, list)
                 and set(candidate_engines) <= {'canvas', 'three'},
                 'animation_method_render_candidate_invalid', 422)
        self.candidate_engines = tuple(candidate_engines)
        _require(type(candidate_authoring_libraries) in (tuple, list)
                 and set(candidate_authoring_libraries) <= {'animejs'}
                 and (hyperframes or not candidate_authoring_libraries)
                 and (hyperframes or authoring_library_admission_file is None),
                 'animation_method_authoring_library_config_invalid', 422)
        self.candidate_authoring_libraries = tuple(candidate_authoring_libraries)
        self.authoring_library_admission_file = (_plain(authoring_library_admission_file)
            if authoring_library_admission_file is not None else None)

    def _host_path(self):
        """Release-owned host; subclasses cannot select a host from task data."""
        return HOST

    def _static_asset_checksums(self, context):
        """Fixed assets admitted by this renderer, before generated resources."""
        return dict(ASSET_SHA256)

    def _static_asset_path(self, name):
        if name == _FONT_NAME and _shared_font_enabled():
            return _SHARED_FONT
        _require(self.assets_dir is not None, 'animation_method_render_assets_missing', 422)
        return self.assets_dir / name

    def _read_static_asset(self, name):
        return _read(self._static_asset_path(name), 32 * 1024 * 1024)

    def capabilities(self):
        assets = {}
        if self.assets_dir is not None:
            for name, expected in ASSET_SHA256.items():
                path = self._static_asset_path(name)
                if path == _SHARED_FONT or path.exists():
                    actual = hashlib.sha256(_read(path, 32 * 1024 * 1024)).hexdigest()
                    _require(actual == expected, 'animation_method_render_assets_changed')
                    assets[name] = actual
        identity = dict(image_digest=self.image_digest,
            host_sha256=hashlib.sha256(_read(self._host_path(), 1024 * 1024)).hexdigest(),
            engine_runtime_sha256=hashlib.sha256(_read(ENGINE_RUNTIME, 1024 * 1024)).hexdigest(),
            admission_id='method-html-svg-v1@' + self.image_digest)
        engines = ['html-svg']
        drawing_admitted = False
        if self.hyperframes:
            identity['admission_id'] = 'method-hyperframes-v3@' + self.image_digest
        if self.engine_admission_file is not None:
            admission, _ = _json(self.engine_admission_file, 65536)
            _require(admission.get('schema') == ('video.animation-engine-admission.v2'
                                               if self.hyperframes else 'video.animation-engine-admission.v1')
                     and admission.get('image_digest') == identity['image_digest']
                     and admission.get('host_sha256') == identity['host_sha256']
                     and admission.get('engine_runtime_sha256') == identity['engine_runtime_sha256']
                     and admission.get('assets') == assets,
                     'animation_method_engine_admission_changed')
            if self.hyperframes:
                _require(admission.get('project_runtime_sha256') ==
                         hashlib.sha256(_read(PROJECT_RUNTIME, 1024 * 1024)).hexdigest()
                         and admission.get('hyperframes_core_sha256') == HYPERFRAMES_CORE_SHA256,
                         'animation_method_hyperframes_admission_changed')
            evidence = admission.get('evidence')
            _require(type(evidence) is dict and bool(evidence)
                     and set(evidence) <= {'canvas', 'three'},
                     'animation_method_engine_admission_invalid')
            for engine, record in evidence.items():
                _require(type(record) is dict and type(record.get('operation_id')) is str,
                         'animation_method_engine_admission_invalid')
                actual = self.lookup(record['operation_id'])
                _require(actual is not None and actual['technical_passed'] is True
                         and actual['runtime']['engine'] == engine
                         and actual['runtime']['image'] == self.image
                         and actual['technical']['evidence_sha256'] == record.get('evidence_sha256'),
                         'animation_method_engine_admission_unproven')
                if self.hyperframes:
                    _require(actual['runtime'].get('project_runtime') == 'hyperframes-core-project-1',
                             'animation_method_hyperframes_admission_unproven')
                if 'drawing_libraries' in record:
                    # The Canvas admission probe must have drawn with these exact release bytes.
                    from .ink_landscape_library import descriptor
                    from .learning_drawing_libraries import observed_drawing_libraries
                    _, binding = self._row(record['operation_id'], historical=True)
                    measured = binding['request']
                    _require(self.hyperframes and engine == 'canvas'
                        and record['drawing_libraries'] == {'ink-landscape': descriptor()}
                        and measured.get('drawing_libraries') == record['drawing_libraries']
                        and measured.get('host_sha256') == identity['host_sha256']
                        and measured.get('engine_runtime_sha256') == identity['engine_runtime_sha256']
                        and measured.get('project_runtime_sha256') == admission['project_runtime_sha256']
                        and measured.get('hyperframes_core_sha256') == HYPERFRAMES_CORE_SHA256
                        and observed_drawing_libraries(actual['runtime']) == ['ink-landscape'],
                        'animation_method_drawing_library_admission_unproven')
                    drawing_admitted = True
            if 'three' in evidence:
                _require({'three.module.min.js', 'three.LICENSE.txt'} <= assets.keys(),
                         'animation_method_render_assets_missing')
            engines += [engine for engine in ('canvas', 'three') if engine in evidence]
            identity['admission_id'] = ('method-hyperframes-v3@' if self.hyperframes else 'method-engines-v2@') + digest(admission)
        capabilities = dict(schema='video.animation-runtime-capabilities.v1',
                    allowed_engines=engines, assets=assets, runtime_identity=identity)
        if self.authoring_library_admission_file is not None:
            from .animejs_library import descriptor, enable_in_capabilities
            _require(self.assets_dir is not None, 'animation_method_authoring_library_assets_missing')
            value = enable_in_capabilities(capabilities, directory=self.assets_dir)
            admission, _ = _json(self.authoring_library_admission_file, 65536)
            _require(type(admission) is dict and set(admission) == {'schema', 'runtime_identity',
                'authoring_libraries', 'evidence'}
                and admission['schema'] == 'video.animation-authoring-library-admission.v1'
                and admission['runtime_identity'] == identity
                and admission['authoring_libraries'] == {'animejs': descriptor()},
                'animation_method_authoring_library_admission_changed')
            evidence = admission['evidence']
            _require(type(evidence) is dict and set(evidence) == {'operation_id', 'evidence_sha256'},
                'animation_method_authoring_library_admission_invalid')
            actual = self.lookup(evidence['operation_id'])
            _, measured_binding = self._row(evidence['operation_id'], historical=True)
            measured = measured_binding['request']
            current_project_runtime = hashlib.sha256(_read(PROJECT_RUNTIME, 1024 * 1024)).hexdigest()
            _require(actual is not None and actual['technical_passed'] is True
                and actual['runtime']['image'] == self.image
                and measured_binding['image'] == self.image
                and measured.get('schema') == 'video.animation-method-render-request.v4'
                and measured.get('host_sha256') == identity['host_sha256']
                and measured.get('engine_runtime_sha256') == identity['engine_runtime_sha256']
                and measured.get('project_runtime_sha256') == current_project_runtime
                and measured.get('hyperframes_core_sha256') == HYPERFRAMES_CORE_SHA256
                and actual['runtime'].get('project_runtime') == 'hyperframes-core-project-1'
                and actual['runtime'].get('project_runtime_sha256') == current_project_runtime
                and actual['runtime'].get('hyperframes_core_sha256') == HYPERFRAMES_CORE_SHA256
                and actual['runtime'].get('authoring_libraries') == value['authoring_libraries']
                and actual['technical']['evidence_sha256'] == evidence['evidence_sha256'],
                'animation_method_authoring_library_admission_unproven')
            capabilities = value
        if drawing_admitted:
            from .formal_drawing_libraries import enable_in_capabilities as enable_drawing
            return enable_drawing(capabilities)
        return capabilities

    def _admit_drawing_libraries(self, libraries, capabilities):
        from .ink_landscape_library import descriptor
        _require(self.hyperframes and libraries == {'ink-landscape': descriptor()}
                 and (capabilities.get('drawing_libraries') == libraries or 'canvas' in self.candidate_engines),
                 'animation_method_render_asset_not_admitted', 422)

    def _directory(self, operation_id):
        _require(type(operation_id) is str and _OP.fullmatch(operation_id),
                 'animation_method_render_operation_invalid', 422)
        return _plain(self.root / 'operations' / hashlib.sha256(operation_id.encode()).hexdigest())

    def _connect(self, create=False, *, write=False):
        _plain(self.ledger)
        if not self.ledger.exists():
            _require(create, 'animation_method_render_not_found', 404)
            _require(not (self.root / 'operations').exists()
                     or not any((self.root / 'operations').iterdir()),
                     'animation_method_render_ledger_missing')
            self.root.mkdir(parents=True, exist_ok=True)
        db = (sqlite3.connect(self.ledger, timeout=15, isolation_level=None) if create or write else
              sqlite3.connect(self.ledger.as_uri() + '?mode=ro', uri=True, timeout=15, isolation_level=None))
        db.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            _require(tables <= {_TABLE}, 'animation_method_render_database_not_isolated')
            if create:
                db.execute('PRAGMA synchronous=FULL')
                db.execute('CREATE TABLE IF NOT EXISTS ' + _TABLE + ' ('
                    'operation_id TEXT PRIMARY KEY,binding_sha256 TEXT NOT NULL,'
                    'binding BLOB NOT NULL,proof_sha256 TEXT,result BLOB)')
            else:
                _require(_TABLE in tables, 'animation_method_render_ledger_invalid')
        except BaseException:
            db.close()
            raise
        return db

    def _snapshot(self, operation_id, source, document, sound_events, deadline_at=None):
        self._directory(operation_id)
        _require(deadline_at is None or type(deadline_at) in (int, float)
                 and math.isfinite(deadline_at), 'animation_method_render_deadline_invalid', 422)
        protocol = contract
        collaborative = type(document) is dict and document.get('schema') == 'video.animation-collaboration-input.v1'
        if collaborative:
            from agent_service.profiles import video_animation_collaboration_contract
            protocol = video_animation_collaboration_contract
        elif type(document) is dict and document.get('schema') == 'video.animation-method-input.v2':
            from agent_service.profiles import video_animation_skill_method
            protocol = video_animation_skill_method
        context = protocol.validate_input(document)
        if collaborative:
            _require(context['phase'] == 'integrate', 'animation_collaboration_final_phase_required', 422)
        bounds = context['constraints']
        _require(bounds['fps'] == 24 and 320 <= bounds['width'] <= 1280
                 and 180 <= bounds['height'] <= 720 and 1 <= bounds['duration_seconds'] <= 60
                 and bounds['duration_seconds'] * 24 == int(bounds['duration_seconds'] * 24),
                 'animation_method_render_budget_not_admitted', 422)
        capabilities = self.capabilities()
        _require(type(source) is dict and source.get('engine') in
                 set(capabilities['allowed_engines']) | set(self.candidate_engines),
                 'animation_method_render_engine_not_admitted', 422)
        payload = _validate_source_output(source, context)
        asset_checksums = self._static_asset_checksums(context)
        from .learning_drawing_libraries import drawing_libraries
        from .animation_creation_selection import validate_drawing_source
        drawing = drawing_libraries(bounds.get('drawing_libraries'), context['assets'])
        request_assets = dict(context['assets'])
        choice = bounds.get('drawing_library', 'auto')
        validate_drawing_source(choice, payload)
        if drawing:
            self._admit_drawing_libraries(drawing, capabilities)
            ink_assets = drawing['ink-landscape']['assets']
            asset_checksums.update(ink_assets)
            # Freeze the full offer in the input. Only materialize a selected Canvas dependency.
            if not any(name in text for name in ink_assets for text in payload['files'].values()):
                for name in ink_assets:
                    request_assets.pop(name, None)
                drawing = {}
            else:
                _require(payload['engine'] == 'canvas', 'animation_method_render_asset_not_admitted', 422)
        else:
            _require(choice != 'ink-landscape' and not any('ink-landscape.mjs' in text
                for text in payload['files'].values()), 'animation_method_drawing_library_not_admitted', 422)
        libraries = bounds.get('authoring_libraries')
        if libraries is not None:
            from .animejs_library import ASSETS as ANIME_ASSETS, validate_libraries, read_assets
            validate_libraries(libraries, context['assets'])
            _require(self.hyperframes and self.assets_dir is not None
                and (libraries == capabilities.get('authoring_libraries')
                    or self.candidate_authoring_libraries == ('animejs',)),
                'animation_method_authoring_library_not_admitted', 422)
            read_assets(self.assets_dir)
            asset_checksums.update(ANIME_ASSETS)
        generated = bounds.get('generated_resources')
        if generated is not None:
            from .manim_method_resources import validate_descriptor
            _require(self.hyperframes and type(generated) is list and len(generated) == 1
                and callable(self.generated_resource_resolver), 'animation_method_resource_not_admitted', 422)
            for descriptor in generated:
                exact_assets = self.generated_resource_resolver(descriptor)
                validate_descriptor(descriptor, assets=exact_assets, duration_seconds=bounds['duration_seconds'])
                _require(not (set(asset_checksums) & set(exact_assets)), 'animation_method_resource_collision', 409)
                asset_checksums.update({name: hashlib.sha256(raw).hexdigest() for name, raw in exact_assets.items()})
        _require(set(context['assets']) <= set(asset_checksums),
                 'animation_method_render_asset_not_admitted', 422)
        engine = payload['engine']
        engine_aware = (self.hyperframes or engine != 'html-svg' or bounds.get('runtime_identity') is not None
                        or 'three.module.min.js' in context['assets'])
        if engine_aware:
            _require(all(asset_checksums[name] == checksum
                         for name, checksum in context['assets'].items()),
                     'animation_method_render_assets_changed')
            _require(engine != 'three' or context['assets'].get('three.module.min.js') ==
                     ASSET_SHA256['three.module.min.js'],
                     'animation_method_render_assets_missing')
        frozen_runtime = bounds.get('runtime_identity')
        if frozen_runtime is not None:
            _require(type(frozen_runtime) is dict and all(
                frozen_runtime.get(key) == capabilities['runtime_identity'][key]
                for key in ('image_digest', 'host_sha256', 'engine_runtime_sha256')),
                'animation_method_render_runtime_changed')
        events = validate_sound_events(sound_events, bounds['duration_seconds'])
        files = {name: hashlib.sha256(text.encode()).hexdigest()
                 for name, text in payload['files'].items()}
        request = dict(schema='video.animation-method-render-request.v1',
            constraints={key: bounds[key] for key in ('width', 'height', 'fps', 'duration_seconds')},
            files_sha256=files, assets_sha256=request_assets, sound_events=events,
            sound_events_sha256=digest(events),
            host_sha256=hashlib.sha256(_read(self._host_path(), 1024 * 1024)).hexdigest(),
            image_digest=self.image_digest, max_frames=MAX_FRAMES,
            max_media_bytes=MAX_MEDIA_BYTES, max_evidence_bytes=MAX_EVIDENCE_BYTES)
        if engine_aware:
            request.update(schema='video.animation-method-render-request.v2', engine=engine,
                           engine_runtime_sha256=capabilities['runtime_identity']['engine_runtime_sha256'])
        if self.hyperframes:
            project = dict(schema='video.hyperframes-project.v1',
                project_id='method-' + digest(dict(operation_id=operation_id, files=files))[:32],
                width=bounds['width'], height=bounds['height'], fps=24,
                duration_seconds=bounds['duration_seconds'], entry='scene.html',
                scenes=[dict(id='scene', start_seconds=0, duration_seconds=bounds['duration_seconds'],
                    entry='scene.html', source_sha256=files['scene.html'], engine=engine)])
            request.update(schema='video.animation-method-render-request.v3',
                project=project, project_sha256=digest(project), legacy_bridge=self.legacy_bridge,
                project_runtime_sha256=hashlib.sha256(_read(PROJECT_RUNTIME, 1024 * 1024)).hexdigest(),
                hyperframes_core_sha256=HYPERFRAMES_CORE_SHA256)
        if libraries is not None:
            request.update(schema='video.animation-method-render-request.v4', authoring_libraries=libraries)
        if generated is not None:
            request.update(schema='video.animation-method-render-request.v5', generated_resources=generated)
        if drawing:
            request['drawing_libraries'] = drawing
        request['identity'] = digest(request)
        return dict(schema='video.animation-method-render-binding.v1',
            operation_id=operation_id, source=payload, source_sha256=source_sha256(payload),
            document=context, input_sha256=digest(context), request=request,
            request_sha256=digest(request), image=self.image,
            image_digest=self.image_digest, timeout_seconds=self.timeout,
            configured_timeout_seconds=self.timeout, deadline_at=deadline_at)

    def _row(self, operation_id, *, historical=False):
        self._directory(operation_id)
        with closing(self._connect()) as db:
            row = db.execute('SELECT * FROM ' + _TABLE + ' WHERE operation_id=?',
                             (operation_id,)).fetchone()
        _require(row is not None, 'animation_method_render_not_found', 404)
        binding = json.loads(row['binding'])
        _require(bytes(row['binding']) == canonical_bytes(binding)
                 and digest(binding) == row['binding_sha256']
                 and binding['operation_id'] == operation_id,
                 'animation_method_render_binding_changed')
        image = _IMAGE.fullmatch(binding.get('image', '')) if type(binding.get('image')) is str else None
        request = binding['request']
        _require(image is not None and image[1] == self.repository
                 and image[2] == binding['image_digest'] == request.get('image_digest')
                 and binding['request_sha256'] == digest(request)
                 and request.get('identity') == digest({k: v for k, v in request.items() if k != 'identity'})
                 and (historical or binding['image'] == self.image),
                 'animation_method_render_binding_changed')
        return dict(row), binding

    def scene_space_capabilities(self):
        from .scene_space_renderer import render_capability
        return render_capability(admitted_engines=self.capabilities()['allowed_engines'] if self.enabled else ())

    def validate_scene_request(self,operation_id,source,document,*,scene_space,deadline_at=None):
        from .scene_space_renderer import scene_renderer
        return scene_renderer(self).validate_request(operation_id,source,document,
            scene_space=scene_space,deadline_at=deadline_at)

    def render(self, operation_id, source, document, sound_events=None, *, deadline_at=None, scene_space=None,
               expected_request_sha256=None):
        if scene_space is not None:
            from .scene_space_renderer import scene_renderer
            return scene_renderer(self).render(operation_id,source,document,sound_events,
                scene_space=scene_space,deadline_at=deadline_at,expected_request_sha256=expected_request_sha256)
        _require(self.enabled, 'animation_method_renderer_disabled', 503)
        binding = self._snapshot(operation_id, source, document, sound_events or [], deadline_at)
        # Existing claims are always reconciled even after their deadline. The
        # effective first-attempt timeout is frozen and never recomputed into
        # an idempotency conflict or an authorization for another container.
        existing = None
        if self.ledger.exists():
            try:
                existing, _ = self._row(operation_id)
            except ServiceError as error:
                if error.status != 404:
                    raise
        if existing is None and deadline_at is not None:
            _require(deadline_at - time.time() >= 30,
                     'animation_method_render_deadline_insufficient')
        with closing(self._connect(create=True)) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT binding_sha256,binding FROM ' + _TABLE + ' WHERE operation_id=?',
                             (operation_id,)).fetchone()
            if row:
                stored = json.loads(row['binding'])
                binding['timeout_seconds'] = stored['timeout_seconds']
                _require(row['binding_sha256'] == digest(binding),
                         'animation_method_render_operation_conflict')
                db.commit()
                return self.lookup(operation_id)
            if deadline_at is not None:
                remaining = deadline_at - time.time()
                _require(remaining >= 30, 'animation_method_render_deadline_insufficient')
                binding['timeout_seconds'] = min(self.timeout, remaining)
            db.execute('INSERT INTO ' + _TABLE + '(operation_id,binding_sha256,binding) VALUES (?,?,?)',
                       (operation_id, digest(binding), canonical_bytes(binding)))
            db.commit()
        root = self._directory(operation_id)
        phase = 'preparing'
        try:
            root.mkdir(parents=True, exist_ok=False)
            (root / 'input/scene/assets').mkdir(parents=True)
            for name, text in binding['source']['files'].items():
                _write(root / 'input/scene' / name, text.encode())
            resource_assets = {}
            if binding['request'].get('drawing_libraries'):
                from .ink_landscape_library import read_assets
                library = binding['request']['drawing_libraries']['ink-landscape']
                resource_assets.update(read_assets(source_revision=library['source_revision']))
            for descriptor in binding['request'].get('generated_resources', []):
                resource_assets.update(self.generated_resource_resolver(descriptor))
            for name, expected in binding['request']['assets_sha256'].items():
                if name in resource_assets:
                    raw = resource_assets[name]
                else:
                    raw = self._read_static_asset(name)
                _require(hashlib.sha256(raw).hexdigest() == expected,
                         'animation_method_render_assets_changed')
                target = root / 'input/scene/assets' / name
                target.parent.mkdir(parents=True, exist_ok=True)
                _write_render_asset(target, raw)
            _write(root / 'host.mjs', _read(self._host_path(), 1024 * 1024))
            if binding['request'].get('engine_runtime_sha256'):
                _write(root / 'engine_runtime.mjs', _read(ENGINE_RUNTIME, 1024 * 1024))
            if binding['request'].get('project_runtime_sha256'):
                _write(root / 'hyperframes_project.mjs', _read(PROJECT_RUNTIME, 1024 * 1024))
            _write(root / 'input/request.json', canonical_bytes(binding['request']))
            _write(root / 'binding.json', canonical_bytes(binding))
            plan = dict(directory=str(root), image=self.image, repository=self.repository,
                        image_digest=self.image_digest, request_sha256=binding['request_sha256'],
                        timeout_seconds=binding['timeout_seconds'], deadline_at=deadline_at)
            _write(root / 'render-plan.json', canonical_bytes(plan))
            phase = 'executing'
            execute_method_render(root)
        except Exception as error:
            if phase == 'preparing' and root.is_dir() and not (root / 'render-outcome.json').exists():
                _write(root / 'render-outcome.json', canonical_bytes(dict(
                    schema='video.animation-method-render-outcome.v1',
                    request_identity=binding['request']['identity'],
                    request_sha256=binding['request_sha256'], image=self.image,
                    status='failed', error=getattr(error, 'code', type(error).__name__),
                    actual_image_id=None, container_id=None,
                    cleanup=dict(status='not_created', container_id=None), automatic_retry=False)))
            # Once execution may have begun, only original evidence can resolve
            # the claim. A lost response never authorizes another container.
        return self.lookup(operation_id)

    def _diagnostic_outputs(self, work, request, receipt):
        """Subclass-owned auxiliary diagnostics; formal renders admit none."""
        return {}

    def _outputs(self, root, binding, outcome):
        request = binding['request']
        work = root / 'work'
        receipt, receipt_raw = _json(work / 'render-receipt.json')
        resource_aware = request.get('schema') == 'video.animation-method-render-request.v5'
        authoring_aware = request.get('schema') == 'video.animation-method-render-request.v4' or (
            resource_aware and 'authoring_libraries' in request)
        project_aware = resource_aware or authoring_aware or request.get('schema') == 'video.animation-method-render-request.v3'
        native = project_aware or request.get('schema') == 'video.animation-method-render-request.v2'
        _require(receipt.get('schema') == 'video.animation-method-render-receipt.' +
                 ('v5' if resource_aware else 'v4' if authoring_aware else 'v3' if project_aware else 'v2' if native else 'v1')
                 and receipt.get('status') == 'rendered' and receipt.get('decode_verified') is True
                 and receipt.get('reverse_seek_verified') is True
                 and receipt.get('request_identity') == request['identity']
                 and receipt.get('request_sha256') == binding['request_sha256']
                 and receipt.get('host_sha256') == request['host_sha256']
                 and receipt.get('image_digest') == binding['image_digest'],
                 'animation_method_render_receipt_invalid')
        if request.get('drawing_libraries'):
            from .learning_drawing_libraries import validate_observation
            validate_observation(receipt.get('drawing_library_observation'), request['drawing_libraries'])
        else:
            _require('drawing_library_observation' not in receipt,
                     'learning_drawing_library_evidence_invalid', 409)
        if authoring_aware:
            observation = receipt.get('authoring_library_observation', {})
            scripts = observation.get('loaded_scripts')
            _require(observation.get('schema') == 'video.animation-authoring-library-observation.v1'
                and observation.get('scope') == 'loaded_scripts_not_api_calls_or_visual_application'
                and observation.get('authoring_libraries') == request['authoring_libraries']
                and type(scripts) is list and all(type(name) is str for name in scripts)
                and len(scripts) == len(set(scripts))
                and (('/assets/anime.esm.min.js' in scripts) == ('/assets/anime_timeline.mjs' in scripts))
                and observation.get('used_libraries') == (['animejs'] if '/assets/anime_timeline.mjs' in scripts else []),
                'animation_method_authoring_library_evidence_invalid')
        if resource_aware:
            observation = receipt.get('generated_resource_observation', {})
            expected_png = sorted('/assets/' + name for item in request['generated_resources']
                                  for name in item['assets_sha256'] if name.endswith('.png'))
            _require(observation.get('schema') == 'video.manim-method-resource-observation.v1'
                and observation.get('scope') == 'loaded_resources_not_visual_acceptance'
                and observation.get('resources_sha256') == [item['sha256'] for item in request['generated_resources']]
                and observation.get('loaded_png_paths') == expected_png
                and observation.get('helpers_loaded') is True,
                'animation_method_generated_resource_evidence_invalid')
        if project_aware:
            proof = receipt.get('project_runtime', {})
            _require(receipt.get('project_runtime_sha256') == request['project_runtime_sha256']
                and proof.get('schema') == 'video.hyperframes-project-runtime-proof.v1'
                and proof.get('project_id') == request['project']['project_id']
                and proof.get('project_sha256') == request['project_sha256']
                and proof.get('runtime') == 'hyperframes-core-project-1'
                and proof.get('version') == '0.8.149'
                and proof.get('core_sha256') == HYPERFRAMES_CORE_SHA256
                and proof.get('seek_protocol') == 'hyperframes-core-renderSeek-exact'
                and proof.get('legacy_bridge') is request['legacy_bridge']
                and type(proof.get('core_seek_count')) is int and proof['core_seek_count'] >= 2
                and type(proof.get('dispatch_count')) is int and proof['dispatch_count'] >= 2,
                'animation_method_hyperframes_evidence_invalid')
        count = int(request['constraints']['duration_seconds'] * 24)
        frames = receipt.get('frames')
        _require(type(frames) is list and len(frames) == count + 1
                 and receipt.get('frame_count') == count,
                 'animation_method_render_frames_invalid')
        total = 0
        for index, frame in enumerate(frames):
            name = f'frame-{index:06d}.jpg' if index < count else 'reverse-initial.jpg'
            _require(type(frame) is dict and frame.get('name') == name
                     and frame.get('timestamp_seconds') == (index / 24 if index < count else 0),
                     'animation_method_render_frames_invalid')
            raw = _read(work / 'frames' / name, 4 * 1024 * 1024)
            _require(raw[:2] == b'\xff\xd8' and raw[-2:] == b'\xff\xd9'
                     and len(raw) == frame.get('bytes')
                     and hashlib.sha256(raw).hexdigest() == frame.get('sha256'),
                     'animation_method_render_frame_changed')
            total += len(raw)
        names = {frame['name'] for frame in frames}
        if native:
            _require(receipt.get('engine') == request['engine']
                     and receipt.get('engine_runtime_sha256') == request['engine_runtime_sha256'],
                     'animation_method_render_engine_evidence_invalid')
            observation = receipt.get('engine_observation', {})
            contexts = observation.get('contexts')
            _require(observation.get('engine') == request['engine']
                     and observation.get('revision') == 'animation-engine-runtime-1'
                     and type(contexts) is list and len(contexts) <= MAX_CANVAS_CONTEXTS,
                     'animation_method_render_engine_evidence_invalid')
            required_kind = '2d' if request['engine'] == 'canvas' else 'webgl2'
            _require((request['engine'] != 'html-svg' or not contexts)
                     and all(type(row) is dict and row.get('kind') in
                         ({'2d'} if request['engine'] == 'canvas' else {'2d', 'webgl2'}) for row in contexts)
                     and (request['engine'] == 'html-svg' or any(row.get('kind') == required_kind and row.get('connected') is True
                         and row.get('visible') is True and type(row.get('width')) is int
                         and type(row.get('height')) is int
                         and 0 < row['width'] <= 4096 and 0 < row['height'] <= 4096 for row in contexts))
                     and all(row.get('software') is True and
                             'swiftshader' in str(row.get('renderer', '')).lower()
                             and row.get('context_lost') is False and row.get('gl_error') == 0
                             for row in contexts if row.get('kind') == 'webgl2'),
                     'animation_method_render_engine_evidence_invalid')
            checks = receipt.get('seek_checks', {})
            probes = checks.get('probes')
            _require(checks.get('schema') == 'video.animation-engine-seek-checks.v1'
                     and all(checks.get(key) is True for key in ('absolute_seek',
                         'non_monotonic_seek_verified', 'repeated_seek_verified', 'idle_frame_verified',
                         'fresh_load_verified'))
                     and type(probes) is list and 4 <= len(probes) <= 8,
                     'animation_method_render_seek_evidence_invalid')
            for probe in probes:
                name = probe.get('name', '')
                ref = probe.get('reference_name', '')
                _require(re.fullmatch(r'[A-Za-z0-9_-]+\.jpg', name)
                         and name not in names and ref in {frame['name'] for frame in frames[:-1]},
                         'animation_method_render_seek_evidence_invalid')
                reference = next(frame for frame in frames if frame['name'] == ref)
                raw = _read(work / 'frames' / name, 4 * 1024 * 1024)
                _require(probe.get('timestamp_seconds') == reference['timestamp_seconds']
                         and probe.get('sha256') == reference['sha256'] == hashlib.sha256(raw).hexdigest()
                         and probe.get('bytes') == len(raw),
                         'animation_method_render_seek_evidence_invalid')
                names.add(name)
                total += len(raw)
        _require(frames[0]['sha256'] == frames[-1]['sha256']
                 and {path.name for path in (work / 'frames').iterdir()} == names,
                 'animation_method_render_reverse_or_directory_invalid')
        media = _read(work / 'output.mp4', MAX_MEDIA_BYTES)
        _require(media[4:8] == b'ftyp' and len(media) == receipt.get('output_bytes')
                 and hashlib.sha256(media).hexdigest() == receipt.get('output_sha256'),
                 'animation_method_render_media_changed')
        expected_audio = bool(request['sound_events'])
        audio_sha256 = None
        if expected_audio:
            audio = _read(work / 'sound-effects.wav', MAX_AUDIO_BYTES)
            audio_sha256 = hashlib.sha256(audio).hexdigest()
            _require(audio_sha256 == receipt.get('audio_sha256'),
                     'animation_method_render_audio_changed')
            with wave.open(io.BytesIO(audio), 'rb') as wav:
                _require(wav.getnchannels() == 1 and wav.getframerate() == 48000
                         and wav.getsampwidth() == 2 and wav.getnframes() ==
                         round(request['constraints']['duration_seconds'] * 48000),
                         'animation_method_render_audio_format_invalid')
            total += len(audio)
        else:
            _require(receipt.get('audio_sha256') is None,
                     'animation_method_render_unexpected_audio')
        _require(receipt.get('sound_events_sha256') == digest(request['sound_events']),
                 'animation_method_render_sound_events_changed')
        diagnostics = self._diagnostic_outputs(work, request, receipt)
        _require(total + len(media) + sum(diagnostics.values()) <= MAX_EVIDENCE_BYTES,
                 'animation_method_render_evidence_budget_exceeded')
        allowed = {'frames', 'output.mp4', 'render-receipt.json'} | diagnostics.keys()
        if expected_audio:
            allowed.add('sound-effects.wav')
        _require({p.name for p in work.iterdir()} <= allowed,
                 'animation_method_render_extra_output')
        probe = receipt.get('probe', {})
        streams = probe.get('streams', [])
        videos = [row for row in streams if row.get('codec_type') == 'video']
        audios = [row for row in streams if row.get('codec_type') == 'audio']
        bounds = request['constraints']
        try:
            probe_ok = (len(videos) == 1 and len(audios) == int(expected_audio)
                and len(streams) == 1 + int(expected_audio)
                and videos[0]['codec_name'] == 'h264'
                and videos[0]['width'] == bounds['width'] and videos[0]['height'] == bounds['height']
                and videos[0]['avg_frame_rate'] == '24/1'
                and abs(float(probe['format']['duration']) - bounds['duration_seconds']) <= 1/24 + .001
                and (not expected_audio or audios[0]['codec_name'] == 'aac'))
        except (KeyError, ValueError, IndexError, TypeError):
            probe_ok = False
        _require(probe_ok, 'animation_method_render_probe_invalid')
        return receipt, receipt_raw, audio_sha256

    def stopping_proof(self, operation_id):
        """Read only the original cleanup receipt; never reconcile or clean up."""
        from .scene_space_renderer import scene_renderer
        spatial=scene_renderer(self).stopping_proof(operation_id)
        if spatial is not None:
            return spatial
        row, binding = self._row(operation_id, historical=True)
        root = self._directory(operation_id)
        outcome, outcome_raw = _json(root / 'render-outcome.json', 65536)
        _require(outcome.get('schema') == 'video.animation-method-render-outcome.v1'
            and outcome.get('request_identity') == binding['request']['identity']
            and outcome.get('request_sha256') == binding['request_sha256']
            and outcome.get('image') == binding['image'] and outcome.get('automatic_retry') is False
            and outcome.get('status') in {'rendered', 'failed'},
            'animation_method_render_outcome_changed')
        receipt = (_json(root / 'work/render-receipt.json', 1024 * 1024)[0]
                   if outcome['status'] == 'rendered' else None)
        proof = digest(dict(binding_sha256=digest(binding),
            outcome_sha256=hashlib.sha256(outcome_raw).hexdigest(),
            receipt_sha256=digest(receipt) if receipt else None))
        _require(row['proof_sha256'] is not None and row['proof_sha256'] == proof,
                 'animation_method_render_proof_changed')
        cleanup = outcome.get('cleanup', {})
        container_id = outcome.get('container_id')
        if container_id is None:
            proven = (outcome['status'] == 'failed' and cleanup.get('status') == 'not_created'
                      and cleanup.get('container_id') is None)
        else:
            proven = (type(container_id) is str and bool(_SHA.fullmatch(container_id))
                      and cleanup.get('container_id') == container_id
                      and cleanup.get('status') in {'confirmed_absent', 'removed_and_confirmed_absent'})
        return dict(operation_id=operation_id, stop_proven=proven,
            scope='original_bound_container_cleanup_receipt_not_new_cleanup')

    def lookup(self, operation_id):
        from .scene_space_renderer import scene_renderer
        spatial=scene_renderer(self).lookup(operation_id)
        if spatial is not None:
            return spatial
        # Reading a stopped historical attempt does not authorize execution
        # with its old pin. render() keeps _row's strict current-image default.
        row, binding = self._row(operation_id, historical=True)
        root = self._directory(operation_id)
        try:
            outcome, outcome_raw = _json(root / 'render-outcome.json', 65536)
        except FileNotFoundError:
            return None
        _require(outcome.get('schema') == 'video.animation-method-render-outcome.v1'
                 and outcome.get('request_identity') == binding['request']['identity']
                 and outcome.get('request_sha256') == binding['request_sha256']
                 and outcome.get('image') == binding['image'] and outcome.get('automatic_retry') is False,
                 'animation_method_render_outcome_changed')
        cleanup = outcome.get('cleanup', {})
        if cleanup.get('status') not in {'not_created', 'confirmed_absent', 'removed_and_confirmed_absent'}:
            return None
        rendered = outcome.get('status') == 'rendered'
        _require(rendered or outcome.get('status') == 'failed')
        result = dict(schema='video.animation-method-render-verification.v1',
            operation_id=operation_id, source_sha256=binding['source_sha256'],
            input_sha256=binding['input_sha256'], technical_passed=False, media=None,
            error=outcome.get('error'), whole_video_watched=False, audio_observed=False)
        receipt = None
        if rendered:
            _require(outcome.get('error') is None
                     and type(outcome.get('container_id')) is str and _SHA.fullmatch(outcome['container_id'])
                     and cleanup.get('container_id') == outcome['container_id']
                     and type(outcome.get('actual_image_id')) is str
                     and re.fullmatch(r'sha256:[0-9a-f]{64}', outcome['actual_image_id']),
                     'animation_method_render_container_evidence_invalid')
            _require(_read(root / 'binding.json', 4 * 1024 * 1024) == canonical_bytes(binding),
                     'animation_method_render_binding_changed')
            _require(_read(root / 'input/request.json', 256 * 1024) == canonical_bytes(binding['request']),
                     'animation_method_render_request_changed')
            _require(hashlib.sha256(_read(root / 'host.mjs', 1024 * 1024)).hexdigest()
                     == binding['request']['host_sha256'], 'animation_method_render_host_changed')
            if binding['request'].get('engine_runtime_sha256'):
                _require(hashlib.sha256(_read(root / 'engine_runtime.mjs', 1024 * 1024)).hexdigest()
                         == binding['request']['engine_runtime_sha256'],
                         'animation_method_render_runtime_changed')
            if binding['request'].get('project_runtime_sha256'):
                _require(hashlib.sha256(_read(root / 'hyperframes_project.mjs', 1024 * 1024)).hexdigest()
                         == binding['request']['project_runtime_sha256'],
                         'animation_method_render_project_runtime_changed')
            for name, checksum in binding['request']['files_sha256'].items():
                _require(hashlib.sha256(_read(root / 'input/scene' / name, 512 * 1024)).hexdigest()
                         == checksum, 'animation_method_render_source_changed')
            for name, checksum in binding['request']['assets_sha256'].items():
                _require(_render_asset_sha256(root / 'input/scene/assets' / name)
                         == checksum, 'animation_method_render_assets_changed')
            receipt, _, audio_sha256 = self._outputs(root, binding, outcome)
            result.update(technical_passed=True, frame_count=receipt['frame_count'],
                media=dict(sha256=receipt['output_sha256'],
                    duration_seconds=binding['request']['constraints']['duration_seconds'],
                    audio_sha256=audio_sha256))
        proof = digest(dict(binding_sha256=digest(binding), outcome_sha256=hashlib.sha256(outcome_raw).hexdigest(),
                            receipt_sha256=digest(receipt) if receipt else None))
        result['technical'] = dict(status='passed' if rendered else 'failed',
            evidence_sha256=proof, scope='isolated_media_reverse_seek_and_sound_timing')
        engine = binding['request'].get('engine', 'html-svg')
        result['runtime'] = dict(engine=engine,
            admission=dict(status='admitted' if rendered else 'not_admitted',
                id=('method-hyperframes-' + engine + '-v5@' if binding['request']['schema'].endswith('.v5')
                    else 'method-hyperframes-' + engine + '-v4@' if binding['request']['schema'].endswith('.v4')
                    else 'method-hyperframes-' + engine + '-v3@' if binding['request']['schema'].endswith('.v3')
                    else 'method-' + engine + '-v2@' if binding['request']['schema'].endswith('.v2')
                    else 'method-html-svg-v1@')
                    + binding['image_digest'], evidence_sha256=proof),
            image=binding['image'], actual_image_id=outcome.get('actual_image_id'),
            observation='rendered_frames_not_agent_motion_or_audio_observation')
        if binding['request']['schema'].endswith(('.v3', '.v4', '.v5')):
            result['runtime'].update(project_runtime='hyperframes-core-project-1',
                hyperframes_core_sha256=HYPERFRAMES_CORE_SHA256,
                project_runtime_sha256=binding['request']['project_runtime_sha256'])
        if 'authoring_libraries' in binding['request']:
            used = receipt['authoring_library_observation']['used_libraries'] if receipt else []
            result['runtime']['authoring_libraries'] = {
                name: deepcopy(binding['request']['authoring_libraries'][name]) for name in used}
            result['runtime']['authoring_library_observation'] = (
                deepcopy(receipt['authoring_library_observation']) if receipt else None)
        if binding['request']['schema'].endswith('.v5'):
            result['runtime']['generated_resources'] = deepcopy(binding['request']['generated_resources'])
            result['runtime']['generated_resource_observation'] = (
                deepcopy(receipt['generated_resource_observation']) if receipt else None)
        # New completions retain the host's fixed library measurements. Do not
        # retroactively alter sealed historical results during media lookup.
        from .animation_motion_evidence import measured_library_inventory
        inventory = measured_library_inventory(receipt, binding['request'])
        previous_runtime = {}
        if row['proof_sha256'] is not None and row['result'] is not None:
            try:
                previous_runtime = json.loads(bytes(row['result'])).get('runtime', {})
            except (TypeError, ValueError):
                pass
        if ('drawing_libraries' in binding['request'] and receipt
                and (row['proof_sha256'] is None or 'drawing_libraries' in previous_runtime)):
            result['runtime'].update(drawing_libraries=deepcopy(binding['request']['drawing_libraries']),
                drawing_library_observation=deepcopy(receipt['drawing_library_observation']))
        if inventory and (row['proof_sha256'] is None or 'library_inventory' in previous_runtime):
            result['runtime']['library_inventory'] = inventory
        # Preserve the immutable historical result/proof shape in the private
        # ledger. Failure receipts only improve the returned diagnostic; they
        # never admit media, alter custody proofs or authorize another attempt.
        public_result = (dict(result, error=_failed_receipt_code(root, binding, outcome),
                             diagnostic=_failure_diagnostic(root, binding, outcome, operation_id, proof))
                         if not rendered else result)
        if row['proof_sha256'] is not None:
            _require(row['proof_sha256'] == proof, 'animation_method_render_proof_changed')
            _require(row['result'] is not None and bytes(row['result']) == canonical_bytes(result),
                     'animation_method_render_result_changed')
            return public_result
        # A previously unrecorded completion may reconcile its original claim.
        # Already completed media/frame reads above never rewrite the ledger.
        with closing(self._connect(write=True)) as db:
            db.execute('BEGIN IMMEDIATE')
            stored = db.execute('SELECT binding_sha256,proof_sha256,result FROM ' + _TABLE + ' WHERE operation_id=?',
                                (operation_id,)).fetchone()
            _require(stored is not None and stored['binding_sha256'] == digest(binding),
                     'animation_method_render_binding_changed')
            _require(stored['proof_sha256'] in (None, proof), 'animation_method_render_proof_changed')
            if stored['proof_sha256'] is None:
                db.execute('UPDATE ' + _TABLE + ' SET proof_sha256=?,result=? WHERE operation_id=?',
                           (proof, canonical_bytes(result), operation_id))
            else:
                _require(stored['result'] is not None and bytes(stored['result']) == canonical_bytes(result),
                         'animation_method_render_result_changed')
            db.commit()
        return public_result

    def _gallery_receipt(self, operation_id, expected_media_sha256):
        """Read sealed evidence only. Never finalize a claim from a browsing request."""
        try:
            return self._sealed_gallery_receipt(operation_id, expected_media_sha256)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise ServiceError('animation_method_render_evidence_invalid', 409) from None

    def _sealed_gallery_receipt(self, operation_id, expected_media_sha256):
        from .scene_space_renderer import scene_renderer
        _require(type(expected_media_sha256) is str and _SHA.fullmatch(expected_media_sha256),
                 'animation_method_render_media_unavailable', 404)
        store = scene_renderer(self).owner
        try:
            row, binding = store._row(operation_id, historical=True)
        except ServiceError as error:
            if error.status != 404:
                raise
            store = self
            row, binding = store._row(operation_id, historical=True)
        _require(row['proof_sha256'] and row['result'], 'animation_method_render_media_unavailable', 404)
        result = json.loads(row['result'])
        root = store._directory(operation_id)
        outcome, outcome_raw = _json(root / 'render-outcome.json', 65536)
        receipt, raw = _json(root / 'work/render-receipt.json')
        outcome_sha = hashlib.sha256(outcome_raw).hexdigest()
        if store is self:
            proof = digest(dict(binding_sha256=row['binding_sha256'], outcome_sha256=outcome_sha,
                                receipt_sha256=digest(receipt)))
            count = receipt.get('frame_count')
        else:
            proof = digest(dict(binding=row['binding_sha256'], outcome=outcome_sha,
                                receipt=hashlib.sha256(raw).hexdigest()))
            count = receipt.get('captured_frames')
            _require(binding['request'].get('static') is False and result.get('mime') == 'video/mp4',
                     'animation_method_render_media_unavailable', 404)
        _require(proof == row['proof_sha256']
                 and outcome.get('status') == receipt.get('status') == 'rendered'
                 and outcome.get('request_identity') == receipt.get('request_identity') == binding['request']['identity']
                 and outcome.get('request_sha256') == receipt.get('request_sha256') == binding['request_sha256']
                 and outcome.get('image') == binding['image'] and receipt.get('image_digest') == binding['image_digest'],
                 'animation_method_render_proof_changed')
        _require(type(result) is dict and canonical_bytes(result) == row['result']
                 and result.get('operation_id') == operation_id and result.get('technical_passed') is True
                 and result.get('source_sha256') == binding['source_sha256']
                 and result.get('input_sha256') == binding['input_sha256']
                 and result.get('frame_count') == count
                 and result['technical']['status'] == 'passed'
                 and result['technical']['evidence_sha256'] == result['runtime']['admission']['evidence_sha256'] == proof
                 and result['runtime']['image'] == binding['image']
                 and result['media']['sha256'] == receipt.get('output_sha256') == expected_media_sha256,
                 'animation_method_render_result_changed')
        return root / 'work', receipt, store is not self

    def gallery_poster(self, operation_id, expected_media_sha256):
        work, receipt, spatial = self._gallery_receipt(operation_id, expected_media_sha256)
        if spatial:
            samples = receipt.get('sample_frames')
            _require(samples and all(row['file_name'].endswith('.jpg') for row in samples),
                     'animation_method_render_poster_unavailable', 404)
            frame = samples[len(samples) // 2]
            name = f"sample-{frame['frame']:06d}.jpg"
            _require(frame['file_name'] == name, 'animation_method_render_frames_invalid')
            path = work / name
        else:
            count = receipt['frame_count']
            _require(type(count) is int and 0 < count <= MAX_FRAMES and len(receipt['frames']) == count + 1,
                     'animation_method_render_frames_invalid')
            index = count * 45 // 100
            frame = receipt['frames'][index]
            name = f'frame-{index:06d}.jpg'
            _require(frame['name'] == name, 'animation_method_render_frames_invalid')
            path = work / 'frames' / name
        raw = _read(path, 4 * 1024 * 1024)
        _require(raw[:2] == b'\xff\xd8' and raw[-2:] == b'\xff\xd9' and len(raw) == frame['bytes']
                 and hashlib.sha256(raw).hexdigest() == frame['sha256'], 'animation_method_render_frame_changed')
        return raw

    def gallery_media_path(self, operation_id, expected_media_sha256):
        work, receipt, _ = self._gallery_receipt(operation_id, expected_media_sha256)
        path = work / 'output.mp4'
        key = _gallery_file_key(path)
        _require(key[2] == receipt.get('output_bytes'), 'animation_method_render_media_changed')
        _verify_gallery_file(path, key, expected_media_sha256)
        return path

    def media_path(self, operation_id):
        from .scene_space_renderer import scene_renderer
        spatial=scene_renderer(self)
        if spatial.lookup(operation_id) is not None:
            return spatial.media_path(operation_id)
        result = self.lookup(operation_id)
        _require(result is not None and result['media'] is not None,
                 'animation_method_render_media_unavailable', 404)
        return self._directory(operation_id) / 'work/output.mp4'

    def review_frame_sizes(self, operation_id, expected_media_sha256):
        """Inventory for ordinary effect review. Spatial captures have no dense JPEG clock."""
        _, receipt, spatial = self._gallery_receipt(operation_id, expected_media_sha256)
        if spatial:
            return None
        return [row['bytes'] for row in receipt['frames'][:receipt['frame_count']]]

    def frames(self, operation_id, max_frames=12, *, indices=None):
        from .scene_space_renderer import scene_renderer
        spatial=scene_renderer(self)
        if spatial.lookup(operation_id) is not None:
            _require(indices is None, 'animation_method_sampling_frame_set_changed', 409)
            return spatial.frames(operation_id,max_frames=max_frames)
        _require(type(max_frames) is int and 1 <= max_frames <= 24,
                 'animation_method_render_frame_budget_invalid', 422)
        result = self.lookup(operation_id)
        _require(result is not None and result['media'] is not None,
                 'animation_method_render_media_unavailable', 404)
        root = self._directory(operation_id) / 'work'
        receipt, _ = _json(root / 'render-receipt.json')
        count = receipt['frame_count']
        from .visual_sampling import select_indices
        indices = select_indices('explicit' if indices is not None else 'method_uniform',
                                 count, max_frames, indices=indices)
        return [dict(timestamp_seconds=index / 24, mime='image/jpeg',
                     raw=_read(root / 'frames' / receipt['frames'][index]['name'], 4 * 1024 * 1024))
                for index in indices]

    def prepare_sampling(self, owner, operation_id, max_frames=12, *, deadline_at=None, indices=None):
        """Explicit advance-only registration of verified native frame bytes."""
        service = self.sampling_service
        if service is None:
            return None
        from .scene_space_renderer import scene_renderer
        spatial = scene_renderer(self)
        if spatial.lookup(operation_id) is not None:
            _require(indices is None, 'animation_method_sampling_frame_set_changed', 409)
            return spatial.prepare_sampling(owner, operation_id, max_frames=max_frames,
                                            deadline_at=deadline_at)
        result = self.lookup(operation_id)
        stop=self.stopping_proof(operation_id)
        _require(result is not None and stop is not None and stop.get('stop_proven') is True
                 and result.get('technical_passed') is True and result.get('media') is not None,
                 'animation_method_render_media_unavailable', 409)
        source = dict(provider='method-native-frames', render_operation_id=operation_id,
            stopping_proof=deepcopy(stop),
            source_sha256=result.get('source_sha256'), media=deepcopy(result.get('media')),
            evidence_sha256=result.get('evidence_sha256') or result.get('technical',{}).get('evidence_sha256'),
            runtime=deepcopy(result.get('runtime')))
        root = self._directory(operation_id) / 'work'
        receipt, receipt_raw = _json(root / 'render-receipt.json')
        source['receipt_sha256'] = hashlib.sha256(receipt_raw).hexdigest()
        policy = dict(strategy='method_uniform', frame_count=receipt['frame_count'], max_frames=max_frames,
                      fps=24, origin='native_renderer_jpeg', quality='original_render_receipt',
                      selection_scope='legacy_round_grid_without_short_clip_coverage_expansion')
        from .visual_sampling import select_indices
        if indices is not None:
            policy.update(strategy='explicit', indices=list(indices), selection_scope='effect_criteria_v1')
        selected = select_indices(policy['strategy'], receipt['frame_count'], max_frames, indices=indices)

        def provider(actual_owner, selected_source, selected_policy, check):
            _require(actual_owner == owner and selected_source == source and selected_policy == policy,
                     'animation_method_sampling_binding_changed', 409)
            frames = self.frames(operation_id, max_frames=max_frames, indices=selected)
            values = []
            for index, row in zip(selected, frames):
                check()
                if indices is not None:
                    _require(hashlib.sha256(row['raw']).hexdigest() == receipt['frames'][index]['sha256'],
                             'animation_method_render_frame_changed', 409)
                values.append(dict(row, frame_id='native-' + str(index), absolute_frame=index,
                    evidence_kind='native_renderer_jpeg', clock_basis='absolute_renderer_frame'))
            _require(len(values) == len(selected), 'animation_method_sampling_frame_set_changed', 409)
            return dict(source=source, frames=values)

        sampling_id = 'native-' + digest(dict(owner=owner, source=source, policy=policy))
        saved = service.prepare_native(owner, sampling_id, source, policy, provider=provider,
                                       deadline_at=deadline_at)
        _require(saved.get('status') == 'completed', 'animation_method_sampling_unavailable', 409)
        return dict(operation_id=sampling_id, manifest_sha256=saved['manifest_sha256'])

    def read_sampling(self, owner, reference):
        _require(self.sampling_service is not None, 'animation_method_sampling_unavailable', 503)
        saved = self.sampling_service.get(owner, reference['operation_id'])
        _require(saved.get('status') == 'completed'
                 and saved.get('manifest_sha256') == reference['manifest_sha256'],
                 'animation_method_sampling_binding_changed', 409)
        return [{key: row[key] for key in ('timestamp_seconds', 'mime', 'raw', 'capture') if key in row}
                for row in self.sampling_service.read_frames(owner, reference['operation_id'])]
