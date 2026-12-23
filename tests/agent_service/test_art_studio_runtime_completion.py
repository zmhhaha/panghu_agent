"""Offline native JSONL and full-tree stop fixtures; no production acceptance."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import threading
import time
from uuid import uuid4

import pytest

from agent_service.contracts import InlineFile, canonical_bytes, digest
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.engines import EngineRequest, PiDriver, StopEvidence
from agent_service.pi_cage import PI_VERSION
from agent_service.profiles import video_art_studio as studio
from agent_service.runtime import PiRuntime, RuntimeExecutionError, RuntimeSettings


NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(not NODE, reason='Node required for native compactor fixture')


def native_fixture(tmp_path, monkeypatch, *, mode='write', revision='2', budget=10):
    cli = tmp_path / 'worker-cli.mjs'
    cli.write_text(r"""
import {writeFileSync} from 'node:fs';
if (process.argv.includes('--version')) { console.log('PI_VERSION'); process.exit(0); }
const mode = MODE;
const emit = event => process.stdout.write(JSON.stringify(event) + '\n');
const provider = process.argv[process.argv.indexOf('--provider') + 1];
const model = process.argv[process.argv.indexOf('--model') + 1];
emit({type:'agent_start'});
emit({type:'message_end',message:{role:'assistant',provider,model,stopReason:'toolUse',content:[]}});
const output = mode === 'invalid' ? '{"broken":' : JSON.stringify({proportions:{},art:{}});
emit({type:'tool_execution_start',toolName:'write',toolCallId:'write-1',args:{path:'output.json',content:output}});
if (mode !== 'missing') writeFileSync('output.json', output);
if (mode === 'write' || mode === 'invalid' || mode === 'missing') {
  emit({type:'tool_execution_end',toolName:'write',toolCallId:'write-1',isError:false,
    result:{content:[{type:'text',text:'Successfully wrote CLAIMED_BYTES'}]}});
}
setTimeout(() => process.exit(0), 90000);
""".replace('PI_VERSION', PI_VERSION).replace('MODE', json.dumps(mode)), encoding='utf-8')
    skill = tmp_path / 'SKILL.md'
    skill.write_text('# Offline fixture\n', encoding='utf-8')
    policy = SimpleNamespace(name=studio.PROFILE, revision=revision, runtime_revision='fixture-runtime',
        max_timeout_seconds=60, engine='pi', execution_binding=None)
    profile = DomainExecutionProfile(policy, studio.BUNDLE_REVISION)
    source = studio.build_input('artwork', dict(system='Supply a drawing.', task=dict(brief='painter')))
    task = dict(input_sha256=digest(source))

    def prepare(wire, workspace):
        root = workspace / 'inputs'
        root.mkdir()
        (root / studio.INPUT_NAME).write_bytes(canonical_bytes(source))
        profile.impl.validate_inputs(workspace, wire['task'])
        profile.native_completion = profile.impl.create_native_completion(workspace, wire['task'])

    # Offline staged input fixture only, not simulated Linux mount acceptance.
    monkeypatch.setattr(profile, 'prepare_workspace', prepare)
    runtime = PiRuntime(RuntimeSettings(command=(NODE, str(cli)), node_command=(NODE,),
        provider='fixture', model='fixture-model', fixture_mode=True, compact_events=True,
        skill_paths=(skill,), skill_hashes=(hashlib.sha256(skill.read_bytes()).hexdigest(),),
        skill_bundle_revision=studio.BUNDLE_REVISION, runtime_revision='fixture-runtime',
        term_grace_seconds=.05, kill_grace_seconds=1), profile=profile)
    request = EngineRequest(str(uuid4()), studio.PROFILE, task, 60,
        datetime.now(timezone.utc) + timedelta(seconds=budget))
    return runtime, profile, request, source


@pytest.mark.parametrize('mode', ['write', 'pending'])
def test_native_write_and_stopped_pending_write_deliver_without_final_model_turn(tmp_path, monkeypatch, mode):
    runtime, profile, request, source = native_fixture(tmp_path, monkeypatch, mode=mode, budget=3)
    workspace, events = tmp_path / 'attempt', []
    started = time.monotonic()
    runtime.execute(profile.make_wire(request), workspace, events.append, threading.Event())
    elapsed = time.monotonic() - started
    assert elapsed < (2 if mode == 'write' else 3)
    if mode == 'pending':
        assert elapsed >= 2.5
    assert not any(event.get('event') == 'agent_end' for event in events)
    assert events[-1]['type'] == 'runtime_finished'
    assert 'CLAIMED_BYTES' not in json.dumps(events)
    proof = StopEvidence(request.execution_id, True, ('fixture-process-tree',))
    envelope = SimpleNamespace(attempt_id=request.execution_id, profile=studio.PROFILE,
        profile_revision='2', task=request.payload, checkpoint_inputs=[], checkpoint_ref=None,
        inputs=[InlineFile.from_bytes(studio.INPUT_NAME, canonical_bytes(source))])
    item, = profile.impl.collect_output(workspace, envelope, proof)
    assert json.loads(item.content())['result'] == dict(proportions={}, art={})
    provenance = json.loads((workspace / 'provenance.json').read_text())
    assert provenance['output_accounting']['physical_output_bytes'] > 0


@pytest.mark.parametrize('mode', ['missing', 'invalid'])
def test_claimed_native_success_cannot_replace_missing_or_invalid_bytes(tmp_path, monkeypatch, mode):
    runtime, profile, request, _ = native_fixture(tmp_path, monkeypatch, mode=mode, budget=2)
    with pytest.raises(RuntimeExecutionError) as error:
        runtime.execute(profile.make_wire(request), tmp_path / 'attempt', lambda _: None, threading.Event())
    assert error.value.code == 'timed_out'
    assert not (tmp_path / 'attempt/provenance.json').exists()


def test_old_revision_keeps_waiting_for_agent_end(tmp_path, monkeypatch):
    runtime, profile, request, _ = native_fixture(tmp_path, monkeypatch, revision='1', budget=1)
    with pytest.raises(RuntimeExecutionError) as error:
        runtime.execute(profile.make_wire(request), tmp_path / 'attempt', lambda _: None, threading.Event())
    assert error.value.code == 'timed_out'
    assert profile.native_completion is None


@pytest.mark.parametrize('boundary', ['cancel', 'hard_deadline', 'stop_failure'])
def test_native_completion_never_overrides_cancel_hard_deadline_or_stop_failure(tmp_path, monkeypatch, boundary):
    runtime, profile, request, _ = native_fixture(tmp_path, monkeypatch)
    cancel = threading.Event()
    original_stop = runtime._stop_tree

    def stop(*args):
        original_stop(*args)
        if boundary == 'cancel':
            cancel.set()
        elif boundary == 'stop_failure':
            raise RuntimeError('offline unverified writer')
        else:
            # Advance the original monotonic deadline after genuine child stop.
            observed = time.monotonic()
            monkeypatch.setattr('agent_service.runtime.adapter.time.monotonic', lambda: observed + 100)

    monkeypatch.setattr(runtime, '_stop_tree', stop)
    expected = dict(cancel='cancelled', hard_deadline='timed_out', stop_failure='process_safety_unverified')
    with pytest.raises(RuntimeExecutionError) as error:
        runtime.execute(profile.make_wire(request), tmp_path / 'attempt', lambda _: None, cancel)
    assert error.value.code == expected[boundary]
    assert not (tmp_path / 'attempt/provenance.json').exists()


@pytest.mark.parametrize('proved', [True, False])
def test_native_completion_still_requires_driver_stop_evidence(tmp_path, monkeypatch, proved):
    runtime, profile, request, _ = native_fixture(tmp_path, monkeypatch)

    class StopController:
        def stop(self, execution_id):
            assert execution_id == request.execution_id

        def prove_stopped(self, execution_id):
            return StopEvidence(execution_id, proved, ('offline-native-scope',) if proved else ())

    driver = PiDriver(runtime, StopController(), wire_builder=profile.make_wire, enabled=True)
    result = driver.execute(request, tmp_path / 'attempt', lambda _: None, threading.Event())
    assert result.status == ('completed' if proved else 'quarantined')
    assert result.stopped is proved
    if not proved:
        assert result.error_code == 'writers_not_stopped'
