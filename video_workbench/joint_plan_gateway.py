"""One bounded project joint_plan request over the existing AgentClient.

The business store persists admission state; this adapter performs no retries,
adoption, rendering or text-to-speech. Static video wire contracts stay intact.
"""
from __future__ import annotations

import hashlib
import math
import time

from agent_service.contracts import ExecutionBindingPins, JobModelLimits, ServiceError, canonical_bytes, digest
from agent_service.execution_budget import FORMAL_VIDEO_MAX_OUTPUT_TOKENS
from agent_service.profiles.video_joint_plan import (INPUT_MAX_BYTES, OUTPUT_MAX_BYTES,
    planner_task)
from agent_service.profiles.video_joint_plan_mixed import (JOINT_PLAN_TIMEOUT_SECONDS,
    VideoJointPlanMixedProfile)
from agent_service.profiles.video_joint_plan_staged import (
    CREATIVE_INPUT_MAX_BYTES, CREATIVE_INPUT_NAME, CREATIVE_PARTIAL_NAME, CREATIVE_PROFILE, CREATIVE_RESULT_MAX_BYTES,
    CREATIVE_RESULT_NAME, PROFILE_REVISION as STAGED_PROFILE_REVISION, TECHNICAL_INPUT_MAX_BYTES,
    TECHNICAL_INPUT_NAME, TECHNICAL_PROFILE, VideoJointPlanTechnicalProfile, creative_task, technical_task,
)
from agent_service.profiles.video_joint_plan_staged_contract import (
    validate_creative_input, validate_creative_partial_result, validate_creative_result,
    validate_technical_input, validate_technical_result,
)
from .mixed_rendering import validate_joint_plan_input, validate_joint_plan_result
from .agent import VideoAgentGateway, _decode, _finite_number, _operation, _sha, _uuid
from .skill_production_gateway import SkillProductionAgentGateway, model_limit_fields
from agent_service.profiles.video_joint_plan_skills import VideoJointPlanSkillsProfile


PROFILE = 'video.joint-plan.v3'
INPUT_NAME, INPUT_ROLE, RESULT_NAME = 'joint-plan-input.json', 'joint_plan_input', 'joint-plan-result.json'
WRITING_STEP_TIMEOUT_SECONDS = 1200


def _require(condition, code='joint_plan_agent_protocol_invalid', status=502):
    if not condition:
        raise ServiceError(code, status)


def _key(operation_id):
    value = _operation(operation_id)
    _require(len(value) <= 116, 'invalid_joint_plan_operation', 422)
    return 'joint_plan-' + value


def _document_bytes(document):
    validate_joint_plan_input(document)
    raw = canonical_bytes(document)
    _require(len(raw) <= INPUT_MAX_BYTES, 'joint_plan_input_too_large', 413)
    return raw


def _job(document, *, job_id=None, operation_id=None):
    _require(type(document) is dict and _uuid(document.get('job_id'))
             and type(document.get('state')) is str and document['state'] in {
                 'queued', 'starting', 'running', 'cancelling', 'completed', 'failed', 'needs_input',
                 'cancelled', 'timed_out', 'quarantined'}
             and (job_id is None or document['job_id'] == job_id)
             and (operation_id is None or document.get('business_ref') == 'video-joint-plan:' + operation_id)
             and document.get('publication_authorized') is False)
    return document


