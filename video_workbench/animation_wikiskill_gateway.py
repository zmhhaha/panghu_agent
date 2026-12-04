"""One generic Agent/Pi compilation with immutable record files and no render."""
from __future__ import annotations

import hashlib
import math
import time
from copy import deepcopy

from agent_service.animation_wikiskill_contract import (
    INPUT_NAME, RESULT_NAME, INPUT_MAX_BYTES, OUTPUT_MAX_BYTES,
    validate_input, validate_input_files, validate_result, require,
    compilation_manifest_limit,
)
from .agent import _uuid, _sha, _finite_number
from agent_service.execution_budget import compilation_data_revision, compilation_native_max_seconds
from .animation_review_gateway import _AnimationGateway


def stopped_job(job, *, profile, revision='1'):
    """Verify the same attempt-bound writer-stop fields for unsuccessful jobs."""
    attempt, proof, pins = job.get('attempt'), job.get('stop_proof'), job.get('pins')
    return (type(attempt) is dict and _uuid(attempt.get('attempt_id'))
        and type(attempt.get('fence')) is int and attempt['fence'] >= 1
        and type(pins) is dict and pins.get('profile') == profile and pins.get('profile_revision') == revision
        and job.get('stop_proven') is True and type(proof) is dict and proof.get('stop_proven') is True
        and proof.get('attempt_id') == attempt['attempt_id'] and proof.get('fence') == attempt['fence']
        and type(proof.get('fence')) is int and _sha(proof.get('request_sha256'))
        and _sha(proof.get('result_sha256')) and type(proof.get('resource_ids')) is list
        and 1 <= len(proof['resource_ids']) <= 64
        and all(type(item) is str and 1 <= len(item) <= 200
                and all(ord(c) >= 32 and ord(c) != 127 for c in item) for item in proof['resource_ids'])
        and len(set(proof['resource_ids'])) == len(proof['resource_ids'])
        and _finite_number(proof.get('observed_at')) and proof['observed_at'] > 0)


def uncreated_compiler_job(job, *, job_id, operation_id, revision):
    """Recognize Agent's fenced Kubernetes prelaunch failure receipt."""
    attempt, pins = job.get('attempt'), job.get('pins')
    return (job.get('job_id') == job_id and _uuid(job_id)
        and job.get('business_ref') == 'animation-wikiskill:' + operation_id
        and job.get('state') == 'failed' and job.get('error_code') == 'worker_not_created'
        and job.get('not_started') is True and job.get('stop_proven') is False
        and job.get('stop_proof') == {'stop_proven': False, 'not_started': True}
        and job.get('publication_authorized') is False and job.get('artifact_manifest_sha256') is None
        and job.get('usage') is None and type(attempt) is dict and _uuid(attempt.get('attempt_id'))
        and type(attempt.get('fence')) is int and attempt['fence'] >= 1
        and type(pins) is dict and pins.get('profile') == AnimationWikiSkillGateway.profile
        and pins.get('profile_revision') == revision)


def stopped_runtime_failure(job, *, job_id, operation_id, revision):
    return (job.get('job_id') == job_id and _uuid(job_id)
        and job.get('business_ref') == 'animation-wikiskill:' + operation_id
        and job.get('state') == 'failed' and job.get('error_code') == 'runtime_not_ready'
        and job.get('publication_authorized') is False and job.get('not_started') is False
        and job.get('usage') is None and job.get('usage_evidence') is None
        and job.get('artifact_manifest_sha256') is None
        and stopped_job(job, profile=AnimationWikiSkillGateway.profile, revision=revision))


