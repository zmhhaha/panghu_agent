"""Image delivery, frozen knowledge and source contracts; no artistic acceptance."""
import base64
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_service.contracts import InlineFile, ServiceError, canonical_bytes, digest
from agent_service.engines import StopEvidence
from agent_service.profiles import implementation, video_reference_learning as protocol
from agent_service.profiles.video_learning_source_handoff import SOURCE_HANDOFF
from agent_service.reference_learning_tools import verified_extensions
from video_workbench.animation_knowledge import AnimationKnowledgeStore
from video_workbench.video_learning_gateway import VideoLearningAuthorGateway, VideoLearningReviewGateway


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC')


def document(mode='create', work_kind='reproduction'):
    frames = []
    if work_kind == 'reproduction':
        frames.append(dict(file_name='reference.png', sha256=hashlib.sha256(PNG).hexdigest(), purpose='reference',media_sha256='a'*64,requested_time=0,actual_pts=0,clip_time=0))
    if mode != 'create':
        frames.append(dict(file_name='output.png', sha256=hashlib.sha256(PNG).hexdigest(), purpose='output',media_sha256='b'*64,requested_time=0,actual_pts=0,clip_time=0))
    return dict(schema=protocol.INPUT_SCHEMA, mode=mode, project_id='picture-1', experiment_id='experiment-1',
        work_kind=work_kind, goal='Learn a paper-like edge, not reference aspect ratio.', criteria=['Irregular ink edge.'],
        constraints=dict(width=1280, height=720, fps=24, duration_seconds=4, allowed_engines=['canvas']),
        observation=dict(frames=frames), base_source=None, feedback='', knowledge_snapshot=None,
        prior_review=None, learned_method=None)


def result(context):
    value = dict(schema=protocol.RESULT_SCHEMA, input_sha256=digest(context), mode=context['mode'],
        source=None, review=None, transfer_task=None, method=None,evidence_scope='sampled_frames_only')
    if context['mode'] == 'create':
        source = dict(engine='canvas', strategy=dict(description='Synthetic source fixture', tradeoffs='No quality evidence.'),
            files={'scene.html': '<canvas></canvas><script src="./scene.js"></script>',
                   'scene.js': 'window.__animationExperiment={seek(t){}};'})
        source['source_sha256'] = protocol.source_sha256(source)
        value['source'] = source
    else:
        value['review'] = dict(score=25, summary='Synthetic static fixture only.',
            issues=['Edge cannot be judged from one pixel.'], stop_recommended=False)
        if context['mode'] == 'transfer_plan':
            value['transfer_task'] = dict(goal='Change foreground structure.', criteria=['Different rock silhouette.'])
    return value


def stage(tmp_path, context):
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    (inputs / protocol.INPUT_NAME).write_bytes(canonical_bytes(context))
    for frame in context['observation']['frames']:
        (inputs / frame['file_name']).write_bytes(PNG)
    return inputs


def test_new_author_and_reviewer_require_direct_vision_without_changing_v2():
    from agent_service.profiles.video_animation_skill_method import VideoAnimationSkillMethodProfile
    for name in (protocol.AUTHOR_PROFILE, protocol.REVIEW_PROFILE):
        profile = implementation(name)
        assert 'vision' in profile.required_model_capabilities
        assert profile.required_tools == ('read_inputs', 'skill_search', 'skill_read', 'write')
    assert 'vision' not in VideoAnimationSkillMethodProfile().required_model_capabilities
    assert protocol.verified_bundle().keys() == protocol.BUNDLE_FILES
    assert verified_extensions()[0].name == 'reference_learning_extension.mjs'


@pytest.mark.parametrize('mode', ['create', 'review', 'transfer_plan'])
def test_mode_contract_and_exact_input_pixels_are_bound(tmp_path, mode):
    value = document(mode)
    inputs = stage(tmp_path, value)
    profile = protocol.VideoReferenceLearningProfile(review=mode != 'create')
    profile.validate_inputs(tmp_path, dict(input_sha256=digest(value)))
    out = result(value)
    assert protocol.validate_result(out, digest(value), value) == out
    (inputs / 'reference.png').write_bytes(PNG + b'changed')
    with pytest.raises(ServiceError, match='image_changed'):
        profile.validate_inputs(tmp_path, dict(input_sha256=digest(value)))


