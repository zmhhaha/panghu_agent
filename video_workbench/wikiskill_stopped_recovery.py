"""Validate a stopped full compilation's exact final model draft."""

from base64 import b64decode
from binascii import Error as Base64Error
from gzip import GzipFile
import hashlib
from io import BytesIO
import json
from zlib import error as CompressionError

from agent_service.animation_skills_contract import PACKAGE_SCHEMA
from agent_service.animation_wikiskill_compact import COMPACT_RESULT_SCHEMA
from agent_service.animation_wikiskill_contract import COMPILATION_LIMITATION, OUTPUT_MAX_BYTES, require
from agent_service.compilation_large_preflight import validate_compilation_output
from agent_service.contracts import digest
from agent_service.profiles.video import decode_video_json

_INELIGIBLE = 'animation_wikiskill_recovery_ineligible'
_INVALID_PROOF = 'animation_wikiskill_recovery_proof_invalid'
_MAX_ENCODED_BYTES = 700 * 1024
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_DRAFT_FIELDS = {'skill_id', 'version', 'kind', 'files', 'runtime_requirements'}
_OUTER_FIELDS = (_DRAFT_FIELDS - {'runtime_requirements'}) | {'schema', 'engines', 'runtime_dependencies'}


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def require_operation(operation):
    require(operation['state'] == 'failed' and operation['remote_state'] == 'failed'
        and operation['remote_stop_proven'] is True and operation['release_id'] is None
        and operation.get('compiler_revision') == '5' and operation.get('compilation_mode') == 'full'
        and operation.get('requested_publication_mode') == 'full'
        and operation['compilation_snapshot_id'] == operation['snapshot_id']
        and operation['compilation_snapshot_sha256'] == operation['snapshot_sha256']
        and operation['submission_attempted'] is True, _INELIGIBLE, 409)


def _completed_response(raw):
    try:
        candidates = []
        text = raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        for block in text.split('\n\n'):
            data = '\n'.join(line[5:].lstrip(' ') for line in block.split('\n') if line.startswith('data:'))
            if not data or data.strip() == '[DONE]':
                continue
            event = json.loads(data)
            if event.get('type') == 'response.completed':
                candidates.append(event['response'])
        if not candidates and text.lstrip().startswith('{'):
            candidates = [json.loads(text)]
        require(bool(candidates) and all(isinstance(value, dict) and value == candidates[0]
            for value in candidates), _INVALID_PROOF, 409)
        response = candidates[0]
        require(response.get('status') == 'completed' and isinstance(response.get('output'), list),
            _INVALID_PROOF, 409)
        return response
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, UnicodeError):
        require(False, _INVALID_PROOF, 409)


