"""Series art packages lock modules without rewriting old production inputs."""
from copy import deepcopy
from hashlib import sha256
import subprocess

import pytest

from agent_service.contracts import ServiceError
from video_workbench.art_library import (
    ArtRepository, build_lock, module_assets, rollback_lock, upgrade_lock, validate_lock,
)
from video_workbench.production_workspace_git import WorkspaceGit
from video_workbench.production_workspace import _plan
from test_production_film_runs import env
from test_production_runs import OWNER, children


SERIES = 'yiming-chinese-adventure'


def sha(raw):
    return sha256(raw).hexdigest()


def module(name, raw, *, kind='character', dependencies=()):
    path = f'characters/{name}.mjs'
    row = dict(id=name, kind=kind, files={path: sha(raw)}, entry=path,
        interface={'exports': ['draw'], 'description': name + ' drawing interface'},
        runtime={'language': 'javascript', 'engine': 'canvas'},
        dependencies=list(dependencies), license='original-series')
    row['_raw_files'] = {path: raw}
    return row


def consistent(modules):
    files = {}
    checked = []
    for source in modules:
        row = deepcopy(source)
        raw_files = row.pop('_raw_files')
        for name in row['files']:
            raw = raw_files[name]
            row['files'][name] = sha(raw)
            files[name] = raw
        checked.append(row)
    return dict(schema='video.series-art.v1', series_id=SERIES, modules=checked), files


def repository(tmp_path):
    remote = tmp_path / 'art.git'
    subprocess.run(['git', 'init', '--bare', str(remote)], check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return ArtRepository(WorkspaceGit(str(remote)))


def test_append_only_adds_the_new_module_and_keeps_the_old_character(tmp_path):
    repo = repository(tmp_path)
    yiming_a = module('yiming', b'A')
    palette = module('palette', b'palette', kind='palette')
    yiming_a['dependencies'] = ['palette']
    first, files = consistent([yiming_a, palette])
    published_a = repo.publish(first, files)
    lock_a = repo.lock(SERIES, published_a['commit'], ['yiming', 'palette'])
    assert set(lock_a['modules']) == {'yiming', 'palette'}
    assert lock_a['modules']['yiming']['commit'] == published_a['commit']
    assert lock_a['modules']['yiming']['dependency_sha256'] == {
        'palette': lock_a['modules']['palette']['module_sha256']}

    yiming_b = module('yiming', b'B')
    yiming_b['dependencies'] = ['palette']
    comma = module('comma', b'comma', dependencies=['palette'])
    second, files = consistent([yiming_b, comma, palette])
    published_b = repo.publish(second, files)
    appended = repo.append(SERIES, lock_a, published_b['commit'], ['comma'])
    validate_lock(appended)
    assert appended['modules']['yiming']['commit'] == published_a['commit']
    assert appended['modules']['yiming']['module_sha256'] == \
        lock_a['modules']['yiming']['module_sha256']
    assert appended['modules']['comma']['commit'] == published_b['commit']
    assert appended['modules']['palette']['commit'] == published_a['commit']
    assert rollback_lock(appended, lock_a) == lock_a


def test_append_refuses_a_changed_dependency_instead_of_silently_swapping_it(tmp_path):
    repo = repository(tmp_path)
    yiming = module('yiming', b'A')
    palette_a = module('palette', b'palette-a', kind='palette')
    first, files = consistent([yiming, palette_a])
    published_a = repo.publish(first, files)
    lock_a = repo.lock(SERIES, published_a['commit'], ['yiming', 'palette'])
    palette_b = module('palette', b'palette-b', kind='palette')
    comma = module('comma', b'comma', dependencies=['palette'])
    second, files = consistent([yiming, comma, palette_b])
    published_b = repo.publish(second, files)
    with pytest.raises(ServiceError, match='series_art_dependency_conflict'):
        repo.append(SERIES, lock_a, published_b['commit'], ['comma'])


def test_explicit_upgrade_changes_only_the_selected_module_and_can_roll_back(tmp_path):
    repo = repository(tmp_path)
    palette_a = module('palette', b'palette-a', kind='palette')
    yiming_a = module('yiming', b'A')
    yiming_a['dependencies'] = ['palette']
    first, files = consistent([yiming_a, palette_a])
    published_a = repo.publish(first, files)
    lock_a = repo.lock(SERIES, published_a['commit'], ['yiming'])
    yiming_b = module('yiming', b'B')
    yiming_b['dependencies'] = ['palette']
    second, files = consistent([yiming_b, palette_a])
    published_b = repo.publish(second, files)
    upgraded, changed = repo.upgrade(SERIES, lock_a, published_b['commit'], ['yiming'])
    assert changed == ['yiming']
    assert upgraded['modules']['yiming']['commit'] == published_b['commit']
    assert upgraded['modules']['palette']['commit'] == published_a['commit']
    assert rollback_lock(upgraded, lock_a) == lock_a


def test_lock_rejects_tampering_and_builds_collision_checked_asset_paths(tmp_path):
    repo = repository(tmp_path)
    yiming = module('yiming', b'A')
    first, files = consistent([yiming])
    published = repo.publish(first, files)
    lock = repo.lock(SERIES, published['commit'], ['yiming'])
    tampered = dict(lock, modules={**lock['modules'],
        'yiming': dict(lock['modules']['yiming'], commit='0' * 40)})
    with pytest.raises(ServiceError, match='series_art_lock_changed'):
        validate_lock(tampered)
    assets = module_assets(lock, {'yiming': {'characters/yiming.mjs': files['characters/yiming.mjs']}})
    assert assets == {
        f'assets/art/{SERIES}/yiming/characters/yiming.mjs': files['characters/yiming.mjs']}
    with pytest.raises(ServiceError, match='series_art_file_changed'):
        module_assets(lock, {'yiming': {
            'characters/yiming.mjs': b'changed'}})


def test_production_run_keeps_the_locked_series_art(env):
    manifest, files = consistent([module('yiming', b'A')])
    lock = build_lock(manifest, files, commit='a' * 40, repository='https://example.test/art.git')
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        project['series_id'] = SERIES
        env.store._save(db, project)
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE project_id=?',
            (env.joint._binding(project), project['id']))
    project = env.store.project(OWNER, env.project['id'])
    run = env.runs.start(OWNER, project['id'], dict(
        expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1',
        audio_mode='silent', production_scope={'mode': 'trial'}, art_lock=lock), 'art-lock-run')
    assert run['art_lock'] == lock
    assert run['art_lock_sha256'] == lock['manifest_sha256']
    with env.store.transaction() as db:
        journal = env.runs._read(db, run['id'])
    assert _plan(journal)['art_lock'] == lock


