import io
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_service.contracts import ServiceError
from video_workbench.production_run_store import ProductionRunStore
from video_workbench.production_workspace import ProductionWorkspace, _archive_files
from video_workbench.production_workspace_git import WorkspaceGit
from test_production_run_sequences import env, finish_reuse
from test_production_film_runs import env as film_env
from test_production_runs import OWNER
from test_production_run_audio_reuse import completed_source, reuse


@pytest.fixture
def git(tmp_path):
    remote = tmp_path / 'shared.git'
    subprocess.run(['git', 'init', '--bare', str(remote)], check=True, capture_output=True)
    return WorkspaceGit(remote)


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
