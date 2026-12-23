"""Native receipts stay private and must match the last stopped file exactly."""
import os

import pytest

from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles import video_art_studio as studio
from test_art_studio import staged


OUTPUT = canonical_bytes(dict(proportions={}, art={'caption': '骑车'})).decode()


def start(call='first', content=OUTPUT, path='output.json'):
    return dict(type='tool_execution_start', toolName='write', toolCallId=call,
                args=dict(path=path, content=content))


def end(call='first', failed=False):
    return dict(type='tool_execution_end', toolName='write', toolCallId=call, isError=failed)


@pytest.fixture
def receipt(tmp_path):
    profile, envelope, _ = staged(tmp_path, 'artwork', revision=studio.PROFILE_REVISION)
    return profile.create_native_completion(tmp_path, envelope.task)


def test_deadline_can_recover_complete_bytes_before_final_write_event(tmp_path, receipt):
    text = OUTPUT + '\r\n'
    receipt.observe(start(content=text))
    (tmp_path/'output.json').write_bytes(text.encode())
    with pytest.raises(ServiceError):
        receipt.validate_stopped_output()
    assert receipt.verified_write is None
    result = receipt.validate_stopped_output(allow_pending=True)
    assert result['mode'] == 'artwork' and result['result']['art']['caption'] == '骑车'
    assert result['input_sha256'] == receipt.task['input_sha256']
    assert receipt.verified_write is not None


@pytest.mark.parametrize('events', [
    [], [end()], [start(path='elsewhere.json'), end()],
    [start(), end('other')], [start(), end(failed=True)],
    [start(), end(), start('second', content=OUTPUT + ' '), end('second')],
    [start(), end(), start('second', content=None)],
    [start(), end(), start('second'), end('second', failed=True)],
    [start(), end(), start('second', content=OUTPUT + ' ')],
])
def test_no_fallback_to_previous_receipt(tmp_path, receipt, events):
    (tmp_path/'output.json').write_bytes(OUTPUT.encode())
    for event in events:
        receipt.observe(event)
    with pytest.raises(ServiceError):
        receipt.validate_stopped_output(allow_pending=True)
    assert receipt.verified_write is None


@pytest.mark.parametrize('change', ['hardlink', 'symlink', 'input', 'bytes'])
def test_recovery_revalidates_files_and_input(tmp_path, receipt, change):
    receipt.observe(start())
    receipt.observe(end())
    output = tmp_path/'output.json'
    if change in ('hardlink', 'symlink'):
        other = tmp_path/'other.json'
        other.write_bytes(OUTPUT.encode())
        if change == 'hardlink':
            os.link(other, output)
        else:
            try:
                output.symlink_to(other)
            except OSError:
                pytest.skip('symlink creation unavailable on this host')
    else:
        output.write_bytes(OUTPUT.encode() + (b'\n' if change == 'bytes' else b''))
        if change == 'input':
            (tmp_path/'inputs'/studio.INPUT_NAME).write_bytes(b'{}')
    with pytest.raises((ServiceError, OSError, ValueError)):
        receipt.validate_stopped_output(allow_pending=True)
    assert receipt.verified_write is None


def test_new_revision_keeps_the_same_prompt_and_model_capabilities(tmp_path):
    old, envelope, doc = staged(tmp_path, 'artwork', revision='1')
    current = studio.VideoArtStudioProfile(studio.PROFILE_REVISION)
    assert old.create_native_completion(tmp_path, envelope.task) is None
    assert not hasattr(old, 'collect_output_with_host_evidence')
    assert old.build_prompt(envelope.task) == current.build_prompt(dict(input_sha256=digest(doc)))
    assert old.required_tools == current.required_tools
    assert old.required_model_capabilities == current.required_model_capabilities
