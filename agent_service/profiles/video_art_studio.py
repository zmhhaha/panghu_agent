"""One bounded, read-only art commission for the Pi worker.

The controller owns the render, revision schedule and publication. The caller
also verifies delivery of the actual image bytes against the stopped attempt.
"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import os
import re

from ..contracts import InlineFile, ServiceError, canonical_bytes, digest
from ..engines import StopEvidence
from ..evaluation_skills import (ART_DESIGN_SKILL_ID, PERFORMANCE_SKILL_ID,
    check_review_contract, render_studio_review, validate_aesthetics, validate_binding)
from .base import ProfileLimits
from .evaluation_skill_task import FIELD
from .video import _read, decode_video_json
from .video_animation_review import MAX_IMAGE_BYTES, _image_header


PROFILE = 'video.art-studio.v1'
TASK_TIMEOUT_SECONDS = 1800
PROFILE_REVISION = '3'
INPUT_NAME, INPUT_ROLE = 'art-studio.json', 'art_studio_input'
RESULT_NAME, IMAGE_NAME = 'art-studio-result.json', 'sheet.png'
INPUT_SCHEMA, RESULT_SCHEMA = 'video.art-studio-input.v1', 'video.art-studio-result.v1'
INPUT_MAX_BYTES, OUTPUT_MAX_BYTES = 1024 * 1024, 256 * 1024
BUNDLE_REVISION = 'video-art-studio-v1'
BUNDLE_ROOT = Path(__file__).resolve().parent.parent / 'resources' / BUNDLE_REVISION
BUNDLE_FILES = frozenset({'CONTRACT.md'})
BUNDLE_MANIFEST_SHA256 = '8640d4d6c7c2934b6c8b69722f9c937042210f488765c88142e2005b2f3d082e'
REVIEWS = {'art-review': ART_DESIGN_SKILL_ID, 'performance-review': PERFORMANCE_SKILL_ID}
MODES = frozenset({'character', 'artwork', 'performance', *REVIEWS})


def require(condition, code='art_studio_input_invalid', status=422):
    if not condition:
        raise ServiceError(code, status)


def _checksum(value):
    return type(value) is str and re.fullmatch('[a-f0-9]{64}', value)


def _text(value, limit):
    return type(value) is str and 0 < len(value) <= limit and value.strip() and all(
        (ord(c) >= 32 or c in '\r\n\t') and not 0xD800 <= ord(c) <= 0xDFFF for c in value)


def verified_bundle():
    manifest = _read(BUNDLE_ROOT, 'manifest.json', 65536)
    require(sha256(manifest).hexdigest() == BUNDLE_MANIFEST_SHA256, 'art_studio_bundle_changed')
    raw = _read(BUNDLE_ROOT, 'CONTRACT.md', 128 * 1024)
    require(decode_video_json(manifest) == dict(bundle_revision=BUNDLE_REVISION, automatic_updates=False,
        upstream_content_vendored=False, license='MIT',
        local_files=[dict(path='CONTRACT.md', sha256=sha256(raw).hexdigest())]), 'art_studio_bundle_changed')
    return {'CONTRACT.md': raw.decode('utf-8')}


def _frame(data):
    require(type(data) is bytes and 0 < len(data) <= MAX_IMAGE_BYTES, 'art_studio_sheet_invalid')
    _image_header(data, IMAGE_NAME)
    return dict(frame_id='sheet', file_name=IMAGE_NAME, sha256=sha256(data).hexdigest())


def build_input(mode, context, poster=None):
    frames = [] if poster is None else [_frame(poster)]
    return validate_input(dict(schema=INPUT_SCHEMA, mode=mode, context=context, observation=dict(frames=frames)))


def validate_input(document):
    require(type(document) is dict and set(document) == {'schema', 'mode', 'context', 'observation'}
            and document['schema'] == INPUT_SCHEMA and type(document['mode']) is str and document['mode'] in MODES)
    mode, ctx, observation = document['mode'], document['context'], document['observation']
    require(type(ctx) is dict and set(ctx) == {'system', 'task'} and _text(ctx['system'], 32 * 1024)
            and type(ctx['task']) is dict and type(observation) is dict and set(observation) == {'frames'})
    frames = observation['frames']
    require(type(frames) is list and len(frames) <= 1 and all(
        type(row) is dict and set(row) == {'frame_id', 'file_name', 'sha256'}
        and row['frame_id'] == 'sheet' and row['file_name'] == IMAGE_NAME and _checksum(row['sha256'])
        for row in frames), 'art_studio_sheet_invalid')
    if mode in REVIEWS or mode == 'performance':
        require(frames, 'art_studio_sheet_required')
    require(len(canonical_bytes(document)) <= INPUT_MAX_BYTES, 'art_studio_input_too_large', 413)
    return deepcopy(document)


def _validate_review(value, frames):
    require(set(value) == {'passed', 'summary', 'issues', 'aesthetics'} and type(value['passed']) is bool
            and _text(value['summary'], 400) and type(value['issues']) is list and len(value['issues']) <= 6
            and all(_text(problem, 400) for problem in value['issues'])
            and value['passed'] == (not value['issues']), 'art_studio_review_invalid')
    validate_aesthetics(value, frames)
    require(any(item['frame_ids'] for item in value['aesthetics'].values()), 'art_studio_sheet_evidence_required')


def validate_result(document, input_sha256, input_document=None):
    source = validate_input(input_document)
    mode = source['mode']
    require(type(document) is dict and set(document) == {'schema', 'input_sha256', 'mode', 'result'}
            and document['schema'] == RESULT_SCHEMA and document['mode'] == mode
            and document['input_sha256'] == input_sha256 == digest(source)
            and type(document['result']) is dict, 'art_studio_result_binding_mismatch')
    # Full shape/geometry validation stays with the drawing compiler. The worker
    # confines each mode to the appropriate output and owns the review contract.
    value = document['result']
    if mode in REVIEWS:
        _validate_review(value, source['observation']['frames'])
    elif mode == 'performance':
        require(set(value) in ({'keys'}, {'keys', 'motion'}) and type(value['keys']) is list
                and bool('motion' in value) == bool(source['context']['task'].get('story_action')),
                'art_studio_acting_invalid')
    else:
        fields = {'artwork': {'proportions', 'art'}, 'character': {'proportions', 'palette', 'features', 'details'}}
        require(set(value) == fields[mode], 'art_studio_result_invalid')
    require(len(canonical_bytes(document)) <= OUTPUT_MAX_BYTES, 'art_studio_result_too_large', 413)
    return deepcopy(document)


class VideoArtStudioProfile:
    name = PROFILE
    task_schema, output_schema = 'video-art-studio.v1', 'video-art-studio-output.v1'
    supports_inputs = True
    input_schemas = frozenset({INPUT_SCHEMA})
    required_tools = ('read_inputs', 'write')
    required_model_capabilities = ('text', 'tool_calls', 'vision')
    limits = ProfileLimits(max_input_bytes=MAX_IMAGE_BYTES, max_input_total_bytes=INPUT_MAX_BYTES + MAX_IMAGE_BYTES,
        max_input_files=2, max_artifact_bytes=OUTPUT_MAX_BYTES, max_artifact_file_bytes=OUTPUT_MAX_BYTES,
        max_artifact_files=1)

    def __init__(self, revision='1'):
        if revision not in {'1', PROFILE_REVISION}:
            raise ValueError('No reviewed profile implementation')
        self.profile_revision = revision
        if revision == PROFILE_REVISION:
            self.collect_output_with_host_evidence = self._collect_with_evidence

    def validate_task(self, task):
        require(type(task) is dict and set(task) in ({'input_sha256'}, {'input_sha256', FIELD})
                and _checksum(task['input_sha256']), 'art_studio_task_invalid')
        if FIELD in task:
            binding = validate_binding(task[FIELD])
            require(binding['skill_id'] in REVIEWS.values() and 'aesthetics' in binding,
                    'art_studio_skill_invalid')

    def _input(self, workspace, task, *, input_root=None):
        self.validate_task(task)
        root = Path(workspace) / 'inputs' if input_root is None else Path(input_root)
        raw = _read(root, INPUT_NAME, INPUT_MAX_BYTES)
        source = validate_input(decode_video_json(raw))
        require(raw == canonical_bytes(source) and task['input_sha256'] == sha256(raw).hexdigest(),
                'art_studio_input_changed')
        skill = REVIEWS.get(source['mode'])
        require((skill is not None) == (FIELD in task) and (not skill or task[FIELD]['skill_id'] == skill),
                'art_studio_skill_mismatch')
        frames = source['observation']['frames']
        require({path.name for path in root.iterdir()} == {INPUT_NAME, *(row['file_name'] for row in frames)},
                'art_studio_files_invalid')
        if frames:
            require(_frame(_read(root, IMAGE_NAME, MAX_IMAGE_BYTES)) == frames[0], 'art_studio_sheet_changed')
        return source

    def validate_inputs(self, workspace, task, *, input_root=None):
        self._input(workspace, task, input_root=input_root)

    def build_prompt(self, task):
        self.validate_task(task)
        prompt = verified_bundle()['CONTRACT.md'] + '\nFrozen input SHA-256 ' + task['input_sha256']
        if FIELD in task:
            prompt, _ = render_studio_review(prompt, task[FIELD], expected_skill_id=task[FIELD]['skill_id'])
        return prompt

    def create_native_completion(self, workspace, task):
        # Revision 1 retains its original agent_end completion contract.
        if self.profile_revision != PROFILE_REVISION:
            return None
        return ArtStudioNativeCompletion(self, workspace, task)

    def _validated_output(self, workspace, task, *, source=None, expected_write=None):
        """Validate a stopped candidate independently of visual acceptance."""
        if source is None:
            verified_bundle()
            source = self._input(workspace, task)
        raw = _read(workspace, 'output.json', OUTPUT_MAX_BYTES)
        if expected_write is not None:
            require((sha256(raw).hexdigest(), len(raw)) == expected_write, 'art_studio_output_write_mismatch')
        result = decode_video_json(raw)
        document = validate_result(dict(schema=RESULT_SCHEMA, input_sha256=task['input_sha256'],
            mode=source['mode'], result=result), task['input_sha256'], source)
        if FIELD in task:
            check_review_contract(result, task[FIELD])
        return document

    def _collect_with_evidence(self, workspace, envelope, proof, evidence):
        # The host uses a fresh profile. Bind its independent read to the
        # receipt retained by the runtime, never to a workspace sidecar.
        require(evidence is not None, 'art_studio_output_not_written')
        return self.collect_output(workspace, envelope, proof, expected_write=evidence)

    def collect_output(self, workspace, envelope, proof, *, expected_write=None):
        require(type(proof) is StopEvidence and proof.execution_id == envelope.attempt_id
                and proof.all_writers_stopped is True and proof.resource_ids, 'writers_not_stopped')
        require(envelope.profile == PROFILE and envelope.profile_revision == self.profile_revision,
                'art_studio_profile_mismatch')
        verified_bundle()
        task = envelope.task
        source = self._input(workspace, task)
        expected = {INPUT_NAME: task['input_sha256'], **{row['file_name']: row['sha256']
                    for row in source['observation']['frames']}}
        require(not envelope.checkpoint_inputs and envelope.checkpoint_ref is None
                and len(envelope.inputs) == len(expected)
                and {row.name: row.sha256 for row in envelope.inputs} == expected, 'art_studio_input_changed')
        document = self._validated_output(workspace, task, source=source, expected_write=expected_write)
        return [InlineFile.from_bytes(RESULT_NAME, canonical_bytes(document))]


class ArtStudioNativeCompletion:
    """Keep only the latest native output receipt. A write never ends a turn."""

    reserve_seconds = 10.0

    def __init__(self, profile, workspace, task):
        profile.validate_task(task)
        self.profile = profile
        self.workspace = Path(workspace).absolute()
        self.task = deepcopy(task)
        self._write_id = None
        self._expected_write = None
        self._successful = False
        self.verified_write = None

    def observe(self, event):
        if event.get('toolName') != 'write':
            return
        self.verified_write = None
        identity = event.get('toolCallId')
        if event.get('type') == 'tool_execution_end':
            if identity != self._write_id or event.get('isError') is not False:
                self._expected_write = None
            else:
                self._successful = True
            return
        if event.get('type') != 'tool_execution_start':
            return
        # The only allowed output is output.json. Even a malformed replacement
        # invalidates the earlier receipt before any of its fields are read.
        self._write_id = self._expected_write = None
        self._successful = False
        args = event.get('args')
        if type(args) is not dict or type(identity) is not str or not 0 < len(identity) <= 200:
            return
        name, content = args.get('path'), args.get('content')
        if (type(name) is not str or '\x00' in name
                or Path(os.path.abspath(self.workspace / name)) != self.workspace / 'output.json'
                or type(content) is not str or not 0 < len(content) <= OUTPUT_MAX_BYTES):
            return
        # Match Node's UTF-8 encoding, including replacement of unpaired surrogates.
        raw = content.encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'replace').encode('utf-8')
        if len(raw) <= OUTPUT_MAX_BYTES:
            self._write_id = identity
            self._expected_write = sha256(raw).hexdigest(), len(raw)

    def validate_stopped_output(self, *, allow_pending=False):
        # Only a deadline stop may interrupt delivery of the last write's end
        # event. The complete file must still match the observed start bytes.
        require(self._expected_write is not None and (self._successful or allow_pending),
                'art_studio_output_not_written')
        document = self.profile._validated_output(self.workspace, self.task, expected_write=self._expected_write)
        self.verified_write = self._expected_write
        return document
