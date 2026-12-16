"""Independent text review of a frozen joint-plan draft."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

from ..contracts import InlineFile, ServiceError, canonical_bytes, digest
from ..engines import StopEvidence
from ..evaluation_skills import EDITORIAL_SKILL_ID, SCRIPT_SKILL_ID, STORYBOARD_SKILL_ID, validate_binding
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


def expected_skill(draft):
    kind = draft.get('review_kind')
    require(kind in (None, 'script', 'storyboard'), 'joint_plan_editorial_input_invalid')
    return {'script': SCRIPT_SKILL_ID, 'storyboard': STORYBOARD_SKILL_ID, None: EDITORIAL_SKILL_ID}[kind]


def validate_input(document):
    code = 'joint_plan_editorial_input_invalid'
    require(type(document) is dict and set(document) == {'schema_version', 'brief', 'draft', 'skill_sha256'}
            and document['schema_version'] == INPUT_SCHEMA and type(document['brief']) is dict
            and type(document['draft']) is dict and _checksum(document['skill_sha256']), code)
    draft = document['draft']
    skill_id = expected_skill(draft)
    shots = draft.get('shots')
    if skill_id == SCRIPT_SKILL_ID:
        script = draft.get('script')
        require(shots == [] and 'staged_context' not in draft and _checksum(draft.get('sha256'))
                and type(script) is dict and type(script.get('segments')) is list and script['segments']
                and all(type(row) is dict and _text(row.get('segment_id'), 200) for row in script['segments'])
                and len({row['segment_id'] for row in script['segments']}) == len(script['segments'])
                and draft.get('audio_mode') in ('silent', 'narrated') and 'narration' in draft, code)
        if draft['audio_mode'] == 'silent':
            require(draft['narration'] is None, code)
        else:
            narration = draft['narration']
            require(type(narration) is dict and type(narration.get('segments')) is list
                and len(narration['segments']) == len(script['segments'])
                and all(type(s) is dict and type(n) is dict and _text(s.get('segment_id'), 200)
                    and n.get('segment_id') == s['segment_id'] and _text(n.get('narration'), INPUT_MAX_BYTES)
                    for s, n in zip(script['segments'], narration['segments'])), code)
        return document
    if skill_id == STORYBOARD_SKILL_ID:
        require('staged_context' in draft, code)
    require(type(shots) is list and 1 <= len(shots) <= 300
            and all(type(shot) is dict and _text(shot.get('id'), 200) for shot in shots), code)
    require(len({shot['id'] for shot in shots}) == len(shots), code)
    if 'staged_context' in document['draft']:
        _validate_staged_context(document['draft']['staged_context'], document['draft'])
    return document


def _validate_staged_context(staged, draft):
    code = 'joint_plan_editorial_staged_context_invalid'
    fields = {'draft_sha256', 'frozen_brief', 'stages', 'facts', 'wikiskill_uses'}
    if expected_skill(draft) == STORYBOARD_SKILL_ID:
        fields |= {'script_approval', 'recording_timeline', 'recording_timeline_sha256'}
        require(type(staged) is dict and type(staged.get('script_approval')) is dict, code)
        approval = staged['script_approval']
        require(all(_checksum(approval.get(k)) for k in ('input_sha256', 'draft_sha256', 'report_sha256'))
                and type(approval.get('skill')) is dict and approval['skill'].get('skill_id') == SCRIPT_SKILL_ID, code)
        timeline = staged.get('recording_timeline')
        if timeline is None:
            require(staged.get('recording_timeline_sha256') is None, code)
        else:
            from .video_joint_plan_staged_contract import validate_recording_timeline
            validate_recording_timeline(timeline)
            require(staged.get('recording_timeline_sha256') == digest(timeline), code)
    require(type(staged) is dict and set(staged) == fields
            and _checksum(staged['draft_sha256']) and staged['draft_sha256'] == draft.get('sha256')
            and type(staged['frozen_brief']) is dict and type(staged['wikiskill_uses']) is list, code)
    stages = staged['stages']
    require(type(stages) is list and all(type(row) is dict for row in stages)
            and [row.get('step') for row in stages] == ['script', 'narration', 'storyboard', 'technical'], code)
    for stage in stages:
        require(set(stage) == {'step', 'input_sha256', 'output_sha256', 'evidence'}
                and _checksum(stage['input_sha256']) and _checksum(stage['output_sha256'])
                and type(stage['evidence']) is dict, code)
    if staged.get('recording_timeline') is not None:
        require(staged['recording_timeline']['narration_sha256'] == stages[1]['output_sha256'], code)
    facts = staged['facts']
    require(type(facts) is list and all(type(row) is dict and _checksum(row.get('id'))
                and _checksum(row.get('binding_sha256')) and _text(row.get('quote'), 4000)
                and type(row.get('sources')) is list and bool(row['sources']) for row in facts)
            and len({row['id'] for row in facts}) == len(facts), code)


def _writing_evidence(draft, evidence):
    for i, segment in enumerate(draft['script']['segments']):
        prefix = '[' + segment['segment_id'] + '] '
        if evidence.startswith(prefix):
            excerpt = evidence[len(prefix):].strip()
            passages = [segment.get('title'), segment.get('understanding'),
                        *segment.get('key_points', []), *segment.get('source_quotes', [])]
            if draft['narration']:
                passages.append(draft['narration']['segments'][i]['narration'])
            return bool(excerpt) and any(type(text) is str and excerpt in text for text in passages)
    return False


def validate_review(review, input_document):
    code = 'joint_plan_editorial_result_invalid'
    fields = {'verdict', 'summary', 'findings'}
    staged = input_document['draft'].get('staged_context')
    allowed = fields | {'fact_confirmations'} if staged is not None else fields
    require(type(review) is dict and fields <= set(review) <= allowed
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
        if input_document['draft'].get('review_kind') == 'script':
            require(_writing_evidence(input_document['draft'], finding['evidence']),
                    'joint_plan_editorial_evidence_invalid')
    blocking = any(finding['severity'] == 'blocking' for finding in review['findings'])
    require((review['verdict'] == 'revise') == blocking, code)
    if 'fact_confirmations' in review:
        _validate_fact_confirmations(review, staged)
    return review


def _validate_fact_confirmations(review, staged):
    code = 'joint_plan_editorial_fact_confirmation_invalid'
    confirmations = review['fact_confirmations']
    offered = {row['id']: row['binding_sha256'] for row in staged['facts']}
    require(type(confirmations) is list and len(confirmations) <= len(offered)
            and (not confirmations or review['verdict'] == 'approve'), code)
    seen = set()
    for row in confirmations:
        require(type(row) is dict and set(row) == {'id', 'binding_sha256'}
                and _checksum(row['id']) and row['id'] in offered and row['id'] not in seen
                and offered[row['id']] == row['binding_sha256'], code)
        seen.add(row['id'])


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
        optional = {'check_spatial_review', 'check_staged_context'}
        require(type(task) is dict and fields <= set(task) <= fields | optional
                and _checksum(task['input_sha256'])
                and all(task[key] is True for key in optional & task.keys()),
                'joint_plan_editorial_task_invalid')
        binding = validate_binding(task['evaluation_skill_binding'])
        require(binding['skill_id'] in (EDITORIAL_SKILL_ID, SCRIPT_SKILL_ID, STORYBOARD_SKILL_ID),
                'joint_plan_editorial_task_invalid')

    def _input(self, workspace, task, input_root=None):
        self.validate_task(task)
        root = Path(input_root) if input_root is not None else Path(workspace) / 'inputs'
        raw = _read(root, INPUT_NAME, INPUT_MAX_BYTES)
        document = validate_input(decode_video_json(raw))
        require(canonical_bytes(document) == raw and hashlib.sha256(raw).hexdigest() == task['input_sha256']
                and document['skill_sha256'] == task['evaluation_skill_binding']['sha256']
                and expected_skill(document['draft']) == task['evaluation_skill_binding']['skill_id']
                and task.get('check_spatial_review', False)
                    == any('spatial_review' in shot for shot in document['draft']['shots'])
                and task.get('check_staged_context', False) == ('staged_context' in document['draft']),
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
        for filename in ('positive-cases.md', 'negative-cases.md', 'calibration.md'):
            if 'references/' + filename in files:
                prompt += '\n\n' + files['references/' + filename]
        if task['evaluation_skill_binding']['skill_id'] == SCRIPT_SKILL_ID:
            prompt += ('\nThis is the pre-recording writing review. Review draft.script and draft.narration '
                'against their original sources. For silent projects review the script alone. '
                'Use null for shot_id. Format each evidence string exactly as "[segment_id] copied passage" '
                'using the actual ID and one verbatim excerpt of the same segment’s narration, title, '
                'understanding, key_points or source_quotes. Put interpretation in impact. For a gap, quote '
                'the passage where the missing explanation belongs. No shots exist yet.')
        if task['evaluation_skill_binding']['skill_id'] == STORYBOARD_SKILL_ID:
            prompt += ('\nReview the technical choices and proposed shots against the approved writing and, '
                'when supplied, the measured recording_timeline anchors. The anchors do not establish audio '
                'quality. Flag necessary text corrections for controlled rewriting and re-recording.')
        if task.get('check_spatial_review'):
            prompt += (
                '\n\nCheck whether each planned spatial_review reflects the relationships that carry the shot. '
                'If perspective, relative scale, occlusion or lighting is central to its effect and the draft '
                'omits an observable check for that relationship, name the gap in a finding. '
                'Apply the planned visual conventions for diagrams and stylized scenes.'
            )
        if task.get('check_staged_context'):
            prompt += (
                '\n\nReview draft.staged_context against the frozen brief, source evidence and assembled draft. '
                'Use the stage evidence and the technical mapping to locate each problem. Name the affected '
                'step in the finding category. Check factual correctness, completeness of explanation, '
                'narration and visual relationships, and the reasons for deliberate visual changes. '
                'On approval you may add fact_confirmations, an array of {id, binding_sha256}, copying '
                'only current fact IDs and hashes whose exact wording or meaning you checked against their '
                'frozen sources and provided placement. Leave unconfirmed facts out of this array. '
                'When requesting revision, omit fact_confirmations or return an empty array.'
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