def _authored_draft(operation, remote, stopped, body):
    require(type(body) is dict and set(body) == {'responses'}
        and type(body['responses']) is list and 1 <= len(body['responses']) <= 8
        and all(type(raw) is str for raw in body['responses'])
        and sum(map(len, body['responses'])) <= _MAX_ENCODED_BYTES, _INVALID_PROOF)
    try:
        tail = []
        remaining = _MAX_RESPONSE_BYTES
        for encoded in body['responses']:
            with GzipFile(fileobj=BytesIO(b64decode(encoded, validate=True))) as stream:
                raw = stream.read(remaining + 1)
            require(0 < len(raw) <= remaining, _INVALID_PROOF)
            remaining -= len(raw)
            tail.append(raw)
    except (ValueError, Base64Error, OSError, EOFError, CompressionError):
        require(False, _INVALID_PROOF)
    prior = operation['remote_receipt']
    require(remote['job_id'] == operation['job_id'] == prior['job_id']
        and remote['business_ref'] == prior['business_ref'] == 'animation-wikiskill:' + operation['id']
        and remote['state'] == 'failed' and remote['error_code'] == 'worker_output_invalid'
        and remote.get('artifact_manifest_sha256') is None and remote.get('checkpoint_ref') is None
        and stopped(remote) and all(remote[key] == prior[key] for key in ('attempt', 'pins', 'stop_proof')),
        _INELIGIBLE, 409)
    evidence = remote.get('usage_evidence') or {}
    attempt = remote['attempt']
    requests = evidence.get('requests') or []
    require(evidence.get('job_id') == remote['job_id'] and evidence.get('attempt_id') == attempt['attempt_id']
        and evidence.get('fence') == attempt['fence'] and evidence.get('state') == 'failed'
        and evidence.get('authoritative') is True and evidence.get('stop_proven') is True
        and evidence.get('all_attempts') is True and evidence.get('attempt_count') == 1
        and evidence.get('request_count') == len(requests) >= len(tail)
        and evidence.get('sha256') == digest({key: value for key, value in evidence.items() if key != 'sha256'}),
        _INVALID_PROOF, 409)
    records = requests[-len(tail):]
    calls = []
    for record, raw in zip(records, tail):
        require(record['attempt_id'] == attempt['attempt_id'] and record['fence'] == attempt['fence']
            and record['execution_request_sha256'] == remote['stop_proof']['request_sha256']
            and record['state'] == 'complete' and record['status'] == 200
            and record['response_sha256'] == _sha(raw), _INVALID_PROOF, 409)
        response = _completed_response(raw)
        calls.extend((record, call) for call in response['output'] if call.get('type') == 'function_call')
    writes = [(index, record, call) for index, (record, call) in enumerate(calls) if call.get('name') == 'write']
    require(bool(writes), _INVALID_PROOF, 409)
    index, record, call = writes[-1]
    require(record == records[0] and type(call.get('call_id')) is str and 0 < len(call['call_id']) <= 256,
        _INVALID_PROOF, 409)
    try:
        args = json.loads(call['arguments'])
        checked = [json.loads(later['arguments']) for _, later in calls[index+1:]
                   if later.get('name') == 'check_compilation_output']
        require(type(args) is dict and set(args) == {'path', 'content'} and args['path'] == 'output.json'
            and type(args['content']) is str and {'input_sha256': operation['input_sha256']} in checked,
            _INVALID_PROOF, 409)
        candidate = args['content'].encode()
    except (ValueError, TypeError, KeyError, RecursionError, UnicodeError):
        require(False, _INVALID_PROOF, 409)
    require(0 < len(candidate) <= OUTPUT_MAX_BYTES, _INVALID_PROOF, 409)
    return candidate, dict(model_write_call_id=call['call_id'], raw_draft_sha256=_sha(candidate),
        model_request_sha256=record['body_sha256'], model_response_sha256=record['response_sha256'],
        checked_model_response_sha256s=[row['response_sha256'] for row in records],
        usage_evidence_sha256=evidence['sha256'], stop_proof_sha256=digest(remote['stop_proof']))


def recover_candidate(operation, remote, stopped, body):
    """Reformat only the observed package envelope and fixed scope statement."""
    require_operation(operation)
    raw, receipt = _authored_draft(operation, remote, stopped, body)
    document = operation['input_document']
    require(digest(document) == operation['input_sha256']
        and document['snapshot']['id'] == operation['snapshot_id']
        and document['snapshot']['sha256'] == operation['snapshot_sha256'], _INVALID_PROOF, 409)
    draft = decode_video_json(raw)
    require(type(draft) is dict and draft.get('schema') == COMPACT_RESULT_SCHEMA
        and type(draft.get('packages')) is list and type(draft.get('limitations')) is list, _INELIGIBLE, 409)
    envelope_count = 0
    for position, package in enumerate(draft['packages']):
        require(type(package) is dict, _INELIGIBLE, 409)
        if set(package) == _DRAFT_FIELDS:
            continue
        require(set(package) == _OUTER_FIELDS and package['schema'] == PACKAGE_SCHEMA
            and type(package['engines']) is list and package['runtime_dependencies'] in ([], {}),
            _INELIGIBLE, 409)
        draft['packages'][position] = {key: package[key] for key in ('skill_id', 'version', 'kind', 'files')}
        draft['packages'][position]['runtime_requirements'] = {'engines': package['engines']}
        envelope_count += 1
    added_notice = COMPILATION_LIMITATION not in draft['limitations']
    if added_notice:
        draft['limitations'].append(COMPILATION_LIMITATION)
    require(envelope_count > 0 or added_notice, _INELIGIBLE, 409)
    result = validate_compilation_output(draft, document, {})
    receipt.update(schema='video.wikiskill-stopped-full-recovery.v1', publication_job_id=operation['id'],
        agent_job_id=operation['job_id'], attempt=remote['attempt'], input_sha256=operation['input_sha256'],
        snapshot_id=operation['snapshot_id'], snapshot_sha256=operation['snapshot_sha256'],
        normalized_draft_sha256=digest(draft), normalized_result_sha256=digest(result),
        package_envelopes_reformatted=envelope_count, added_scope_notice=added_notice)
    return result, receipt
