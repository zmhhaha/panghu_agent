import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from agent_service import animation_method_output_tools as tools
from agent_service.contracts import canonical_bytes
from agent_service.domain_runtime import DomainExecutionProfile
from agent_service.input_tools import READ_INPUTS_ENVIRONMENT_NAME, read_inputs_environment_revision
from agent_service.profiles.video_animation_skill_method import (BUNDLE_REVISION, INPUT_NAME,
    check_author_draft, checked_author_prompt_appendix)
from agent_service.registry import ToolEnvironment
from test_animation_skill_method_profile import context, output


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


@pytest.fixture
def staged_author_draft(tmp_path):
    value = context(tmp_path, 'plan')
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    (inputs / INPUT_NAME).write_bytes(canonical_bytes(value))
    return output(value), tmp_path / 'output.json'


@pytest.mark.parametrize('files_as_list', [False, True], ids=['mixed-package', 'missing-runtime-and-files-list'])
def test_author_draft_reports_missing_and_unexpected_package_fields_with_method_errors(staged_author_draft,
        files_as_list):
    result, path = staged_author_draft
    method = result['methods'][0]
    package = method['skill_package']
    draft = {key: package[key] for key in ('skill_id', 'version', 'kind', 'files', 'runtime_requirements')}
    method['skill_package'] = {**draft, 'schema': package['schema']}
    del method['skill_package']['kind']
    guidance = method.pop('guidance')
    expected = {('methods[0].guidance', 'missing'), ('methods[0].skill_package.kind', 'missing'),
                ('methods[0].skill_package.schema', 'unexpected')}
    if files_as_list:
        del method['skill_package']['runtime_requirements']
        method['skill_package']['files'] = ['SKILL.md']
        expected.update({('methods[0].skill_package.files', 'expected_object'),
                         ('methods[0].skill_package.runtime_requirements', 'missing')})
    raw = canonical_bytes(result)
    path.write_bytes(raw)
    report = check_author_draft(path.parent)
    assert report['valid'] is False
    assert {(entry['path'], entry['code']) for entry in report['errors']} == expected
    assert path.read_bytes() == raw

    method.update(guidance=guidance, skill_package=draft)
    path.write_bytes(canonical_bytes(result))
    assert check_author_draft(path.parent) == {'valid': True, 'errors': []}


def test_author_draft_also_accepts_the_complete_canonical_package(staged_author_draft):
    result, path = staged_author_draft
    raw = canonical_bytes(result)
    path.write_bytes(raw)
    assert check_author_draft(path.parent) == {'valid': True, 'errors': []}
    assert path.read_bytes() == raw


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
