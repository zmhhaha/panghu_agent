import io
from hashlib import sha256
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.production_run_store import ProductionRunStore
from video_workbench.production_workspace import ProductionWorkspace, _archive_files
from video_workbench.production_workspace_git import WorkspaceGit
from video_workbench.store import Store
from test_production_run_sequences import env, finish_reuse
from test_production_film_runs import env as film_env
from test_production_runs import OWNER
from test_production_run_audio_reuse import completed_source, reuse
from test_production_film_runs import finish_render


@pytest.fixture
def git(tmp_path):
    remote = tmp_path / 'shared.git'
    subprocess.run(['git', 'init', '--bare', str(remote)], check=True, capture_output=True)
    return WorkspaceGit(remote)


def test_workspace_initializes_empty_database_and_preserves_cursor_on_restart(tmp_path):
    path = tmp_path / 'workbench.db'
    sequences = Mock()
    sequences.workspace_source_position.side_effect = [0, 23]
    sequences.workspace_sources_after.return_value = []
    for expected in (0, 11):
        store = Store(path)
        workspace = ProductionWorkspace(store, sequences, None, None, None)
        workspace._collect_versions()
        sequences.workspace_sources_after.assert_called_with(expected)
        with store.transaction() as db:
            db.execute("UPDATE metadata SET value='11' WHERE key='production_workspace_source_cursor'")


def test_concurrent_projects_and_immutable_replay(git):
    paths = ['projects/one/runs/initial', 'projects/two/runs/initial']
    files = {'workspace.json': b'{}\n', 'project/modules/main.js': b'export default 1\n'}
    with ThreadPoolExecutor(max_workers=2) as pool:
        commits = list(pool.map(lambda path: git.publish(path, files), paths))
    assert len(set(commits)) == 2
    for path, commit in zip(paths, commits):
        assert git.read_files(commit, path) == files
        assert git.publish(path, files) == commit
    with pytest.raises(ServiceError, match='production_workspace_remote_version_conflict'):
        git.publish(paths[0], dict(files, **{'workspace.json': b'{"changed":true}'}))


def test_normal_formal_run_and_derivative_publish_and_restore_exact_bundle(env, git, monkeypatch):
    workspace = ProductionWorkspace(env.store, env.sequences, env.facade, None, git)
    env.runs = ProductionRunStore(env.store, env.joint, env.motion, env.production,
        film_creation=env.facade, sequence_store=env.sequences, workspace=workspace)
    original = completed_source(env)
    revision = finish_reuse(env, reuse(env, original))
    project_id = original['project_id']
    assert revision['project_id'] == project_id and original['sequence_id'] == revision['sequence_id']

    publish = git.publish
    interrupted = []

    def lost_push_response(path, files):
        commit = publish(path, files)
        if not interrupted:
            interrupted.append(commit)
            raise ServiceError('production_workspace_git_unavailable', 503)
        return commit

    monkeypatch.setattr(git, 'publish', lost_push_response)
    workspace.tick()
    with env.store.transaction() as db:
        db.execute('UPDATE production_workspace_publications SET retry_at=0 WHERE commit_sha IS NULL')
    workspace = ProductionWorkspace(env.store, env.sequences, env.facade, None, git)
    for _ in range(4):
        workspace.tick()

    records = workspace.status(OWNER, project_id)['versions']
    assert len(records) == 4 and all(item['commit_sha'] and not item['error'] for item in records)
    plans = [row for row in records if row['kind'] == 'runs']
    assert plans[0]['commit_sha'] == interrupted[0]
    versions = [row for row in records if row['kind'] == 'versions']
    assert {row['run_id'] for row in versions} == {original['id'], revision['id']}
    for row in versions:
        assert row['path'].startswith(f'projects/{project_id}/versions/')
        with zipfile.ZipFile(io.BytesIO(workspace.restore(OWNER, project_id, row['version_id']))) as restored:
            files = _archive_files(env.facade.render_snapshot(row['version_id']))
            assert {name: restored.read(name) for name in restored.namelist()
                    if name != 'workspace.json'} == files
        tracked = git.read_files(row['commit_sha'], row['path'])
        assert 'project/manifest.json' in tracked
        assert any(name.startswith('project/modules/') for name in tracked)
        assert all(not name.endswith('.wav') for name in tracked)
    with pytest.raises(ServiceError, match='not_found'):
        workspace.status('another-owner', project_id)
    with pytest.raises(ServiceError, match='not_found'):
        workspace.restore('another-owner', project_id, versions[0]['version_id'])


