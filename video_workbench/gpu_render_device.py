"""Windows job entry point. Paths and the admitted source release come only from the operator."""
import json
import os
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


def render(source, target):
    import playwright

    start = time.monotonic()
    check(source.stat().st_size <= MAX_REQUEST_BYTES and source.is_file() and not source.is_symlink())
    check(target.parent.resolve() == source.parent.resolve() and not target.exists())
    release = json.loads(local('GPU_RENDER_RUNTIME_CONFIG').read_bytes())
    check(set(release) == {'runtime_fingerprint', 'trusted_host_sha256', 'image'})
    data = source.read_bytes()
    snapshot = json.loads(data)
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