class AnimationWikiSkillGateway(_AnimationGateway):
    profile = 'video.animation-wikiskill-compile.v4'
    input_name, result_name = INPUT_NAME, RESULT_NAME
    input_role = 'animation_wikiskill_input'
    business_prefix, idempotency_prefix = 'animation-wikiskill:', 'wikiskill-'
    input_limit, output_limit = INPUT_MAX_BYTES, OUTPUT_MAX_BYTES

    def __init__(self, client, profile_revision='1'):
        require(type(profile_revision) is str and profile_revision in {'1', '2', '3', '4', '5'},
                'animation_wikiskill_compiler_revision_invalid')
        super().__init__(client, profile_revision=profile_revision)
        self.input_limit = compilation_manifest_limit(compilation_data_revision(profile_revision))

    def for_revision(self, revision):
        """Each durable operation retains its own admitted compiler contract."""
        return type(self)(self.client, profile_revision=revision)

    def validate_input(self, document):
        return validate_input(document, compilation_revision=compilation_data_revision(self.profile_revision))

    def validate_result(self, result, input_sha256, document):
        if self.profile_revision in {'4', '5'}:
            from agent_service.animation_wikiskill_incremental import PATCH_SCHEMA
            from agent_service.contracts import canonical_bytes, digest
            require(digest(self.validate_input(document)) == input_sha256,
                    'animation_wikiskill_result_binding_mismatch')
            if type(result) is dict and result.get('schema') == PATCH_SCHEMA:
                # The worker has checked this patch against its frozen base
                # context. The publisher additionally merges against the real
                # archived originals before any active pointer can change.
                require(_sha(result.get('plan_sha256')) and _sha(result.get('base_release_sha256'))
                    and _sha(result.get('current_snapshot_sha256'))
                    and any(row['record_id'].startswith('wikiskill-incremental:' + result['plan_sha256'] + ':')
                        for row in document['records']) and len(canonical_bytes(result)) <= self.output_limit,
                    'animation_wikiskill_result_binding_mismatch')
                return deepcopy(result)
        return validate_result(result, input_sha256, document,
                               compilation_revision=compilation_data_revision(self.profile_revision))

    def _files(self, document, files=None):
        self._document_bytes(document)
        validate_input_files(document, files, compilation_revision=compilation_data_revision(self.profile_revision))
        return files

    def upload(self, document, files=None):
        refs = []
        for name, raw in self._files(document, files).items():
            checksum = hashlib.sha256(raw).hexdigest()
            uploaded = self._remote(self.client.upload_input, name, raw)
            require(type(uploaded) is dict and _uuid(uploaded.get('input_id'))
                and uploaded.get('name') == name and uploaded.get('sha256') == checksum
                and type(uploaded.get('size')) is int and uploaded['size'] == len(raw),
                'animation_wikiskill_upload_receipt_invalid', 502)
            refs.append(dict(input_id=uploaded['input_id'], sha256=checksum, path=name,
                role=self.input_role if name == self.input_name else 'animation_wikiskill_record'))
        require(len({row['input_id'] for row in refs}) == len(refs),
                'animation_wikiskill_input_ref_duplicate', 502)
        return refs

    def prepare_submission(self, operation_id, document, deadline_at, input_refs=None, *,
                           collection_reserve_seconds=0, native_max_seconds=None):
        key = self._operation_key(operation_id)
        raw = self._document_bytes(document)
        expected = {self.input_name: hashlib.sha256(raw).hexdigest(),
            **{row['file_name']: row['file_sha256'] for row in document['records']}}
        require(type(input_refs) is list and len(input_refs) == len(expected),
                'animation_wikiskill_input_refs_invalid')
        names, ids = set(), set()
        for ref in input_refs:
            require(type(ref) is dict and set(ref) == {'input_id', 'sha256', 'path', 'role'}
                and _uuid(ref.get('input_id')) and type(ref.get('path')) is str
                and ref['path'] in expected and ref['sha256'] == expected[ref['path']]
                and ref['role'] == (self.input_role if ref['path'] == self.input_name else 'animation_wikiskill_record')
                and ref['path'] not in names and ref['input_id'] not in ids,
                'animation_wikiskill_input_refs_invalid')
            names.add(ref['path'])
            ids.add(ref['input_id'])
        allowed_reserves = {450} if self.profile_revision in {'3', '4', '5'} else {0, 250}
        require(type(collection_reserve_seconds) is int and collection_reserve_seconds in allowed_reserves,
            'animation_wikiskill_publication_timing_invalid', 409)
        # Only the publisher's new timing marker supplies this reserve. The
        # public schemas and old compiler clocks remain fixed. The new compiler
        # revision has its own admitted 3600s route and outer collection margin.
        execution_deadline = deadline_at - collection_reserve_seconds
        route = self.preflight(execution_deadline)
        maximum = compilation_native_max_seconds(self.profile_revision)
        require(native_max_seconds is None or native_max_seconds == maximum,
            'animation_wikiskill_publication_timing_invalid', 409)
        remaining = execution_deadline - time.time()
        if self.profile_revision == '5':
            require(native_max_seconds == 7200 and route['max_timeout_seconds'] >= maximum
                and remaining >= maximum, 'animation_wikiskill_full_execution_window_unavailable', 409)
        require(remaining > 0, 'animation_wikiskill_deadline_expired', 409)
        request = dict(api_version='1', profile=self.profile, profile_revision=self.profile_revision,
            business_ref=self.business_prefix + operation_id, task=dict(input_sha256=hashlib.sha256(raw).hexdigest()),
            inputs=[dict(row) for row in input_refs], execution_deadline_at=execution_deadline,
            timeout_seconds=min(compilation_native_max_seconds(self.profile_revision),
                route['max_timeout_seconds'], math.ceil(remaining)))
        def admit():
            response = self._remote(self.client.submit, request, idempotency_key=key)
            return self._checked_job(response, operation_id=operation_id)
        return admit

    def stopped(self, job):
        return stopped_job(job, profile=self.profile, revision=self.profile_revision)
