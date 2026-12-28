"""Ordinary streaming defaults preserve old frozen requests and media inputs.

Synthetic stopped modules/media test custody and execution selection only;
these tests do not run a model, Chromium, or a Kubernetes renderer.
"""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.film_creation_store import FilmCreationStore
from video_workbench.film_production_assembly import assemble_film_production
from video_workbench.film_production_config import FilmProductionSettings
from video_workbench.hyperframes_film_limits import (
    FRAME_FILES_MODE, PERSISTENT_LIFECYCLE, STREAM_MODE,
    frozen_capture_mode, ordinary_render_timeout, render_timeout,
    validate_ordinary_capture_policy,
)
from video_workbench.hyperframes_film_snapshot import decode_film_execution_snapshot
from video_workbench.production_run_store import ProductionRunStore
from test_film_creation_workflow import (
    OWNER as FILM_OWNER, env as film_env, completed_modules, render_request,
)
from test_film_production_assembly import assembly_input
from test_film_production_config import release
from test_production_film_runs import (
    OWNER as RUN_OWNER, env as run_env, begin, audio_phase, module_phase, children,
)
from test_production_refinement_driver import driver, state


def policy():
    return dict(schema='video.film-capture-policy.v1', capture_mode=STREAM_MODE,
        capture_lifecycle=PERSISTENT_LIFECYCLE, short_timeout_seconds=3600,
        long_timeout_seconds=10800)


def configured_store(env):
    previous = env.creation
    value = FilmCreationStore(env.store, runtime_capabilities=previous.runtime_capabilities,
        runtime_fingerprint=previous.runtime, host_files=previous.host_files,
        trusted_host_sha256=previous.hosts, image=previous.image, assets=previous.assets,
        enabled=True, capture_policy=policy())
    env.creation = value
    return value


@pytest.mark.parametrize('change', [
    lambda p: p.update(capture_mode=FRAME_FILES_MODE),
    lambda p: p.update(capture_lifecycle='rebuild-each-frame'),
    lambda p: p.update(short_timeout_seconds=3601),
    lambda p: p.update(short_timeout_seconds=3600.0),
    lambda p: p.update(long_timeout_seconds=10800.0),
    lambda p: p.update(extra='unreviewed'),
    lambda p: p.pop('capture_lifecycle'),
])
def test_policy_rejects_untrusted_mode_lifecycle_budget_or_extra_fields(change):
    value = policy()
    change(value)
    with pytest.raises(ServiceError, match='film_capture_policy_invalid'):
        validate_ordinary_capture_policy(value)


def test_policy_is_a_release_owned_new_default_and_old_release_is_unmodified(tmp_path):
    old, path = release(tmp_path)
    env = dict(VIDEO_FILM_PRODUCTION_RELEASE_FILE=str(path))
    assert FilmProductionSettings.from_env(env).capture_policy is None
    new = dict(old, capture_policy=policy())
    path.write_text(json.dumps(new), encoding='utf-8')
    settings = FilmProductionSettings.from_env(env)
    assert settings.capture_policy == policy()
    assert settings.image == old['image'] and settings.admission == old['execution_admission']
    new['capture_policy']['short_timeout_seconds'] = 3601
    path.write_text(json.dumps(new), encoding='utf-8')
    with pytest.raises(ValueError):
        FilmProductionSettings.from_env(env)


@pytest.mark.parametrize('frames,old,new', [(1, 600, 3600), (840, 600, 3600),
    (1440, 600, 3600), (1441, 10800, 10800), (7200, 10800, 10800), (14400, 10800, 10800)])
def test_new_policy_and_old_frozen_timeout_have_separate_boundaries(frames, old, new):
    assert render_timeout(frames) == ordinary_render_timeout(frames) == old
    assert ordinary_render_timeout(frames, policy()) == new


@pytest.mark.parametrize('frames', [0, 14401, True, 840.0])
def test_new_budget_cannot_be_obtained_from_an_invalid_film_clock(frames):
    with pytest.raises(ServiceError, match='film_capture_policy_invalid'):
        ordinary_render_timeout(frames, policy())


