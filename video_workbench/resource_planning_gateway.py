"""Use the existing stopped-artifact transport with a distinct admitted profile."""
from agent_service.profiles.video_resource_plan import PROFILE, INPUT_NAME, INPUT_ROLE, RESULT_NAME
from agent_service.profiles.video_resource_plan_contract import (
    INPUT_MAX_BYTES, OUTPUT_MAX_BYTES, validate_input, validate_result)
from .joint_plan_gateway import JointPlanAgentGateway


class HistoricalResourcePlanningAgentGateway(JointPlanAgentGateway):
    profile = PROFILE
    input_name, input_role, result_name = INPUT_NAME, INPUT_ROLE, RESULT_NAME
    input_limit, output_limit = INPUT_MAX_BYTES, OUTPUT_MAX_BYTES
    business_prefix, key_prefix = 'video-resource-plan:', 'resource_plan-'
    input_validator = staticmethod(validate_input)
    result_validator = staticmethod(validate_result)


class ResourcePlanningAgentGateway(HistoricalResourcePlanningAgentGateway):
    profile = 'video.resource-plan.v2'

    def _for_document(self, document):
        if document.get('schema_version') == 'video-resource-plan-input.v1':
            return HistoricalResourcePlanningAgentGateway(self.client, self.profile_revision)
        return None

    def _task(self, document, checksum):
        self.input_validator(document)
        return dict(input_sha256=checksum)

    def upload(self, document):
        gateway = self._for_document(document)
        return gateway.upload(document) if gateway else super().upload(document)

    def submit(self, operation_id, document, deadline_at, input_ref=None):
        gateway = self._for_document(document)
        return (gateway.submit(operation_id, document, deadline_at, input_ref) if gateway
            else super().submit(operation_id, document, deadline_at, input_ref))

    def collect(self, job_id, input_sha256, input_document):
        gateway = self._for_document(input_document)
        return (gateway.collect(job_id, input_sha256, input_document) if gateway
            else super().collect(job_id, input_sha256, input_document))

    from agent_service.profiles.video_resource_plan_mixed_contract import (
        validate_input as _input_validator, validate_result as _result_validator)
    input_validator = staticmethod(_input_validator)
    result_validator = staticmethod(_result_validator)