def test_transfer_excludes_original_reference_and_review_requires_real_output():
    value = document('review')
    value['observation']['frames'] = value['observation']['frames'][:1]
    with pytest.raises(ServiceError, match='rendered_output_required'):
        protocol.validate_input(value)
    value = document(work_kind='transfer')
    assert protocol.validate_input(value) == value
    value['observation']['frames'] = document()['observation']['frames']
    with pytest.raises(ServiceError, match='transfer_reference_forbidden'):
        protocol.validate_input(value)


def test_comparison_requires_supplied_baseline_and_finite_enum():
    value = document('review')
    out = result(value)
    for preferred in ('other', {}, 'baseline'):
        out['review']['preferred'] = preferred
        with pytest.raises(ServiceError, match='comparison_invalid'):
            protocol.validate_result(out, digest(value), value)
    value['observation']['frames'].append(dict(file_name='baseline.png',
        sha256=hashlib.sha256(PNG).hexdigest(), purpose='baseline',media_sha256='c'*64,requested_time=0,actual_pts=0,clip_time=0))
    out = result(value)
    out['review'].update(preferred='baseline', comparison='Output loses the baseline dry brush structure.')
    assert protocol.validate_result(out, digest(value), value) == out


@pytest.mark.parametrize('file_handoff', [False, True])
def test_collector_computes_actual_source_identity_and_requires_proven_stop(tmp_path, file_handoff):
    value = document()
    task_fields = {}
    if file_handoff:
        task_fields['source_handoff'] = SOURCE_HANDOFF
        value.update(task_fields)
    stage(tmp_path, value)
    out = result(value)
    expected = out['source']
    expected['files']['scene.js'] = 'const label = "引号 \\u6c34";\r\nwindow.__animationExperiment = {seek(t){}};\n'
    expected['source_sha256'] = protocol.source_sha256(expected)
    deferred = out['source'] = deepcopy(expected)
    del deferred['source_sha256']
    if file_handoff:
        directory = tmp_path / 'output-source'
        directory.mkdir()
        files = deferred.pop('files')
        for name, content in files.items():
            (directory / name).write_bytes(content.encode('utf-8'))
        deferred['file_names'] = list(files)
    (tmp_path / 'output.json').write_bytes(canonical_bytes(out))
    attempt = str(uuid4())
    envelope = SimpleNamespace(profile=protocol.AUTHOR_PROFILE, profile_revision='1', attempt_id=attempt,
        task=dict(input_sha256=digest(value), **task_fields), checkpoint_ref=None, checkpoint_inputs=[], inputs=[
            InlineFile.from_bytes(protocol.INPUT_NAME, canonical_bytes(value)), InlineFile.from_bytes('reference.png', PNG)])
    stopped = StopEvidence(execution_id=attempt, all_writers_stopped=True, resource_ids=('fixture-writer',))
    profile = protocol.VideoReferenceLearningProfile()
    assert ('output-source/scene.html' in profile.build_prompt(envelope.task)) == file_handoff
    assert ('"file_names":["scene.html","scene.js"]' in profile.build_prompt(envelope.task)) == file_handoff
    collected = profile.collect_output(tmp_path, envelope, stopped)
    assert json.loads(collected[0].content())['source'] == expected
    if file_handoff:
        del envelope.task['source_handoff']
        with pytest.raises(ServiceError, match='input_binding_mismatch'):
            profile.collect_output(tmp_path, envelope, stopped)
        envelope.task.update(task_fields)
    unsafe = StopEvidence(execution_id=attempt, all_writers_stopped=False, resource_ids=('fixture-writer',))
    with pytest.raises(ServiceError, match='writers_not_stopped'):
        protocol.VideoReferenceLearningProfile().collect_output(tmp_path, envelope, unsafe)
    envelope.inputs[-1] = InlineFile.from_bytes('reference.png', PNG + b'changed')
    with pytest.raises(ServiceError, match='input_binding_mismatch'):
        protocol.VideoReferenceLearningProfile().collect_output(tmp_path, envelope, stopped)


@pytest.mark.parametrize('raw,reason,location',[
    (b'{"source":{"files":{"scene.js":"private-source\nnext-line"}}}', 'json_syntax', True),
    (b'{"private-key":1,"private-key":2}', 'duplicate_key', False),
    (b'{"private-value":NaN}', 'non_finite_number', False),
    (b'\xff', 'invalid_utf8', False),
])
def test_output_diagnostics_keep_strict_json_rejection_and_do_not_echo_source(raw,reason,location):
    with pytest.raises(ServiceError) as caught:protocol._decode_author_output(raw)
    error=caught.value
    assert error.code=='invalid_video_json' and error.status==422
    assert error.details['phase']=='collect_output' and error.details['path']=='/output.json'
    assert error.details['reason']==reason
    assert ('line' in error.details)==location
    if location:
        with pytest.raises(json.JSONDecodeError) as parsed:json.loads(raw)
        assert {key:error.details[key] for key in ('line','column','offset')}==dict(
            line=parsed.value.lineno,column=parsed.value.colno,offset=parsed.value.pos)
    assert 'private' not in json.dumps(error.details)


