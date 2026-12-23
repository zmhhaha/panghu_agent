"""Late Pi events must pass exactly the same checks as live events."""
import queue
import threading
from types import SimpleNamespace

import pytest

from agent_service.runtime import adapter
from test_art_studio_runtime_completion import NativeRun


@pytest.mark.parametrize('script,code', [
    ("write('first'); process.exitCode=1;", 'runtime_exit'),
    ("write('first');", 'runtime_protocol_error'),
    ("write('first', draft('first'), true); emit({type:'agent_end'});", 'runtime_protocol_error'),
    ("write('first'); end('first',true); emit({type:'agent_end'});", 'runtime_protocol_error'),
    ("write('first'); writeFileSync('output.json',draft('other')); emit({type:'agent_end'});",
     'runtime_protocol_error'),
    ("write('first'); process.stdout.write('invalid-json\\n');", 'runtime_protocol_error'),
])
def test_normal_exit_cannot_hide_invalid_or_incomplete_events(tmp_path, monkeypatch, script, code):
    NativeRun(tmp_path, monkeypatch, script).assert_failed(code)


def test_nonzero_exit_racing_with_deadline_stop_still_fails(tmp_path, monkeypatch):
    run = NativeRun(tmp_path, monkeypatch, """
import {existsSync} from 'node:fs';
write('first');
emit({type:'turn_start'});
while (!existsSync('exit-now')) await new Promise(resolve => setTimeout(resolve, 10));
process.exitCode = 1;
""")
    original_stop = run.runtime._stop_tree

    def stop(process, *args):
        # Exit after the controller's final poll but before its termination signal.
        try:
            (run.workspace / 'exit-now').touch()
            assert process.wait(timeout=2) == 1
        finally:
            original_stop(process, *args)

    monkeypatch.setattr(run.runtime, '_stop_tree', stop)
    run.assert_failed('runtime_exit')


@pytest.mark.parametrize('held_by_reader,tail,code', [
    (False, "start('second',draft('first')); end('second',true);", 'timed_out'),
    (False, "emit({type:'message_end',message:{...assistant,model:'wrong'}});", 'model_mismatch'),
    (True, "end('first',true);", 'timed_out'),
    (True, "emit({type:'turn_end',message:{...assistant,stopReason:'error'}});", 'model_error'),
    (True, "emit({type:'turn_end',message:assistant});", None),
])
def test_recovery_drains_queued_and_in_flight_events(tmp_path, monkeypatch, held_by_reader, tail, code):
    run = NativeRun(tmp_path, monkeypatch, "write('first'); stall();" + tail)
    arrived = threading.Event()
    stopped = threading.Event()

    class TailQueue(queue.Queue):
        """Hold the actual next stdout line either before or after it enters the queue."""
        in_tail = False

        def put(self, item, *args, **kwargs):
            if item[0] != 'stdout':
                return super().put(item, *args, **kwargs)
            if self.in_tail and held_by_reader:
                arrived.set()
                stopped.wait(5)
            super().put(item, *args, **kwargs)
            if self.in_tail:
                arrived.set()
            if b'"type":"turn_start"' in item[1]:
                self.in_tail = True

    monkeypatch.setattr(adapter, 'queue', SimpleNamespace(Queue=TailQueue, Empty=queue.Empty, Full=queue.Full))
    original_stop = run.runtime._stop_tree

    def stop(*args):
        original_stop(*args)
        stopped.set()

    def progress(event):
        if event.get('event') == 'turn_start':
            assert arrived.wait(5)
        run.sink(event)

    monkeypatch.setattr(run.runtime, '_stop_tree', stop)
    if code:
        run.assert_failed(code, progress)
    else:
        run.execute(progress)
        assert (run.workspace / 'provenance.json').is_file()
    assert arrived.is_set() and stopped.is_set()
