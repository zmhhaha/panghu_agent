"""Project navigation against real SQLite and a local, private bare repository."""

import json

import pytest
from fastapi.testclient import TestClient

from video_workbench.app import create_app
from video_workbench.project_catalog import SCHEMA, encode
from video_workbench.project_catalog_git import read_catalog, sync_catalog
from video_workbench.production_workspace_git import WorkspaceGit


OWNER = 'local-developer'
HISTORY = '4ce02605-69a6-4f71-9b9f-21f6f8a4ab3b'
HIDDEN = '9846f5d8-3b44-4471-8a65-16c5f95c5ab1'
FIELDS = dict(title='New production', script='Private script', style='Private direction')


@pytest.fixture
def env(tmp_path, monkeypatch):
    remote = tmp_path / 'catalog.git'
    remote.mkdir()
    git = WorkspaceGit(remote)
    git._initialize(remote)
    monkeypatch.setenv('VIDEO_PROJECT_CATALOG_OWNER', OWNER)
    monkeypatch.setattr('video_workbench.production_workspace._production_git', lambda: git)
    app = create_app(db_path=tmp_path / 'projects.db', local_mode=True,
                     background=False, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        session = client.get('/api/session').json()
        assert session['user_id'] == OWNER
        client.headers['X-CSRF-Token'] = session['csrf_token']
        yield client, app.state.store.catalog, git


def historical(key, visibility='active'):
    return encode(dict(schema=SCHEMA, id=key, title='Earlier production', visibility=visibility,
                       created_at=10, updated_at=11, version_count=3, latest_version='render-3'))


def listing(client, **params):
    response = client.get('/api/projects', params=params)
    assert response.status_code == 200
    result = response.json()
    assert result['catalog_enabled']
    return result['projects']


def change(client, key, action, revision, **kwargs):
    return client.post(f'/api/projects/{key}/{action}', json=dict(expected_revision=revision), **kwargs)


def test_unsynced_creation_survives_first_pull_and_history_is_navigation_only(env):
    client, catalog, git = env
    sync_catalog(git, lambda _: {HISTORY: historical(HISTORY), HIDDEN: historical(HIDDEN, 'hidden')})
    assert client.post('/api/projects', json=FIELDS, headers={'X-CSRF-Token': ''}).status_code == 403
    assert listing(client) == []
    project = client.post('/api/projects', json=FIELDS).json()
    key = project['id']
    pending, = listing(client)
    assert pending['id'] == key and pending['catalog_pending'] and not pending['catalog_only']
    assert client.get('/api/projects').json()['catalog_status'] == 'pending'
    catalog.sync()
    local, history = listing(client)
    assert local['id'] == key and not local['catalog_pending'] and not local['catalog_only']
    assert history['id'] == HISTORY and history['catalog_only']
    assert history['version_count'] == 3 and history['latest_version'] == 'render-3'
    assert history['repository_url'].endswith('/tree/main/projects/' + HISTORY)
    assert client.get('/api/projects').json()['catalog_status'] == 'synced'
    assert listing(client, deleted=True) == listing(client, archived=True) == []
    assert client.get('/api/projects', params=dict(deleted=True, archived=True)).status_code == 422
    assert client.get('/api/projects/' + key).json()['script'] == FIELDS['script']
    assert client.get('/api/projects/' + HISTORY).status_code == 404
    for action in ('trash', 'restore'):
        assert change(client, HISTORY, action, history['revision']).status_code == 404
    assert change(client, HIDDEN, 'unarchive', 1).status_code == 404
    _, files = read_catalog(git)
    assert files[HISTORY] == historical(HISTORY) and files[HIDDEN] == historical(HIDDEN, 'hidden')
    summary = json.loads(files[key])
    assert summary['title'] == FIELDS['title'] and summary['visibility'] == 'active'
    assert not {'owner', 'script', 'style', 'scenes', 'workflow_automation'} & summary.keys()


def test_history_only_visible_through_owner_catalog_no_external_link_needed(env):
    from types import SimpleNamespace
    from agent_service.contracts import ServiceError
    client, catalog, git = env
    sync_catalog(git, lambda _: {HISTORY: historical(HISTORY), HIDDEN: historical(HIDDEN, 'hidden')})
    catalog.sync()
    record = dict(stage='全片配音 · 待确认', runs=[dict(id='previous')])
    catalog.history = SimpleNamespace(projects={HISTORY: record, HIDDEN: record})
    assert listing(client)[0]['stage'] == record['stage']
    path = f'/api/v1/projects/{HISTORY}/catalog-history'
    assert client.get(path).json()['runs'] == record['runs']
    with pytest.raises(ServiceError):
        catalog.history_entry('unrelated', HISTORY)
    assert client.get(path.replace(HISTORY, HIDDEN)).status_code == 404
    assert client.get(path.replace(HISTORY, HIDDEN) + '/media/video-id').status_code == 404
    change(client, HISTORY, 'archive', 1).raise_for_status()
    assert client.get(path).json()['stage'] == record['stage']
    assert client.get('/api/projects/'+HISTORY).status_code == 404
    assert not catalog.store.list_projects(OWNER)


@pytest.mark.parametrize('historical_only', [False, True])
def test_archive_and_unarchive_require_csrf_and_current_catalog_revision(env, historical_only):
    client, catalog, git = env
    if historical_only:
        sync_catalog(git, lambda _: {HISTORY: historical(HISTORY)})
    else:
        client.post('/api/projects', json=FIELDS).raise_for_status()
    catalog.sync()
    project, = listing(client)
    key, revision = project['id'], project['catalog_revision']
    for action in ('archive', 'unarchive'):
        assert change(client, key, action, revision, headers={'X-CSRF-Token': ''}).status_code == 403
    archived = change(client, key, 'archive', revision).json()['project']
    assert archived['archived'] and archived['catalog_revision'] == revision + 1
    assert change(client, key, 'unarchive', revision).status_code == 409
    assert listing(client) == listing(client, deleted=True) == []
    archived_row, = listing(client, archived=True)
    assert archived_row['id'] == key and archived_row['archived'] and archived_row['catalog_pending']
    catalog.sync()
    assert json.loads(read_catalog(git)[1][key])['visibility'] == 'archived'
    archived_row, = listing(client, archived=True)
    assert not archived_row['catalog_pending']
    if not historical_only:
        assert archived_row['revision'] == project['revision'] != archived_row['catalog_revision']
        assert client.get('/api/projects/' + key).json()['script'] == FIELDS['script']
    active = change(client, key, 'unarchive', archived_row['catalog_revision']).json()['project']
    assert not active['archived']
    catalog.sync()
    assert json.loads(read_catalog(git)[1][key])['visibility'] == 'active'
    restored, = listing(client)
    assert restored['id'] == key and restored['catalog_only'] == historical_only
    assert listing(client, archived=True) == []


def test_trash_restore_use_project_revision_and_never_archive_deleted_entries(env):
    client, catalog, git = env
    project = client.post('/api/projects', json=FIELDS).json()
    key = project['id']
    change(client, key, 'archive', listing(client)[0]['catalog_revision']).raise_for_status()
    archived, = listing(client, archived=True)
    assert change(client, key, 'trash', archived['catalog_revision']).status_code == 409
    trashed = change(client, key, 'trash', project['revision']).json()['project']
    assert trashed['deleted_at'] and trashed['revision'] > project['revision']
    catalog.sync()
    assert json.loads(read_catalog(git)[1][key])['visibility'] == 'hidden'
    assert listing(client) == listing(client, archived=True) == []
    deleted, = listing(client, deleted=True)
    assert deleted['id'] == key and deleted['deleted_at'] == trashed['deleted_at']
    assert client.get('/api/projects/' + key).status_code == 404
    for action in ('archive', 'unarchive'):
        assert change(client, key, action, deleted['catalog_revision']).status_code == 404
    assert change(client, key, 'restore', project['revision']).status_code == 409
    restored = change(client, key, 'restore', deleted['revision']).json()['project']
    assert restored['deleted_at'] is None
    assert listing(client, deleted=True) == listing(client, archived=True) == []
    catalog.sync()
    assert json.loads(read_catalog(git)[1][key])['visibility'] == 'active'
    active, = listing(client)
    assert active['id'] == key and not active['archived']
    assert client.get('/api/projects/' + key).json()['script'] == FIELDS['script']


def test_catalog_cannot_grant_access_to_another_owners_project(env):
    client, catalog, git = env
    other = catalog.store.create_project('another-owner', FIELDS)
    key = other['id']
    sync_catalog(git, lambda _: {key: historical(key)})
    catalog.sync()
    assert listing(client) == listing(client, archived=True) == listing(client, deleted=True) == []
    assert client.get('/api/projects/' + key).status_code == 404
    for action in ('archive', 'unarchive', 'trash', 'restore'):
        assert change(client, key, action, 1).status_code == 404
    assert catalog.store.project('another-owner', key)['script'] == FIELDS['script']
