"""Independent text review of a frozen joint-plan draft."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

from ..contracts import InlineFile, ServiceError, canonical_bytes, digest
from ..engines import StopEvidence
from ..evaluation_skills import EDITORIAL_SKILL_ID, validate_binding
from .base import ProfileLimits
from .video import _read, decode_video_json


PROFILE = 'video.joint-plan-editorial-review.v1'
INPUT_NAME = 'joint-plan-editorial-input.json'
INPUT_ROLE = 'joint_plan_editorial_input'
RESULT_NAME = 'joint-plan-editorial-result.json'
INPUT_SCHEMA = 'video.joint-plan-editorial-input.v1'
OUTPUT_SCHEMA = 'video-joint-plan-editorial-review-output.v1'
INPUT_MAX_BYTES = (1024 + 16) * 1024
OUTPUT_MAX_BYTES = 128 * 1024
BUNDLE_REVISION = 'video-joint-plan-editorial-review-v1'
BUNDLE_ROOT = Path(__file__).resolve().parent.parent / 'resources' / BUNDLE_REVISION
BUNDLE_FILES = frozenset({'CONTRACT.md'})
BUNDLE_MANIFEST_SHA256 = 'd5c7cc2158db2e820e6176422e71debb7a9da2ef9df811b212b157f63689258f'
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')


def require(condition, code):
    if not condition:
        raise ServiceError(code, 422)


def _text(value, max_chars):
    return (type(value) is str and bool(value.strip()) and len(value) <= max_chars
            and not any((ord(c) < 32 and c not in '\t\r\n') or ord(c) == 127
                        or 0xD800 <= ord(c) <= 0xDFFF for c in value))


def _checksum(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def verified_bundle():
    raw = _read(BUNDLE_ROOT, 'manifest.json', 65536)
    require(hashlib.sha256(raw).hexdigest() == BUNDLE_MANIFEST_SHA256, 'joint_plan_editorial_bundle_changed')
    manifest = decode_video_json(raw)
    expected = manifest['local_files'][0]['sha256']
    contract = _read(BUNDLE_ROOT, 'CONTRACT.md', 128 * 1024)
    require(hashlib.sha256(contract).hexdigest() == expected, 'joint_plan_editorial_bundle_changed')
    return {'CONTRACT.md': contract.decode('utf-8')}


def validate_input(document):
    code = 'joint_plan_editorial_input_invalid'
    require(type(document) is dict and set(document) == {'schema_version', 'brief', 'draft', 'skill_sha256'}
            and document['schema_version'] == INPUT_SCHEMA and type(document['brief']) is dict
            and type(document['draft']) is dict and _checksum(document['skill_sha256']), code)
    shots = document['draft'].get('shots')
    require(type(shots) is list and 1 <= len(shots) <= 300
            and all(type(shot) is dict and _text(shot.get('id'), 200) for shot in shots), code)
    require(len({shot['id'] for shot in shots}) == len(shots), code)
    return document


def validate_review(review, input_document):
    code = 'joint_plan_editorial_result_invalid'
    require(type(review) is dict and set(review) == {'verdict', 'summary', 'findings'}
            and review['verdict'] in ('approve', 'revise') and _text(review['summary'], 4000)
            and type(review['findings']) is list and len(review['findings']) <= 50, code)
    shot_ids = {shot['id'] for shot in input_document['draft']['shots']}
    for finding in review['findings']:
        require(type(finding) is dict and set(finding) == {
            'severity', 'category', 'shot_id', 'evidence', 'impact', 'recommendation'
        } and finding['severity'] in ('blocking', 'advisory') and _text(finding['category'], 100)
            and all(_text(finding[key], 2500) for key in ('evidence', 'impact', 'recommendation')), code)
        shot_id = finding['shot_id']
        require(shot_id is None or (type(shot_id) is str and shot_id in shot_ids), code)
    blocking = any(finding['severity'] == 'blocking' for finding in review['findings'])
    require((review['verdict'] == 'revise') == blocking, code)
    return review


def validate_result(result, input_sha256, input_document):
    context = validate_input(input_document)
    require(type(result) is dict and set(result) == {'schema_version', 'input_sha256', 'skill_sha256', 'review'}
            and result['schema_version'] == OUTPUT_SCHEMA and _checksum(input_sha256)
            and result['input_sha256'] == input_sha256 == digest(context)
            and result['skill_sha256'] == context['skill_sha256'], 'joint_plan_editorial_result_binding_mismatch')
    return validate_review(result['review'], context)


class VideoJointPlanEditorialProfile:
    name = PROFILE
    task_schema = 'video.joint-plan-editorial-review-task.v1'
    output_schema = OUTPUT_SCHEMA
    supports_inputs = True
    required_tools = ('read_inputs', 'write')
    required_model_capabilities = ('text', 'tool_calls')
    limits = ProfileLimits(max_input_bytes=INPUT_MAX_BYTES, max_input_total_bytes=INPUT_MAX_BYTES,
        max_input_files=1, max_artifact_bytes=OUTPUT_MAX_BYTES,
        max_artifact_file_bytes=OUTPUT_MAX_BYTES, max_artifact_files=1)

    def validate_task(self, task):
        fields = {'input_sha256', 'evaluation_skill_binding'}
        require(type(task) is dict and fields <= set(task) <= fields | {'check_spatial_review'}
                and _checksum(task['input_sha256'])
                and ('check_spatial_review' not in task or task['check_spatial_review'] is True),
                'joint_plan_editorial_task_invalid')
        validate_binding(task['evaluation_skill_binding'], expected_skill_id=EDITORIAL_SKILL_ID)

    def _input(self, workspace, task, input_root=None):
        self.validate_task(task)
        root = Path(input_root) if input_root is not None else Path(workspace) / 'inputs'
        raw = _read(root, INPUT_NAME, INPUT_MAX_BYTES)
        document = validate_input(decode_video_json(raw))
        require(canonical_bytes(document) == raw and hashlib.sha256(raw).hexdigest() == task['input_sha256']
                and document['skill_sha256'] == task['evaluation_skill_binding']['sha256']
                and task.get('check_spatial_review', False)
                    == any('spatial_review' in shot for shot in document['draft']['shots']),
                'joint_plan_editorial_input_binding_mismatch')
        entries = list(root.iterdir())
        require(entries == [root / INPUT_NAME], 'joint_plan_editorial_unexpected_input')
        return document

    def validate_inputs(self, workspace, task, *, input_root=None):
        self._input(workspace, task, input_root)

    def build_prompt(self, task):
        self.validate_task(task)
        files = task['evaluation_skill_binding']['files']
        prompt = (verified_bundle()['CONTRACT.md'] + '\nImmutable review input: ' + INPUT_NAME + '\nInput SHA-256: '
                  + task['input_sha256'] + '\n\n' + files['SKILL.md'] + '\n\n' + files['references/guidance.md'])
        if task.get('check_spatial_review'):
            prompt += (
                '\n\nCheck whether each planned spatial_review reflects the relationships that carry the shot. '
                'If perspective, relative scale, occlusion or lighting is central to its effect and the draft '
                'omits an observable check for that relationship, name the gap in a finding. '
                'Apply the planned visual conventions for diagrams and stylized scenes.'
            )
        return prompt

    def collect_output(self, workspace, envelope, proof):
        require(type(proof) is StopEvidence and proof.execution_id == envelope.attempt_id
                and proof.all_writers_stopped is True and bool(proof.resource_ids), 'writers_not_stopped')
        require(envelope.profile == PROFILE and envelope.profile_revision == '1',
                'joint_plan_editorial_profile_binding_mismatch')
        require(not envelope.checkpoint_inputs and envelope.checkpoint_ref is None
                and len(envelope.inputs) == 1 and envelope.inputs[0].name == INPUT_NAME
                and envelope.inputs[0].sha256 == envelope.task['input_sha256'],
                'joint_plan_editorial_input_binding_mismatch')
        context = self._input(workspace, envelope.task)
        review = validate_review(decode_video_json(_read(workspace, 'output.json', OUTPUT_MAX_BYTES)), context)
        result = dict(schema_version=OUTPUT_SCHEMA, input_sha256=envelope.task['input_sha256'],
                      skill_sha256=context['skill_sha256'], review=review)
        return [InlineFile.from_bytes(RESULT_NAME, canonical_bytes(result))]