class JointPlanAgentGateway(VideoAgentGateway):
    profile = PROFILE
    input_name, input_role, result_name = INPUT_NAME, INPUT_ROLE, RESULT_NAME
    input_limit, output_limit = INPUT_MAX_BYTES, OUTPUT_MAX_BYTES
    business_prefix, key_prefix = 'video-joint-plan:', 'joint_plan-'
    input_validator = staticmethod(validate_joint_plan_input)
    result_validator = staticmethod(validate_joint_plan_result)
    model_limits = None

    def __init__(self, client, profile_revision='1', *, skill_adapter=None):
        super().__init__(client, profile_revision=profile_revision)
        self.skill_adapter = skill_adapter

    def _skills(self, document=None):
        if document and document.get('schema_version') == 'video-joint-plan-input.v2':
            return JointPlanMixedAgentGateway(self.client, self.skill_adapter, self.profile_revision)
        return JointPlanSkillAgentGateway(self.client, self.skill_adapter)

    def _task(self, document, checksum):
        if document.get('schema_version') == 'video-joint-plan-input.v2':
            from agent_service.profiles.video_joint_plan_mixed import planner_task as task
            return task(document, checksum)
        if document.get('schema_version') == 'video-joint-plan-input.v1':
            return planner_task(document, checksum)
        return dict(input_sha256=checksum)

    def _key(self, operation_id):
        value = _operation(operation_id)
        _require(len(self.key_prefix + value) <= 128, 'invalid_joint_plan_operation', 422)
        return self.key_prefix + value

    def _document_bytes(self, document):
        self.input_validator(document)
        _require(document.get('schema_version') != 'video-joint-plan-input.v2'
            or document.get('skill_catalog') is not None, 'joint_plan_skill_catalog_required', 503)
        raw = canonical_bytes(document)
        _require(len(raw) <= self.input_limit, 'joint_plan_input_too_large', 413)
        return raw

    def _job(self, document, *, job_id=None, operation_id=None):
        document = _job(document, job_id=job_id)
        _require(operation_id is None or document.get('business_ref') == self.business_prefix + operation_id)
        return document

    def upload(self, document):
        if document.get('skill_catalog') is not None:
            return self._skills(document).upload(document)
        raw = self._document_bytes(document)
        checksum = hashlib.sha256(raw).hexdigest()
        uploaded = self._remote(self.client.upload_input, self.input_name, raw)
        _require(type(uploaded) is dict and _uuid(uploaded.get('input_id'))
                 and uploaded.get('name') == self.input_name and uploaded.get('sha256') == checksum
                 and type(uploaded.get('size')) is int and uploaded['size'] == len(raw))
        return dict(input_id=uploaded['input_id'], sha256=checksum, path=self.input_name, role=self.input_role)

    def submit(self, operation_id, document, deadline_at, input_ref=None):
        if document.get('skill_catalog') is not None:
            return self._skills(document).submit(operation_id, document, deadline_at, input_ref)
        if document.get('schema_version') == 'video-joint-plan-input.v1' and self.profile == PROFILE:
            return HistoricalJointPlanAgentGateway(self.client).submit(operation_id, document, deadline_at, input_ref)
        return self.prepare_submission(operation_id, document, deadline_at, input_ref)()

    def prepare_submission(self, operation_id, document, deadline_at, input_ref=None, *, expected_binding=None):
        key = self._key(operation_id)
        checksum = hashlib.sha256(self._document_bytes(document)).hexdigest()
        _require(type(input_ref) is dict and set(input_ref) == {'input_id', 'sha256', 'path', 'role'}
                 and _uuid(input_ref.get('input_id')) and input_ref.get('sha256') == checksum
                 and input_ref.get('path') == self.input_name and input_ref.get('role') == self.input_role,
                 'invalid_joint_plan_input_ref', 422)
        _require(_finite_number(deadline_at) and deadline_at > time.time(), 'joint_plan_deadline_expired', 409)
        try:
            capabilities = self.capabilities()
        except ServiceError:
            raise ServiceError('joint_plan_preflight_unavailable', 503) from None
        profiles = capabilities.get('profiles') if type(capabilities) is dict else None
        matches = ([item for item in profiles if type(item) is dict and item.get('profile') == self.profile
                    and item.get('profile_revision') == self.profile_revision]
                   if type(profiles) is list else [])
        _require(len(matches) == 1, 'joint_plan_profile_unavailable', 503)
        route = matches[0]
        _require(route.get('configured') is True and route.get('ready') is True
                 and route.get('supports_inputs') is True and type(route.get('max_timeout_seconds')) is int
                 and 1 <= route['max_timeout_seconds'] <= 3600, 'joint_plan_profile_unavailable', 503)
        if expected_binding is not None:
            self.verify_preflight_binding(route, expected_binding)
        remaining = deadline_at - time.time()
        _require(remaining > 0, 'joint_plan_deadline_expired', 409)
        request = dict(api_version='1', profile=self.profile, profile_revision=self.profile_revision,
            business_ref=self.business_prefix + operation_id, task=self._task(document, checksum),
            inputs=[dict(input_ref)], execution_deadline_at=deadline_at,
            timeout_seconds=min(self._submission_timeout(document), route['max_timeout_seconds'], math.ceil(remaining)),
            **model_limit_fields(route, self.model_limits))

        def admit():
            _require(deadline_at > time.time(), 'joint_plan_deadline_expired', 409)
            response = self._remote(self.client.submit, request, idempotency_key=key)
            try:
                return self._job(response, operation_id=operation_id)
            except ServiceError:
                # Admission may have succeeded even when its response is malformed.
                # The durable coordinator must query the original key, not resubmit.
                raise ServiceError('service_protocol_invalid', 502) from None
        return admit

    def _submission_timeout(self, document):
        return 600

    def lookup(self, operation_id):
        response = self._remote(self.client.lookup_job, self._key(operation_id))
        try:
            return self._job(response, operation_id=operation_id)
        except ServiceError:
            raise ServiceError('service_protocol_invalid', 502) from None

    def poll(self, job_id):
        response = self._remote(self.client.get_job, job_id)
        try:
            return self._job(response, job_id=job_id)
        except ServiceError:
            raise ServiceError('service_protocol_invalid', 502) from None

    def cancel(self, job_id):
        response = self._remote(self.client.cancel, job_id)
        try:
            return self._job(response, job_id=job_id)
        except ServiceError:
            raise ServiceError('service_protocol_invalid', 502) from None

    def collect(self, job_id, input_sha256, input_document):
        """Verify stopped writers and immutable manifest before interpreting the proposal."""
        if input_document.get('skill_catalog') is not None:
            return self._skills(input_document).collect(job_id, input_sha256, input_document)
        if input_document.get('schema_version') == 'video-joint-plan-input.v1' and self.profile == PROFILE:
            return HistoricalJointPlanAgentGateway(self.client).collect(job_id, input_sha256, input_document)
        _require(_sha(input_sha256), 'invalid_joint_plan_input_ref', 422)
        result, _ = self._collect_artifact(self.poll(job_id), state='completed', name=self.result_name)
        return self.result_validator(result, input_sha256, input_document)

    def _collect_artifact(self, job, *, state, name):
        job_id = job['job_id']
        _require(job.get('state') == state, 'joint_plan_result_not_ready', 409)
        attempt, proof, pins = job.get('attempt'), job.get('stop_proof'), job.get('pins')
        _require(type(attempt) is dict and _uuid(attempt.get('attempt_id'))
                 and type(attempt.get('fence')) is int and attempt['fence'] >= 1
                 and type(pins) is dict and pins.get('profile') == self.profile
                 and pins.get('profile_revision') == self.profile_revision
                 and job.get('stop_proven') is True and type(proof) is dict
                 and proof.get('stop_proven') is True and proof.get('attempt_id') == attempt['attempt_id']
                 and type(proof.get('fence')) is int and proof['fence'] == attempt['fence']
                 and _sha(proof.get('request_sha256')) and _sha(proof.get('result_sha256'))
                 and type(proof.get('resource_ids')) is list and 1 <= len(proof['resource_ids']) <= 64
                 and all(type(item) is str and 1 <= len(item) <= 200
                         and all(ord(c) >= 32 and ord(c) != 127 for c in item) for item in proof['resource_ids'])
                 and len(set(proof['resource_ids'])) == len(proof['resource_ids'])
                 and _finite_number(proof.get('observed_at')) and proof['observed_at'] > 0)
        manifest = self._remote(self.client.artifact_manifest, job_id)
        _require(type(manifest) is dict and set(manifest) == {
            'schema_version', 'job_id', 'attempt_id', 'files', 'total_bytes', 'publication_authorized', 'sha256'})
        try:
            checksum = hashlib.sha256(canonical_bytes({k: v for k, v in manifest.items() if k != 'sha256'})).hexdigest()
        except (ValueError, TypeError, UnicodeError, RecursionError):
            raise ServiceError('joint_plan_agent_protocol_invalid', 502) from None
        entries = manifest['files']
        _require(manifest['schema_version'] == 'agent-artifacts.v1' and manifest['job_id'] == job_id
                 and manifest['attempt_id'] == attempt['attempt_id'] and manifest['publication_authorized'] is False
                 and manifest['sha256'] == checksum and job.get('artifact_manifest_sha256') == checksum
                 and type(entries) is list and len(entries) == 1)
        item = entries[0]
        _require(type(item) is dict and set(item) == {'artifact_id', 'name', 'sha256', 'size'}
                 and _uuid(item.get('artifact_id')) and item.get('name') == name
                 and _sha(item.get('sha256')) and type(item.get('size')) is int
                 and 1 <= item['size'] <= self.output_limit and type(manifest['total_bytes']) is int
                 and manifest['total_bytes'] == item['size'])
        raw = self._remote(self.client.download_artifact, item['artifact_id'])
        _require(type(raw) is bytes and len(raw) == item['size']
                 and hashlib.sha256(raw).hexdigest() == item['sha256'], 'joint_plan_artifact_digest_mismatch')
        receipt = dict(job_id=job_id, attempt_id=attempt['attempt_id'],
            manifest_sha256=checksum, artifact_sha256=item['sha256'])
        return _decode(raw), receipt


