"""Versioned visual/create jobs over the generic Agent's stopped-artifact API.

Upload is separate from a single paid submission. Durable callers must claim
their ledger slot before submit, and reconcile the same operation after any
uncertain response. This adapter never retries, renders or approves a result.
"""
from __future__ import annotations

import hashlib
import math
import re
import time

from agent_service.execution_budget import max_timeout_seconds
from agent_service.contracts import ServiceError, canonical_bytes
from agent_service.profiles import video_animation_review as visual
from agent_service.profiles import video_animation_create as creation
from agent_service.profiles.video_learning_source_handoff import task_for_input
from .agent import _finite_number, _sha, _uuid
from .motion_gateway import MotionAgentGateway
from .animation_observation import MAX_FRAME_TOTAL_BYTES


FILM_REVIEW_MAX_SECONDS = 1200


def _require(condition, code='animation_agent_protocol_invalid', status=502):
    if not condition:
        raise ServiceError(code, status)


class _AnimationGateway(MotionAgentGateway):
    """Keep shared stop/manifest verification while supporting all input refs."""
    visual_input = False
    task_timeout_seconds = 600

    def _operation_timeout(self, operation_id):
        return self.task_timeout_seconds

    def _frame_input_limits(self):
        """Legacy transports retain their original frame-only 3 MiB ceiling."""
        return None

    def _files(self, document, files=None):
        raw = self._document_bytes(document)
        expected = {self.input_name: raw}
        if self.visual_input:
            _require(type(files) is dict, 'animation_frame_inputs_required', 422)
            limits = self._frame_input_limits()
            total = 0 if limits is None else len(raw)
            image_limit = (visual.MAX_IMAGE_BYTES if limits is None
                           else min(visual.MAX_IMAGE_BYTES, limits.max_input_bytes))
            total_limit = MAX_FRAME_TOTAL_BYTES if limits is None else limits.max_input_total_bytes
            if limits is not None:
                _require(1 + len(document['observation']['frames']) <= limits.max_input_files,
                         'animation_input_files_too_many', 413)
            for frame in document['observation']['frames']:
                name = frame['file_name']
                content = files.get(name)
                _require(type(content) is bytes and 1 <= len(content) <= image_limit
                         and hashlib.sha256(content).hexdigest() == frame['sha256'],
                         'animation_frame_integrity', 422)
                visual._image_header(content, name)
                expected[name] = content
                total += len(content)
            _require(total <= total_limit, 'animation_frame_inputs_too_large', 413)
        if files is not None:
            _require(type(files) is dict and files == expected, 'animation_input_files_changed', 422)
        return expected

    def upload(self, document, files=None):
        """Upload every immutable file before a single job POST is possible."""
        content = self._files(document, files)
        refs = []
        for name, raw in content.items():
            checksum = hashlib.sha256(raw).hexdigest()
            uploaded = self._remote(self.client.upload_input, name, raw)
            _require(type(uploaded) is dict and _uuid(uploaded.get('input_id'))
                     and uploaded.get('name') == name and uploaded.get('sha256') == checksum
                     and type(uploaded.get('size')) is int and uploaded['size'] == len(raw))
            refs.append(dict(input_id=uploaded['input_id'], sha256=checksum, path=name,
                             role=self.input_role if name == self.input_name else 'animation_frame'))
        _require(len({ref['input_id'] for ref in refs}) == len(refs), 'animation_input_ref_duplicate')
        return refs

    def preflight(self, deadline_at):
        _require(_finite_number(deadline_at) and deadline_at > time.time(),
                 'animation_deadline_expired', 409)
        try:
            capabilities = self.capabilities()
        except ServiceError:
            raise ServiceError('animation_preflight_unavailable', 503) from None
        profiles = capabilities.get('profiles') if type(capabilities) is dict else None
        matches = ([row for row in profiles if type(row) is dict
                    and row.get('profile') == self.profile and row.get('profile_revision') == self.profile_revision]
                   if type(profiles) is list else [])
        _require(len(matches) == 1, 'animation_profile_unavailable', 503)
        route = matches[0]
        _require(route.get('configured') is True and route.get('ready') is True
                 and route.get('supports_inputs') is True and type(route.get('max_timeout_seconds')) is int
                 and 1 <= route['max_timeout_seconds'] <= max_timeout_seconds(self.profile, self.profile_revision),
                 'animation_profile_unavailable', 503)
        required = route.get('required_model_capabilities')
        expected = {'text', 'tool_calls', *({'vision'} if self.visual_input else set())}
        _require(type(required) is list and all(type(item) is str for item in required)
                 and expected <= set(required), 'animation_model_capability_unavailable', 503)
        return route

    def preflight_model_limits(self, deadline_at, model_limits):
        from .scene_review_continuation import MODEL_LIMITS, MODEL_LIMIT_CAPABILITY
        _require(model_limits == MODEL_LIMITS, 'animation_model_request_limits_invalid', 422)
        route = self.preflight(deadline_at)
        _require(route.get('model_request_limits') == MODEL_LIMIT_CAPABILITY,
            'animation_model_request_limits_unavailable', 503)
        return route

    def prepare_submission(self, operation_id, document, deadline_at, input_refs=None, *, model_limits=None,
                           evaluation_skill_binding=None):
        """Validate and read readiness before the durable admission claim.

        The returned callable performs one job POST. A preparation outage has
        not attempted admission and must not strand a ledger in unknown state.
        The remote API still checks its authoritative route at that POST.
        """
        key = self._operation_key(operation_id)
        raw = self._document_bytes(document)
        expected = {self.input_name: hashlib.sha256(raw).hexdigest()}
        if self.visual_input:
            expected.update({row['file_name']: row['sha256'] for row in document['observation']['frames']})
        _require(type(input_refs) is list and len(input_refs) == len(expected),
                 'invalid_animation_input_refs', 422)
        seen, identities = set(), set()
        for ref in input_refs:
            _require(type(ref) is dict and set(ref) == {'input_id', 'sha256', 'path', 'role'}
                     and _uuid(ref.get('input_id')) and type(ref.get('path')) is str
                     and ref['path'] in expected and ref['sha256'] == expected[ref['path']]
                     and ref['role'] == (self.input_role if ref['path'] == self.input_name else 'animation_frame')
                     and ref['path'] not in seen and ref['input_id'] not in identities,
                     'invalid_animation_input_refs', 422)
            seen.add(ref['path'])
            identities.add(ref['input_id'])
        route = (self.preflight_model_limits(deadline_at, model_limits)
                 if model_limits is not None else self.preflight(deadline_at))
        remaining = deadline_at - time.time()
        _require(remaining > 0, 'animation_deadline_expired', 409)
        request = dict(api_version='1', profile=self.profile, profile_revision=self.profile_revision,
            business_ref=self.business_prefix + operation_id,
            task=task_for_input(document, expected[self.input_name]), inputs=[dict(ref) for ref in input_refs],
            execution_deadline_at=deadline_at,
            timeout_seconds=min(self._operation_timeout(operation_id), route['max_timeout_seconds'], math.ceil(remaining)))
        if evaluation_skill_binding is not None:
            from agent_service.evaluation_skills import validate_binding
            skill_id={
                'video.picture-learning-review.v1':'picture-learning-review',
                'video.reference-learning-review.v1':'video-learning-review',
                'video.animation-method-review.v1':'effect-review',
                'video.animation-method-review.v2':'effect-review',
                'video.animation-review.v4':'production-review',
            }.get(self.profile)
            if self.profile == 'video.art-studio.v1':
                from agent_service.profiles.video_art_studio import REVIEWS
                skill_id = REVIEWS.get(document['mode'])
            _require(skill_id is not None,'evaluation_skill_profile_mismatch',409)
            request['task']['evaluation_skill_binding']=validate_binding(evaluation_skill_binding,
                expected_skill_id=skill_id)
        if model_limits is not None:
            request['model_limits'] = dict(model_limits)
        def admit():
            response = self._remote(self.client.submit, request, idempotency_key=key)
            try:
                checked = self._checked_job(response, operation_id=operation_id)
                if model_limits is not None:
                    _require(checked.get('model_limits') == model_limits,
                        'animation_model_request_limits_unproven')
                return checked
            except ServiceError:
                raise ServiceError('service_protocol_invalid', 502) from None
        return admit

    def submit(self, operation_id, document, deadline_at, input_refs=None, *, evaluation_skill_binding=None):
        options={} if evaluation_skill_binding is None else dict(evaluation_skill_binding=evaluation_skill_binding)
        return self.prepare_submission(operation_id, document, deadline_at, input_refs,**options)()

    def model_frame_receipt(self, job_id):
        """Read control-plane evidence, bound to the completed stopped attempt.

        Matching actual image SHAs to the manifest remains the business adapter's
        responsibility. Neither model output nor supplied-frame lists are receipts.
        """
        _require(self.visual_input, 'animation_visual_profile_required', 422)
        job = self.poll(job_id)
        attempt, proof, pins = job.get('attempt'), job.get('stop_proof'), job.get('pins')
        _require(job.get('state') == 'completed' and job.get('stop_proven') is True
                 and type(attempt) is dict and _uuid(attempt.get('attempt_id'))
                 and type(attempt.get('fence')) is int and attempt['fence'] >= 1
                 and type(pins) is dict and pins.get('profile') == self.profile
                 and pins.get('profile_revision') == self.profile_revision
                 and type(proof) is dict and proof.get('stop_proven') is True
                 and proof.get('attempt_id') == attempt['attempt_id']
                 and type(proof.get('fence')) is int and proof['fence'] == attempt['fence']
                 and _sha(proof.get('request_sha256')), 'animation_frame_receipt_attempt_unproven')
        receipt = self._remote(self.client.model_image_evidence, job_id)
        _require(type(receipt) is dict and receipt.get('schema') == 'agent-model-image-evidence.v1'
                 and receipt.get('evidence_scope') == 'completed_upstream_transport'
                 and receipt.get('job_id') == job_id and receipt.get('attempt_id') == attempt['attempt_id']
                 and receipt.get('request_sha256') == proof['request_sha256']
                 and type(receipt.get('images')) is list, 'animation_frame_receipt_binding_mismatch')
        return receipt


