from unittest.mock import Mock

import pytest

from agent_service.contracts import ServiceError
from test_art_library import consistent, module, repository, SERIES


def test_retry_read_and_recheck_latest_pinned_package(tmp_path, monkeypatch):
    repo = repository(tmp_path)
    pack = consistent([module('child', b'old')])
    first = repo.publish(*pack)
    lock = repo.lock(SERIES, first['commit'])
    other = repo.publish(*consistent([module('child', b'new')]))
    next_lock = repo.lock(SERIES, other['commit'])
    packages = [repo.read(SERIES, x['commit']) for x in [first, other]]
    read = Mock(side_effect=[ServiceError('production_workspace_git_failed',503), *packages])
    monkeypatch.setattr(repo, 'read', read)
    monkeypatch.setattr('video_workbench.art_library.time.sleep', lambda _:None)
    previous = repo.locked_files(lock)
    assert previous['child']['characters/child.mjs'] == b'old'
    previous['child'].clear()
    assert repo.locked_files(lock)['child']['characters/child.mjs'] == b'old'
    assert read.call_count == 2
    packages[0]['files']['characters/child.mjs'] = b'changed'
    with pytest.raises(ServiceError, match='series_art_locked_file_missing'):
        repo.locked_files(lock)
    assert repo.locked_files(next_lock)['child']['characters/child.mjs'] == b'new'
    assert read.call_count == 3


@pytest.mark.parametrize('code,count',[('production_workspace_git_unavailable',3),
                                      ('production_workspace_commit_missing',1),
                                      ('series_art_manifest_invalid',1)])
def test_never_cache_failed_fetch_or_retry_invalid_content(tmp_path, monkeypatch, code, count):
    repo = repository(tmp_path)
    mock = Mock(side_effect=ServiceError(code, 503))
    monkeypatch.setattr(repo, 'read', mock)
    monkeypatch.setattr('video_workbench.art_library.time.sleep', lambda _:None)
    with pytest.raises(ServiceError, match=code):
        repo._read_locked(SERIES, 'a' * 40)
    assert mock.call_count == count
    assert repo._locked_package is None
