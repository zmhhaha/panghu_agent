"""Production admission and isolated, bounded execution for Python2D prefabs."""
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys
from tempfile import TemporaryFile
import time

from agent_service.contracts import ServiceError
from agent_service.profiles.video_python2d_contract import default_limits, description
from . import python2d_renderer as renderer
from .python2d_resource import Python2DProducer, MAX_FRAME_BYTES
from .resource_plan import require


# A fixed entry point, no user-controlled module names, source code or environment.
# The image installs the pinned ABI in its own directory. In particular the
# workbench's own Pillow and NumPy versions need not match the renderer's.
_BOOT = """import runpy,sys
sys.path.insert(0, sys.argv.pop(1))
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""
_DEPS = Path('/opt/python2d')
_LOG = logging.getLogger(__name__)


class PrefabRenderer:
    def __init__(self, dependencies=_DEPS):
        self.path = Path(renderer.__file__).resolve()
        self.dependencies = Path(dependencies).resolve()
        self.identity = dict(requirement=renderer.PRODUCER_REQUIREMENT,
                             renderer_sha256=sha256(self.path.read_bytes()).hexdigest(),
                             architecture=platform.machine(), python=sys.implementation.cache_tag)

    @staticmethod
    def preflight(recipe):
        validate_size(recipe)
        raw = json.dumps(recipe, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
        require(len(raw) <= renderer.MAX_REQUEST, 'python2d_recipe_invalid')
        return raw

    def frames(self, recipe, start, end, deadline):
        raw = self.preflight(recipe)
        require(0 <= start < end <= recipe['frame_count'] and end-start <= renderer.MAX_BATCH,
                'python2d_frame_budget', 413)
        command = [sys.executable, '-I', '-B', '-S', '-c', _BOOT, str(self.dependencies),
                   str(self.path), '--start', str(start), '--end', str(end)]
        env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
        env.update(OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
        # The child has no network client, queue credentials, untrusted code,
        # uploader or persistent output path. Wait for exit before publishing.
        with TemporaryFile() as output:
            remaining = min(60.0, deadline - time.time())
            require(remaining > 0, 'python2d_stopped', 409)
            try:
                result = subprocess.run(command, input=raw, env=env, stdout=output,
                                        stderr=subprocess.DEVNULL, timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                raise ServiceError('python2d_render_timeout', 504) from exc
            except OSError as exc:
                raise ServiceError('python2d_runtime_unavailable', 503) from exc
            require(result.returncode == 0, 'python2d_render_failed', 502)
            output.seek(0)
            for _ in range(start, end):
                header = output.read(4)
                require(len(header) == 4, 'python2d_incomplete_resource', 502)
                size, = struct.unpack('>I', header)
                require(0 < size <= MAX_FRAME_BYTES, 'python2d_frame_budget', 413)
                data = output.read(size)
                require(len(data) == size, 'python2d_incomplete_resource', 502)
                yield data
            require(not output.read(1), 'python2d_extra_frame', 502)

    def probe(self):
        from .python2d_resource import _inspect
        for backend in default_limits()['backends']:
            recipe = renderer.example_recipe(64, 36, 2, backend=backend)
            frames = list(self.frames(recipe, 0, 2, time.time()+25))
            require(len(frames) == 2 and _inspect(frames[0], recipe) != _inspect(frames[1], recipe),
                    'python2d_probe_failed', 503)


def validate_size(recipe):
    limits = default_limits()
    require(recipe['width'] <= limits['max_width'] and recipe['height'] <= limits['max_height']
            and recipe['frame_count'] <= limits['max_frames']
            and recipe['backend'] in limits['backends'], 'python2d_frame_budget', 413)


def create_producer(store, *, runtime=None):
    if runtime is None and os.environ.get('VIDEO_PYTHON2D_PREFABS') != '1':
        return None
    try:
        runtime = runtime or PrefabRenderer()
        runtime.probe()
        return Python2DProducer(Path(store.path).with_suffix('.python2d.sqlite3'), runtime)
    except (ServiceError, OSError, ValueError, RuntimeError):
        _LOG.warning('Python2D unavailable, omitting the production offer', exc_info=True)
        return None


def offer(film, producer):
    def current(owner):
        if not (film is not None and film.enabled and callable(getattr(film, 'register_python2d_resource', None))):
            return None
        film.readiness()
        caps = producer.capabilities()
        limits = default_limits()
        return dict(id='python2d', kind=caps['kind'], revision=caps['revision'],
                    admitted=caps['admitted'], capabilities=caps['capabilities'],
                    description=description(limits), limits=limits)
    return current