class AnimationObserveGateway(_AnimationGateway):
    profile = visual.OBSERVE_PROFILE
    input_name, input_role = visual.OBSERVE_INPUT_NAME, 'animation_observation_input'
    result_name = visual.OBSERVE_RESULT_NAME
    business_prefix, idempotency_prefix = 'animation-observe:', 'animation-observe-'
    input_limit, output_limit = visual.INPUT_MAX_BYTES, visual.OUTPUT_MAX_BYTES
    validate_input = staticmethod(visual.validate_observation_input)
    validate_result = staticmethod(visual.validate_observation_result)
    visual_input = True


class AnimationReviewGateway(_AnimationGateway):
    profile = visual.REVIEW_PROFILE
    input_name, input_role = visual.REVIEW_INPUT_NAME, 'animation_review_input'
    result_name = visual.REVIEW_RESULT_NAME
    business_prefix, idempotency_prefix = 'animation-review:', 'animation-review-'
    input_limit, output_limit = visual.INPUT_MAX_BYTES, visual.OUTPUT_MAX_BYTES
    validate_input = staticmethod(visual.validate_review_input)
    validate_result = staticmethod(visual.validate_review_result)
    visual_input = True


class AnimationCreateGateway(_AnimationGateway):
    profile = creation.PROFILE
    input_name, input_role = creation.INPUT_NAME, 'animation_creation_input'
    result_name = creation.RESULT_NAME
    business_prefix, idempotency_prefix = 'animation-create:', 'animation-create-'
    input_limit, output_limit = creation.INPUT_MAX_BYTES, creation.OUTPUT_MAX_BYTES
    validate_input = staticmethod(creation.validate_creation_input)
    validate_result = staticmethod(creation.validate_creation_result)


class AnimationSequenceReviewGateway(AnimationReviewGateway):
    """Explicit opt-in; original v1 identity and defaults remain frozen."""
    profile = visual.REVIEW_SEQUENCE_PROFILE
    business_prefix, idempotency_prefix = 'animation-review-sequence:', 'animation-review-seq-'


class AnimationBatchReviewGateway(AnimationReviewGateway):
    """Production review with a bounded batch of independent frame reads."""
    profile = visual.REVIEW_BATCH_PROFILE
    business_prefix, idempotency_prefix = 'animation-review-batch:', 'animation-review-batch-'


class AnimationInputReviewGateway(AnimationReviewGateway):
    """One bounded tool result supplies manifest and all original frames."""
    profile = visual.REVIEW_PACKED_PROFILE
    business_prefix, idempotency_prefix = 'animation-review-input:', 'animation-review-input-'

    def _operation_timeout(self, operation_id):
        # This v4 route is shared. Only the formal proxy uses an owner-bound digest.
        if self.profile == visual.REVIEW_PACKED_PROFILE and re.fullmatch(r'film-review-[0-9a-f]{64}', operation_id):
            return FILM_REVIEW_MAX_SECONDS
        return super()._operation_timeout(operation_id)
