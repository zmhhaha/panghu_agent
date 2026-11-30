"""Independent recovery custody checks; synthetic workers/media, zero models."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import digest
from agent_service.profiles import video_animation_film_module as role
from video_workbench import creative_film_module_contract as creative
from video_workbench import film_appearance_context as appearance
from video_workbench.production_run_store import ProductionRunStore, packed
from video_workbench.production_sequence_store import ProductionSequenceStore
from test_production_film_runs import env, children, finish_module, finish_render, OWNER
from test_production_module_preparation_resume import failed_preparation, retry, journal
from test_production_runs import wav


def restart(env):
    env.runs = ProductionRunStore(env.store, env.joint, env.motion, env.production,
        film_creation=env.facade, **({'sequence_store': env.sequences} if hasattr(env, 'sequences') else {}))


def legacy_failed_preparation(env, monkeypatch):
    """Build frozen original v1-clock/v3-bundle packages without editing them."""
    target = deepcopy(env.creation.configuration)
    source = deepcopy(target)
    source['bundle_manifest_sha256'] = role.HISTORICAL_BUNDLES['animation-film-module-v3'][1]
    source['sha256'] = digest({k: v for k, v in source.items() if k != 'sha256'})
    env.creation.configuration = source
    env.facade.identity = source['sha256']
    with monkeypatch.context() as patch:
        patch.setattr(appearance, 'attach_structured_recording_predecessor_appearance',
            lambda task, package=None: task)
        patch.setattr(creative, 'BUNDLE_REVISION', 'animation-film-module-v3')
        failed = failed_preparation(env, patch)
    env.creation.configuration = target
    env.facade.identity = target['sha256']
    return failed


def test_legacy_prefix_and_v4_suffix_complete_one_draft_and_register_once_after_restart(env, monkeypatch):
    env.sequences = ProductionSequenceStore(env.path / 'review-sequences.db')
    restart(env)
    source = legacy_failed_preparation(env, monkeypatch)
    archived = [env.creation.module_package(OWNER, item['module_version_id']) for item in source['items'][:2]]
    assert all(package['profile']['bundle_revision'] == 'animation-film-module-v3' for package in archived)
    assert all(package['input_document']['film_context']['schema'].endswith('.v1') for package in archived)
    retry(env, source)
    restart(env)
    for index in range(2, 5):
        env.runs.tick()
        operation = children(env, 'film_module_operations')[-1]
        assert operation['request']['current_scene_index'] == index
        finish_module(env, operation['id'])
    original_render = env.facade.start_render
    def lose_render_response(*args, **kwargs):
        original_render(*args, **kwargs)
        raise RuntimeError('synthetic response loss after committed draft admission')
    monkeypatch.setattr(env.facade, 'start_render', lose_render_response)
    env.runs.tick()
    render = children(env, 'film_render_operations')[-1]
    assert len(children(env, 'film_render_operations')) == 1
    monkeypatch.setattr(env.facade, 'start_render', original_render)
    restart(env)
    env.runs.tick()  # Find the admitted draft; do not treat it as an orphan.
    assert len(children(env, 'film_render_operations')) == 1
    finish_render(env, render['id'])
    env.runs.tick()
    done = env.runs.get(OWNER, source['id'])
    assert done['status'] == 'completed'
    assert done['sequence_registration']['status'] == 'registered'
    for item, package in zip(source['items'], archived):
        assert env.creation.module_package(OWNER, item['module_version_id']) == package
    final = journal(env, source['id'])
    suffix = [env.creation.module_package(OWNER, item['module_version_id']) for item in final['items'][2:]]
    assert all(package['profile']['bundle_revision'] == 'animation-film-module-v4' for package in suffix)
    assert all(package['input_document']['film_context']['schema'].endswith('.v4') for package in suffix)
    assert len(children(env, 'audio_operations')) == 5
    assert len(children(env, 'film_module_operations')) == 5
    restart(env)
    env.runs.tick()
    assert env.runs.get(OWNER, source['id']) == done
    with env.sequences._connect() as db:
        assert db.execute('SELECT count(*) FROM production_sequence_sources').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM production_sequence_rounds').fetchone()[0] == 0


@pytest.mark.parametrize('phase,change', [('suffix', 'wav'), ('suffix', 'configuration'), ('draft', 'prefix')])
def test_custody_is_rechecked_after_resume_before_each_actual_admission(env, monkeypatch, phase, change):
    source = legacy_failed_preparation(env, monkeypatch)
    retry(env, source)
    if phase == 'draft':
        for _ in range(2, 5):
            env.runs.tick()
            finish_module(env, children(env, 'film_module_operations')[-1]['id'])
    counts = {table: len(children(env, table)) for table in
        ('audio_operations', 'film_module_operations', 'film_render_operations')}
    if change == 'configuration':
        env.creation.configuration['image'] = 'registry.invalid/changed:latest@sha256:' + 'd' * 64
        env.creation.configuration['sha256'] = digest({k: v for k, v in env.creation.configuration.items() if k != 'sha256'})
        env.facade.identity = env.creation.configuration_sha256
    else:
        with env.store.transaction() as db:
            if change == 'wav':
                db.execute('UPDATE audio_versions SET data=? WHERE id=?',
                    (wav(1.1), source['items'][0]['audio_version_id']))
            else:
                version = source['items'][0]['module_version_id']
                row = db.execute('SELECT package FROM film_module_versions WHERE id=?', (version,)).fetchone()
                package = json.loads(row[0])
                module = package['result']['module']
                module['files'][module['entry']] += '\n// altered after resume receipt'
                db.execute('UPDATE film_module_versions SET package=? WHERE id=?', (packed(package), version))
    env.runs.tick()
    assert env.runs.get(OWNER, source['id'])['status'] == 'failed'
    assert {table: len(children(env, table)) for table in counts} == counts
