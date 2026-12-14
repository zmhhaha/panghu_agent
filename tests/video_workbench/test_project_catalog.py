import json

import pytest

from video_workbench import project_catalog as catalog
from video_workbench.production_workspace_git import WorkspaceGit
from video_workbench.store import Store


@pytest.fixture
def pair(tmp_path):
    store = Store(tmp_path / 'workbench.db')
    remote = tmp_path / 'projects.git'
    remote.mkdir()
    git = WorkspaceGit(remote)
    git._initialize(remote)
    c = catalog.ProjectCatalog(store, git, 'manager')
    project = store.create_project('manager', {'title': 'Original', 'script': 'never share this'})
    return c, project['id']


def test_new_offline_project_queued_restart_and_remote_updates(pair, monkeypatch):
    c, key = pair
    with monkeypatch.context() as m:
        def fail(*args):
            raise OSError()
        m.setattr(catalog, 'sync_catalog', fail)
        with pytest.raises(OSError):
            c.sync()
    c = catalog.ProjectCatalog(c.store, c.git, c.owner)
    c.sync()
    _, rows = catalog.read_catalog(c.git)
    assert set(rows) == {key}
    assert b'never share' not in rows[key] and b'manager' not in rows[key]
    c.archive(c.owner, key, 1, True)
    doc = json.loads(rows[key])
    doc.update(title='Renamed')
    catalog.sync_catalog(c.git, lambda files: {key: catalog.encode(doc)})
    c.sync()
    _, rows = catalog.read_catalog(c.git)
    assert json.loads(rows[key])['title'] == 'Renamed'
    assert json.loads(rows[key])['visibility'] == 'archived'
    assert c.status == 'synced'


def test_project_archived_during_push_is_not_lost(pair, monkeypatch):
    c, key = pair
    real = catalog.sync_catalog
    def race(git, decide):
        result = real(git, decide)
        c.archive(c.owner, key, 1, True)
        return result
    with monkeypatch.context() as m:
        m.setattr(catalog, 'sync_catalog', race)
        c.sync()
    c.sync()
    assert json.loads(catalog.read_catalog(c.git)[1][key])['visibility'] == 'archived'


def test_remote_deletion_cannot_be_resurrected_by_local_archive(pair, monkeypatch):
    c, key = pair
    c.sync()
    c.archive(c.owner, key, 1, True)
    def removed(git, decide):
        assert decide({}) == {}
        return 'new', {}
    monkeypatch.setattr(catalog, 'sync_catalog', removed)
    c.sync()
    assert c.status == 'conflict'
    assert not c.listing(c.owner)['projects']
    assert not c.listing(c.owner, archived=True)['projects']
    assert c.store.list_projects(c.owner)[0]['title'] == 'Original'


def test_invalid_remote_document_retains_previous_cache(pair, monkeypatch):
    c, key = pair
    c.sync()
    old = c.head
    monkeypatch.setattr(catalog, 'read_catalog', lambda *a, **kw: ('new', {key: b'{}'}))
    with pytest.raises(ValueError):
        c.sync()
    assert c.head == old
    with c.store.transaction() as db:
        assert json.loads(c._entry(db, key)['document'])['title'] == 'Original'
