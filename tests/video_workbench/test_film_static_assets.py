import hashlib
import os
from pathlib import Path

import pytest

from video_workbench.deploy.film_static_assets import install


def test_init_can_repeat_and_repair_incomplete_files(tmp_path, monkeypatch):
    destination = tmp_path / 'assets'
    destination.mkdir()
    source = tmp_path / 'NotoSansCJK-Regular.ttc'
    target = destination / source.name
    source.write_bytes(b'ttcf-content')
    items = {source.name: hashlib.sha256(source.read_bytes()).hexdigest()}
    target.write_bytes(b'ttcf')
    if os.name != 'nt':
        target.chmod(0o444)
    install(tmp_path, destination, items)
    assert target.read_bytes() == source.read_bytes()
    assert not target.stat().st_mode & 0o222
    monkeypatch.setattr(Path, 'replace', lambda *args: pytest.fail('rewrote a verified file'))
    install(tmp_path, destination, items)
    assert list(destination.iterdir()) == [target]
    source.write_bytes(b'corrupt')
    with pytest.raises(ValueError, match='integrity'):
        install(tmp_path, destination, items)
    assert target.read_bytes() == b'ttcf-content'


def test_init_keeps_old_content_on_interrupted_replace(tmp_path, monkeypatch):
    destination = tmp_path / 'assets'
    destination.mkdir()
    source = tmp_path / 'film_composition.mjs'
    target = destination / source.name
    target.write_bytes(b'previous')
    source.write_bytes(b'new')
    items = {source.name: hashlib.sha256(b'new').hexdigest()}

    def fail_replace(*args):
        raise OSError('interrupted')

    monkeypatch.setattr(Path, 'replace', fail_replace)
    with pytest.raises(OSError):
        install(tmp_path, destination, items)
    assert target.read_bytes() == b'previous'
    assert list(destination.iterdir()) == [target]


def test_init_rejects_unsafe_paths_and_module_crlf(tmp_path):
    destination = tmp_path / 'assets'
    destination.mkdir()
    source = tmp_path / 'film_composition.mjs'
    source.write_bytes(b'bad\r\n')
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match='integrity'):
        install(tmp_path, destination, {source.name: sha})
    with pytest.raises(ValueError, match='filename'):
        install(tmp_path, destination, {'../module': sha})
    assert not list(destination.iterdir())