class JointPlanSkillAgentGateway(SkillProductionAgentGateway):
    """Same planner identity, with the existing authenticated Skill transport."""
    profile = 'video.joint-plan.v2'
    input_name, input_role, result_name = INPUT_NAME, INPUT_ROLE, RESULT_NAME
    business_prefix, idempotency_prefix = 'video-joint-plan:', 'joint_plan-'
    input_limit, output_limit = INPUT_MAX_BYTES, OUTPUT_MAX_BYTES
    validate_input = staticmethod(validate_joint_plan_input)
    validate_result = staticmethod(validate_joint_plan_result)
    profile_implementation = VideoJointPlanSkillsProfile

    def _task(self, document, input_sha256):
        return planner_task(document, input_sha256)


class JointPlanMixedAgentGateway(JointPlanSkillAgentGateway):
    profile = PROFILE
    max_timeout_seconds = JOINT_PLAN_TIMEOUT_SECONDS
    previous_profile_revisions = ('1',)
    profile_implementation = VideoJointPlanMixedProfile

    def _task(self, document, input_sha256):
        from agent_service.profiles.video_joint_plan_mixed import planner_task as task
        return task(document, input_sha256)


class _StagedJointPlanBinding:
    """Freeze the concrete advertised route rather than just a task profile name."""
    _pin_fields = ('profile', 'profile_revision', 'engine', 'runtime_revision', 'image_digest', 'execution_binding')

    def binding(self, deadline_at):
        _require(_finite_number(deadline_at) and deadline_at > time.time(), 'joint_plan_deadline_expired', 409)
        capabilities = self.capabilities()
        rows = capabilities.get('profiles') if type(capabilities) is dict else None
        matches = [row for row in (rows or []) if type(row) is dict and row.get('profile') == self.profile
                   and row.get('profile_revision') == self.profile_revision] if type(rows) is list else []
        _require(len(matches) == 1, 'service_staged_joint_plan_profile_unavailable', 503)
        route = matches[0]
        binding = route.get('execution_binding')
        _require(route.get('engine') == 'pi', 'joint_plan_staged_pi_required', 503)
        _require(route.get('configured') is True and route.get('ready') is True and route.get('supports_inputs') is True
                 and all(key in route for key in self._pin_fields) and type(binding) is dict
                 and _sha(binding.get('sha256')) and _sha(binding.get('model_policy_sha256')),
                 'service_staged_joint_plan_profile_unavailable', 503)
        model_limit_fields(route, self.model_limits)
        return {key: route[key] for key in self._pin_fields}

    def verify_binding(self, job, frozen):
        pins = job.get('pins')
        _require(type(pins) is dict and all(pins.get(key) == frozen[key] for key in self._pin_fields),
                 'joint_plan_staged_route_changed', 409)

    def verify_preflight_binding(self, route, frozen):
        _require(all(key in route and route[key] == frozen[key] for key in self._pin_fields),
                 'joint_plan_staged_route_changed', 409)


