"""Stopped Agent handoffs for composable film modules, never legacy scenes.

Reuse the frozen Skill transport and host-observed tool evidence. A registered
implementation does not grant a caller or make an unadmitted profile ready.
"""
from copy import copy
from pydantic import ValidationError
from agent_service.contracts import canonical_bytes, digest, JobModelLimits
from agent_service.film_revision_evidence import MANIFEST_NAME, validate_revision_evidence
from agent_service.profiles.video_animation_film_module import (
    PROFILE, INPUT_NAME, INPUT_ROLE, RESULT_NAME, INPUT_MAX_BYTES, OUTPUT_MAX_BYTES,
    VideoAnimationFilmModuleProfile,
)
from agent_service.profiles.video_animation_film_module_contract import validate_result
from agent_service.profiles.video_animation_film_module_mixed import (
    FILM_PREVIEW_REVISIONS, FILM_CHARACTER_PROFILE_REVISION, FILM_SHOT_PROFILE_REVISION,
)
from .creative_film_module_contract import validate_module_input
from .film_production_config import FILM_AUTHOR_TIMEOUTS
from .skill_production_gateway import SkillProductionAgentGateway, _require
from .visual_sampling import verify_delivery


class HistoricalFilmModuleAgentGateway(SkillProductionAgentGateway):
    profile = PROFILE
    input_name, input_role, result_name = INPUT_NAME, INPUT_ROLE, RESULT_NAME
    business_prefix = 'video-film-module:'
    idempotency_prefix = 'film-module-'
    input_limit, output_limit = INPUT_MAX_BYTES, OUTPUT_MAX_BYTES
    validate_input = staticmethod(validate_module_input)
    validate_result = staticmethod(validate_result)
    profile_implementation = VideoAnimationFilmModuleProfile


class FilmModuleAgentGateway(HistoricalFilmModuleAgentGateway):
    from agent_service.profiles.video_animation_film_module_mixed import (
        PROFILE as profile, VideoAnimationFilmModuleMixedProfile as profile_implementation)
    from agent_service.profiles.video_animation_film_module_mixed_contract import validate_result as _result_validator
    validate_result = staticmethod(_result_validator)

    def __init__(self, client, skill_adapter, profile_revision='1'):
        super().__init__(client, skill_adapter, profile_revision)
        _require(profile_revision in FILM_AUTHOR_TIMEOUTS, 'film_module_profile_unavailable', 503)
        self.max_timeout_seconds = FILM_AUTHOR_TIMEOUTS[profile_revision]

    def for_profile_revision(self, revision):
        """Reconcile an already-submitted job using its exact original profile."""
        if revision == self.profile_revision:
            return self
        gateway = FilmModuleAgentGateway(self.client, self.skill_adapter, revision)
        gateway.model_limits = self.model_limits
        return gateway

    def with_model_limits(self, limits):
        gateway = copy(self)
        try:
            gateway.model_limits = JobModelLimits.model_validate(limits)
        except (ValidationError, TypeError, ValueError):
            _require(False, 'canvas_model_limits_invalid', 409)
        return gateway

    def _checked_job(self, response, **bindings):
        job = super()._checked_job(response, **bindings)
        if self.model_limits is not None:
            _require(job.get('model_limits') == self.model_limits.model_dump(),
                     'canvas_model_limits_mismatch', 502)
        return job

    def preflight(self, deadline_at):
        route = super().preflight(deadline_at)
        if self.model_limits is not None:
            from .skill_production_gateway import model_limit_fields
            model_limit_fields(route, self.model_limits)
        if self.profile_revision in FILM_PREVIEW_REVISIONS:
            _require('vision' in route['required_model_capabilities'], 'film_preview_vision_not_admitted', 503)
        if self.profile_revision == FILM_SHOT_PROFILE_REVISION:
            _require(route['max_timeout_seconds'] == self.max_timeout_seconds,
                     'film_shot_budget_unavailable', 503)
        if self.profile_revision == FILM_CHARACTER_PROFILE_REVISION:
            _require(route['max_timeout_seconds'] == self.max_timeout_seconds,
                     'direction_canvas_budget_unavailable', 503)
        return route

    def for_revision_evidence(self, evidence):
        gateway = _FilmModuleRevisionAgentGateway(self.client, self.skill_adapter, self.profile_revision, evidence)
        gateway.model_limits = self.model_limits
        return gateway

    def _historical(self, document):
        return (HistoricalFilmModuleAgentGateway(self.client, self.skill_adapter, '1')
            if document.get('schema') == 'video.animation-film-module-input.v1' else None)

    def upload(self, document):
        gateway = self._historical(document)
        return gateway.upload(document) if gateway else super().upload(document)

    def prepare_submission(self, operation_id, document, deadline_at, input_ref=None):
        gateway = self._historical(document)
        return (gateway.prepare_submission(operation_id, document, deadline_at, input_ref) if gateway
            else super().prepare_submission(operation_id, document, deadline_at, input_ref))

    def collect(self, job_id, input_sha256, document, *, expected_manifest_sha256=None):
        gateway = self._historical(document) or super()
        return gateway.collect(job_id, input_sha256, document, expected_manifest_sha256=expected_manifest_sha256)

    def validate_input_receipt(self, document, input_ref):
        gateway = self._historical(document) or self
        gateway._refs(document, input_ref)


class _FilmModuleRevisionAgentGateway(FilmModuleAgentGateway):
    """Hold one immutable attachment through upload, replay and stopped collection."""

    def __init__(self, client, skill_adapter, profile_revision, evidence):
        super().__init__(client, skill_adapter, profile_revision)
        self.attachment = validate_revision_evidence(evidence)

    def _historical(self, document):
        _require(document.get('schema') == 'video.animation-film-module-input.v2',
            'film_revision_evidence_mixed_author_required', 409)
        return None

    def _files(self, document):
        files, delivery = super()._files(document)
        files[MANIFEST_NAME] = canonical_bytes(self.attachment['manifest'])
        files.update(self.attachment['files'])
        limits = self.profile_implementation.limits
        _require(len(files) <= limits.max_input_files and sum(map(len, files.values())) <= limits.max_input_total_bytes,
            'skill_production_inputs_too_large', 413)
        return files, delivery

    def _task(self, document, input_sha256):
        return dict(input_sha256=input_sha256, revision_evidence_sha256=digest(self.attachment['manifest']))

    def preflight(self, deadline_at):
        route = super().preflight(deadline_at)
        _require('vision' in route['required_model_capabilities'],
            'film_revision_vision_not_admitted', 503)
        return route

    def verify_revision_delivery(self, job):
        receipt = self._remote(self.client.model_image_evidence, job['job_id'])
        _require(type(receipt) is dict and receipt.get('schema') == 'agent-model-image-evidence.v1'
            and receipt.get('job_id') == job['job_id']
            and receipt.get('attempt_id') == job['attempt']['attempt_id']
            and receipt.get('request_sha256') == job['stop_proof']['request_sha256'],
            'film_revision_evidence_delivery_mismatch', 409)
        return verify_delivery(self.attachment['manifest']['frames'], self.attachment['files'], receipt)
