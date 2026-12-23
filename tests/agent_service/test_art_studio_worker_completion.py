"""Offline WorkerHost receives only a stopped, independently collected candidate."""
import json
import shutil
import time
from uuid import uuid4

import pytest

from agent_service.contracts import ExecutionEnvelope, InlineFile, ProfilePolicy, WorkerResult, canonical_bytes, verify_receipt
from agent_service.engines import PiDriver, StopEvidence
from agent_service.profiles import video_art_studio as studio
from agent_service.staging import stage_inputs
from agent_service.worker_api import WorkerHost
from test_art_studio_runtime_completion import native_fixture


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for offline native fixture')
@pytest.mark.parametrize('corrupt_after_stop', [False, True])
def test_host_recollects_after_writer_stop_and_signs_only_valid_output(tmp_path, monkeypatch, corrupt_after_stop):
    runtime, profile, _, source = native_fixture(tmp_path, monkeypatch, budget=15)
    class StopController:
        def stop(self, execution_id):
            pass
        def prove_stopped(self, execution_id):
            return StopEvidence(execution_id, True, ('offline-native-scope',))
    driver = PiDriver(runtime, StopController(), wire_builder=profile.make_wire, enabled=True)
    monkeypatch.setattr(PiDriver, 'ready', property(lambda self: True))
    monkeypatch.setattr('agent_service.worker_api.stage_inputs',
        lambda *args, **kwargs: stage_inputs(*args, **kwargs, require_root=False))
    if corrupt_after_stop:
        collect = studio.VideoArtStudioProfile.collect_output
        def mutate_then_collect(self, workspace, envelope, proof):
            (workspace/'output.json').write_bytes(b'{')
            return collect(self, workspace, envelope, proof)
        monkeypatch.setattr(studio.VideoArtStudioProfile, 'collect_output', mutate_then_collect)
    role = studio.VideoArtStudioProfile('2')
    configured = ProfilePolicy(studio.PROFILE, '2', 'pi', 'fixture-runtime', 'sha256:'+'a'*64,
        enabled=True, task_validator=role.validate_task, task_schema=role.task_schema,
        output_schema=role.output_schema, supports_inputs=True, **role.limits.as_dict())
    raw = canonical_bytes(source)
    now = time.time()
    envelope = ExecutionEnvelope(job_id=str(uuid4()), attempt_id=str(uuid4()), fence=1,
        **configured.pins(), **configured.execution_limits(), task_schema=role.task_schema,
        output_schema=role.output_schema, task={'input_sha256': __import__('hashlib').sha256(raw).hexdigest()},
        inputs=[InlineFile.from_bytes(studio.INPUT_NAME, raw)], deadline_at=now+15, lease_expires_at=now+15)
    key = b'offline-host-receipt-signing-key-00000'
    host = WorkerHost(configured, driver, tmp_path/'control', tmp_path/'host-work', key)
    host.initialize()
    try:
        host.start(envelope)
        host._thread.join(20)
        assert not host._thread.is_alive()
        result = WorkerResult.model_validate(host.result(envelope.attempt_id))
        assert result.state == ('failed' if corrupt_after_stop else 'completed')
        assert verify_receipt(envelope, result, key, time.time())
        if corrupt_after_stop:
            assert not result.artifacts
        else:
            artifact, = result.artifacts
            assert artifact.name == studio.RESULT_NAME
            assert json.loads(artifact.content())['result'] == dict(proportions={}, art={})
    finally:
        host.close()
