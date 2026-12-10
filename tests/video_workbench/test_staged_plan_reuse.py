"""Child stage reuse verifies the old chain and binds a new one."""
from copy import deepcopy
from uuid import uuid4

import pytest

from agent_service.animation_skills_contract import freeze_skill_catalog
from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_staged import PROMPT_SHA256S, STAGED_INSTRUCTION_REVISION
from agent_service.profiles.video_joint_plan_staged_contract import (
    CREATIVE_STAGES, SCRIPT_FIELDS, make_creative_input, make_creative_result, make_creative_step_input,
    make_technical_input, validate_technical_result,
)
from video_workbench.mixed_rendering import planning_method_task
from video_workbench.staged_plan_reuse import rebuild_creative_prefix

from test_joint_plan_gateway import document
from test_staged_joint_plan_api import StagedGateway, creative_result


def with_catalog(planning, consumer_id):
    planning['skill_catalog'] = freeze_skill_catalog([], recipient_owner='reviewer', consumer_id=consumer_id,
        task_sha256=digest(planning_method_task(planning)), allowed_engines=planning['allowed_engines'])
    return planning


@pytest.fixture
def staged_lineage():
    project_id, op_id, version_id = (str(uuid4()) for _ in range(3))
    planning = with_catalog(dict(document(), schema_version='video-joint-plan-input.v2'), 'source-job')
    binding = dict(project_id=project_id, project_revision=1, project_input_sha256='a' * 64,
        workflow_brief_generation=2, instruction_revision=STAGED_INSTRUCTION_REVISION,
        prompt_sha256s=deepcopy(PROMPT_SHA256S), library_binding=dict(batch_id='source', release_id='release-1',
            release_sha256='b' * 64, publisher_owner='publisher', release_sequence=1),
        agent_routes=dict(creative=dict(profile='video.joint-plan-creative.v1', model='frozen-creative'),
                          technical=dict(profile='video.joint-plan-technical.v1', model='frozen-technical')),
        rendering_capabilities=dict(engines=['html-svg']), use_wikiskill=True)
    original_input = make_creative_input(planning, binding)
    original_result = creative_result(original_input)
    technical = make_technical_input(original_input, original_result)
    wire_result = StagedGateway('technical').collect(str(uuid4()), digest(technical), technical)
    v2 = validate_technical_result(wire_result, technical)['result']
    staged = dict(phase='technical', binding=binding, creative_input_sha256=digest(original_input),
        creative_result_sha256=digest(original_result), creative_result=original_result,
        creative_job_id=str(uuid4()))
    staged['independent'] = dict(steps={row['step']: dict(status='confirmed', job_id=str(uuid4()),
        stage={key: value for key, value in row.items() if key != 'result'}) for row in original_result['stages']})
    operation = dict(id=op_id, project_id=project_id, version_id=version_id, input_sha256=digest(planning),
        document=planning, staged=staged)
    version = dict(id=version_id, project_id=project_id, operation_id=op_id, input_sha256=digest(planning),
        result=v2, staged={key: staged[key] for key in ('creative_input_sha256', 'creative_result_sha256')})
    child_planning = dict(planning, refinement=dict(version_id=version_id, notes=['保持蓝色任务卡。'],
        previous_plan={key: v2[key] for key in (*SCRIPT_FIELDS, 'scenes')}))
    child_binding = dict(binding, project_revision=2, library_binding=dict(binding['library_binding'], batch_id='child'))
    child = make_creative_input(with_catalog(child_planning, 'child-job'), child_binding)
    return operation, version, child


@pytest.mark.parametrize('step, count', [('script', 0), ('narration', 1), ('storyboard', 2), ('technical', 3)])
def test_reuse_builds_only_the_confirmed_prefix_and_rebinds_its_receipts(staged_lineage, step, count):
    operation, version, child = staged_lineage
    before = deepcopy(operation)
    records = rebuild_creative_prefix(operation, version, child, restart_step=step)
    assert list(records) == list(CREATIVE_STAGES[:count])
    assert operation == before
    if step in CREATIVE_STAGES:
        next_input = make_creative_step_input(child, step, {
            key: value['stage']['result'] for key, value in records.items()})
        assert next_input['prior'] == [record['stage'] for record in records.values()]
    for index, record in enumerate(records.values()):
        original = operation['staged']['creative_result']['stages'][index]
        receipt = record['reuse']
        assert record['status'] == 'confirmed' and record['job_id'] is None
        assert record['stage']['result'] == original['result']
        assert record['stage']['output_sha256'] == original['output_sha256']
        assert record['stage']['input_sha256'] != original['input_sha256']
        assert receipt['parent_version_id'] == version['id']
        assert receipt['parent_job_id'] == operation['staged']['independent']['steps'][original['step']]['job_id']
        assert receipt['parent_creative_result_sha256'] == operation['staged']['creative_result_sha256']
        assert receipt['sha256'] == digest({key: value for key, value in receipt.items() if key != 'sha256'})


