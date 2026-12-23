"""The collection window must consume queued native failure evidence."""
import shutil
import threading
import time

import pytest

from agent_service.runtime import RuntimeExecutionError
from test_art_studio_runtime_completion import native_fixture


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for native compactor fixture')
@pytest.mark.parametrize('failure', ['write-error', 'model-mismatch', 'malformed', 'new-write-failure', 'nonzero'])
def test_queued_failure_is_not_hidden_by_collection_window(tmp_path, monkeypatch, failure):
    mode = 'write' if failure in ('new-write-failure', 'nonzero') else 'pending'
    runtime, profile, request, _ = native_fixture(tmp_path, monkeypatch, mode=mode, budget=20)
    cli = tmp_path/'worker-cli.mjs'
    source = cli.read_text(encoding='utf-8')
    tail = {
        'write-error': "emit({type:'tool_execution_end',toolName:'write',toolCallId:'write-1',isError:true});",
        'model-mismatch': "emit({type:'message_end',message:{role:'assistant',provider:'wrong',model:'wrong',stopReason:'stop'}});",
        'malformed': "process.stdout.write('not-valid-json\\n');",
        'new-write-failure': "emit({type:'tool_execution_start',toolName:'write',toolCallId:'write-2',args:{path:'output.json',content:output}});emit({type:'tool_execution_end',toolName:'write',toolCallId:'write-2',isError:true});",
        'nonzero': 'process.exit(1);',
    }[failure]
    cli.write_text(source.replace('setTimeout(() => process.exit(0), 90000);',
                                  tail+'\nsetTimeout(() => process.exit(0), 90000);'), encoding='utf-8')
    delayed = []
    monotonic = time.monotonic
    offset = [0.0]
    monkeypatch.setattr('agent_service.runtime.adapter.time.monotonic', lambda: monotonic() + offset[0])
    def sink(event):
        if event.get('event') == 'tool_execution_start':
            delayed.append(True)
            # Allow the real child/compactor to queue its tail, then advance
            # into the collection window with ample original budget left.
            time.sleep(.3)
            offset[0] = 18.5
    with pytest.raises(RuntimeExecutionError) as error:
        runtime.execute(profile.make_wire(request), tmp_path/'attempt', sink, threading.Event())
    assert error.value.code == {'write-error':'timed_out', 'model-mismatch':'model_mismatch',
        'malformed':'runtime_protocol_error', 'new-write-failure':'timed_out', 'nonzero':'runtime_exit'}[failure]
    assert delayed == [True]
    assert not (tmp_path/'attempt'/'provenance.json').exists()


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for native compactor fixture')
@pytest.mark.parametrize('failure', ['write-error', 'replacement'])
def test_normal_agent_end_does_not_accept_failed_or_replaced_write(tmp_path, monkeypatch, failure):
    runtime, profile, request, _ = native_fixture(tmp_path, monkeypatch, mode='pending', budget=5)
    cli = tmp_path/'worker-cli.mjs'
    source = cli.read_text(encoding='utf-8')
    tail = ("emit({type:'tool_execution_end',toolName:'write',toolCallId:'write-1',isError:true});"
            if failure == 'write-error' else
            "writeFileSync('output.json', JSON.stringify({proportions:{},art:{hair:'changed'}}));"
            "emit({type:'tool_execution_end',toolName:'write',toolCallId:'write-1',isError:false});")
    tail += "emit({type:'agent_end'});process.exit(0);"
    cli.write_text(source.replace('setTimeout(() => process.exit(0), 90000);', tail), encoding='utf-8')
    with pytest.raises(RuntimeExecutionError):
        runtime.execute(profile.make_wire(request), tmp_path/'attempt', lambda _: None, threading.Event())
    assert not (tmp_path/'attempt'/'provenance.json').exists()


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for native compactor fixture')
@pytest.mark.parametrize('tail', ['write-error', 'model-mismatch', 'normal'])
def test_tail_arriving_during_stop_is_checked(tmp_path, monkeypatch, tail):
    runtime, profile, request, _ = native_fixture(tmp_path, monkeypatch, mode='write', budget=15)
    cli = tmp_path/'worker-cli.mjs'
    source = cli.read_text(encoding='utf-8').replace("import {writeFileSync} from 'node:fs';",
        "import {writeFileSync,existsSync} from 'node:fs';")
    event = {
        'write-error': "emit({type:'tool_execution_end',toolName:'write',toolCallId:'write-1',isError:true});",
        'model-mismatch': "emit({type:'message_end',message:{role:'assistant',provider:'wrong',model:'wrong',stopReason:'stop'}});",
        'normal': "emit({type:'turn_end',message:{role:'assistant',provider,model,stopReason:'stop'}});",
    }[tail]
    loop = "setInterval(() => {if (existsSync('tail-trigger') && !existsSync('tail-emitted')) {" + event + "writeFileSync('tail-emitted','1');}},10);"
    cli.write_text(source.replace('setTimeout(() => process.exit(0), 90000);', loop), encoding='utf-8')
    original_stop = runtime._stop_tree
    def stop(*args):
        workspace = tmp_path/'attempt'
        (workspace/'tail-trigger').write_text('1')
        deadline = time.monotonic() + 3
        while not (workspace/'tail-emitted').exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert (workspace/'tail-emitted').exists()
        time.sleep(.1)  # Let the real compactor and pipe reader queue the tail.
        return original_stop(*args)
    monkeypatch.setattr(runtime, '_stop_tree', stop)
    workspace = tmp_path/'attempt'
    if tail == 'normal':
        runtime.execute(profile.make_wire(request), workspace, lambda _: None, threading.Event())
        assert (workspace/'provenance.json').is_file()
    else:
        with pytest.raises(RuntimeExecutionError) as error:
            runtime.execute(profile.make_wire(request), workspace, lambda _: None, threading.Event())
        assert error.value.code == ('model_mismatch' if tail == 'model-mismatch' else 'runtime_protocol_error')
        assert not (workspace/'provenance.json').exists()