def test_ordinary_assembly_selects_stream_without_a_recovery_bridge_and_preserves_sources(tmp_path):
    value = assembly_input(tmp_path)
    original = deepcopy(value)
    old = assemble_film_production(**value)
    new = assemble_film_production(**value, timeout_seconds=3600, ordinary_capture_policy=policy())
    assert value == original
    release_args = {name: value[name] for name in ('runtime_fingerprint', 'trusted_host_sha256', 'image')}
    before = decode_film_execution_snapshot(old['snapshot'],
        expected_snapshot_sha256=old['snapshot']['sha256'], **release_args)
    after = decode_film_execution_snapshot(new['snapshot'],
        expected_snapshot_sha256=new['snapshot']['sha256'], **release_args)
    assert frozen_capture_mode(json.loads(before['host/config.json']), 48) == FRAME_FILES_MODE
    assert frozen_capture_mode(json.loads(after['host/config.json']), 48) == STREAM_MODE
    assert new['snapshot']['timeout_seconds'] == 3600
    assert new['snapshot']['clock'] == old['snapshot']['clock']
    assert new['snapshot']['recording_sha256'] == old['snapshot']['recording_sha256']
    assert new['snapshot']['module_sha256'] == old['snapshot']['module_sha256']
    assert {n:b for n,b in before.items() if n not in {'host/config.json', 'browser-manifest.json'}} == {
        n:b for n,b in after.items() if n not in {'host/config.json', 'browser-manifest.json'}}
    assert 'source_runtime_admission' not in new['manifest']
    assert new['manifest']['capture_policy'] == policy()
    assert assemble_film_production(**value) == old
    with pytest.raises(ServiceError, match='film_recorded_export_admission_required'):
        assemble_film_production(**value, execution_mode=STREAM_MODE)


def test_policy_changes_configuration_identity_and_new_readiness_is_frozen(film_env):
    old = film_env.creation
    old_config = deepcopy(old.configuration)
    old_readiness = film_env.workflow.readiness()
    new = configured_store(film_env)
    film_env.workflow.creation = new
    current = film_env.workflow.readiness()
    assert 'capture_policy' not in old_config and 'capture_policy' not in old_readiness
    assert old.configuration == old_config
    assert current['capture_policy'] == new.configuration['capture_policy'] == policy()
    assert current['configuration_sha256'] != old_readiness['configuration_sha256']
    assert current['configuration_sha256'] == digest({k:v for k,v in new.configuration.items() if k != 'sha256'})
    stale = dict(configuration_sha256=old_readiness['configuration_sha256'])
    with pytest.raises(ServiceError, match='film_creation_configuration_changed'):
        new._configured(stale)


def test_new_run_keeps_its_policy_and_child_identity_across_restart_and_replay(run_env):
    new = configured_store(run_env)
    run_env.facade.creation = new
    run_env.facade.identity = new.configuration_sha256
    old_ready = run_env.facade.readiness
    run_env.facade.readiness = lambda: dict(old_ready(), capture_policy=policy())
    run = begin(run_env, 'new-stream-policy-run')
    with run_env.store.transaction() as db:
        frozen_configuration = deepcopy(run_env.runs._read(db, run['id'], RUN_OWNER)['film_creation_configuration'])
    assert frozen_configuration['capture_policy'] == policy()
    audio_phase(run_env)
    module_phase(run_env)
    operations = children(run_env, 'film_render_operations')
    assert len(operations) == 1
    operation = operations[0]
    assert operation['request']['timeout_seconds'] == 3600
    assert 'execution_mode' not in operation['request']
    snapshot = new.render_snapshot(operation['id'])
    files = decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'],
        runtime_fingerprint=new.runtime, trusted_host_sha256=new.hosts, image=new.image)
    assert json.loads(files['host/config.json'])['capture_mode'] == STREAM_MODE
    assert snapshot['timeout_seconds'] == 3600
    replay = new.start_render(RUN_OWNER, run_env.project['id'], operation['request'], operation['request_key'])
    assert replay['id'] == operation['id']
    recovered = ProductionRunStore(run_env.store, run_env.joint, run_env.motion,
        run_env.production, film_creation=run_env.facade)
    recovered.tick()
    assert len(children(run_env, 'film_render_operations')) == 1
    with run_env.store.transaction() as db:
        assert recovered._read(db, run['id'], RUN_OWNER)['film_creation_configuration'] == frozen_configuration
    assert new.render_snapshot(operation['id']) == snapshot


def test_refinement_inherits_the_actual_new_render_budget_and_old_context_stays_600(film_env, tmp_path):
    new = configured_store(film_env)
    film_env.workflow.creation = film_env.gateway.creation = film_env.renderer.creation = new
    modules = completed_modules(film_env)
    request = dict(render_request(film_env, modules), timeout_seconds=3600)
    operation = film_env.workflow.start_render(FILM_OWNER, film_env.project['id'], request, 'new-stream-refine-source')
    film_env.workflow.tick()
    operation = film_env.workflow.get_render(FILM_OWNER, operation['id'])
    assert operation['status'] == 'completed'
    source = dict(run_id='production-whole-film', version_id=operation['id'], sha256=operation['sha256'])
    instance = driver(film_env, tmp_path)
    context = instance.freeze(FILM_OWNER, film_env.project['id'], source)
    assert context['render_timeout_seconds'] == 3600
    assert instance._request('render', context, state(context))['timeout_seconds'] == 3600
    historical = dict(context)
    historical.pop('render_timeout_seconds')
    assert instance._request('render', historical, state(historical))['timeout_seconds'] == 600
