"""Bridge executor-only PVCs to the host Docker daemon for one isolated attempt."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat

from agent_service.contracts import ServiceError
from .animation_creation_renderer import _plain, _read, _write


DATA_ROOT = Path('/var/lib/video-animation-creation')
_STORES = {'method-renders', 'video-learning-renders', 'picture-renders'}
_MAX_ENTRIES = 8192
_MAX_BYTES = 256 * 1024 * 1024
_MAX_FILE = 32 * 1024 * 1024


def enabled(root):
    if os.environ.get('VIDEO_ANIMATION_LOCAL_STAGE') != '1' or not root.is_relative_to(DATA_ROOT):
        return False
    parts = root.relative_to(DATA_ROOT).parts
    return bool(parts and parts[0] in _STORES and '..' not in parts)


def _check(value):
    if not value:
        raise ServiceError('animation_method_render_stage_invalid', 409)


def _reclaim(path, info, mode):
    # CHOWN and FOWNER, but no DAC_OVERRIDE. The stopped renderer can leave
    # private directories that the executor cannot otherwise traverse or unlink.
    if os.name == 'posix':
        if info.st_uid != os.geteuid():
            os.chown(path, os.geteuid(), -1, follow_symlinks=False)
        path.chmod(mode)


def _copy_tree(source, target, *, publish):
    count = total = 0

    def copy(path, dest, depth):
        nonlocal count, total
        count += 1
        _check(count <= _MAX_ENTRIES and depth <= 8)
        info = _plain(path).lstat()
        if stat.S_ISDIR(info.st_mode):
            if publish:
                _reclaim(path, info, 0o700)
            dest.mkdir(mode=0o700)
            with os.scandir(path) as entries:
                for entry in entries:
                    copy(path / entry.name, dest / entry.name, depth + 1)
            if not publish:
                dest.chmod(0o755)
            return
        total += info.st_size
        _check(depth > 0 and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
               and info.st_size <= _MAX_FILE and total <= _MAX_BYTES)
        if publish and not info.st_mode & stat.S_IROTH:
            _reclaim(path, info, 0o600)
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
        with os.fdopen(os.open(path, flags), 'rb') as stream:
            opened = os.fstat(stream.fileno())
            _check(os.path.samestat(info, opened) and opened.st_nlink == 1)
            raw = stream.read(info.st_size + 1)
            _check(len(raw) == info.st_size)
        if publish:
            _write(dest, raw)
        else:
            with dest.open('xb') as stream:
                stream.write(raw)
            dest.chmod(0o644)

    copy(source, target, 0)


def prepare(root, token, runtime_names):
    parent = _plain(DATA_ROOT / '.render-staging')
    parent.mkdir(mode=0o700, exist_ok=True)
    # The owner token is a fresh UUID already recorded in render-start.json.
    stage = parent / token
    stage.mkdir(mode=0o700)
    try:
        _copy_tree(root / 'input', stage / 'input', publish=False)
        for name in ('host.mjs', *runtime_names):
            raw = _read(root / name, 1024 * 1024)
            target = stage / name
            target.write_bytes(raw)
            target.chmod(0o644)
        return stage
    except BaseException:
        shutil.rmtree(stage)
        raise


def publish_work(root, stage):
    """Expose only a fully copied tree, never rename across filesystems."""
    work = stage / 'work'
    target = root / 'work'
    temp = root / ('.publishing-' + stage.name)
    _check(not os.path.lexists(target) and not os.path.lexists(temp))
    try:
        _copy_tree(work, temp, publish=True)
        temp.rename(target)
    except BaseException:
        if temp.is_dir():
            shutil.rmtree(temp)
        raise


def discard(stage):
    _check(stage.parent == DATA_ROOT / '.render-staging')
    shutil.rmtree(_plain(stage))