def test_properly_serialized_multiline_source_stays_byte_exact_and_bundle_unchanged(tmp_path):
    value=document();stage(tmp_path,value)
    out=result(value)
    out['source']['files']['scene.js']='window.__animationExperiment={\n  seek(t){}\n};\n'
    out['source']['source_sha256']=protocol.source_sha256(out['source'])
    raw=canonical_bytes(out);(tmp_path/'output.json').write_bytes(raw)
    attempt=str(uuid4())
    envelope=SimpleNamespace(profile=protocol.AUTHOR_PROFILE,profile_revision='1',attempt_id=attempt,
        task=dict(input_sha256=digest(value)),checkpoint_ref=None,checkpoint_inputs=[],inputs=[
            InlineFile.from_bytes(protocol.INPUT_NAME,canonical_bytes(value)),InlineFile.from_bytes('reference.png',PNG)])
    stopped=StopEvidence(execution_id=attempt,all_writers_stopped=True,resource_ids=('fixture-writer',))
    before=protocol.verified_bundle()
    collected=protocol.VideoReferenceLearningProfile().collect_output(tmp_path,envelope,stopped)
    assert json.loads(collected[0].content())['source']==out['source']
    assert (tmp_path/'output.json').read_bytes()==raw
    assert protocol.verified_bundle()==before


def test_source_change_or_wrong_knowledge_policy_cannot_be_hidden(tmp_path):
    value = document()
    out = result(value)
    out['source']['files']['scene.js'] += '// different'
    with pytest.raises(ServiceError, match='source_changed'):
        protocol.validate_result(out, digest(value), value)
    store = AnimationKnowledgeStore(tmp_path / 'wiki.sqlite3')
    value['knowledge_snapshot'] = store.snapshot('fixture-owner')
    value['knowledge_binding'] = dict(enabled=False)
    with pytest.raises(ServiceError, match='disabled_knowledge_present'):
        protocol.validate_input(value)


def test_gateway_author_uploads_actual_reference_and_rejects_changed_bytes_before_upload():
    value = document()
    gateway = VideoLearningAuthorGateway(SimpleNamespace())
    files = {protocol.INPUT_NAME: canonical_bytes(value), 'reference.png': PNG}
    assert gateway._files(value, files) == files
    files['reference.png'] += b'different'
    with pytest.raises(ServiceError, match='frame_integrity'):
        gateway._files(value, files)
    assert VideoLearningReviewGateway.visual_input is VideoLearningAuthorGateway.visual_input is True


@pytest.mark.parametrize('file_handoff', [False, True])
def test_author_gateway_relays_the_handoff_from_frozen_input(file_handoff):
    value = document()
    if file_handoff:
        value['source_handoff'] = SOURCE_HANDOFF
    requests = []

    def submit(request, *, idempotency_key):
        requests.append(request)
        return dict(job_id=str(uuid4()), state='queued', business_ref=request['business_ref'],
                    publication_authorized=False)

    gateway = VideoLearningAuthorGateway(SimpleNamespace(submit=submit))
    gateway.preflight = lambda deadline: dict(max_timeout_seconds=60)
    refs = [dict(input_id=str(uuid4()), sha256=digest(value), path=protocol.INPUT_NAME,
                 role=gateway.input_role),
            dict(input_id=str(uuid4()), sha256=hashlib.sha256(PNG).hexdigest(),
                 path='reference.png', role='animation_frame')]
    gateway.submit('author-fixture', value, time.time() + 60, refs)
    task = requests[0]['task']
    assert task['input_sha256'] == digest(value)
    assert task.get('source_handoff') == value.get('source_handoff')
    assert ('source_handoff' in task) == file_handoff


@pytest.mark.parametrize('files', [[], ['scene.js'], ['scene.html', 'scene.html'],
    ['scene.html', '../scene.js'], ['scene.html', ['scene.js']],
    {'scene.html': 'inlined source'}])
def test_workspace_manifest_requires_unique_supported_source_filenames(tmp_path, files):
    from agent_service.profiles.video_learning_source_handoff import collect_source

    out = dict(source=dict(engine='canvas', strategy={}, file_names=files))
    with pytest.raises(ServiceError, match='learning_source_manifest_invalid'):
        collect_source(tmp_path, out, file_handoff=True)