class StagedJointPlanCreativeGateway(_StagedJointPlanBinding, JointPlanAgentGateway):
    profile = CREATIVE_PROFILE
    input_name, input_role, result_name = CREATIVE_INPUT_NAME, 'joint_plan_creative_input', CREATIVE_RESULT_NAME
    input_limit, output_limit = CREATIVE_INPUT_MAX_BYTES, CREATIVE_RESULT_MAX_BYTES
    business_prefix, key_prefix = 'video-joint-plan-creative:', 'joint-plan-creative-'
    input_validator = staticmethod(validate_creative_input)
    model_limits = JobModelLimits(max_requests=24, max_output_tokens=FORMAL_VIDEO_MAX_OUTPUT_TOKENS)
    _task = staticmethod(creative_task)

    def __init__(self, client):
        super().__init__(client, STAGED_PROFILE_REVISION)

    @staticmethod
    def result_validator(result, input_sha256, document):
        _require(input_sha256 == hashlib.sha256(canonical_bytes(document)).hexdigest(),
                 'joint_plan_staged_input_changed', 409)
        return validate_creative_result(result, document)

    def collect_partial(self, job, input_sha256, document):
        _require(input_sha256 == digest(document), 'joint_plan_staged_input_changed', 409)
        result, receipt = self._collect_artifact(job, state='needs_input', name=CREATIVE_PARTIAL_NAME)
        checked = validate_creative_partial_result(result, document)
        _require(job.get('error_code') == checked['reason'])
        return checked, receipt


