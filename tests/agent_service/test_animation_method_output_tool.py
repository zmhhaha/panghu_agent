import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from agent_service import animation_method_output_tools as tools
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.input_tools import READ_INPUTS_ENVIRONMENT_NAME, read_inputs_environment_revision
from agent_service.profiles.video_animation_skill_method import BUNDLE_REVISION, checked_author_prompt_appendix
from agent_service.registry import ToolEnvironment


def environment(**changed):
    data = dict(name=tools.CHECKED_AUTHOR_ENVIRONMENT_NAME, tools=['read_inputs', 'write'],
        capabilities=[tools.AUTHOR_OUTPUT_SCHEMA], image_digest='sha256:' + 'a' * 64,
        runtime_revision='fixture-v1')
    data.update(changed)
    if 'revision' not in data:
        data['revision'] = tools.checked_author_environment_revision(data)
    return ToolEnvironment.model_validate(data)


def test_handoff_checker_has_pinned_identity_and_exact_author_tools(monkeypatch):
    original = environment()
    assert original.tools == ('read_inputs', 'write')
    assert original.revision != environment(image_digest='sha256:' + 'b' * 64).revision
    assert original.revision != environment(runtime_revision='fixture-v2').revision
    assert tools.verified_author_output_check_extension().name == 'animation_method_output_write_extension.mjs'
    monkeypatch.setattr(tools, '_read', lambda *_: b'changed extension')
    with pytest.raises(ValueError, match='animation_method_output_checker_integrity'):
        tools.verified_author_output_check_extension()


@pytest.mark.parametrize('changed', [dict(tools=['read_inputs', 'write', 'bash']),
    dict(capabilities=['video-animation-method-review-output.v2']), dict(revision='unverified')])
def test_handoff_checker_cannot_widen_tools_or_accept_unpinned_identity(changed):
    with pytest.raises(ValueError, match='fixed author tool environment'):
        environment(**changed)


def test_checked_author_prompt_preserves_historical_author_instructions():
    def prompt(environment_name):
        policy = SimpleNamespace(name=tools.CHECKED_AUTHOR_PROFILE, revision='1',
            runtime_revision='fixture-v1', max_timeout_seconds=1200,
            execution_binding=SimpleNamespace(tool_environment_name=environment_name))
        runtime = DomainExecutionProfile(policy, BUNDLE_REVISION)
        return runtime.build_prompt(dict(schema_version='1', task_id='fixture-attempt',
            runtime_revision='fixture-v1', skill_bundle_revision=BUNDLE_REVISION,
            timeout_seconds=60, execution_deadline_at='2026-12-04T00:00:00Z', task={'input_sha256': 'a' * 64}))

    historical = prompt(READ_INPUTS_ENVIRONMENT_NAME)
    assert prompt(tools.CHECKED_AUTHOR_ENVIRONMENT_NAME) == historical + checked_author_prompt_appendix()
    prior = environment().model_dump(mode='json')
    prior['name'] = READ_INPUTS_ENVIRONMENT_NAME
    prior['revision'] = read_inputs_environment_revision(prior)
    assert ToolEnvironment.model_validate(prior).tools == ('read_inputs', 'write')


@pytest.mark.skipif(not shutil.which('node'), reason='Node is required for Pi hook integration')
def test_write_hook_reports_errors_then_accepts_correction_on_same_workspace(tmp_path):
    script = r'''
import { strict as assert } from 'node:assert';
import childProcess from 'node:child_process';
import { syncBuiltinESMExports } from 'node:module';
import path from 'node:path';
const workspace = process.argv[2];
const calls = [];
const missing = { valid: false, errors: [{ path: 'methods[0].guidance', code: 'missing' }] };
const checked = { valid: true, errors: [] };
childProcess.execFile = function (executable, args, options, callback) {
  calls.push({ executable, args, options });
  callback(null, { stdout: JSON.stringify(calls.length === 1 ? missing : checked) });
};
syncBuiltinESMExports();
const { default: extension } = await import(process.argv[1]);
const events = new Map();
extension({ on: (event, fn) => events.set(event, fn) });
const hook = events.get('tool_result');
const invoke = (toolName, name, isError = false) => hook({ toolName, input: { path: name }, isError }, { cwd: workspace });
assert.equal(await invoke('read', 'output.json'), undefined);
assert.equal(await invoke('write', 'other.json'), undefined);
assert.equal(await invoke('write', '../output.json'), undefined);
assert.equal(await invoke('write', 'output.json', true), undefined);
assert.equal(calls.length, 0);
const first = await invoke('write', 'output.json');
assert.equal(first.isError, true);
assert.deepEqual(first.details.animation_method_output_check, missing);
assert.deepEqual(JSON.parse(first.content[0].text), missing);
const second = await invoke('write', path.join(workspace, 'output.json'));
assert.equal(second.isError, false);
assert.deepEqual(second.details.animation_method_output_check, checked);
assert.equal(calls.length, 2);
assert.deepEqual(calls[0], calls[1]);
assert.equal(calls[0].args.at(-1), workspace);
assert.match(calls[0].args.at(-2), /check_author_draft/);
assert.deepEqual(calls[0].args.slice(0, 3), ['-P', '-B', '-c']);
'''
    result = subprocess.run(['node', '--input-type=module', '-e', script,
        tools.verified_author_output_check_extension().as_uri(), str(tmp_path)],
        capture_output=True, timeout=15, check=True)
    assert not result.stdout and not result.stderr