def push_edit(git, local, base, files, branch):
    local.mkdir()
    git._initialize(local)
    git._head(local)
    git._git(local, 'read-tree', base)
    for path, raw in files.items():
        blob = git._git(local, 'hash-object', '-w', '--stdin', data=raw).stdout.strip()
        git._git(local, 'update-index', '-z', '--index-info',
                 data=b'100644 ' + blob + b'\t' + path.encode() + b'\0')
    tree = git._git(local, 'write-tree').stdout.strip().decode()
    commit = git._git(local, 'commit-tree', tree, '-p', base, '-m', 'Edit a shot').stdout.strip().decode()
    git._git(local, 'push', '--', git.remote, commit + ':refs/heads/' + branch)
    return commit


@pytest.mark.parametrize(('legacy', 'failed_export'), [(False, False), (False, True), (True, False)])
def test_verified_git_shot_becomes_next_formal_version_on_explicit_registration(env, git, monkeypatch, legacy,
                                                                                 failed_export):
    env.facade.enabled = True
    env.facade.git_render_readiness = lambda: None
    env.facade.git_preview_available = True
    env.facade.check_git_preview_readiness = lambda: None
    env.facade.git_preview_release = dict(image=env.creation.image, runtime_fingerprint=env.creation.runtime,
        trusted_host_sha256=env.creation.hosts)
    workspace = ProductionWorkspace(env.store, env.sequences, env.facade, None, git)
    env.runs = ProductionRunStore(env.store, env.joint, env.motion, env.production,
        film_creation=env.facade, sequence_store=env.sequences, workspace=workspace)
    run = completed_source(env)
    project_id = run['project_id']
    source = run['sequence_registration']['source']
    revision = env.store.project(OWNER, project_id)['revision']
    for _ in range(2):
        workspace.tick()
    previews = workspace.git_previews
    original_configuration = env.creation.configuration_sha256
    updated = dict(env.creation.configuration, bundle_manifest_sha256=digest('new authoring bundle'))
    updated.pop('sha256')
    monkeypatch.setattr(env.creation, 'configuration', dict(updated, sha256=digest(updated)))
    with monkeypatch.context() as patch:
        patch.setattr(env.creation, 'image', 'different-renderer-image')
        assert previews.catalogue(OWNER, project_id)['bases'] == []
    catalogue = previews.catalogue(OWNER, project_id)
    base = catalogue['bases'][0]
    scene = base['scenes'][1]
    archive = f"projects/{project_id}/versions/{source['version_id']}"
    entry = scene['source_path']
    raw = git.read_files(base['commit_sha'], archive)[entry]
    changes = {f'{archive}/{entry}': raw + b'\n// edited shot\n'}
    forbidden = push_edit(git, env.path / 'extra-file', base['commit_sha'],
        dict(changes, **{archive + '/workspace.json': b'{}'}), 'extra-file')
    request = dict(base_version_id=source['version_id'], scene_id=scene['scene_id'],
                   expected_revision=revision, commit_sha=forbidden)
    with pytest.raises(ServiceError, match='production_workspace_shot_edit_scope_changed'):
        previews.start(OWNER, project_id, request, 'bad-request-key')
    newer_main = git.publish('projects/other/versions/example', {'workspace.json': b'{}'})
    request['commit_sha'] = push_edit(git, env.path / 'single-shot', newer_main, changes, 'single-shot')
    operation = previews.start(OWNER, project_id, request, 'preview-request-key')
    assert operation['status'] == 'queued'
    assert previews.start(OWNER, project_id, request, 'preview-request-key') == operation
    assert env.creation.renders(OWNER, project_id)[0]['id'] == source['version_id']
    with pytest.raises(ServiceError, match='production_workspace_preview_not_ready'):
        previews.register(OWNER, project_id, operation['id'], revision, 'register-first')
    with pytest.raises(ServiceError, match='project_delete_busy'):
        env.store.set_project_deleted(OWNER, project_id, revision, deleted=True)
    raw_clip = b'fixture scoped video'
    attempts = []

    def render_clip(snapshot, *, owner, operation_id, **options):
        assert owner == OWNER and operation_id == operation['id']
        assert 'frame_window' in snapshot
        attempts.append(snapshot['sha256'])
        if len(attempts) == 1:
            raise ServiceError('render_transport_unavailable', 503)
        return dict(bytes=len(raw_clip), sha256=sha256(raw_clip).hexdigest()), raw_clip

    env.facade.render_git_preview = render_clip
    with env.store.transaction() as db:
        row = previews._row(db, OWNER, project_id, operation['id'])
        assert db.execute('SELECT count(*) FROM film_render_operations').fetchone()[0] == 1
        assert row['git_edit']['base_configuration_sha256'] == original_configuration
        if legacy:
            original = env.creation._read(db, 'render', source['version_id'], OWNER)
            env.creation.admit_git_render(db, original, previews._full_snapshot(db, row),
                row['git_edit'], 'legacy-render', row['id'], revision)
            row['render_id'] = 'legacy-render'
            row.pop('clip')
            previews._save(db, row)
    if legacy:
        finish_render(env, row['render_id'])
        assert 'media_start_seconds' not in previews.catalogue(OWNER, project_id)['previews'][0]
    else:
        assert operation['media_start_seconds'] == 0 and operation['start_seconds'] > 0
        previews.tick_clip()
        assert previews.catalogue(OWNER, project_id)['previews'][0]['status'] == 'running'
        workspace = ProductionWorkspace(env.store, env.sequences, env.facade, None, git)
        previews = workspace.git_previews
        previews.tick_clip()
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert previews.video(OWNER, project_id, operation['id']) == raw_clip
        with env.store.transaction() as db:
            assert db.execute('SELECT count(*) FROM film_render_operations').fetchone()[0] == 1
    assert previews.catalogue(OWNER, project_id)['previews'][0]['status'] == 'completed'
    with pytest.raises(ServiceError, match='revision_conflict'):
        previews.register(OWNER, project_id, operation['id'], revision + 1, 'stale-registration')
    if not legacy:
        if failed_export:
            previews.register(OWNER, project_id, operation['id'], revision, 'failed-export')
            with env.store.transaction() as db:
                failed = previews._row(db, OWNER, project_id, operation['id'])['render_id']
            env.creation.update_operation('render', failed, status='failed', error='fixture_full_export_failed')
            previews.tick()
            recovered = previews.catalogue(OWNER, project_id)['previews'][0]
            assert recovered['status'] == 'completed' and recovered['registration_error'] == 'fixture_full_export_failed'
            assert recovered['registration_error_request_key'] == 'failed-export'
            assert previews.register(OWNER, project_id, operation['id'], revision, 'failed-export') == recovered
            assert previews.video(OWNER, project_id, operation['id']) == raw_clip
            assert len(env.creation.renders(OWNER, project_id)) == 1
        accepted = previews.register(OWNER, project_id, operation['id'], revision, 'register-preview')
        assert accepted['status'] == 'registering' and accepted['registration_request_key'] == 'register-preview'
        assert previews.register(OWNER, project_id, operation['id'], revision, 'register-preview') == accepted
        with pytest.raises(ServiceError, match='production_workspace_registration_in_progress'):
            previews.register(OWNER, project_id, operation['id'], revision, 'duplicate-export')
        with env.store.transaction() as db:
            row = previews._row(db, OWNER, project_id, operation['id'])
            assert db.execute('SELECT count(*) FROM film_render_operations').fetchone()[0] == (3 if failed_export else 2)
        assert env.creation.render_snapshot(row['render_id'])['sha256'] == row['clip']['full_snapshot_sha256']
        assert 'frame_window' not in env.creation.render_snapshot(row['render_id'])
        finish_render(env, row['render_id'])
    with pytest.raises(ServiceError, match='production_sequence_source_not_found'):
        env.sequences.source_for_run(OWNER, project_id, run['id'], row['render_id'])
    bind = env.sequences.bind_next_workspace_source
    with monkeypatch.context() as patch:
        def lose_binding_response(*args, **kwargs):
            bind(*args, **kwargs)
            raise ServiceError('sequence_response_interrupted', 503)
        patch.setattr(env.sequences, 'bind_next_workspace_source', lose_binding_response)
        with pytest.raises(ServiceError, match='sequence_response_interrupted'):
            previews.register(OWNER, project_id, operation['id'], revision, 'register-preview')
    assert previews.catalogue(OWNER, project_id)['previews'][0]['status'] == 'registering'
    workspace = ProductionWorkspace(env.store, env.sequences, env.facade, None, git)
    workspace.tick()
    previews = workspace.git_previews
    registered = previews.catalogue(OWNER, project_id)['previews'][0]
    assert registered['status'] == 'registered' and registered['registered_version_id'] == row['render_id']
    assert previews.register(OWNER, project_id, operation['id'], revision, 'register-preview') == registered
    assert env.creation.renders(OWNER, project_id)[0]['id'] == row['render_id']
    assert env.creation.renders(OWNER, project_id)[0]['git_edit']['candidate_commit'] == request['commit_sha']
    assert env.sequences.operations(OWNER, project_id, run['sequence_id']) == []
    assert previews.video(OWNER, project_id, operation['id']) == (
        env.creation.video(OWNER, row['render_id']) if legacy else raw_clip)
    workspace.tick()
    with zipfile.ZipFile(io.BytesIO(workspace.restore(OWNER, project_id, row['render_id']))) as restored:
        assert restored.read(entry) == changes[f'{archive}/{entry}']
    with pytest.raises(ServiceError, match='not_found'):
        previews.video('another-owner', project_id, operation['id'])
