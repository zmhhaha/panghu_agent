from base64 import b64encode
from copy import deepcopy
from gzip import compress
import hashlib
import json

import pytest

from agent_service import animation_wikiskill_contract as C
from agent_service.animation_wikiskill_compact import COMPACT_RESULT_SCHEMA
from agent_service.contracts import ServiceError, canonical_bytes, digest
from test_animation_wikiskill import result_for, finish
from test_wikiskill_full_publication import full_request
from test_wikiskill_incremental_publication import setup, start


def stop_fixture(work):
    store, gateway, coordinator, _ = work
    pending = start(work, full_request())
    for _ in range(3):
        current = coordinator.advance('publisher', pending['id'])
    assert current['state'] == 'running'
    native = gateway.jobs[current['operation_id']]
    attempt = dict(attempt_id='stopped-attempt', fence=2)
    proof = dict(request_sha256='a' * 64, result_sha256='b' * 64)
    native.update(state='failed', error_code='worker_output_invalid', stop_proven=True,
                  business_ref='animation-wikiskill:' + pending['id'], attempt=attempt,
                  stop_proof=proof, pins={'profile_revision': '5'})
    failed = coordinator.advance('publisher', pending['id'])
    assert failed['state'] == 'failed'
    return failed, native


def retained_draft(work, failed):
    store, _, _, _ = work
    document = store.operation('publisher', failed['id'])['input_document']
    output = result_for(document)
    output['schema'] = COMPACT_RESULT_SCHEMA
    package = output['packages'][0]
    output['packages'] = [{key: package[key] for key in ('schema', 'skill_id', 'version', 'kind', 'files')}
                          | {'engines': package['runtime_requirements']['engines'], 'runtime_dependencies': []}]
    row = output['index'][0]
    del row['source_record_ids']
    row['source_record_ranges'] = [[0, len(document['records'])]]
    output['limitations'] = ['Partial source reading.']
    return output


def record_responses(failed, native, draft):
    def response(name=None, arguments=None):
        output = [] if name is None else [dict(type='function_call', name=name, call_id='call-' + name,
                                               arguments=json.dumps(arguments))]
        document = dict(type='response.completed', response=dict(status='completed', output=output))
        return b'data: ' + canonical_bytes(document) + b'\n\n'

    raw = canonical_bytes(draft)
    responses = [response('write', dict(path='output.json', content=raw.decode())),
                 response('check_compilation_output', dict(input_sha256=failed['input_sha256'])),
                 response()]
    attempt = native['attempt']
    rows = [dict(attempt, body_sha256=f'{index:064x}',
                 execution_request_sha256=native['stop_proof']['request_sha256'],
                 state='complete', status=200, response_sha256=hashlib.sha256(response).hexdigest())
            for index, response in enumerate(responses)]
    evidence = dict(attempt, job_id=native['job_id'], state='failed', authoritative=True,
                    stop_proven=True, all_attempts=True, attempt_count=1,
                    request_count=len(rows), requests=rows)
    evidence['sha256'] = digest(evidence)
    native['usage_evidence'] = evidence
    return dict(responses=[b64encode(compress(response)).decode('ascii') for response in responses]), raw


def test_recovery_reuses_original_failed_job_and_full_archive(tmp_path):
    work, _ = setup(tmp_path)
    store, gateway, coordinator, captures = work
    assert finish(work, start(work))['state'] == 'published'
    prior = store.active('publisher')
    failed, native = stop_fixture(work)
    before = deepcopy(store.operation('publisher', failed['id']))
    draft = retained_draft(work, failed)
    request, raw = record_responses(failed, native, draft)
    counters = len(captures), len(gateway.uploads), len(gateway.submissions)

    receipt = coordinator.recover_stopped_full('publisher', failed['id'], request)
    release = store.active('publisher')
    assert receipt['release_id'] == release['id'] and release['sequence'] == prior['sequence'] + 1
    assert release['input_sha256'] == failed['input_sha256'] and release['job_id'] == failed['id']
    assert receipt['raw_draft_sha256'] == hashlib.sha256(raw).hexdigest()
    assert receipt['package_envelopes_reformatted'] == 1 and receipt['added_scope_notice']
    files = release['packages'][0]['files']
    assert files['SKILL.md'].startswith(draft['packages'][0]['files']['SKILL.md'])
    assert set(files) == set(draft['packages'][0]['files']) | {
        'references/animation-objectives.json', 'references/animation-group-guide.md'}
    assert release['limitations'] == [*draft['limitations'], C.COMPILATION_LIMITATION]
    assert store.get_release('publisher', prior['id']) == prior
    after = store.operation('publisher', failed['id'])
    assert after.pop('stopped_full_recovery') == receipt
    assert after == before
    assert coordinator.recover_stopped_full('publisher', failed['id'], request) == receipt
    assert (len(captures), len(gateway.uploads), len(gateway.submissions)) == counters


@pytest.mark.parametrize('rejection,match', [
    ('foreign_response', 'proof_invalid'), ('missing_end', 'proof_invalid'),
    ('wrong_owner', 'job_not_found'), ('unsupported_package', 'recovery_ineligible'),
    ('missing_record', 'snapshot_coverage_incomplete'), ('base_moved', 'base_changed'),
])
def test_recovery_patently_invalid_evidence_or_history_cannot_activate(tmp_path, rejection, match):
    work, _ = setup(tmp_path)
    store, _, coordinator, _ = work
    failed, native = stop_fixture(work)
    draft = retained_draft(work, failed)
    if rejection == 'unsupported_package':
        draft['packages'][0]['runtime_dependencies'] = ['not-authored-as-self-contained']
    if rejection == 'missing_record':
        draft['index'][0]['source_record_ranges'] = [[0, 1]]
    request, _ = record_responses(failed, native, draft)
    owner = 'other' if rejection == 'wrong_owner' else 'publisher'
    if rejection == 'foreign_response':
        request['responses'][0] = b64encode(b'other').decode('ascii')
    if rejection == 'missing_end':
        request['responses'].pop()
    if rejection == 'base_moved':
        assert finish(work, start(work))['state'] == 'published'
    active = store.active('publisher')
    with pytest.raises(ServiceError, match=match):
        coordinator.recover_stopped_full(owner, failed['id'], request)
    assert store.active('publisher') == active
    assert 'stopped_full_recovery' not in store.get('publisher', failed['id'])
