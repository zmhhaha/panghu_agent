"""Windows job entry point. Paths and the admitted source release come only from the operator."""
import json
import os
import re
from pathlib import Path, PureWindowsPath
import sys
import time

from agent_service.contracts import canonical_bytes
from .gpu_render_protocol import check, pack_result
from .hyperframes_film_export import export_film_browser_bundle
from .hyperframes_film_snapshot import MAX_REQUEST_BYTES, decode_film_execution_snapshot


def local(name):
    value = Path(os.environ[name])
    check(value.is_absolute())
    return value.resolve(strict=True)


def _admitted_release(settings, snapshot):
    sources = settings if type(settings) is list else [settings]
    check(0 < len(sources) <= 4 and all(type(entry) is dict and
        set(entry) == {'runtime_fingerprint', 'trusted_host_sha256', 'image'} for entry in sources))
    matches = [entry for entry in sources if entry['image'] == snapshot.get('image')]
    check(len(matches) == 1)
    return matches[0]


def render(source, target):
    try:
        _render(source, target)
    except Exception as error:
        # A browser report is more specific. Keep it if present.
        code = getattr(error, 'code', '')
        if not isinstance(code, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,95}', code):
            code = 'gpu_render_failed'
        stage = ('audio' if 'audio' in code else 'verify' if 'result' in code or 'media' in code
                 else 'input' if 'snapshot' in code or 'archive' in code else 'export')
        try:
            with (target.parent / 'render-failure.json').open('xb') as report:
                report.write(canonical_bytes(dict(schema='video.render-failure.v1', stage=stage,
                    code=code, frame=None, comparison=None)))
        except OSError:
            pass
        raise


def _render(source, target):
    import playwright

    start = time.monotonic()
    check(source.stat().st_size <= MAX_REQUEST_BYTES and source.is_file() and not source.is_symlink())
    check(target.parent.resolve() == source.parent.resolve() and not target.exists())
    data = source.read_bytes()
    snapshot = json.loads(data)
    release = _admitted_release(json.loads(local('GPU_RENDER_RUNTIME_CONFIG').read_bytes()), snapshot)
    check(canonical_bytes(snapshot) == data)
    files = decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'], **release)
    del data
    # The snapshot is portable across filesystems. Reject Windows name aliases before staging.
    for name in files:
        check(':' not in name and '\\' not in name and not Path(name).is_absolute()
              and all(part and part.rstrip(' .') == part
                      and not (os.path.isreserved(part) if hasattr(os.path, 'isreserved')
                               else PureWindowsPath(part).is_reserved())
                      for part in name.split('/')))
    engine = Path(playwright.__file__).parent / 'driver/package/index.mjs'
    os.environ['PANGHU_LOCAL_PLAYWRIGHT'] = str(engine.resolve(strict=True))
    result = export_film_browser_bundle(files, expected_bundle_sha256=snapshot['bundle_sha256'],
        scratch_dir=target.parent.resolve(), chromium_path=str(local('GPU_RENDER_CHROME')),
        hyperframes_dist=str(local('GPU_RENDER_HYPERFRAMES_DIST')), desktop_gpu=True,
        timeout_seconds=snapshot['timeout_seconds'], frame_window=snapshot.get('frame_window'))
    packet = pack_result(snapshot, result, time.monotonic()-start, os.environ['GPU_RENDER_DEVICE_ID'])
    with target.open('xb') as stream:
        stream.write(packet)


if __name__ == '__main__':
    render(Path(sys.argv[1]), Path(sys.argv[2]))
