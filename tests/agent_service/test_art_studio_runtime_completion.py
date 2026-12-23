"""Offline Pi JSONL through the real compactor, event readers and process fence."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import shutil
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import InlineFile, canonical_bytes, digest
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.engines import EngineRequest, PiDriver, StopEvidence
from agent_service.pi_cage import PI_VERSION
from agent_service.profiles import video_art_studio as studio
from agent_service.runtime import PiRuntime, RuntimeExecutionError, RuntimeSettings
from agent_service.runtime import adapter


CLI = r"""
import {writeFileSync} from 'node:fs';
if (process.argv.includes('--version')) { console.log('PI_VERSION'); process.exit(0); }
const emit = event => process.stdout.write(JSON.stringify(event) + '\n');
const provider = process.argv[process.argv.indexOf('--provider') + 1];
const model = process.argv[process.argv.indexOf('--model') + 1];
const assistant = {role:'assistant', provider, model, stopReason:'toolUse'};
const draft = hair => JSON.stringify({proportions:{}, art:{hair}});
function start(toolCallId, content) {
  emit({type:'tool_execution_start', toolName:'write', toolCallId, args:{path:'output.json',content}});
}
function end(toolCallId, isError=false) {
  emit({type:'tool_execution_end', toolName:'write', toolCallId, isError,
        result:{content:[{type:'text',text:'Successfully wrote CLAIMED_BYTES'}]}});
}
function write(id, content=draft(id), pending=false) {
  start(id, content);
  writeFileSync('output.json', content);
  if (!pending) end(id);
}
function stall() {
  emit({type:'turn_start'});
  setTimeout(() => process.exit(0), 15000);
}
emit({type:'agent_start'});
emit({type:'message_end', message:assistant});
""".replace('PI_VERSION', PI_VERSION)


class NativeRun:
    def __init__(self, tmp_path, monkeypatch, script="write('first'); stall();", *, revision='3', budget=60):
        node = shutil.which('node')
        if not node:
            pytest.skip('Node required for native compactor fixture')
        cli = tmp_path / 'worker-cli.mjs'
        cli.write_text(CLI + script, encoding='utf-8')
        skill = tmp_path / 'SKILL.md'
        skill.write_text('# Offline fixture\n', encoding='utf-8')
        policy = SimpleNamespace(name=studio.PROFILE, revision=revision, runtime_revision='fixture-runtime',
            max_timeout_seconds=budget, engine='pi', execution_binding=None)
        self.profile = DomainExecutionProfile(policy, studio.BUNDLE_REVISION)
        self.source = studio.build_input('artwork', dict(system='Supply a drawing.', task=dict(brief='painter')))

        def prepare(wire, workspace):
            # Exercise the domain input contract offline without Linux mounts.
            root = workspace / 'inputs'
            root.mkdir()
            (root / studio.INPUT_NAME).write_bytes(canonical_bytes(self.source))
            self.profile.impl.validate_inputs(workspace, wire['task'])
            self.profile.native_completion = self.profile.impl.create_native_completion(workspace, wire['task'])

        monkeypatch.setattr(self.profile, 'prepare_workspace', prepare)
        self.runtime = PiRuntime(RuntimeSettings(command=(node, str(cli)), node_command=(node,),
            provider='fixture', model='fixture-model', fixture_mode=True, compact_events=True,
            skill_paths=(skill,), skill_hashes=(hashlib.sha256(skill.read_bytes()).hexdigest(),),
            skill_bundle_revision=studio.BUNDLE_REVISION, runtime_revision='fixture-runtime',
            term_grace_seconds=.05, kill_grace_seconds=2), profile=self.profile)
        self.workspace = tmp_path / 'attempt'
        self.cancel = threading.Event()
        self.events = []
        self.request = EngineRequest(str(uuid4()), studio.PROFILE, dict(input_sha256=digest(self.source)),
            budget, datetime.now(timezone.utc) + timedelta(seconds=budget))
        # Advance only the adapter's clock. Subprocess and queue timeouts still use real time.
        self.deadline = time.monotonic() + budget
        self.offset = 0
        monkeypatch.setattr(adapter, 'time', SimpleNamespace(
            monotonic=lambda: time.monotonic() + self.offset, sleep=time.sleep))

    def advance_to(self, remaining):
        self.offset = self.deadline - remaining - time.monotonic()

    def sink(self, event):
        self.events.append(event)
        if event.get('event') == 'turn_start':
            self.advance_to(3)

    def execute(self, sink=None):
        self.runtime.execute(self.profile.make_wire(self.request), self.workspace, sink or self.sink, self.cancel)

    def assert_failed(self, code, sink=None):
        with pytest.raises(RuntimeExecutionError) as error:
            self.execute(sink)
        assert error.value.code == code
        assert not (self.workspace / 'provenance.json').exists()


@pytest.mark.parametrize('budget,remaining,finish', [
    (60, 8, 'agent_end'), (60, 8, 'stalled'), (1800, 15, 'pending'),
])
def test_delayed_revision_delivers_second_draft(tmp_path, monkeypatch, budget, remaining, finish):
    script = """
