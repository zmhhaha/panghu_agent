"""WorkerHost rechecks the stopped candidate and signs the resulting receipt."""
import json
import time
from uuid import uuid4

import pytest

from agent_service.contracts import (ExecutionEnvelope, InlineFile, ProfilePolicy, WorkerResult,
                                     canonical_bytes, verify_receipt)
from agent_service.engines import PiDriver, StopEvidence
from agent_service.profiles import video_art_studio as studio
from agent_service.staging import stage_inputs
from agent_service.worker_api import WorkerHost
from test_art_studio_runtime_completion import NativeRun


@pytest.mark.parametrize('replacement', [None, b'{', b'{"proportions":{},"art":{"hair":"other"}}'])
def test_host_signs_only_the_last_verified_write(tmp_path, monkeypatch, replacement):
    run = NativeRun(tmp_path, monkeypatch, "write('first'); write('final',draft('final'),true); stall();")

    class StopController:
        def stop(self, execution_id):
            pass

        def prove_stopped(self, execution_id):
            return StopEvidence(execution_id, True, ('offline-native-scope',))

    driver = PiDriver(run.runtime, StopController(), wire_builder=run.profile.make_wire, enabled=True)
    monkeypatch.setattr(PiDriver, 'ready', property(lambda self: True))
    monkeypatch.setattr('agent_service.worker_api.stage_inputs',
        lambda *args, **kwargs: stage_inputs(*args, **kwargs, require_root=False))
    # Simulate a replacement between Pi's validation and the independent host read.
    if replacement is not None:
        monkeypatch.setattr(run.profile, 'after_stopped',
                            lambda workspace: (workspace / 'output.json').write_bytes(replacement))
    role = run.profile.impl
    policy = ProfilePolicy(studio.PROFILE, '3', 'pi', 'fixture-runtime', 'sha256:' + 'a' * 64,
        enabled=True, task_validator=role.validate_task, task_schema=role.task_schema,
        output_schema=role.output_schema, supports_inputs=True, **role.limits.as_dict())
    deadline = run.request.deadline_at.timestamp()
    envelope = ExecutionEnvelope(job_id=str(uuid4()), attempt_id=run.request.execution_id, fence=1,
        **policy.pins(), **policy.execution_limits(), task_schema=role.task_schema,
        output_schema=role.output_schema, task=run.request.payload,
        inputs=[InlineFile.from_bytes(studio.INPUT_NAME, canonical_bytes(run.source))],
        deadline_at=deadline, lease_expires_at=deadline)
    key = b'offline-host-receipt-signing-key-00000'
    host = WorkerHost(policy, driver, tmp_path / 'control', tmp_path / 'host-work', key)
    emit = host._emit

    def progress(event):
        run.sink(event)
        emit(event)

    monkeypatch.setattr(host, '_emit', progress)
    host.initialize()
    try:
        host.start(envelope)
        host._thread.join(10)
        assert not host._thread.is_alive()
        result = WorkerResult.model_validate(host.result(envelope.attempt_id))
        assert verify_receipt(envelope, result, key, time.time())
        assert any(event['type'] == 'runtime_finished' for event in run.events)
        assert run.profile.native_completion is None
        if replacement is not None:
            assert result.state == 'failed' and not result.artifacts
        else:
            assert result.state == 'completed'
            artifact, = result.artifacts
            assert artifact.name == studio.RESULT_NAME
            assert json.loads(artifact.content())['result'] == dict(proportions={}, art={'hair': 'final'})
    finally:
        host.close()