def test_reuse_retains_provenance_across_multiple_refinements(staged_lineage):
    operation, version, child = staged_lineage
    records = rebuild_creative_prefix(operation, version, child, restart_step='technical')
    result = make_creative_result(child, {step: record['stage']['result'] for step, record in records.items()})
    technical = make_technical_input(child, result)
    wire_result = StagedGateway('technical').collect(str(uuid4()), digest(technical), technical)
    v2 = validate_technical_result(wire_result, technical)['result']
    op_id, version_id = str(uuid4()), str(uuid4())
    planning = child['planning_input']
    staged = dict(phase='technical', binding=child['binding'], creative_input_sha256=digest(child),
        creative_result_sha256=digest(result), creative_result=result, independent=dict(steps=records))
    operation = dict(operation, id=op_id, version_id=version_id, input_sha256=digest(planning), document=planning,
        staged=staged)
    version = dict(version, id=version_id, operation_id=op_id, input_sha256=digest(planning), result=v2,
        staged={key: staged[key] for key in ('creative_input_sha256', 'creative_result_sha256')})
    next_planning = dict(planning, refinement=dict(version_id=version_id, notes=['保留开场。'],
        previous_plan={key: v2[key] for key in (*SCRIPT_FIELDS, 'scenes')}))
    next_input = make_creative_input(with_catalog(next_planning, 'grandchild-job'), child['binding'])
    reused = rebuild_creative_prefix(operation, version, next_input, restart_step='narration')['script']['reuse']
    assert reused['parent_job_id'] is None
    assert reused['parent_reuse_sha256'] == records['script']['reuse']['sha256']

    records['script']['reuse']['parent_version_id'] = str(uuid4())
    with pytest.raises(ServiceError, match='joint_plan_creative_reuse_source_invalid'):
        rebuild_creative_prefix(operation, version, next_input, restart_step='narration')


@pytest.mark.parametrize('change', ['source', 'brief', 'brief_generation', 'source_binding', 'model',
    'library_release', 'renderer', 'instruction_revision', 'prompt'])
def test_changed_dependency_cannot_reuse_parent_prefix(staged_lineage, change):
    operation, version, child = staged_lineage
    planning, binding = child['planning_input'], child['binding']
    if change == 'source':
        planning['project']['script'] += '  新来源。'
    elif change == 'brief':
        planning['brief']['goal'] = '另一个主题'
    elif change == 'brief_generation':
        binding['workflow_brief_generation'] += 1
    elif change == 'source_binding':
        binding['project_input_sha256'] = 'c' * 64
    elif change == 'model':
        binding['agent_routes']['creative']['model'] = 'different-model'
    elif change == 'library_release':
        binding['library_binding']['release_sha256'] = 'c' * 64
    elif change == 'renderer':
        binding['rendering_capabilities']['engines'].append('three')
    elif change == 'instruction_revision':
        binding['instruction_revision'] = 'joint-plan-staged-instructions-3'
    else:
        binding['prompt_sha256s']['script'] = 'c' * 64
    with_catalog(planning, 'child-job')
    with pytest.raises(ServiceError, match='joint_plan_creative_reuse_dependencies_changed'):
        rebuild_creative_prefix(operation, version, child, restart_step='storyboard')


@pytest.mark.parametrize('change, code', [
    ('legacy', 'joint_plan_creative_reuse_source_invalid'),
    ('digest', 'joint_plan_creative_result_binding_mismatch'),
    ('unconfirmed', 'joint_plan_creative_reuse_source_invalid'),
    ('other_parent', 'joint_plan_creative_reuse_parent_changed'),
])
def test_rejects_legacy_tampered_or_unconfirmed_stage_sources(staged_lineage, change, code):
    operation, version, child = staged_lineage
    if change == 'legacy':
        operation.pop('staged')
    elif change == 'digest':
        result = operation['staged']['creative_result']
        result['stages'][1]['input_sha256'] = 'c' * 64
        operation['staged']['creative_result_sha256'] = version['staged']['creative_result_sha256'] = digest(result)
    elif change == 'unconfirmed':
        operation['staged']['independent']['steps']['script']['status'] = 'validated'
    else:
        child['planning_input']['refinement']['version_id'] = str(uuid4())
        with_catalog(child['planning_input'], 'child-job')
    with pytest.raises(ServiceError, match=code):
        rebuild_creative_prefix(operation, version, child, restart_step='storyboard')