class StagedJointPlanCreativeStepGateway(StagedJointPlanCreativeGateway):
    business_prefix, key_prefix = 'video-joint-plan-creative-step:', 'joint-plan-creative-step-'
    input_limit = 2 * 1024 * 1024
    result_name = 'joint-plan-creative-step-result.json'
    model_limits = JobModelLimits(max_requests=8, max_output_tokens=FORMAL_VIDEO_MAX_OUTPUT_TOKENS)

    def _submission_timeout(self, document):
        if document['step'] == 'storyboard':
            return JOINT_PLAN_TIMEOUT_SECONDS
        if document['step'] in ('script', 'narration'):
            # Includes writer shutdown and publication of the validated result.
            return WRITING_STEP_TIMEOUT_SECONDS
        return super()._submission_timeout(document)

    @staticmethod
    def input_validator(document):
        from agent_service.profiles.video_joint_plan_staged_contract import validate_creative_step_input

        return validate_creative_step_input(document)

    @staticmethod
    def _task(document, input_sha256):
        from agent_service.profiles.video_joint_plan_staged import creative_step_task

        return creative_step_task(document, input_sha256)

    @staticmethod
    def result_validator(result, input_sha256, document):
        from agent_service.profiles.video_joint_plan_staged_contract import validate_creative_step_result

        _require(input_sha256 == digest(document), 'joint_plan_staged_input_changed', 409)
        return validate_creative_step_result(result, document)

    def collect_partial(self, job, input_sha256, document):
        _require(input_sha256 == digest(document), 'joint_plan_staged_input_changed', 409)
        result, receipt = self._collect_artifact(job, state='needs_input', name=CREATIVE_PARTIAL_NAME)
        checked = validate_creative_partial_result(result, document['creative_input'])
        _require(job.get('error_code') == checked['reason'] and checked['blocked_step'] == document['step']
            and checked['stages'] == document['prior'])
        return checked, receipt


