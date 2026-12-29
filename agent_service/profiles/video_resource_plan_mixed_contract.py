"""Use the mixed-rendering joint plan and the shared resource producer contracts."""
from .video_joint_plan_mixed_contract import validate_joint_plan_input, validate_joint_plan_result
from .video_resource_plan_contract import (
    INPUT_MAX_BYTES, OUTPUT_MAX_BYTES, NODE_FIELDS, catalogue, checksum, labels, require, text,
    _validate_input, _validate_result,
)


INPUT_SCHEMA = 'video-resource-plan-input.v2'
RESULT_SCHEMA = 'video-resource-plan-result.v2'


def validate_input(document):
    return _validate_input(document, INPUT_SCHEMA, validate_joint_plan_input, validate_joint_plan_result)


def validate_result(result, input_sha256, input_document):
    return _validate_result(result, input_sha256, validate_input(input_document), RESULT_SCHEMA)
