"""The new profile reviews only the exact independently submitted draft."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest

from agent_service.contracts import InlineFile, ServiceError, digest
from agent_service.deploy.acceptance_probe import candidate_config
from agent_service.deploy.joint_plan_catalog import prepare_joint_plan_catalog
from agent_service.engines import StopEvidence
from agent_service.evaluation_skills import EDITORIAL_SKILL_ID, EXAMPLE_FILES, SOURCE_REPOSITORY, receipt
from agent_service.profiles import implementation, video_joint_plan_editorial as editorial
from test_animation_review_catalog import IMAGE, public_config
from video_workbench.joint_plan_editorial_gateway import JointPlanEditorialAgentGateway


def editorial_binding(skill_id=EDITORIAL_SKILL_ID):
    files = {'SKILL.md': 'Check whether each planned beat adds a useful audience inference.',
        'references/guidance.md': 'Flag an unexplained change of setting when it confuses the return.'}
    if skill_id != EDITORIAL_SKILL_ID:
        files.update({path: f'Sample for {skill_id} in {path}' for path in EXAMPLE_FILES})
    manifest = [dict(path=path, bytes=len(raw.encode()), sha256=hashlib.sha256(raw.encode()).hexdigest())
                 for path, raw in sorted(files.items())]
    result = dict(schema='video.evaluation-skill-binding.v1', skill_id=skill_id,
        content_version='test-1.0.0', source_repository=SOURCE_REPOSITORY, source_commit='a' * 40,
        catalog_sha256='b' * 64, provenance_sha256='c' * 64,
        framework_recipe_sha256=editorial.BUNDLE_MANIFEST_SHA256,
        package_sha256=digest(dict(skill_id=skill_id, files=manifest)),
        file_manifest=manifest, files=files)
    result['sha256'] = digest(result)
    return result


@pytest.fixture
def binding():
    return editorial_binding()


@pytest.mark.parametrize('spatial_decision', [False, True])
def test_immutable_input_and_stopped_review_artifact(binding, tmp_path, spatial_decision):
    handler = implementation(editorial.PROFILE)
    gateway = JointPlanEditorialAgentGateway(object())
    shot = {'id': 'shot-4', 'narration': '500 seconds is eight minutes and twenty seconds'}
    if spatial_decision:
        shot['spatial_review'] = None
    draft = gateway.document({'audience': 'general'}, {'shots': [shot]}, binding)
    raw = gateway._document_bytes(draft)
    sha256 = hashlib.sha256(raw).hexdigest()
    task = gateway._task(draft, sha256)
    assert task.get('check_spatial_review', False) is spatial_decision
    assert ('omits an observable check' in handler.build_prompt(task)) is spatial_decision
    assert 'evaluation_skill_binding' not in json.loads(raw)
    assert receipt(binding)['source_commit'] == 'a' * 40
    assert [value for value in binding['files'].values() if value in handler.build_prompt(task)] == list(binding['files'].values())
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    (inputs / editorial.INPUT_NAME).write_bytes(raw)
    handler.validate_inputs(tmp_path, task)
    mismatched_task = dict(task)
    if spatial_decision:
        mismatched_task.pop('check_spatial_review')
    else:
        mismatched_task['check_spatial_review'] = True
    with pytest.raises(ServiceError, match='joint_plan_editorial_input_binding_mismatch'):
        handler.validate_inputs(tmp_path, mismatched_task)
    review = dict(verdict='revise', summary='Compress the final conversion beat.', findings=[
        dict(severity='blocking', category='pacing', shot_id='shot-4', evidence='The conversion is already stated.',
            impact='Repeating the calculation dilutes the ending.', recommendation='Use a single spoken result.')
    ])
    (tmp_path / 'output.json').write_text(json.dumps(review), encoding='utf-8')
    envelope = SimpleNamespace(profile=editorial.PROFILE, profile_revision='1', attempt_id='attempt-1',
        task=task, checkpoint_inputs=[], checkpoint_ref=None,
        inputs=[InlineFile.from_bytes(editorial.INPUT_NAME, raw)])
    with pytest.raises(ServiceError, match='writers_not_stopped'):
        handler.collect_output(tmp_path, envelope, StopEvidence('attempt-1', False, ('uid:123',)))
    artifacts = handler.collect_output(tmp_path, envelope, StopEvidence('attempt-1', True, ('uid:123',)))
    result = json.loads(artifacts[0].content())
    assert artifacts[0].name == editorial.RESULT_NAME
    assert gateway.result_validator(result, sha256, draft) == review
    with pytest.raises(ServiceError, match='result_binding_mismatch'):
        gateway.result_validator(result, 'e' * 64, draft)

    for field, replacement in [('shot_id', 'made-up-shot'), ('severity', 'advisory')]:
        tampered = deepcopy(review)
        tampered['findings'][0][field] = replacement
        with pytest.raises(ServiceError, match='result_invalid'):
            editorial.validate_review(tampered, json.loads(raw))
    original_binding = deepcopy(binding)
    original_binding['files']['SKILL.md'] += ' altered'
    with pytest.raises(ServiceError, match='evaluation_skill_binding_changed'):
        gateway.document({'audience': 'general'}, {'shots': [{'id': 'shot-4'}]}, original_binding)


def prepare_editorial(current):
    manifests = {editorial.BUNDLE_REVISION: json.loads((editorial.BUNDLE_ROOT / 'manifest.json').read_bytes())}
    return prepare_joint_plan_catalog(current, worker_image=IMAGE,
        resource_manifests=manifests, source_pool_id='existing-pool', editorial=True)


def test_catalog_prepares_separate_disabled_editorial_route():
    current = public_config()
    merged, hosts, report = prepare_editorial(current)
    host, policy, agent_binding = candidate_config(hosts[editorial.PROFILE])
    assert not host.profile.enabled and not policy.enabled and agent_binding.acceptance is None
    assert merged['routes'][:-1] == current['routes']
    assert merged['callers'][-1]['profiles'] == [editorial.PROFILE]
    assert merged['callers'][-1]['token_ref'] == 'video-joint-plan-editorial'
    assert report['combinations'][0]['max_model_calls_per_attempt'] == 6


def test_staged_editorial_context_binds_fact_evidence_and_worker_confirmations(binding, tmp_path):
    from video_workbench.joint_plan_editorial_review import JointPlanEditorialReview
    from video_workbench.staged_plan_facts import build_staged_fact_review, confirm_staged_facts

    quote = 'Two sails can help show the direction of the wind.'
    brief = dict(audience='General audience', goal='Understand how sails react to wind', tone='precise')
    planned = dict(project=dict(title='Sailing', script=f'Opening. {quote} Closing.', style='Diagrams'),
                   brief=brief, scenes=[], instruction='Use a fixed viewpoint.', allowed_engines=['html-svg'])
    segment = dict(segment_id='sails', source_scene_ids=[], source_quotes=[quote])
    creative = dict(stages=[
        dict(step=name, input_sha256='a' * 64, output_sha256=digest(value), result=value)
        for name, value in (
            ('script', dict(segments=[segment])),
            ('narration', dict(segments=[dict(segment_id='sails', narration=quote,
                                             pronunciation={}, duration_seconds=8)])),
            ('storyboard', dict(scenes=[dict(segment_id='sails', visual_relation='Wind and sails',
                                            narration_excerpt=quote)]))
        )
    ])
    result = dict(summary='Sails respond to wind', understanding_goal=brief['goal'], continuity='Same boat',
        visual_style='Diagrams', scenes=[dict(segment, title='Two sails', narration=quote,
            duration_seconds=8, visual_description='Keep the two sails visible.', visual_steps=['Move the wind arrows'],
            spatial_review=None, rendering_choices={'preferred_engine': 'html-svg'})])
    fact_review = build_staged_fact_review(planned, creative, result)
    version = dict(result=result, editorial_review=dict(draft_sha256=digest(result)), fact_review=fact_review,
                   staged_wikiskill_uses=[dict(id='example', step='storyboard', title='Stage the reveal')])
    technical = dict(creative_input=dict(planning_input=planned,
        binding={'workflow_brief_generation': 2}), creative_result=creative)
    store = SimpleNamespace(version=lambda *_: version, staged_input=lambda _: (technical, digest(technical)))
    gateway = JointPlanEditorialAgentGateway(object())
    workbench = JointPlanEditorialReview(store, gateway)
    operation = dict(owner='owner', version_id='draft', document=planned, staged={}, editorial_skill=binding)

    document = workbench._document(operation)
    staged = document['draft']['staged_context']
    assert staged['draft_sha256'] == digest(result)
    assert [row['step'] for row in staged['stages']] == ['script', 'narration', 'storyboard', 'technical']
    assert staged['stages'][-1]['evidence']['rendering_choices'][0]['scene_id'] == 'sails'
    assert staged['wikiskill_uses'] == version['staged_wikiskill_uses']
    fact, = staged['facts']
    assert fact['quote'] == quote
    origin, = fact['sources']
    assert origin['preceding_context'] == 'Opening. '
    assert origin['following_context'] == ' Closing.'
    version['fact_review'] = confirm_staged_facts(fact_review, fact_review['review_sha256'],
        [fact['id']], basis='human', confirmed_at=100)
    assert workbench._document(operation) == document

    worker = implementation(editorial.PROFILE)
    wire = gateway._document_bytes(document)
    checksum = hashlib.sha256(wire).hexdigest()
    task = gateway._task(document, checksum)
    assert task['check_staged_context'] is True
    assert 'fact_confirmations' in worker.build_prompt(task)
    inputs = tmp_path / 'inputs'
    inputs.mkdir()
    (inputs / editorial.INPUT_NAME).write_bytes(wire)
    worker.validate_inputs(tmp_path, task)
    with pytest.raises(ServiceError, match='joint_plan_editorial_input_binding_mismatch'):
        worker.validate_inputs(tmp_path, {key: value for key, value in task.items() if key != 'check_staged_context'})

    report = dict(verdict='approve', summary='Both wording and diagram match the source.', findings=[],
                  fact_confirmations=[{key: fact[key] for key in ('id', 'binding_sha256')}])
    bound = dict(schema_version=editorial.OUTPUT_SCHEMA, input_sha256=checksum,
                 skill_sha256=binding['sha256'], review=report)
    assert gateway.result_validator(bound, checksum, document) == report
    with pytest.raises(ServiceError, match='joint_plan_editorial_fact_confirmation_invalid'):
        wrong_fact = dict(report, fact_confirmations=[dict(id=fact['id'], binding_sha256='f' * 64)])
        gateway.result_validator(dict(bound, review=wrong_fact), checksum, document)
    general = dict(verdict='approve', summary='Readable draft.', findings=[])
    assert gateway.result_validator(dict(bound, review=general), checksum, document) == general

    legacy = workbench._document({key: value for key, value in operation.items() if key != 'staged'})
    assert 'staged_context' not in legacy['draft']
    assert 'check_staged_context' not in gateway._task(legacy, digest(gateway._model_input(legacy)))