@pytest.mark.parametrize('revision', ['1', '4'])
def test_locked_art_files_enter_the_module_input_and_render_asset_inventory(env, revision):
    from agent_service.contracts import digest
    env.creation.configuration['profile_revision'] = revision
    env.creation.configuration['sha256'] = digest({k: v for k, v in env.creation.configuration.items() if k != 'sha256'})
    env.facade.identity = env.creation.configuration_sha256
    manifest, files = consistent([module('yiming', b'A')])
    lock = build_lock(manifest, files, commit='a' * 40, repository='https://example.test/art.git')
    class ArtRepo:
        def locked_files(self, value):
            assert value == lock
            return {'yiming': {'characters/yiming.mjs': files['characters/yiming.mjs']}}
    env.creation.art_repository = ArtRepo()
    with env.store.transaction() as db:
        project = env.store._project(db, OWNER, env.project['id'])
        project['series_id'] = SERIES
        env.store._save(db, project)
        db.execute('UPDATE joint_plan_heads SET applied_binding_sha256=? WHERE project_id=?',
            (env.joint._binding(project), project['id']))
    project = env.store.project(OWNER, env.project['id'])
    run = env.runs.start(OWNER, project['id'], dict(
        expected_revision=project['revision'], joint_plan_version_id='adopted-plan-1',
        audio_mode='silent', production_scope={'mode': 'trial'}, art_lock=lock), 'art-runtime-run')
    env.runs.tick()
    operation, = children(env, 'film_module_operations')
    task = operation['document']['core_task']
    asset = f'assets/art/{SERIES}/yiming/characters/yiming.mjs'
    assert asset in task['assets']
    assert 'Frozen series art library' in task['scene']['instruction']
    assert 'yiming' in task['scene']['instruction']
    instruction = task['scene']['instruction']
    assert 'Shot staging:' not in instruction
    with env.store.transaction() as db:
        available = env.creation._assets_for_operations(db, OWNER, [operation['id']])
    assert available[asset] == files['characters/yiming.mjs']
