"""Offline completion checks: event claims never substitute for bound disk output."""
import os

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import implementation, video_art_studio as studio
from test_art_studio import staged


def start(call='call-1', path='output.json', content=None):
    return dict(type='tool_execution_start', toolName='write', toolCallId=call,
                args=dict(path=path, content=content if content is not None else
                          canonical_bytes(dict(proportions={}, art={})).decode()))


def end(call='call-1', error=False):
    return dict(type='tool_execution_end', toolName='write', toolCallId=call,
                isError=error, result=dict(content=[dict(type='text', text='Successfully wrote output.json')]))


def policy(tmp_path):
    profile, env, doc = staged(tmp_path, 'artwork', revision=studio.PROFILE_REVISION)
    return profile.create_native_completion(tmp_path, env.task), doc


def test_legacy_profile_does_not_change_completion_contract(tmp_path):
    profile, env, _ = staged(tmp_path, 'artwork', revision='1')
    assert profile.create_native_completion(tmp_path, env.task) is None


def test_real_output_and_matching_successful_write_are_required(tmp_path):
    completion, doc = policy(tmp_path)
    completion.observe(start())
    completion.observe(end())
    assert not completion.output_ready()
    (tmp_path/'output.json').write_bytes(canonical_bytes(dict(proportions={}, art={})))
    assert completion.output_ready()
    assert completion.validate_stopped_output() == dict(schema=studio.RESULT_SCHEMA, mode='artwork',
        input_sha256=digest(doc), result=dict(proportions={}, art={}))


@pytest.mark.parametrize('bad', ['no-start', 'wrong-path', 'other-call', 'failed', 'invalid', 'input-changed'])
def test_unverified_output_cannot_complete(tmp_path, bad):
    completion, _ = policy(tmp_path)
    output = tmp_path/'output.json'
    output.write_bytes(b'{' if bad == 'invalid' else canonical_bytes(dict(proportions={}, art={})))
    if bad == 'input-changed':
        (tmp_path/'inputs'/studio.INPUT_NAME).write_bytes(b'{}')
    if bad != 'no-start':
        completion.observe(start(path='other.json' if bad == 'wrong-path' else 'output.json'))
    completion.observe(end(call='other' if bad == 'other-call' else 'call-1', error=bad == 'failed'))
    assert not completion.output_ready()
    if bad != 'other-call':
        with pytest.raises((ServiceError, OSError, ValueError)):
            completion.validate_stopped_output()


def test_stopped_recovery_requires_actual_write_start(tmp_path):
    completion, _ = policy(tmp_path)
    (tmp_path/'output.json').write_bytes(canonical_bytes(dict(proportions={}, art={})))
    assert not completion.output_ready()
    with pytest.raises((ServiceError, OSError, ValueError)):
        completion.validate_stopped_output()
    completion.observe(start())
    assert not completion.output_ready()
    assert completion.validate_stopped_output()['result'] == dict(proportions={}, art={})


def test_new_write_cannot_recover_an_older_valid_output(tmp_path):
    completion, _ = policy(tmp_path)
    (tmp_path/'output.json').write_bytes(canonical_bytes(dict(proportions={}, art={})))
    completion.observe(start())
    completion.observe(end())
    assert completion.output_ready()
    completion.observe(start('call-2', content=canonical_bytes(dict(proportions={}, art={'hair':'new'})).decode()))
    assert not completion.output_ready()
    with pytest.raises((ServiceError, OSError, ValueError)):
        completion.validate_stopped_output()


def test_invalid_new_write_cannot_borrow_old_receipt(tmp_path):
    completion, _ = policy(tmp_path)
    (tmp_path/'output.json').write_bytes(canonical_bytes(dict(proportions={}, art={})))
    completion.observe(start())
    completion.observe(end())
    assert completion.output_ready()
    next_write = start('call-2')
    del next_write['args']['content']
    completion.observe(next_write)
    completion.observe(end('call-2'))
    assert not completion.output_ready()
    with pytest.raises((ServiceError, OSError, ValueError)):
        completion.validate_stopped_output()


def test_output_replaced_after_early_stop_hint_cannot_be_collected(tmp_path):
    completion, _ = policy(tmp_path)
    output = tmp_path/'output.json'
    output.write_bytes(canonical_bytes(dict(proportions={}, art={})))
    completion.observe(start())
    completion.observe(end())
    assert completion.output_ready()
    output.write_bytes(canonical_bytes(dict(proportions={}, art={'hair':'replacement'})))
    with pytest.raises((ServiceError, OSError, ValueError)):
        completion.validate_stopped_output()


@pytest.mark.parametrize('kind', ['hard', 'symbolic'])
def test_linked_output_is_not_recovered(tmp_path, kind):
    completion, _ = policy(tmp_path)
    outside = tmp_path/'other.json'
    outside.write_bytes(canonical_bytes(dict(proportions={}, art={})))
    try:
        if kind == 'hard':
            os.link(outside, tmp_path/'output.json')
        else:
            (tmp_path/'output.json').symlink_to(outside)
    except OSError:
        pytest.skip('link creation unavailable on this host')
    completion.observe(start())
    completion.observe(end())
    assert not completion.output_ready()
    with pytest.raises((ServiceError, OSError, ValueError)):
        completion.validate_stopped_output()