def test_workspace_manifest_requires_real_utf8_files(tmp_path):
    from agent_service.profiles.video_learning_source_handoff import collect_source

    out = dict(source=dict(engine='canvas', strategy={}, file_names=['scene.html']))
    with pytest.raises(ServiceError, match='learning_source_file_invalid'):
        collect_source(tmp_path, out, file_handoff=True)
    directory = tmp_path / 'output-source'
    directory.mkdir()
    (directory / 'scene.html').write_bytes(b'\xff')
    with pytest.raises(ServiceError, match='learning_source_utf8_invalid'):
        collect_source(tmp_path, out, file_handoff=True)


@pytest.mark.parametrize('raw,reason',[
    (b'{"private-field":"literal\nnewline"}', 'json_syntax'),
    (b'{"private-field":1,"private-field":2}', 'duplicate_key'),
    (b'{"private-field":1e999}', 'non_finite_number'),
])
def test_workspace_metadata_errors_reach_worker_diagnostics_without_raw_text(tmp_path, raw, reason):
    from agent_service.diagnostics import SAFE_OUTPUT_CODES
    from agent_service.profiles.video_learning_source_handoff import read_manifest
    from agent_service.worker_api import _output_failure_diagnostic

    with pytest.raises(ServiceError, match='learning_output_manifest_file_invalid'):
        read_manifest(tmp_path, 1024)
    (tmp_path / 'output.json').write_bytes(raw)
    with pytest.raises(ServiceError, match='learning_output_json_invalid') as caught:
        read_manifest(tmp_path, 1024)
    assert caught.value.code in SAFE_OUTPUT_CODES
    diagnostic = _output_failure_diagnostic('collect_output', caught.value)
    assert diagnostic['classification'] == 'invalid_json' and diagnostic['reason'] == reason
    assert 'private-field' not in json.dumps(diagnostic)