write('first');
emit({type:'turn_end',message:assistant});
await new Promise(resolve => setTimeout(resolve, 250));
write('second', draft('second'), PENDING);
""".replace('PENDING', json.dumps(finish == 'pending'))
    script += "emit({type:'agent_end'});" if finish == 'agent_end' else 'stall();'
    run = NativeRun(tmp_path, monkeypatch, script, budget=budget)

    def progress(event):
        run.sink(event)
        if event.get('event') == 'turn_end':
            # Still outside the 10% window for 60s and the 10s cap for 1800s.
            run.advance_to(remaining)

    run.execute(progress)
    names = [event.get('event') for event in run.events]
    assert names.count('tool_execution_start') == 2
    assert ('agent_end' in names) == (finish == 'agent_end')
    assert ('turn_start' in names) == (finish != 'agent_end')
    assert run.events[-1]['type'] == 'runtime_finished'
    assert 'CLAIMED_BYTES' not in json.dumps(run.events)
    request = run.request
    proof = StopEvidence(request.execution_id, True, ('fixture-process-tree',))
    envelope = SimpleNamespace(attempt_id=request.execution_id, profile=studio.PROFILE,
        profile_revision='3', task=request.payload, checkpoint_inputs=[], checkpoint_ref=None,
        inputs=[InlineFile.from_bytes(studio.INPUT_NAME, canonical_bytes(run.source))])
    evidence = run.profile.collect_tool_evidence(request.execution_id)
    item, = run.profile.impl.collect_output_with_host_evidence(run.workspace, envelope, proof, evidence)
    assert json.loads(item.content())['result'] == dict(proportions={}, art={'hair': 'second'})
    provenance = json.loads((run.workspace / 'provenance.json').read_text())
    assert provenance['output_accounting']['physical_output_bytes'] > 0


@pytest.mark.parametrize('script', [
    "start('missing',draft('first')); end('missing');",
    "write('broken','{');",
    "write('first'); start('second',draft('second'));",
    "write('first'); writeFileSync('output.json',draft('replacement'));",
])
def test_recovery_rejects_missing_invalid_stale_and_replaced_output(tmp_path, monkeypatch, script):
    NativeRun(tmp_path, monkeypatch, script + 'stall();').assert_failed('timed_out')


def test_revision_one_still_waits_for_agent_end(tmp_path, monkeypatch):
    run = NativeRun(tmp_path, monkeypatch, revision='1')

    def progress(event):
        if event.get('event') == 'turn_start':
            run.advance_to(.3)

    run.assert_failed('timed_out', progress)
    assert run.profile.native_completion is None


@pytest.mark.parametrize('boundary,code', [
    ('cancel', 'cancelled'), ('deadline', 'timed_out'), ('stop_failure', 'process_safety_unverified'),
])
def test_recovery_never_overrides_cancel_hard_deadline_or_stop_failure(tmp_path, monkeypatch, boundary, code):
    run = NativeRun(tmp_path, monkeypatch)
    original_stop = run.runtime._stop_tree

    def stop(*args):
        original_stop(*args)
        if boundary == 'cancel':
            run.cancel.set()
        elif boundary == 'deadline':
            run.advance_to(-1)
        else:
            raise RuntimeError('offline unverified writer')

    monkeypatch.setattr(run.runtime, '_stop_tree', stop)
    run.assert_failed(code)


@pytest.mark.parametrize('proved', [True, False])
def test_recovery_still_requires_driver_stop_evidence(tmp_path, monkeypatch, proved):
    run = NativeRun(tmp_path, monkeypatch)

    class StopController:
        def stop(self, execution_id):
            assert execution_id == run.request.execution_id

        def prove_stopped(self, execution_id):
            return StopEvidence(execution_id, proved, ('offline-native-scope',) if proved else ())

    driver = PiDriver(run.runtime, StopController(), wire_builder=run.profile.make_wire, enabled=True)
    result = driver.execute(run.request, run.workspace, run.sink, run.cancel)
    assert result.status == ('completed' if proved else 'quarantined')
    assert result.stopped is proved
    if not proved:
        assert result.error_code == 'writers_not_stopped'
