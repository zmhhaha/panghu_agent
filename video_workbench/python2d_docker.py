"""Opt-in Linux Docker adapter. Never pull images, bind mounts or run recipe code."""
from hashlib import sha256
import json
import math
import os
import re
import select
import struct
import subprocess
from tempfile import TemporaryFile
import time
from uuid import uuid4

from . import animation_lab_capture as docker
from .python2d_renderer import MAX_BATCH, MAX_REQUEST, PRODUCER_REQUIREMENT, validate_recipe


_IMAGE_ID = re.compile(r'sha256:[a-f0-9]{64}')
_LIMITS = ('--network=none', '--read-only', '--user=10001:10001', '--cap-drop=ALL',
           '--security-opt=no-new-privileges', '--cpus=0.5', '--memory=384m', '--memory-swap=384m',
           '--pids-limit=32', '--restart=no', '--log-driver=none')


def _error(code, status=503):
    from agent_service.contracts import ServiceError
    return ServiceError(code, status)


def _read(pipe, count, deadline, *, eof=False):
    data = bytearray()
    while len(data) < count:
        if not select.select([pipe], [], [], docker._remaining(deadline, 150))[0]:
            raise TimeoutError()
        block = os.read(pipe.fileno(), min(65536, count - len(data)))
        if not block:
            if eof and not data:
                return b''
            raise ValueError('truncated frame')
        data.extend(block)
    return bytes(data)


def _attach(cid, payload, count, deadline):
    # A private stdin spool avoids a blocking write if the daemon fails before
    # attaching stdin. The worker receives only the bytes, never a filesystem path.
    with TemporaryFile() as source:
        source.write(payload)
        source.seek(0)
        process = subprocess.Popen(['docker', 'container', 'start', '--attach', '--interactive', cid],
            stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        try:
            total = 0
            for _ in range(count):
                length, = struct.unpack('>I', _read(process.stdout, 4, deadline))
                total += length
                if not 0 < length <= docker.MAX_FRAME_BYTES or total > docker.MAX_EVIDENCE_BYTES:
                    raise ValueError('frame budget')
                yield _read(process.stdout, length, deadline)
            if _read(process.stdout, 1, deadline, eof=True) or process.wait(docker._remaining(deadline)) != 0:
                raise ValueError('invalid output or exit')
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)


class DockerRenderer:
    def __init__(self, image):
        if type(image) is not str or not (_IMAGE_ID.fullmatch(image) or docker._IMAGE.fullmatch(image)):
            raise _error('python2d_image_invalid', 422)
        self._image = image

    @property
    def identity(self):
        return dict(schema='video.python2d-docker.v1', image=self._image,
                    libraries=PRODUCER_REQUIREMENT['python2d']['libraries'].copy(), limits=list(_LIMITS))

    def _image_id(self, deadline):
        info = json.loads(docker._checked(['image', 'inspect', '--format', docker._IMAGE_FORMAT,
                                           self._image], deadline))
        ref = docker._IMAGE.fullmatch(self._image)
        image_id = info['image_id']
        if not _IMAGE_ID.fullmatch(image_id):
            raise ValueError('invalid image ID')
        if ref:
            if ref[1] + '@' + ref[2] not in (info.get('repo_digests') or []):
                raise ValueError('unmatched repository digest')
        elif image_id != self._image:
            raise ValueError('unmatched image ID')
        return image_id

    def frames(self, recipe, start, end, deadline):
        try:
            validate_recipe(recipe)
            payload = docker._canonical(recipe)
            if not (type(start) is type(end) is int and 0 <= start < end <= recipe['frame_count']
                    and end - start <= MAX_BATCH and len(payload) <= MAX_REQUEST
                    and type(deadline) in (int, float) and math.isfinite(deadline)):
                raise ValueError()
        except (KeyError, TypeError, ValueError, OverflowError):
            raise _error('python2d_batch_invalid', 422) from None
        expires = time.monotonic() + min(150, deadline - time.time())
        if time.monotonic() >= expires:
            raise _error('python2d_stopped', 409)
        try:
            image_id = self._image_id(expires)
        except Exception:
            raise _error('python2d_image_unavailable') from None

        owner = dict(name='python2d-' + uuid4().hex, token=uuid4().hex, image_id=image_id, container_id=None,
                     capture=sha256(struct.pack('>II', start, end) + payload).hexdigest())
        args = ['container', 'create', '--name', owner['name'], '--label', docker._OWNER + '=' + owner['token'],
                '--label', docker._CAPTURE + '=' + owner['capture'], '--pull=never', '--interactive', *_LIMITS,
                '--entrypoint=python', image_id, '-B', '-m', 'video_workbench.python2d_renderer',
                '--start', str(start), '--end', str(end)]
        try:
            cid = docker._checked(args, expires)
            if not docker._SHA.fullmatch(cid):
                raise ValueError('invalid container ID')
            owner['container_id'] = cid
            if not docker._owned(docker._container(cid, expires), **owner):
                raise ValueError('unmatched container')
            yield from _attach(cid, payload, end - start, expires)
            final = docker._container(cid, expires)
            if not (docker._owned(final, **owner) and final['running'] is False
                    and final['exit_code'] == 0 and final['oom_killed'] is False):
                raise ValueError('unsuccessful worker exit')
        except Exception:
            if time.time() >= deadline:
                raise _error('python2d_stopped', 409) from None
            raise _error('python2d_render_failed') from None
        finally:
            # The caller may close the generator after any frame. A terminated
            # CLI is not proof that the daemon stopped the owned container.
            try:
                docker._cleanup(**owner, deadline=time.monotonic() + 20)
            except Exception:
                raise _error('python2d_stop_unknown') from None
