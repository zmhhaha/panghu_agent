"""Standalone python3 -B -c script for the film-static-assets init container."""
import hashlib
import json
import os
from pathlib import Path
import tempfile


def verify(path, expected):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'expected a regular film asset: {path}')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected or (path.suffix == '.mjs' and b'\r' in raw):
        raise ValueError(f'film asset integrity check failed: {path}')
    return raw


def install(root, destination, items):
    for name, expected in items.items():
        if not name or Path(name).name != name or name in ('.', '..'):
            raise ValueError('expected a film asset filename')
        raw = verify(root / name, expected)
        target = destination / name
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f'unsafe film asset destination: {target}')
        if target.is_file() and target.read_bytes() == raw:
            if target.stat().st_mode & 0o7777 != 0o444:
                target.chmod(0o444)
            continue
        # The pod's emptyDir can survive a node restart, including an interrupted copy.
        # A rename in this same directory also replaces a read-only stale file on Linux.
        with tempfile.TemporaryDirectory(dir=destination, prefix='.film-') as staging:
            temporary = Path(staging) / name
            temporary.write_bytes(raw)
            verify(temporary, expected)
            temporary.chmod(0o444)
            temporary.replace(target)
        verify(target, expected)


def main():
    assets = json.loads(os.environ['FILM_ASSETS'])
    helpers = json.loads(os.environ['FILM_HELPERS'])
    destination = Path('/film-assets')
    install(Path('/opt/assets'), destination, assets)
    install(Path('/opt/renderer'), destination, helpers)
    print(json.dumps(dict(status='fixed_assets_and_helpers_verified', assets=len(assets), helpers=len(helpers))))


if __name__ == '__main__':
    main()
