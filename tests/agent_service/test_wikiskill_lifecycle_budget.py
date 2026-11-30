"""Normal full Wiki compilation reserves its hour after bounded cold staging."""
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agent_service.contracts import JobRequest, ProfilePolicy, ServiceError
from agent_service.execution_budget import (
    max_timeout_seconds, native_execution_window, preparation_deadline,
    valid_model_grant_expiry,
)
from agent_service.kubernetes_provider import KubernetesWorkerAdapter
from agent_service.profiles import implementation
from agent_service.registry import TaskContract
from agent_service.worker_entry import HostProfile

PROFILE = 'video.animation-wikiskill-compile.v4'


def policy(revision='5', seconds=7200):
    return ProfilePolicy(name=PROFILE, revision=revision, engine='pi',
        runtime_revision='test-runtime', image_digest='sha256:'+'a'*64,
        max_timeout_seconds=seconds)


def request(name=PROFILE, revision='5', seconds=7200):
    return dict(profile=name,profile_revision=revision,business_ref='offline',
        timeout_seconds=seconds,task={'input_sha256':'b'*64})


def test_only_the_new_budget_contract_accepts_two_hour_lifecycle():
    assert JobRequest.model_validate(request()).timeout_seconds == 7200
    assert policy().max_timeout_seconds == 7200
    handler=implementation(PROFILE,'5')
    assert handler.max_timeout_seconds == 7200
    assert implementation(PROFILE,'4').max_timeout_seconds == 3600
    assert implementation(PROFILE,'3').max_timeout_seconds == 3600
    TaskContract(name=PROFILE,revision='5',task_schema=handler.task_schema,
        output_schema=handler.output_schema,required_tools=handler.required_tools,
        required_model_capabilities=['text','tool_calls'],max_timeout_seconds=7200)
    HostProfile(name=PROFILE,revision='5',runtime_revision='test',
        image_digest='sha256:'+'a'*64,max_timeout_seconds=7200)
    for name,revision in [(PROFILE,'4'),(PROFILE,'3'),('workspace-task.v1','1')]:
        assert max_timeout_seconds(name,revision) == 3600
        with pytest.raises(ValidationError):JobRequest.model_validate(request(name,revision,3601))
        with pytest.raises(ValueError):
            ProfilePolicy(name=name,revision=revision,engine='pi',runtime_revision='r',
                image_digest='sha256:'+'a'*64,max_timeout_seconds=3601)
        with pytest.raises(ValidationError):
            HostProfile(name=name,revision=revision,runtime_revision='r',
                image_digest='sha256:'+'a'*64,max_timeout_seconds=3601)


def test_full_hour_survives_47_minutes_of_cold_staging_and_does_not_reset():
    value=policy();accepted_at=1000.;deadline=accepted_at+7200
    assert preparation_deadline(value,deadline)==accepted_at+3600
    seconds,end=native_execution_window(value,deadline,accepted_at+47*60)
    assert seconds==3600 and end==accepted_at+47*60+3600 and end<=deadline
    assert native_execution_window(value,deadline,accepted_at+3600)==(3600,deadline)
    with pytest.raises(ValueError,match='preparation_deadline'):
        native_execution_window(value,deadline,accepted_at+3600.001)
    legacy=policy('4',3600)
    assert preparation_deadline(legacy,deadline) is None
    assert native_execution_window(legacy,1300.,1000.)==(300,1300.)


def test_model_grant_tracks_lifecycle_without_widening_old_profiles():
    assert valid_model_grant_expiry(policy(),8200.,1000.)
    assert not valid_model_grant_expiry(policy(),8200.001,1000.)
    assert not valid_model_grant_expiry(policy('4',3600),8200.,1000.)
    assert not valid_model_grant_expiry(policy(),1000.,1000.)
    assert not valid_model_grant_expiry(policy(),float('inf'),1000.)


def test_provider_ends_expired_preparation_via_existing_stop_reconciliation():
    provider=object.__new__(KubernetesWorkerAdapter)
    provider.pool=SimpleNamespace(policy=policy());provider.clock=lambda:4600.01
    calls=[]
    provider.store=SimpleNamespace(cancel=lambda *args:calls.append(('store.cancel',args)))
    provider.cancel=lambda envelope:calls.append(('provider.cancel',envelope.job_id))
    envelope=SimpleNamespace(job_id='exact-existing-job',deadline_at=8200.)
    assert provider._preparation_expired(envelope) is True
    assert calls==[('store.cancel',(None,None,'exact-existing-job')),
                  ('provider.cancel','exact-existing-job')]
    provider.clock=lambda:4600.
    assert provider._preparation_expired(envelope) is False