def test_actual_tools_deliver_all_images_but_only_requested_frozen_knowledge(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    value = document('review')
    store = AnimationKnowledgeStore(tmp_path / 'wiki.sqlite3')
    evidence = store.record_experience('fixture-owner', 'brief', 'fixture-1', {'goal': 'Synthetic fixture only.'})
    store.revise_page('fixture-owner', 'ink-edge', dict(title='Ink edge technique',
        content='PRIVATE_BODY_ONLY_ON_REQUEST', applicability=['ink'], limitations=['Static fixture only.']),
        expected_revision=0, evidence_ids=[evidence['id']], change_note='Synthetic tool fixture.')
    value['knowledge_snapshot'] = store.snapshot('fixture-owner', experience_ids=[evidence['id']])
    stage(tmp_path, value)
    module = verified_extensions()[0].resolve().as_uri()
    script = '''
const m=await import(process.argv[1]);
const read=await m.readReferenceInputs({});
const search=await m.searchReferenceSkills({query:'ink'});
const page=await m.readReferenceSkill({page_id:'ink-edge',limit:8});
let unknown=false;try{await m.readReferenceSkill({page_id:'unselected'})}catch{unknown=true}
let path=false;try{await m.searchReferenceSkills({path:'../../other'})}catch{path=true}
process.stdout.write(JSON.stringify({read,search,page,unknown,path}));
'''
    run = subprocess.run([node, '--input-type=module', '-e', script, module], cwd=tmp_path,
        capture_output=True, text=True, encoding='utf-8', timeout=15,
        env={key: val for key, val in os.environ.items()
             if key.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP'}})
    assert run.returncode == 0, run.stderr
    output = json.loads(run.stdout)
    assert 'PRIVATE_BODY_ONLY_ON_REQUEST' not in json.dumps(output['read'])
    assert len([row for row in output['read']['content'] if row['type'] == 'image']) == 2
    for row in output['read']['content']:
        if row['type'] == 'image':
            assert base64.b64decode(row['data']) == PNG
    assert 'ink-edge' in output['search']['content'][0]['text']
    assert json.loads(output['page']['content'][0]['text'])['text'] == 'PRIVATE_'
    assert output['page']['details']['understanding_verified'] is False
    assert output['unknown'] is output['path'] is True


def analysis_document():
    value=document('analyze')
    value['constraints']['duration_seconds']=180.125
    value['observation']['frames']=value['observation']['frames'][:1]
    value['observation']['frames'][0].update(frame_id='reference-1',requested_time=12,actual_pts=12,clip_time=12)
    return value


def analysis_result(context):
    return dict(schema=protocol.RESULT_SCHEMA,input_sha256=digest(context),mode='analyze',source=None,
        review=None,transfer_task=None,method=None,evidence_scope='sampled_frames_only',analysis=dict(
            summary='One sampled candidate state.',candidate_segments=[dict(start_seconds=10,end_seconds=15,
                title='Impact expansion',learning_goal='Learn a causal visual change',difficulty='Between-frame behavior unknown',
                evidence_frame_ids=['reference-1'])],observed_scope='Only one actual image at 12 seconds',
            limitations=['No full playback or audio input.']))


def test_incremental_candidates_require_new_evidence_and_complete_learning_value():
    context = analysis_document()
    context['constraints']['reference_analysis_sampling'] = dict(strategy=protocol.INCREMENTAL_STRATEGY,
        new_frame_ids=['reference-1'])
    out = analysis_result(context)
    validate = lambda: protocol.validate_result(out, digest(context), context)
    row = out['analysis']['candidate_segments'][0]
    with pytest.raises(ServiceError):
        validate()
    row['learning_value'] = dict(aesthetic='Contrast', technical='Masks', transfer='Maps')
    with pytest.raises(ServiceError, match='learning_value_invalid'):
        validate()
    row['learning_value']['novelty'] = 'New edge treatment'
    assert validate() == out
    row.update(end_seconds=12)
    with pytest.raises(ServiceError, match='segment_unobserved'):
        validate()
    out['analysis']['candidate_segments'] = []
    assert validate() == out
    legacy = analysis_document()
    altered = analysis_result(legacy)
    altered['analysis']['candidate_segments'][0]['learning_value'] = row['learning_value']
    with pytest.raises(ServiceError):
        protocol.validate_result(altered, digest(legacy), legacy)


def test_long_source_analysis_is_independent_and_does_not_author_source(tmp_path):
    value=analysis_document()
    assert protocol.validate_input(value)==value
    out=analysis_result(value)
    assert protocol.validate_result(out,digest(value),value)==out
    stage(tmp_path,value)
    profile=protocol.VideoReferenceLearningProfile(review=True)
    profile.validate_inputs(tmp_path,dict(input_sha256=digest(value)))
    out['source']=result(document())['source']
    with pytest.raises(ServiceError,match='analysis_output_invalid'):
        protocol.validate_result(out,digest(value),value)


@pytest.mark.parametrize('change',[
    lambda row:row.update(start_seconds=20,end_seconds=30),
    lambda row:row.update(end_seconds=100),
    lambda row:row.update(evidence_frame_ids=['invented']),
    lambda row:row.update(evidence_frame_ids=[]),
])
def test_analysis_candidates_need_real_in_range_frame_evidence(change):
    value=analysis_document();out=analysis_result(value)
    change(out['analysis']['candidate_segments'][0])
    with pytest.raises(ServiceError,match='analysis_segment'):
        protocol.validate_result(out,digest(value),value)


@pytest.mark.parametrize('start,end,valid', [(10.1,15.1,True), (10,15+1/24,True),
    (10.1,15.2,False), (10,15.0001,False)])
def test_analysis_candidates_can_be_selected_without_changing_their_range(start,end,valid):
    value=analysis_document();out=analysis_result(value)
    out['analysis']['candidate_segments'][0].update(start_seconds=start,end_seconds=end)
    if valid:
        assert protocol.validate_result(out,digest(value),value)==out
    else:
        with pytest.raises(ServiceError,match='analysis_segment_invalid'):
            protocol.validate_result(out,digest(value),value)


def test_create_cannot_propose_a_transfer_before_independent_review():
    value=document();out=result(value)
    out['transfer_task']=dict(goal='Changed content',criteria=['Different geometry'])
    with pytest.raises(ServiceError,match='protocol_invalid'):
        protocol.validate_result(out,digest(value),value)


def test_duplicate_decode_and_fake_motion_or_audio_are_rejected():
    value=document()
    same=deepcopy(value['observation']['frames'][0]);same['file_name']='duplicate.png'
    value['observation']['frames'].append(same)
    with pytest.raises(ServiceError,match='duplicate_decoded_frame'):
        protocol.validate_input(value)
    value=document('review');out=result(value)
    for key in ('motion','audio'):
        out['review'][key]='verified'
        with pytest.raises(ServiceError,match='unobserved_scope'):
            protocol.validate_result(out,digest(value),value)
        out['review'].pop(key)
    out['review']['evidence_frame_ids']=['invented']
    with pytest.raises(ServiceError,match='unknown_evidence_frame'):
        protocol.validate_result(out,digest(value),value)
