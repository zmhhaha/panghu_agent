"""A historical execution mount cannot authorize an updated author bundle."""
from copy import deepcopy
import json

import pytest

from agent_service.contracts import ServiceError,digest
from agent_service.profiles.video_animation_film_module import HISTORICAL_BUNDLES, PROFILE as HISTORICAL_PROFILE
from video_workbench import film_source_runtime_admission as admission
from video_workbench.film_creation_store import FilmCreationStore
from test_film_source_runtime_admission import bridge,seal,target_store
from test_production_film_runs import env


def old_policy(case):
    # Synthetic policy metadata only; this does not relabel real module files.
    policy=deepcopy(case.policy)
    policy['source']['configuration']['profile']=HISTORICAL_PROFILE
    policy['source']['configuration']['bundle_manifest_sha256']=HISTORICAL_BUNDLES['animation-film-module-v3'][1]
    seal(policy['source']['configuration'])
    return seal(policy)


def test_current_execution_authority_remains_exact(bridge):
    creation=target_store(bridge)
    assert creation.source_runtime_authority['current_target_authorized'] is True
    assert creation.source_runtime_policy()==bridge.policy
    preview = FilmCreationStore(bridge.env.store, **bridge.target_kwargs,
        source_runtime_admission=bridge.policy, profile_revision='2')
    assert preview.source_runtime_authority['current_target_authorized'] is False
    with pytest.raises(ServiceError, match='target_configuration_mismatch'):
        preview.source_runtime_policy()


def test_historical_mount_loads_at_frozen_target_without_granting_current_reuse(bridge,tmp_path):
    policy=old_policy(bridge)
    path=tmp_path/'frozen-authority.json'
    path.write_text(json.dumps(policy),encoding='utf-8')
    creation=FilmCreationStore(bridge.env.store,**bridge.target_kwargs,
        source_runtime_admission=policy,source_runtime_admission_file=path)
    authority=creation.source_runtime_authority
    assert authority['current_target_authorized'] is False
    assert authority['policy_sha256']==policy['sha256']
    assert authority['current_configuration_sha256']==creation.configuration_sha256
    assert authority['frozen_target_configuration_sha256']!=creation.configuration_sha256
    with pytest.raises(ServiceError,match='target_configuration_mismatch'):
        creation.source_runtime_policy()
    # A separately frozen current streaming policy is not a regrant of the
    # historical target. Its fields still pass their own strict validator.
    current=deepcopy(creation.configuration)
    current['capture_policy']=dict(schema='video.film-capture-policy.v1',
        capture_mode='streaming-png-v2', capture_lifecycle='persistent-active-modules-v1',
        short_timeout_seconds=3600, long_timeout_seconds=10800)
    seal(current)
    assert admission.validate_loaded_authority(policy,current,
        execution_admission_sha256=bridge.target_kwargs['execution_admission_sha256'])['current_target_authorized'] is False
    current['capture_policy']['short_timeout_seconds']=7200;seal(current)
    with pytest.raises(ServiceError):
        admission.validate_loaded_authority(policy,current,
            execution_admission_sha256=bridge.target_kwargs['execution_admission_sha256'])
    # Current author fields and its execution identity are independently
    # checked; an inert historical mount cannot relax those requirements.
    for field,value in [('max_seconds',299),('profile_revision','changed')]:
        changed=deepcopy(creation.configuration);changed[field]=value;seal(changed)
        with pytest.raises(ServiceError):
            admission.validate_loaded_authority(policy,changed,
                execution_admission_sha256=bridge.target_kwargs['execution_admission_sha256'])
    with pytest.raises(ServiceError):
        admission.validate_loaded_authority(policy,creation.configuration,execution_admission_sha256='f'*64)
    path.write_text(json.dumps(bridge.policy),encoding='utf-8')
    with pytest.raises(ServiceError,match='policy_changed'):
        creation.source_runtime_policy()
    with pytest.raises(ServiceError,match='policy_changed'):
        FilmCreationStore(bridge.env.store,**bridge.target_kwargs,
            source_runtime_admission=policy,source_runtime_admission_file=path)