def require_technical_retry_route(previous, current):
    """Only an explicitly retried technical job may move to a replacement Pi image."""
    if previous == current:
        return
    from agent_service.skill_tools import JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME, skill_tools_environment_revision

    error = 'joint_plan_staged_route_changed'
    # The registry includes the image in the tool-environment identity. Rebuild
    # it from the same technical tools and output schema for each worker.
    identities = []
    for route in (previous, current):
        _require(type(route) is dict and set(route) == set(_StagedJointPlanBinding._pin_fields)
                 and route['profile'] == TECHNICAL_PROFILE and route['profile_revision'] == STAGED_PROFILE_REVISION
                 and route['engine'] == 'pi', error, 409)
        try:
            pins = ExecutionBindingPins.model_validate(route['execution_binding'])
        except ValueError:
            raise ServiceError(error, 409) from None
        environment = dict(name=JOINT_PLAN_TECHNICAL_ENVIRONMENT_NAME,
                           tools=sorted(VideoJointPlanTechnicalProfile.required_tools),
                           capabilities=[VideoJointPlanTechnicalProfile.output_schema],
                           image_digest=pins.image_digest, runtime_revision=pins.runtime_revision)
        environment['revision'] = skill_tools_environment_revision(environment)
        _require(pins.matches_base(route) and pins.tool_environment_name == environment['name']
                 and pins.tool_environment_revision == environment['revision']
                 and pins.tool_environment_sha256 == digest(environment)
                 and pins.binding_revision == 'binding-' + pins.combination_sha256[:20], error, 409)
        identities.append(pins.model_dump(exclude={'image_digest', 'tool_environment_revision',
            'tool_environment_sha256', 'combination_sha256', 'binding_revision', 'acceptance_sha256', 'sha256'}))
    _require(previous['image_digest'] != current['image_digest'] and identities[0] == identities[1], error, 409)


class StagedJointPlanTechnicalGateway(_StagedJointPlanBinding, JointPlanMixedAgentGateway):
    profile = TECHNICAL_PROFILE
    input_name, input_role = TECHNICAL_INPUT_NAME, 'joint_plan_technical_input'
    input_limit = TECHNICAL_INPUT_MAX_BYTES
    previous_profile_revisions = ()
    business_prefix, idempotency_prefix = 'video-joint-plan-technical:', 'joint-plan-technical-'
    validate_input = staticmethod(validate_technical_input)
    profile_implementation = VideoJointPlanTechnicalProfile
    model_limits = JobModelLimits(max_requests=16, max_output_tokens=FORMAL_VIDEO_MAX_OUTPUT_TOKENS)
    _task = staticmethod(technical_task)

    def __init__(self, client, skill_adapter):
        super().__init__(client, skill_adapter, STAGED_PROFILE_REVISION)

    def _delivery(self, document):
        return super()._delivery(document['creative_input']['planning_input'])

    @staticmethod
    def validate_result(result, input_sha256, document, **evidence_options):
        _require(input_sha256 == hashlib.sha256(canonical_bytes(document)).hexdigest(),
                 'joint_plan_staged_input_changed', 409)
        return validate_technical_result(result, document, **evidence_options)

    def collect(self, job_id, input_sha256, document, **evidence_options):
        collected = super().collect(job_id, input_sha256, document, **evidence_options)
        if 'scene_adaptation' in collected['result']:
            collected.update(collected['result'])
        return collected


class HistoricalJointPlanAgentGateway(JointPlanAgentGateway):
    profile = 'video.joint-plan.v1'
