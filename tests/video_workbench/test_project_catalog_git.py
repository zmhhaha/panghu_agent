from unittest.mock import Mock

import pytest

from agent_service.contracts import ServiceError
from video_workbench import project_catalog_git as catalog
from video_workbench.production_workspace_git import WorkspaceGit


ONE = '27f4d342-2a25-426f-801b-cbd3b77eaa28'
TWO = '75f3430a-647e-434f-8472-6defcb52c0dd'
FILE = f'projects/{ONE}/project.json'
MAIN = 'refs/heads/main'


@pytest.fixture
def git(tmp_path):
    remote = tmp_path / 'remote.git'
    remote.mkdir()
    git = WorkspaceGit(remote)
    git._initialize(remote)
    return git


def _seed(git, path, raw, mode='100644'):
    """Directly seed a bare remote, including entries the catalog must never write."""
    blob = git._git(git.remote, 'hash-object', '-w', '--stdin', data=raw).stdout.strip()
    git._git(git.remote, 'update-index', '-z', '--index-info',
             data=mode.encode() + b' ' + blob + b'\t' + path.encode() + b'\0')
    tree = git._git(git.remote, 'write-tree').stdout.strip().decode()
    commit = git._git(git.remote, 'commit-tree', tree, '-m', 'Seed').stdout.strip().decode()
    git._git(git.remote, 'update-ref', MAIN, commit)
    return commit


def test_empty_repository_batch_roundtrip_noop_and_unchanged_head(git, monkeypatch):
    assert catalog.read_catalog(git) == (None, {})
    assert catalog.sync_catalog(git, lambda docs: docs) == (None, {})
    docs = {ONE: b'{"id":1}\n', TWO: b'{\r\n"id":2\r\n}'}
    head, saved = catalog.sync_catalog(git, lambda _: docs)
    assert head and saved == docs
    calls = Mock(wraps=git._git)
    monkeypatch.setattr(git, '_git', calls)
    assert catalog.read_catalog(git, known_head=head) == (head, None)
    assert [call.args[1] for call in calls.call_args_list] == ['init', 'ls-remote']
    calls.reset_mock()
    assert catalog.sync_catalog(git, lambda current: current) == (head, docs)
    commands = [call.args[1] for call in calls.call_args_list]
    assert commands.count('fetch') == commands.count('cat-file') == 1
    assert 'push' not in commands
    assert catalog.read_catalog(git) == (head, docs)


def test_updates_do_not_delete_other_summaries_runs_versions_or_other_refs(git):
    paths = [f'projects/{ONE}/runs/r1', f'projects/{ONE}/versions/v1', 'projects/old-id/runs/r2']
    files = {'workspace.json': b'{}\n', 'project/modules/main.js': b'const title = 3;\n'}
    for path in paths:
        original = git.publish(path, files)
    git._git(git.remote, 'update-ref', 'refs/heads/review', original)
    base, _ = catalog.sync_catalog(git, lambda _: {ONE: b'{}', TWO: b'{}'})

    def edit(docs):
        del docs[TWO]
        docs[ONE] = b'{"changed":true}'
        return docs

    head, docs = catalog.sync_catalog(git, edit)
    assert docs == {ONE: b'{"changed":true}', TWO: b'{}'}
    assert catalog.read_catalog(git, known_head=base) == (head, docs)
    assert git._git(git.remote, 'rev-parse', f'{head}^').stdout.strip().decode() == base
    assert git._git(git.remote, 'rev-parse', 'refs/heads/review').stdout.strip().decode() == original
    for path in paths:
        assert git.read_files(head, path) == files


@pytest.mark.parametrize('race', ['advance', 'rewind', 'delete', 'create'])
def test_cas_rejects_lost_tip_without_replaying_decision(git, race):
    if race != 'create':
        first, _ = catalog.sync_catalog(git, lambda _: {ONE: b'{}'})
        catalog.sync_catalog(git, lambda _: {ONE: b'{"v":2}'})

    def edit(_):
        if race == 'rewind':
            git._git(git.remote, 'update-ref', MAIN, first)
        elif race == 'delete':
            git._git(git.remote, 'update-ref', '-d', MAIN)
        else:
            catalog.sync_catalog(git, lambda _: {TWO: b'{"winner":true}'})
        return {ONE: b'{"lost":true}'}

    decide = Mock(side_effect=edit)
    with pytest.raises(ServiceError, match='project_catalog_git_conflict'):
        catalog.sync_catalog(git, decide)
    decide.assert_called_once()
    assert catalog.read_catalog(git)[1] == {
        'rewind': {ONE: b'{}'}, 'delete': {}, 'create': {TWO: b'{"winner":true}'},
        'advance': {ONE: b'{"v":2}', TWO: b'{"winner":true}'},
    }[race]


def test_invalid_updates_never_reach_remote(git):
    for project_id in ('../escape', ONE + '/versions/evil', ONE.upper(), ONE + '\n', ONE.replace('-', ''), 1):
        with pytest.raises(ServiceError, match='project_catalog_path_invalid'):
            catalog.sync_catalog(git, lambda _: {project_id: b'{}'})
    for raw in (None, '{}', b'', b'null', b'[]', b'\xff', b'{'):
        with pytest.raises(ServiceError, match='project_catalog_document_invalid'):
            catalog.sync_catalog(git, lambda _: {ONE: b'{}', TWO: raw})
    assert catalog.read_catalog(git) == (None, {})


@pytest.mark.parametrize(('path', 'mode', 'raw'), [
    ('projects', '100644', b'{}'),
    (f'projects/{ONE}', '120000', b'elsewhere'),
    (FILE, '120000', b'{}'),
    (FILE, '100755', b'{}'),
    (FILE + '/keep.json', '100644', b'{}'),
    (FILE.replace(ONE, ONE.upper()), '100644', b'{}'),
    (FILE, '100644', b'not JSON'),
    pytest.param(FILE, '100644', b'{}' + b' ' * catalog.MAX_PROJECT_BYTES, id='oversize'),
])
def test_malformed_remote_never_interpreted_as_missing(git, path, mode, raw):
    head = _seed(git, path, raw, mode)
    decide = Mock(return_value={ONE: b'{}'})
    with pytest.raises(ServiceError, match='project_catalog_'):
        catalog.sync_catalog(git, decide)
    decide.assert_not_called()
    assert git._git(git.remote, 'rev-parse', MAIN).stdout.strip().decode() == head


@pytest.mark.parametrize(('limit', 'value'), [
    ('MAX_PROJECT_BYTES', 2), ('MAX_CATALOG_BYTES', 4), ('MAX_PROJECTS', 1),
])
def test_limits_apply_to_read_and_to_merged_document_set(git, monkeypatch, limit, value):
    head, docs = catalog.sync_catalog(git, lambda _: {ONE: b'{}'})
    with monkeypatch.context() as patch:
        patch.setattr(catalog, limit, value)
        with pytest.raises(ServiceError, match='project_catalog_too_large'):
            catalog.sync_catalog(git, lambda _: {TWO: b'{}\n'})
        assert catalog.read_catalog(git) == (head, docs)
    catalog.sync_catalog(git, lambda _: {TWO: b'{}\n'})
    monkeypatch.setattr(catalog, limit, value)
    with pytest.raises(ServiceError, match='project_catalog_too_large'):
        catalog.read_catalog(git)
