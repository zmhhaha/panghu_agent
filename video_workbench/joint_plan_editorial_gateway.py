"""Transport for a separate, stopped-artifact editorial review Agent."""
from copy import deepcopy

from agent_service.contracts import canonical_bytes
from agent_service.evaluation_skills import (
    SCRIPT_SKILL_ID, STORYBOARD_SKILL_ID, configured_repository, validate_binding,
)
from agent_service.profiles import video_joint_plan_editorial as editorial
from .joint_plan_gateway import JointPlanAgentGateway


class JointPlanEditorialAgentGateway(JointPlanAgentGateway):
    profile = editorial.PROFILE
    input_name, input_role, result_name = editorial.INPUT_NAME, editorial.INPUT_ROLE, editorial.RESULT_NAME
    input_limit, output_limit = editorial.INPUT_MAX_BYTES, editorial.OUTPUT_MAX_BYTES
    business_prefix, key_prefix = 'video-joint-plan-editorial:', 'joint_plan_editorial-'

    def __init__(self, client, profile_revision='1', *, skill_repository=None):
        super().__init__(client, profile_revision=profile_revision)
        self.skill_repository = skill_repository

    def freeze_skill(self):
        repository = self.skill_repository if self.skill_repository is not None else configured_repository()
        return {kind: validate_binding(repository.freeze(identity), expected_skill_id=identity)
                for kind, identity in [('script', SCRIPT_SKILL_ID), ('storyboard', STORYBOARD_SKILL_ID)]}

    @staticmethod
    def document(brief, draft, skill_binding):
        binding = validate_binding(skill_binding, expected_skill_id=editorial.expected_skill(draft))
        model_input = editorial.validate_input(dict(schema_version=editorial.INPUT_SCHEMA,
            brief=deepcopy(brief), draft=deepcopy(draft), skill_sha256=binding['sha256']))
        return dict(model_input, evaluation_skill_binding=binding)

    @staticmethod
    def _model_input(document):
        return {key: value for key, value in document.items() if key != 'evaluation_skill_binding'}

    def _document_bytes(self, document):
        binding = validate_binding(document.get('evaluation_skill_binding'),
                                   expected_skill_id=editorial.expected_skill(document['draft']))
        model_input = editorial.validate_input(self._model_input(document))
        editorial.require(model_input['skill_sha256'] == binding['sha256'],
                          'joint_plan_editorial_input_binding_mismatch')
        raw = canonical_bytes(model_input)
        editorial.require(len(raw) <= self.input_limit, 'joint_plan_editorial_input_too_large')
        return raw

    def _task(self, document, checksum):
        task = dict(input_sha256=checksum, evaluation_skill_binding=document['evaluation_skill_binding'])
        if any('spatial_review' in shot for shot in document['draft']['shots']):
            task['check_spatial_review'] = True
        if 'staged_context' in document['draft']:
            task['check_staged_context'] = True
        return task

    @staticmethod
    def result_validator(result, input_sha256, input_document):
        return editorial.validate_result(result, input_sha256,
            JointPlanEditorialAgentGateway._model_input(input_document))
