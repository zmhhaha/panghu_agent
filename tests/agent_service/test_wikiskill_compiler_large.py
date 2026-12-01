"""Real fixed reader/checker and stopped profile share the revision-4 validators."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service import animation_wikiskill_contract as C
from agent_service import animation_wikiskill_incremental as I
from agent_service import compilation_input_tools as tools
from agent_service.compilation_large_preflight import (CompilationInputFiles, check,
    load_compilation_input, validate_compilation_output)
from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.engines import StopEvidence
from agent_service.profiles.video_animation_wikiskill_v4 import VideoAnimationWikiSkillV4Profile
from test_animation_wikiskill_incremental import (base, changed, record, patch, snapshot, package, release)
from test_wikiskill_compiler_v3 import compact


def stage(root, source):
    document = C.build_input(source, compilation_revision='4')
    files = C.input_files(source, document, compilation_revision='4')
    for name, raw in files.items():
        target = root / 'inputs' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    return document, files


def node_tool(root, extension, name, parameters):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    script = '''
const m=await import(process.argv[1]);const tools=new Map();m.default({registerTool(t){tools.set(t.name,t);}});
try{const reply=await tools.get(process.argv[2]).execute('offline',JSON.parse(process.argv[3]),new AbortController().signal);
process.stdout.write(JSON.stringify(JSON.parse(reply.content[0].text)));}
catch(e){process.stdout.write(JSON.stringify({error:e.message}));}
'''
    value = subprocess.run([node, '--input-type=module', '-e', script, extension.resolve().as_uri(), name,
        json.dumps(parameters)], cwd=root, capture_output=True, encoding='utf-8', timeout=60)
    assert value.returncode == 0, value.stderr
    return json.loads(value.stdout)


def test_fixed_python_and_node_checker_agree_with_full_first_compilation(tmp_path):
    document, files = stage(tmp_path, snapshot([record('first'), record('second')]))
    output = compact(document)
    (tmp_path / 'output.json').write_bytes(canonical_bytes(output))
    before = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    expected = check(tmp_path, digest(document))
    observed = node_tool(tmp_path, tools.COMPILATION_LARGE_EXTENSION, 'check_compilation_output',
        dict(input_sha256=digest(document)))
    assert expected == observed and expected['valid']
    assert before == {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    _, lazy = load_compilation_input(tmp_path, dict(input_sha256=digest(document)))
    assert isinstance(lazy, CompilationInputFiles) and not isinstance(lazy, dict)
    assert lazy.manifest == files[C.INPUT_NAME]
    output['exclusions'] = []
    (tmp_path / 'output.json').write_bytes(canonical_bytes(output))
    assert check(tmp_path, digest(document))['errors'][0]['code'].endswith('coverage_incomplete')


def test_compact_patch_and_stopped_collector_preserve_current_source_binding(tmp_path, base):
    published, old = base
    current = changed(old, record('new-failure', {'state': 'failed', 'accepted': False}))
    plan = I.plan_incremental(published, old, current)
    selected = snapshot(I.build_incremental_records(published, old, current, plan=plan))
    document, files = stage(tmp_path, selected)
    authored = patch(published, plan, exclusions=[dict(record_id='new-failure', reason='Actual failed attempt.')])
    compact_patch = deepcopy(authored)
    compact_patch['schema'] = I.PATCH_COMPACT_SCHEMA
    position = next(index for index, row in enumerate(document['records']) if row['record_id'] == 'new-failure')
    compact_patch['exclusions'] = [dict(record_ranges=[[position, position + 1]], reason='Actual failed attempt.')]
    assert I.expand_incremental_patch(compact_patch, document) == authored
    (tmp_path / 'output.json').write_bytes(canonical_bytes(compact_patch))
    assert check(tmp_path, digest(document))['valid'] is True
    result = node_tool(tmp_path, tools.COMPILATION_LARGE_EXTENSION, 'check_compilation_output',
        dict(input_sha256=digest(document)))
    assert result['valid'] is True
    handler = VideoAnimationWikiSkillV4Profile('4')
    envelope = SimpleNamespace(attempt_id=str(uuid4()), profile=handler.name, profile_revision='4',
        task=dict(input_sha256=digest(document)), checkpoint_inputs=[], checkpoint_ref=None,
        inputs=[SimpleNamespace(name=name, sha256=hashlib.sha256(raw).hexdigest()) for name, raw in files.items()])
    proof = StopEvidence(execution_id=envelope.attempt_id, all_writers_stopped=True, resource_ids=('offline',))
    artifact = json.loads(handler.collect_output(tmp_path, envelope, proof)[0].content())
    assert artifact == authored and artifact['schema'] == I.PATCH_SCHEMA
    context_position = next(index for index, row in enumerate(document['records']) if row['kind'] == I.CONTEXT_KIND)
    compact_patch['exclusions'][0]['record_ranges'] = [[context_position, context_position + 1]]
    with pytest.raises(ServiceError, match='synthetic_context_is_not_source'):
        I.expand_incremental_patch(compact_patch, document)


def test_large_manifest_is_paged_without_relaxing_frozen_old_readers(tmp_path):
    source = snapshot([record(f'{index:05}-' + 'x' * 380, {'n': index}) for index in range(2400)])
    document = C.build_input(source, compilation_revision='4')
    raw = canonical_bytes(document)
    assert len(raw) > 1024 * 1024
    (tmp_path / 'inputs').mkdir()
    (tmp_path / 'inputs' / C.INPUT_NAME).write_bytes(raw)
    parameters = dict(mode='manifest', input_sha256=digest(document), offset=0, limit=128)
    result = node_tool(tmp_path, Path(tools.__file__).with_name('read_compilation_large_extension.mjs'),
        'read_compilation_input', parameters)
    assert result['total_records'] == 2400 and result['next_offset'] > 0
    assert len(canonical_bytes(result)) <= 32768
    old = node_tool(tmp_path, tools.COMPILATION_CAPACITY_EXTENSION, 'read_compilation_input', parameters)
    assert old['error'] == 'compilation_input_invalid'


def test_linux_checker_pins_the_packaged_venv_and_cannot_select_an_interpreter(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    script = '''
import child from 'node:child_process';import {syncBuiltinESMExports} from 'node:module';import {promisify} from 'node:util';
Object.defineProperty(process,'platform',{value:'linux'});let observed;
const fake=()=>{};fake[promisify.custom]=async(command,args,options)=>{observed={command,args,options:{shell:options.shell,pythonPath:options.env.PYTHONPATH}};
return {stdout:JSON.stringify({valid:true,errors:[],read_only:true,input_sha256:'a'.repeat(64)}),stderr:''};};child.execFile=fake;
syncBuiltinESMExports();const m=await import(process.argv[1]);
await m.checkCompilationOutput({input_sha256:'a'.repeat(64)},new AbortController().signal);
let rejected=false;try{await m.checkCompilationOutput({input_sha256:'a'.repeat(64),python:'./evil'},new AbortController().signal);}catch{rejected=true;}
process.stdout.write(JSON.stringify({observed,rejected}));
'''
    run = subprocess.run([node, '--input-type=module', '-e', script, tools.COMPILATION_LARGE_EXTENSION.resolve().as_uri()],
        cwd=tmp_path, capture_output=True, encoding='utf-8', timeout=20)
    assert run.returncode == 0, run.stderr
    result = json.loads(run.stdout)
    assert result['rejected'] is True
    assert result['observed']['command'] == '/opt/agent-service/.venv/bin/python'
    assert result['observed']['args'] == ['-B', '-P', '-m', 'agent_service.compilation_large_preflight', 'a' * 64]
    assert result['observed']['options']['shell'] is False


def test_revision4_pins_new_bundle_tools_and_disabled_catalog():
    from agent_service.deploy.wikiskill_catalog import prepare_wikiskill_catalog, measure_wikiskill_bundle
    from test_animation_review_catalog import IMAGE, public_config
    handler = VideoAnimationWikiSkillV4Profile('4')
    assert handler.limits.max_input_bytes == 64 * 1024 * 1024
    assert handler.limits.max_input_total_bytes == 664 * 1024 * 1024
    assert handler.limits.max_input_files == 65536 and handler.max_timeout_seconds == 3600
    assert tools.verified_compilation_input_extension(tools.COMPILATION_LARGE_ENVIRONMENT_NAME) == tools.COMPILATION_LARGE_EXTENSION
    prompt = handler.build_prompt(dict(input_sha256='a' * 64))
    assert 'incremental-patch.v2' in prompt and 'unchanged' in prompt and 'not all supplied or read' in prompt
    manifests, _ = measure_wikiskill_bundle(handler.name, '4')
    merged, hosts, receipt = prepare_wikiskill_catalog(public_config(), profile=handler.name, profile_revision='4',
        worker_image=IMAGE, source_pool_id='existing-pool', resource_manifests=manifests)
    assert receipt['route_enabled'] is receipt['pool_enabled'] is False
    host = hosts[handler.name]
    assert host['execution_catalog']['tool_environments'][0]['name'] == tools.COMPILATION_LARGE_ENVIRONMENT_NAME
    assert host['execution_catalog']['capability_bundles'][0]['name'] == 'animation-wikiskill-incremental-errata-v1'
    from agent_service.deploy.acceptance_probe import candidate_config
    from agent_service.deploy.video_catalog import registry
    from agent_service.deploy.wikiskill_acceptance import _bundle
    _, policy, binding = candidate_config(host)
    measured = _bundle(Path(tools.__file__).parent, registry(merged), binding, policy)
    resources = {row['name']: row['sha256'] for row in host['execution_catalog']['capability_bundles'][0]['resources']}
    assert measured['manifest.json'] == resources['manifest.json']
