"""Stopped Agent handoffs for composable film modules, never legacy scenes.

Reuse the frozen Skill transport and host-observed tool evidence. A registered
implementation does not grant a caller or make an unadmitted profile ready.
"""
from agent_service.profiles.video_animation_film_module import (
    PROFILE, INPUT_NAME, INPUT_ROLE, RESULT_NAME, INPUT_MAX_BYTES, OUTPUT_MAX_BYTES,
    VideoAnimationFilmModuleProfile,
)
from agent_service.profiles.video_animation_film_module_contract import validate_result
from .creative_film_module_contract import validate_module_input
from .skill_production_gateway import SkillProductionAgentGateway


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

    def _historical(self, document):
        return (HistoricalFilmModuleAgentGateway(self.client, self.skill_adapter, self.profile_revision)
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
