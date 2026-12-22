"""Offline regression for large Pi tool-result events on the diagnostic wire."""
import json
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import threading
from uuid import uuid4

import pytest


NODE = shutil.which('node')
COMPACTOR = Path(__file__).resolve().parents[2] / 'agent_service/runtime/jsonl_compactor.mjs'
pytestmark = pytest.mark.skipif(not NODE, reason='Node is required for the Pi transport')


def run_js(body):
    script = f"import {{CompactStream, LIMITS}} from {json.dumps(COMPACTOR.as_uri())};\n" + body
    result = subprocess.run([NODE, '--input-type=module', '-e', script], capture_output=True,
                            text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_large_image_events_are_compacted_without_mutating_model_context():
    value = run_js(r"""
import {createHash} from 'node:crypto';
const original = Array.from({length:24}, (_,i) => Buffer.concat([Buffer.from('89504e470d0a1a0a','hex'),Buffer.alloc(140000,i)]));
const imageData = original.map(data=>data.toString('base64'));
const content = [{type:'text',text:'任务证据🙂'}, ...imageData.map((data,i) =>
  ({type:'image',mimeType:'image/png',data}))];
const result = {content,details:{fixture:'keep'},isError:false};
const toolMessage = {role:'toolResult',toolCallId:'call-1',toolName:'read_inputs',content,isError:false};
const events = [
  {type:'tool_execution_end',toolCallId:'call-1',toolName:'read_inputs',result},
  {type:'message_start',message:toolMessage}, {type:'message_end',message:toolMessage},
  {type:'turn_end',message:{role:'assistant',provider:'fixture',model:'fixture',stopReason:'toolUse'},toolResults:[toolMessage]},
  {type:'agent_end',messages:[toolMessage]},
];
const originalEvents = JSON.stringify(events);
const lines=[]; const stream=new CompactStream(line=>lines.push(line));
const wire=events.map(e=>JSON.stringify(e)+'\n').join('');
// Exercise multiple complete events and event boundaries crossing chunk boundaries.
for(let i=0;i<wire.length;i+=7919) stream.feed(wire.slice(i,i+7919));
stream.finish();
const out=lines.map(JSON.parse);
const reduced=out.filter(e=>e.type==='tool_execution_end'||e.type==='message_start'||e.type==='message_end');
const valid=reduced.length===3 && reduced.every(e=>{
  const parts=e.result?.content ?? e.message?.content;
  return parts.length===25 && parts[0].text==='任务证据🙂' && parts.slice(1).every((p,i)=>
    p.type==='image' && p.mimeType==='image/png' && !('data' in p) &&
    p.data_omitted===true && p.data_bytes===Buffer.byteLength(imageData[i]) &&
    p.data_sha256===createHash('sha256').update(imageData[i]).digest('hex'));
});
console.log(JSON.stringify({failed:stream.failed,raw:stream.stats.raw_max_line_bytes,
  output:stream.stats.output_max_line_bytes,valid,original:JSON.stringify(events)===originalEvents,
  modelEvidence:imageData.every((data,i)=>Buffer.from(content[i+1].data,'base64').equals(original[i])),
  noHistory:out.some(e=>e.type==='turn_end' && !('toolResults' in e)) && out.some(e=>e.type==='agent_end' && !('messages' in e)),
  details:out[0]?.result?.details?.fixture,terminal:out.some(e=>e.type==='agent_end')}));
""")
    assert not value['failed']
    assert value['raw'] > 4 * 1024 * 1024
    assert value['output'] < 4 * 1024 * 1024
    assert all(value[key] for key in ('valid', 'original', 'modelEvidence', 'terminal', 'noHistory'))
    assert value['details'] == 'keep'


def test_raw_and_output_bounds_remain_independent_and_other_channels_are_not_elided():
    values = run_js(r"""
const run=(limits,event,chunks=false)=>{
  const lines=[]; const s=new CompactStream(line=>lines.push(line),{...LIMITS,...limits});
  const text=JSON.stringify(event)+'\n';
  if(chunks) for(let i=0;i<text.length;i+=13) s.feed(text.slice(i,i+13)); else s.feed(text);
  s.finish(); const out=lines.map(JSON.parse);
  return {failed:s.failed,code:out.find(e=>e.type==='runtime_stream_error')?.code,
    pending:Buffer.byteLength(s.pending),leak:lines.join('').includes('SECRET_PAYLOAD')};
};
const large='SECRET_PAYLOAD'+'x'.repeat(400);
const image={type:'image',mimeType:'image/png',data:large};
console.log(JSON.stringify([
 run({rawLineBytes:128},{type:'tool_execution_end',toolName:'read_inputs',result:{content:[image]}},true),
 run({lineBytes:128},{type:'message_end',message:{role:'assistant',content:[image]}}),
 run({lineBytes:128},{type:'tool_execution_end',toolName:'read_inputs',result:{content:[{type:'text',text:large}]}}),
 run({lineBytes:128},{type:'tool_execution_end',toolName:'read_inputs',result:{details:{image}}}),
 run({lineBytes:128},{type:'tool_execution_end',toolName:'render',result:{content:[image]}}),
 run({outputBytes:10},{type:'agent_start'}),
 run({rawBytes:30},{type:'agent_start',padding:large})
]));
""")
    assert [value.get('code') for value in values] == [
        'runtime_raw_line_limit', 'runtime_output_line_limit', 'runtime_output_line_limit',
        'runtime_output_line_limit', 'runtime_output_line_limit', 'runtime_output_limit', 'runtime_raw_output_limit']
    assert all(value['failed'] and not value['leak'] and value['pending'] == 0 for value in values)


def test_unrelated_render_tool_small_image_is_preserved():
    value = run_js(r"""
const image=Buffer.concat([Buffer.from('ffd8ff','hex'),Buffer.alloc(1024)]).toString('base64');
const event={type:'tool_execution_end',toolName:'render_preview',result:{content:[
  {type:'image',mimeType:'image/jpeg',data:image}]}};
const lines=[]; const s=new CompactStream(line=>lines.push(line));
s.feed(JSON.stringify(event)+'\n'); s.finish();
console.log(JSON.stringify({failed:s.failed,exact:JSON.stringify(JSON.parse(lines[0]))===JSON.stringify(event)}));
""")
    assert value == {'failed': False, 'exact': True}


@pytest.mark.parametrize('code', ['runtime_output_limit', 'runtime_raw_output_limit',
    'runtime_raw_line_limit', 'runtime_output_line_limit', 'runtime_event_limit', 'runtime_protocol_error'])
def test_driver_preserves_reviewed_transport_errors_without_leaking_details(tmp_path, caplog, code):
    from agent_service.engines import EngineRequest, PiDriver, StopEvidence
    from agent_service.runtime import RuntimeExecutionError

    secret = 'PRIVATE_TRANSPORT_PAYLOAD'
    class Runtime:
        def execute(self, *args):
            raise RuntimeExecutionError(code, secret)
    class Stopper:
        def stop(self, execution_id):
            pass
        def prove_stopped(self, execution_id):
            return StopEvidence(execution_id, True, ('offline-writer',))
    request = EngineRequest(str(uuid4()), 'workspace-task.v1', {'prompt': 'offline'}, 30,
        datetime.now(timezone.utc) + timedelta(seconds=30))
    wire = {'timeout_seconds': request.timeout_seconds, 'execution_deadline_at': request.deadline_at.isoformat()}
    driver = PiDriver(Runtime(), Stopper(), wire_builder=lambda _: wire, enabled=True)
    events = []
    outcome = driver.execute(request, tmp_path, events.append, threading.Event())
    assert (outcome.status, outcome.error_code, outcome.stopped) == ('failed', code, True)
    assert secret not in caplog.text and secret not in json.dumps(events)


def test_utf8_multibyte_split_and_invalid_final_bytes():
    value = run_js(r"""
const lines=[]; const s=new CompactStream(line=>lines.push(line));
const raw=Buffer.from(JSON.stringify({type:'message_end',message:{role:'assistant',content:[{type:'text',text:'中🙂'}]}})+'\n');
const split=raw.indexOf(Buffer.from('🙂'))+1;
s.feed(raw.subarray(0,split)); s.feed(raw.subarray(split,split+1)); s.feed(raw.subarray(split+1)); s.finish();
const bad=[]; const b=new CompactStream(line=>bad.push(line)); b.feed(Buffer.from([0xf0,0x9f])); b.finish();
console.log(JSON.stringify({failed:s.failed,text:JSON.parse(lines[0]).message.content[0].text,
  bad:b.failed,code:bad.map(JSON.parse).find(e=>e.type==='runtime_stream_error')?.code}));
""")
    assert value == {'failed': False, 'text': '中🙂', 'bad': True, 'code': 'runtime_protocol_error'}


def test_invalid_image_shapes_cannot_bypass_the_regular_line_limit():
    values = run_js(r"""
const png=Buffer.concat([Buffer.from('89504e470d0a1a0a','hex'),Buffer.alloc(900)]).toString('base64');
const image={type:'image',mimeType:'image/png',data:png};
const variants=[{...image,extra:'x'}, {...image,mimeType:'image/gif'},
  {...image,data:Buffer.alloc(900).toString('base64')}, {...image,data:png+'!'},
  {...image,type:'text'}, {...image,data:png.slice(0,-1)}];
console.log(JSON.stringify(variants.map(part=>{
  const lines=[]; const stream=new CompactStream(x=>lines.push(x),{...LIMITS,lineBytes:512});
  stream.feed(JSON.stringify({type:'tool_execution_end',toolName:'read_inputs',result:{content:[part]}})+'\n');
  return {failed:stream.failed,code:lines.map(JSON.parse).find(e=>e.type==='runtime_stream_error')?.code};
})));
""")
    assert all(value == {'failed': True, 'code': 'runtime_output_line_limit'} for value in values)


def test_large_tool_result_through_preload_and_runtime_adapter(tmp_path):
    from agent_service.engine_profiles import WorkspaceTaskProfile
    from agent_service.engines import EngineRequest
    from agent_service.pi_cage import PI_VERSION
    from agent_service.runtime import PiRuntime, RuntimeSettings

    cli = tmp_path / 'worker-cli.mjs'
    cli.write_text(r"""
import {writeFileSync} from 'node:fs';
if (process.argv.includes('--version')) { console.log('PI_VERSION'); process.exit(0); }
const originals=Array.from({length:24},(_,i)=>Buffer.concat([Buffer.from('89504e470d0a1a0a','hex'),Buffer.alloc(140000,i)]));
const content=originals.map(data=>({type:'image',mimeType:'image/png',data:data.toString('base64')}));
const result={content,isError:false};
const message={role:'toolResult',toolName:'read_inputs',toolCallId:'read-1',content,isError:false};
const assistant={role:'assistant',provider:'fixture',model:'fixture-model',stopReason:'stop',content:[]};
for(const event of [{type:'agent_start'},
  {type:'tool_execution_end',toolName:'read_inputs',toolCallId:'read-1',result},
  {type:'message_end',message}, {type:'turn_end',message:assistant,toolResults:[message]},
  {type:'message_end',message:assistant},{type:'agent_end',messages:[message,assistant]}]) {
  process.stdout.write(JSON.stringify(event)+'\n');
}
// Simulated subsequent model turn sees the same full image bytes after writing diagnostics.
writeFileSync('model-evidence.json',JSON.stringify({images:content.length,correct:content.every((part,i)=>
  Buffer.from(part.data,'base64').equals(originals[i]))}));
""".replace('PI_VERSION', PI_VERSION), encoding='utf-8')
    skill = tmp_path / 'SKILL.md'
    skill.write_text('# Offline fixture\n', encoding='utf-8')
    profile = WorkspaceTaskProfile(runtime_revision='fixture-runtime', skill_bundle_revision='fixture-bundle')
    settings = RuntimeSettings(command=(NODE, str(cli)), node_command=(NODE,), provider='fixture',
        model='fixture-model', fixture_mode=True, compact_events=True, skill_paths=(skill,),
        skill_hashes=(hashlib.sha256(skill.read_bytes()).hexdigest(),),
        skill_bundle_revision='fixture-bundle', runtime_revision='fixture-runtime',
        term_grace_seconds=.1, kill_grace_seconds=1)
    runtime = PiRuntime(settings, profile=profile)
    request = EngineRequest(str(uuid4()), 'workspace-task.v1', {'prompt': 'Offline fixture'}, 60,
        datetime.now(timezone.utc) + timedelta(seconds=60))
    events = []
    workspace = tmp_path / 'workspace'
    runtime.execute(profile.make_wire(request), workspace, events.append, threading.Event())
    assert json.loads((workspace / 'model-evidence.json').read_text()) == {'images': 24, 'correct': True}
    provenance = json.loads((workspace / 'provenance.json').read_text())
    assert provenance['model'] == 'fixture-model' and provenance['provider'] == 'fixture'
    assert provenance['output_accounting']['raw_max_line_bytes'] > 4 * 1024 * 1024
    assert provenance['output_accounting']['output_max_line_bytes'] < 4 * 1024 * 1024
    assert any(e.get('event') == 'tool_execution_end' for e in events)
    assert 'data' not in json.dumps(events)
